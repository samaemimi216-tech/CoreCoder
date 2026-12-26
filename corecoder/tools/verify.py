import os
import subprocess
import sys
from typing import ClassVar

from .base import Tool


class TestResult(str):
    def __new__(cls, output, exit_code, argv):
        result = super().__new__(cls, f"{output.strip() or '(no output)'}\n[exit code: {exit_code}]")
        result.exit_code = exit_code
        result.argv = argv
        return result


def _test_command(argv):
    if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) or "\0" in arg for arg in argv):
        return False
    if any(arg in {"-h", "--help", "--version", "-V", "--collect-only", "--co", "--list", "--dry-run", "-n", "--fixtures", "--fixtures-per-test", "--if-present"}
           or arg.startswith(("--collect-only=", "--passWithNoTests", "--test.skip")) for arg in argv[1:]):
        return False
    name = argv[0]
    return (name == "pytest"
            or (name in {"python", "python3"} and argv[1:3] in (["-m", "pytest"], ["-m", "unittest"]))
            or (name in {"go", "cargo", "npm", "pnpm", "yarn"} and argv[1:2] == ["test"])
            or (name == "make" and argv[1:] == ["test"]))


class VerifyTestsTool(Tool):
    name = "verify_tests"
    description = (
        "Run a test runner directly, without shell syntax, and record its real exit code. "
        "Use after code changes. Examples: [\"python\",\"-m\",\"pytest\",\"-q\"], [\"npm\",\"test\"], [\"go\",\"test\",\"./...\"]."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {"argv": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                       "cwd": {"type": "string"}, "timeout": {"type": "integer", "minimum": 1, "maximum": 120}},
        "required": ["argv"],
    }
    fail_fast = True

    def __init__(self, workspace):
        self.workspace = workspace
        self.sandbox_snapshot = workspace.sandbox is not None

    def execute(self, argv: list[str], cwd: str = ".", timeout: int = 120) -> str:
        if not _test_command(argv):
            return "Error: provide a supported test runner as argv, without shell syntax or listing modes."
        if not isinstance(cwd, str) or type(timeout) is not int or not 1 <= timeout <= 120:
            return "Error: expected cwd as a path and timeout between 1 and 120 seconds."
        target = (self.workspace.root / cwd).resolve()
        if not target.is_relative_to(self.workspace.root) or not target.is_dir():
            return f"Error: test directory is outside the workspace or missing: {cwd}"
        if self.workspace.sandbox is not None:
            code, out = self.workspace.sandbox.run("verify_tests", {"argv": argv, "cwd": target.relative_to(self.workspace.root).as_posix()}, timeout)
        else:
            command = argv
            if argv[0] in {"python", "python3"}:
                command = [sys.executable, *argv[1:]]
            elif argv[0] == "pytest":
                command = [sys.executable, "-m", "pytest", *argv[1:]]
            env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
            try:
                proc = subprocess.run(command, check=False, cwd=target, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=timeout, env=env)
            except subprocess.TimeoutExpired:
                return TestResult(f"Error: tests timed out after {timeout}s", 124, argv)
            except FileNotFoundError:
                return f"Error: test executable is not installed: {argv[0]}"
            code, out = proc.returncode, proc.stdout
            if len(out) > 16000:
                out = out[:8000] + "\n... (output truncated) ...\n" + out[-8000:]
        if code == 0 and ("Ran 0 tests in" in out or "no tests ran" in out):
            return "Error: the runner reported zero tests. Select actual tests before finishing."
        return TestResult(out, code, argv)
