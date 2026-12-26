import difflib
import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path("/workspace")


def edit_match(content, target):
    if not target:
        return "Error: old_string is empty. Supply an exact code block."
    first = content.find(target)
    if first != -1:
        second = content.find(target, first + len(target))
        if second == -1:
            return None
        lines = [content.count("\n", 0, first) + 1, content.count("\n", 0, second) + 1]
        return f"Error: old_string appears {content.count(target)} times, including lines {lines[0]} and {lines[1]}. Add exact surrounding context."
    actual = content.splitlines()
    if not actual:
        return "Error: old_string not found. The file is empty."
    expected = next((line.strip() for line in target.splitlines() if line.strip()), target)
    nearby = max(range(len(actual)), key=lambda i: difflib.SequenceMatcher(None, expected, actual[i].strip()).ratio())
    start, end = max(0, nearby - 2), min(len(actual), nearby + 4)
    preview = "\n".join(f"{i + 1}\t{actual[i][:250]}" for i in range(start, end))
    return f"Error: old_string not found. File excerpt at lines {start + 1}-{end} (nearest text):\n{preview}"


def _path(name):
    target = (ROOT / name).resolve()
    if not target.is_relative_to(ROOT) or ".git" in target.relative_to(ROOT).parts:
        raise ValueError(f"Path outside the workspace files: {name}")
    return target


def _run(operation, args):
    if operation in {"bash", "verify_tests"}:
        argv = ["/bin/bash", "-c", args["command"]] if operation == "bash" else args["argv"]
        cwd = ROOT if operation == "bash" else _path(args["cwd"])
        with subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL) as proc:
            head = proc.stdout.read(12000)
            size = len(head)
            while chunk := proc.stdout.read(8192):
                size += len(chunk)
            sys.stdout.write(head.decode("utf-8", "replace"))
            if size > len(head):
                print(f"\n... ({size} bytes, output truncated)")
            return proc.wait()

    if operation in {"glob", "grep"}:
        base = _path(args.get("path", "."))
        if not base.exists():
            raise FileNotFoundError(base)
        pattern = args["pattern"]
        if operation == "glob":
            matches = (item for item in base.glob(pattern)
                       if item.resolve().is_relative_to(ROOT) and ".git" not in item.relative_to(ROOT).parts)
            for number, item in enumerate(matches):
                if number >= 100:
                    print("... (100 matches shown)")
                    break
                print(item.relative_to(ROOT))
            return 0
        regex = re.compile(pattern)
        candidates = [base] if base.is_file() else base.rglob(args.get("include") or "*")
        files_matched = 0
        lines_matched = 0
        for item in candidates:
            if not item.is_file() or item.is_symlink() or not item.resolve().is_relative_to(ROOT):
                continue
            if set(item.relative_to(ROOT).parts) & {".git", ".venv", "node_modules", "__pycache__", "dist", "build"}:
                continue
            files_matched += 1
            with item.open(encoding="utf-8", errors="replace") as file:
                for number, line in enumerate(file, 1):
                    if regex.search(line):
                        print(f"{item.relative_to(ROOT)}:{number}:{line.rstrip()[:1000]}")
                        lines_matched += 1
                        if lines_matched >= 200:
                            print("... (200 matches shown)")
                            return 0
            if files_matched >= 5000:
                print("... (5000 files scanned)")
                break
        return 0

    name = args["file_path"]
    path = _path(name)
    if operation == "write_file":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(args["content"], encoding="utf-8")
        print(f"Wrote {name}")
        return 0
    if operation == "read_file":
        offset, limit = max(1, args["offset"]), max(0, args["limit"])
        with path.open(encoding="utf-8", errors="replace") as file:
            for number, line in enumerate(file, 1):
                if number >= offset + limit:
                    print("... (more lines available)")
                    break
                if number >= offset:
                    print(f"{number}\t{line.rstrip(chr(10))[:4000]}")
        return 0

    old = path.read_text(encoding="utf-8")
    error = edit_match(old, args["old_string"])
    if error is not None:
        print(error)
        return 1
    new = old.replace(args["old_string"], args["new_string"], 1)
    path.write_text(new, encoding="utf-8")
    diff = difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True), f"a/{name}", f"b/{name}")
    print(f"Edited {name}\n" + "".join(diff)[:3000])
    return 0


if __name__ == "__main__":
    with open("/corecoder-input.json", encoding="utf-8") as payload:
        operation, arguments, timeout = json.load(payload)

    def expire(_signum, _frame):
        os.write(2, f"Error: sandbox command timed out after {timeout}s.\n".encode())
        os._exit(124)

    # SDK 客户端异常退出时，容器内的计时器仍会终止命令。
    signal.signal(signal.SIGALRM, expire)
    signal.alarm(timeout)
    # 文件错误返回给模型，容器与 Docker API 错误由宿主直接抛出。
    try:
        sys.exit(_run(operation, arguments))
    except (OSError, UnicodeError, ValueError, re.error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
