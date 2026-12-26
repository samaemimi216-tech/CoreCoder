import json
import os
import shutil
import subprocess
from contextlib import nullcontext
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import ClassVar

from .tools.base import Tool

_BASE = "refs/heads/corecoder"
_UNDO = "refs/corecoder/undo"
_RUNNER = Path(__file__).with_name("sandbox_runner.py").resolve()


def _git_env():
    # 独立 Git 目录不加载宿主的钩子、过滤器或外部 diff 配置。
    return {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "CoreCoder", "GIT_COMMITTER_NAME": "CoreCoder",
            "GIT_AUTHOR_EMAIL": "snapshot@corecoder.local", "GIT_COMMITTER_EMAIL": "snapshot@corecoder.local"}


def _docker_env():
    env = os.environ.copy()
    context = env.get("DOCKER_CONTEXT")
    if env.get("DOCKER_HOST") and not context:
        return env
    cli = shutil.which("docker")
    if cli is None:
        if context:
            raise RuntimeError(f"Docker CLI is required to resolve context {context!r}")
        return env
    command = [cli, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]
    if context:
        command.append(context)
    # SDK 7.1 需要把 CLI 当前上下文显式传成 Docker endpoint。
    try:
        endpoint = subprocess.run(command, check=True, capture_output=True, text=True, timeout=10).stdout.strip()
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"Docker context lookup failed: {exc.stderr.strip()}") from exc
    if not endpoint.startswith("unix://"):
        raise RuntimeError("Docker sandbox requires a local Unix socket for workspace mounts")
    env["DOCKER_HOST"] = endpoint
    for name in ("DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
        env.pop(name, None)
    return env


class Sandbox:
    def __init__(self, source: Path, directory: Path, image: str):
        if os.name != "posix":
            raise RuntimeError("Docker sandbox requires a POSIX host")
        import fcntl

        import docker
        from docker.errors import DockerException, ImageNotFound

        try:
            self.client = docker.from_env(timeout=10, environment=_docker_env())
            try:
                self.client.ping()
                self.client.images.get(image)
            except DockerException:
                self.client.close()
                raise
        except ImageNotFound as exc:
            raise RuntimeError(f"Docker image {image!r} is unavailable locally") from exc
        except DockerException as exc:
            raise RuntimeError(f"Docker daemon unavailable: {exc}") from exc
        self.image = image
        self.directory = directory.resolve()
        self.root = self.directory / "work"
        self._metadata = self.directory / "git"
        self._lock = RLock()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lease = (self.directory / ".lock").open("a")
        try:
            fcntl.flock(self._lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.close()
            raise RuntimeError(f"Sandbox is already in use: {self.directory}") from exc
        try:
            if not self._metadata.exists():
                self._initialize(source.resolve())
            self._git("rev-parse", "--verify", _BASE)
        except BaseException:
            self.close()
            raise

    def close(self):
        self._lease.close()
        self.client.close()

    def _initialize(self, source):
        command = ["git", "-C", str(source), "ls-files", "-z"]
        tracked = subprocess.check_output([*command, "--cached"], env=_git_env())
        untracked = subprocess.check_output([*command, "--others", "--exclude-standard"], env=_git_env())
        self.root.mkdir(parents=True)
        (self.root / ".git").mkdir()
        copied_tracked = []
        tracked_names = set(tracked.split(b"\0"))
        for name in sorted(tracked_names.union(untracked.split(b"\0")) - {b""}):
            relative = Path(os.fsdecode(name))
            if relative.as_posix() == ".agent/repomap.json":
                continue
            path = source / relative
            if path.parent.resolve() != path.parent or not (path.is_symlink() or path.is_file()):
                continue
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target, follow_symlinks=False)
            if name in tracked_names:
                copied_tracked.append(name)
        if os.getuid() == 0:
            # 保持容器非 root，同时让容器用户拥有工作树。
            for path in [self.root, *self.root.rglob("*")]:
                os.chown(path, 65534, 65534, follow_symlinks=False)

        subprocess.run(["git", "init", "--bare", "--template=", str(self._metadata)], check=True,
                       capture_output=True, env=_git_env())
        self._git("config", "core.bare", "false")
        self._git("symbolic-ref", "HEAD", _BASE)
        if copied_tracked:
            self._git("add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
                      input_bytes=b"\0".join(copied_tracked) + b"\0", literal=True)
        self._git("update-ref", _BASE, self._commit())
        self._git("update-ref", _UNDO, self._git("rev-parse", _BASE).decode().strip())

    def _git(self, *args, input_bytes=None, literal=False):
        return subprocess.run(
            ["git", f"--git-dir={self._metadata}", f"--work-tree={self.root}", *args],
            cwd=self.root, env={**_git_env(), **({"GIT_LITERAL_PATHSPECS": "1"} if literal else {})},
            input=input_bytes, stdout=subprocess.PIPE, check=True,
        ).stdout

    def _stage(self):
        self._git("add", "-A", "--", ".", ":!.agent/repomap.json")

    def _commit(self, parent=None):
        self._stage()
        tree = self._git("write-tree").decode().strip()
        args = ("-p", parent) if parent else ()
        return self._git("commit-tree", tree, *args, "-m", "CoreCoder snapshot").decode().strip()

    def workspace_tree(self):
        with self._lock:
            self._stage()
            return self._git("write-tree").decode().strip()

    def checkpoint(self):
        with self._lock:
            parent = self._git("rev-parse", _UNDO).decode().strip()
            checkpoint = self._commit(parent)
            self._git("update-ref", _UNDO, checkpoint, parent)
            return checkpoint

    def files(self):
        out = self._git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
        return [os.fsdecode(name) for name in out.split(b"\0") if name]

    def patch(self):
        with self._lock:
            self._stage()
            return self._git("diff", "--cached", "--binary", "--no-ext-diff", _BASE)

    def apply_patch(self, patch):
        with self._lock:
            self._git("apply", "--binary", "-", input_bytes=patch.encode("utf-8", errors="surrogateescape"))

    def changed_files(self):
        with self._lock:
            self._stage()
            return sorted(os.fsdecode(name) for name in self._git("diff", "--cached", "--name-only", "-z", _BASE).split(b"\0") if name)

    def rollback(self):
        with self._lock:
            checkpoint, base = self._git("rev-parse", _UNDO, _BASE).decode().splitlines()
            if checkpoint == base:
                return "No sandbox checkpoint to roll back."
            previous = self._git("rev-parse", f"{checkpoint}^").decode().strip()
            # 保留回滚前的状态，再恢复上一棵树。
            self._git("update-ref", "refs/corecoder/before-rollback", self._commit(checkpoint))
            self._git("read-tree", "--reset", "-u", checkpoint)
            self._git("update-ref", _UNDO, previous, checkpoint)
            return f"Restored sandbox checkpoint {checkpoint[:12]}."

    def run(self, operation, arguments, timeout=120, *, snapshot=True):
        from docker.errors import NotFound
        from docker.types import LogConfig, Mount
        from requests.exceptions import ReadTimeout

        with (self._lock if snapshot else nullcontext()), NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory) as payload:
            json.dump([operation, arguments, timeout], payload, ensure_ascii=False)
            payload.flush()
            if os.getuid() == 0:
                os.fchown(payload.fileno(), 65534, 65534)
            if snapshot:
                parent = self._git("rev-parse", _UNDO).decode().strip()
                checkpoint = self._commit(parent)
            container = self.client.containers.create(
                self.image, command=["/corecoder-runner.py"], entrypoint=["python3"],
                working_dir="/workspace", user=f"{os.getuid() or 65534}:{os.getgid() or 65534}",
                environment={"HOME": "/tmp", "GIT_OPTIONAL_LOCKS": "0", "PYTHONDONTWRITEBYTECODE": "1"},
                mounts=[Mount("/workspace", str(self.root), "bind"),
                        Mount("/workspace/.git", str(self._metadata), "bind", read_only=True),
                        Mount("/corecoder-runner.py", str(_RUNNER), "bind", read_only=True),
                        Mount("/corecoder-input.json", payload.name, "bind", read_only=True)],
                read_only=True, network_mode="none", cap_drop=["ALL"], security_opt=["no-new-privileges"],
                pids_limit=128, mem_limit="1g", memswap_limit="1g", nano_cpus=1_000_000_000,
                tmpfs={"/tmp": "rw,nosuid,nodev,size=128m,mode=1777"},
                log_config=LogConfig(type="local", config={"max-size": "1m", "max-file": "3"}),
                init=True,
            )
            try:
                if snapshot:
                    self._git("update-ref", _UNDO, checkpoint, parent)
                container.start()
                try:
                    status = container.wait(timeout=timeout)
                except ReadTimeout:
                    code, output = 124, f"Error: sandbox command timed out after {timeout}s."
                else:
                    if status.get("Error"):
                        raise RuntimeError(f"Docker wait failed: {status['Error']}")
                    code = status["StatusCode"]
                    output = container.logs(tail=200).decode("utf-8", "replace")
            finally:
                try:
                    container.remove(force=True, v=True)
                except NotFound:
                    pass
            if snapshot:
                # 只读测试或失败且没有改动的命令不占用回滚栈。
                self._stage()
                if not self._git("diff", "--cached", "--raw", checkpoint):
                    self._git("update-ref", _UNDO, parent, checkpoint)
            return code, output.strip() or "(no output)"


