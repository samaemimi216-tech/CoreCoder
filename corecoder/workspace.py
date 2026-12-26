import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

_NON_CODE = {".md", ".rst", ".txt", ".adoc", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf"}


class Workspace:
    def __init__(self, root, sandbox=None, snapshot_id=None):
        self.root = Path(root).resolve()
        self.sandbox = sandbox
        self.snapshot_id = snapshot_id or uuid4().hex
        self.tree = None
        self.unverified = []
        self.verified = None
        self.running = None

    def _git(self, *args, extra_env=None):
        env = {name: val for name, val in os.environ.items() if not name.startswith("GIT_")}
        env.update(extra_env or {})
        proc = subprocess.run(["git", "-C", str(self.root), *args], check=False, capture_output=True, env=env)
        if proc.returncode:
            raise RuntimeError(f"Git {' '.join(args[:2])}: {proc.stderr.decode(errors='replace').strip()}")
        return proc.stdout

    def _tree(self):
        if self.sandbox is not None:
            return self.sandbox.workspace_tree()
        with TemporaryDirectory(prefix="corecoder-index-") as directory:
            original = self._git("rev-parse", "--git-path", "index").decode().strip()
            source = self.root / original
            index = Path(directory) / "index"
            if source.is_file():
                # 保留索引时间戳，让 Git 仍会复查同一时刻写入的文件。
                shutil.copy2(source, index)
            env = {"GIT_INDEX_FILE": str(index)}
            # 通过单独的 index 获取完整工作树，不改用户的暂存区。
            self._git("add", "-A", "--", ":/", ":!**/.agent/repomap.json", extra_env=env)
            return self._git("write-tree", extra_env=env).decode().strip()

    def _changed(self, before, after):
        if before is None or before == after:
            return []
        args = ("diff-tree", "--no-commit-id", "--name-only", "-r", "-z", before, after)
        raw = self.sandbox._git(*args) if self.sandbox is not None else self._git(*args)
        return sorted(path for path in map(os.fsdecode, raw.split(b"\0")) if path
                      and (Path(path).suffix.lower() not in _NON_CODE or Path(path).name.startswith("requirements"))
                      and ".agent" not in Path(path).parts)

    def _observe(self, tree):
        changed = self._changed(self.tree, tree)
        if changed:
            self.unverified = sorted(set(self.unverified) | set(changed))
            self.verified = None
        self.tree = tree
        return changed

    def begin(self, name, sandbox_snapshot=False):
        self._observe(self._tree())
        checkpoint = None
        if not sandbox_snapshot:
            if self.sandbox is not None:
                checkpoint = self.sandbox.checkpoint()
            else:
                ref = f"refs/corecoder/{self.snapshot_id}"
                found = self._git("for-each-ref", "--format=%(objectname)", ref).decode().strip()
                parent = ("-p", found) if found else ()
                author = {"GIT_AUTHOR_NAME": "CoreCoder", "GIT_COMMITTER_NAME": "CoreCoder",
                          "GIT_AUTHOR_EMAIL": "snapshot@corecoder.local", "GIT_COMMITTER_EMAIL": "snapshot@corecoder.local"}
                checkpoint = self._git("commit-tree", self.tree, *parent, "-m", f"Before {name}", extra_env=author).decode().strip()
                self._git("update-ref", ref, checkpoint)
        self.running = {"name": name, "checkpoint": checkpoint}

    def finish(self, verified_command=None):
        changed = self._observe(self._tree())
        self.running = None
        if verified_command is not None and not changed and self.unverified:
            self.verified = {"argv": verified_command, "paths": self.unverified, "tree": self.tree, "exit_code": 0}
            self.unverified = []

    def refresh(self):
        if self.tree is not None:
            self._observe(self._tree())
        self.running = None

    def state(self):
        return {key: getattr(self, key) for key in ("snapshot_id", "tree", "unverified", "verified", "running")}

    def restore(self, data):
        for key in self.state():
            setattr(self, key, data[key])
        self.refresh()
