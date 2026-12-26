import json
import subprocess
import sys
from types import ModuleType
from unittest.mock import Mock

import pytest

from corecoder.agent import Agent
from corecoder.demo import ScriptedLLM
from corecoder.llm import LLMResponse, ToolCall
from corecoder.memory.project import _symbols
from corecoder.sandbox import Sandbox
from corecoder.tools.todo import TodoWriteTool
from corecoder.trace import Trace
from eval.run_benchmark import load_tasks, print_summary


def test_trace_uses_provider_usage_and_preserves_call_order(tmp_path):
    path = tmp_path / "trace.jsonl"
    agent = Agent(ScriptedLLM([
        LLMResponse(tool_calls=[ToolCall("c1", "todo_write", {}, "expected a JSON object")],
                    prompt_tokens=8, completion_tokens=3, usage_reported=True),
        LLMResponse(content="done"),
    ]), [TodoWriteTool()], trace=Trace(path))
    assert agent.chat("private prompt") == "done"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert [item["event"] for item in events] == ["inference", "tool", "inference"]
    assert events[0]["tools"] == [{"id": "c1", "name": "todo_write"}]
    assert events[0]["ttft_ms"] is None
    assert events[0]["prompt_tokens"] == 8 and events[0]["usage_complete"]
    assert events[1]["status"] == "blocked"
    assert events[2]["ttft_ms"] >= 0 and events[2]["completion_tokens"] is None
    assert "private prompt" not in path.read_text()


def test_tree_sitter_symbol_positions_and_qualification():
    pack = pytest.importorskip("tree_sitter_language_pack")
    python = b"class Repository:\n    def fetch_item(self, item_id: int):\n        return item_id\n"
    symbols = list(_symbols(pack.get_parser("python"), "storage.py", python))
    assert [(s.name, s.line, s.end) for s in symbols] == [("Repository", 1, 3), ("Repository.fetch_item", 2, 3)]
    assert symbols[1].signature == "def fetch_item(self, item_id: int):"
    typescript = b"export class Store { get(id: string) { return id; } }\nconst openStore = () => new Store();"
    symbols = list(_symbols(pack.get_parser("typescript"), "storage.ts", typescript))
    assert [s.name for s in symbols] == ["Store", "Store.get", "openStore"]


@pytest.mark.skipif(sys.platform == "win32", reason="沙盒使用 POSIX 宿主")
def test_sandbox_takes_snapshot_before_timeout_and_restores_workspace(tmp_path, monkeypatch):
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/corecoder-test.sock")
    sandbox_root = tmp_path / "session"
    source = tmp_path / "repo"
    source.mkdir()
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    (source / ".gitignore").write_text("local.env\n")
    (source / "tracked.py").write_text("initial\n")
    (source / "local.env").write_text("private\n")
    subprocess.run(["git", "-C", str(source), "add", "tracked.py"], check=True)

    class ReadTimeout(Exception):
        pass

    class NotFound(Exception):
        pass

    fake = Mock()
    container = fake.containers.create.return_value

    def wait(timeout):
        assert timeout == 1
        (sandbox_root / "work" / "tracked.py").write_text("changed\n")
        (sandbox_root / "work" / "added.py").write_text("added\n")
        raise ReadTimeout()

    container.wait.side_effect = wait
    modules = {
        "docker": {"from_env": lambda **kwargs: fake},
        "docker.errors": {"DockerException": RuntimeError, "ImageNotFound": NotFound, "NotFound": NotFound},
        "docker.types": {"Mount": lambda *args, **kwargs: args, "LogConfig": lambda **kwargs: kwargs},
        "requests.exceptions": {"ReadTimeout": ReadTimeout},
    }
    for key, attributes in modules.items():
        module = ModuleType(key)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, key, module)

    sandbox = Sandbox(source, sandbox_root, "test-image")
    try:
        assert not (sandbox.root / "local.env").exists()
        code, result = sandbox.run("bash", {"command": "test"}, timeout=1)
        assert code == 124 and "timed out" in result
        container.remove.assert_called_once_with(force=True, v=True)
        options = fake.containers.create.call_args.kwargs
        assert options["network_mode"] == "none" and options["read_only"] and options["cap_drop"] == ["ALL"]
        assert options["log_config"]["config"]["max-file"] == "3"
        assert sandbox.changed_files() == ["added.py", "tracked.py"]
        container.wait.side_effect = None
        container.wait.return_value = {"StatusCode": 1}
        container.logs.return_value = b"tests failed"
        assert sandbox.run("bash", {"command": "test"}, timeout=1) == (1, "tests failed")
        assert "Restored" in sandbox.rollback()
        assert sandbox.changed_files() == []
        assert (sandbox.root / "tracked.py").read_text() == "initial\n"
        assert (source / "tracked.py").read_text() == "initial\n"
    finally:
        sandbox.close()


def test_eval_reads_swebench_jsonl_and_marks_missing_token_usage(tmp_path, capsys):
    task = {"instance_id": "owner__repo-1", "repo": "owner/repo", "base_commit": "b" * 40,
            "problem_statement": "Fix the calculation."}
    path = tmp_path / "tasks.jsonl"
    path.write_text(json.dumps(task) + "\n" + json.dumps({**task, "instance_id": "owner__repo-2"}) + "\n")
    assert load_tasks(path)[0] == task
    row = {"rounds": 2, "passed": True, "prompt_tokens": 10, "completion_tokens": 3, "estimated_cost_usd": 0.001}
    print_summary([{**row, "variant": "baseline"}, {**row, "variant": "enhanced", "prompt_tokens": None, "passed": False}])
    result = capsys.readouterr().out
    assert "| baseline | 100.0% (1/1) | 2.0 | 13.0 |" in result
    assert "| enhanced | 0.0% (0/1) | 2.0 | N/A (0/1 complete) |" in result


def test_hybrid_search_exact_semantic_and_incremental_refresh(tmp_path, monkeypatch):
    pytest.importorskip("faiss")
    pytest.importorskip("rank_bm25")
    pytest.importorskip("tree_sitter_language_pack")
    from corecoder.tools.code_search import CodeSearchTool

    seen = []

    class Encoder:
        def __init__(self, **_kwargs):
            pass

        def passage_embed(self, documents, **_kwargs):
            seen.extend(documents)
            for document in documents:
                yield [1, 0] if "flush_cache" in document else [0, 1]

        def query_embed(self, _documents):
            yield [1, 0]

    monkeypatch.setattr("corecoder.tools.code_search._make_encoder", Encoder)
    a, b = tmp_path / "cache.py", tmp_path / "io.py"
    a.write_text("def flush_cache():\n    return True\n")
    b.write_text("def read_record():\n    return None\n")
    tool = CodeSearchTool(tmp_path, files=lambda: ["cache.py", "io.py"])
    assert tool.execute("discard obsolete entries", 1).startswith("cache.py:1-2 flush_cache")
    assert tool.execute("read_record", 1).startswith("io.py:1-2 read_record")
    assert len(seen) == 2
    b.write_text("def read_new_record():\n    return None\n")
    assert tool.execute("read_new_record", 1).startswith("io.py:1-2 read_new_record")
    assert len(seen) == 3