class SandboxTool(Tool):
    fail_fast = True

    def __init__(self, sandbox, native):
        from jsonschema import Draft202012Validator

        self.sandbox = sandbox
        self.name, self.description, self.parameters = native.name, native.description, native.parameters
        self.read_only = native.read_only
        self.workspace_mutation = native.workspace_mutation
        self.sandbox_snapshot = self.workspace_mutation
        self._validator = Draft202012Validator({**self.parameters, "additionalProperties": False})
        if self.name == "bash":
            self.description = "Run bash in the isolated workspace. Each command starts at /workspace; network is disabled."

    def execute(self, **kwargs):
        error = next(self._validator.iter_errors(kwargs), None)
        if error is not None:
            return f"Error: bad arguments for {self.name}: {error.message}"
        timeout = kwargs.pop("timeout", 120) if self.name == "bash" else 30
        if not 1 <= timeout <= 120:
            return "Error: timeout must be between 1 and 120 seconds."
        if self.name == "read_file":
            kwargs = {"offset": 1, "limit": 2000, **kwargs}
        code, result = self.sandbox.run(self.name, kwargs, timeout, snapshot=self.name in {"bash", "edit_file", "write_file"})
        return f"{result}\n[exit code: {code}]" if code else result


class RollbackTool(Tool):
    sandbox_snapshot = True
    name = "rollback"
    description = "Restore the Git checkpoint before the most recent sandbox workspace change."
    parameters: ClassVar[dict] = {"type": "object", "properties": {}}
    fail_fast = True

    def __init__(self, sandbox):
        self.sandbox = sandbox

    def execute(self):
        return self.sandbox.rollback()
