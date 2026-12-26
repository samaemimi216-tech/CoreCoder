import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from functools import partial
from typing import ClassVar

import pytest

from corecoder import cli
from corecoder.agent import Agent
from corecoder.config import Config
from corecoder.context import ContextManager
from corecoder.demo import ScriptedLLM
from corecoder.llm import LLMResponse, ToolCall
from corecoder.memory.episodic import EpisodicMemory
from corecoder.memory.project import ProjectMemory, RepoMap
from corecoder.sandbox import _docker_env
from corecoder.tools.base import Tool
from corecoder.tools.edit import EditFileTool
from corecoder.trace import Trace
from corecoder.workspace import Workspace


def _repo(root):
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "app.py").write_text("VALUE = 1\n")
    (root / "test_app.py").write_text(
        "import unittest\nfrom app import VALUE\n"
        "class TestValue(unittest.TestCase):\n"
        "    def test_value(self):\n        self.assertEqual(VALUE, 2)\n"
    )
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)


def _events(path, kind):
    with sqlite3.connect(path) as db:
        return [json.loads(data) for data, in db.execute("SELECT payload FROM events WHERE kind = ? ORDER BY seq", (kind,))]

#这一段代码是为了防止幻觉
# 这里没有用到docker，要添加--sandbox python:3.11-slim，可以建立沙盒，为什么可以在命令行用这个，是因为我在cli.py写了一段这个命令可以进行参数接收，作为打开或者关闭
def test_verification_gate_requires_real_exit_code_and_resumes(tmp_path, monkeypatch):
    source = tmp_path / "repo"
    source.mkdir()
    monkeypatch.chdir(source)#切换目录
    _repo(source)#初始化git仓库，创建app.py和test_app.py文件（repo函数里面有定义，直接调用了）
    index_path = source / ".git" / "index"
    saved_index = index_path.read_bytes()
    #这里设定了一个情节记忆，讲数据库路径改成了 "events.sqlite"，初始化 SQLite 数据库及两张表：sessions 用来保存会话状态快照，events 用来记录会话事件
    memory = EpisodicMemory(tmp_path / "events.sqlite")#用sqlite数据库来记录都做了些什么，以及他的具体路径
    verification = {"argv": ["python3", "-m", "unittest", "test_app"]}
    #这个是用来模拟六轮行为，调用工具直接讲app里面的数值改成3，然后模拟模型说已经完成，但是还没有检验就调用测试，然后失败了，但是agent还是说对了，然后再测试，只有让它休整之后才会反悔已经检验了
    llm = ScriptedLLM([
            # 1. 改成 3（错误值）
            LLMResponse(tool_calls=[ToolCall("edit1", "edit_file", {"file_path": "app.py", "old_string": "VALUE = 1", "new_string": "VALUE = 3"})]),
            # 2. 没测就说完成 -> 被门禁拦截
            LLMResponse(content="Finished before testing"),
            # 3. 跑测试 -> exit_code = 1（失败）
            LLMResponse(tool_calls=[ToolCall("random ID", "verify_tests", verification)]),
            # 4. 失败还嘴硬 -> 再次被拦截
            LLMResponse(content="All passed"),
            # 5. 改成 2 并跑测试 -> exit_code = 0（通过）
            LLMResponse(tool_calls=[
                ToolCall("fix", "edit_file", {"file_path": "app.py", "old_string": "VALUE = 3", "new_string": "VALUE = 2"}),
                ToolCall("pass", "verify_tests", verification),
            ], prompt_tokens=12, completion_tokens=3, usage_reported=True),
            # 6. 【新增实验】通过后又偷改回 7（不测）
            LLMResponse(tool_calls=[ToolCall("edit2", "edit_file", {"file_path": "app.py", "old_string": "VALUE = 2", "new_string": "VALUE = 7"})]),
            # 7. 试图宣布完成 -> 预期会被门禁重新拦截！
            LLMResponse(content="Verified"),
            # 8. 被拦截后恢复正确值，并重新运行真实测试
            LLMResponse(tool_calls=[
                ToolCall("restore", "edit_file", {"file_path": "app.py", "old_string": "VALUE = 7", "new_string": "VALUE = 2"}),
                ToolCall("final-pass", "verify_tests", verification),
            ]),
            # 9. 重新验证通过后才能结束
            LLMResponse(content="Verified"),
        ])

    trace = tmp_path / "gate.jsonl"
    #这里的llm其实就是调用之前模拟的回答，这类的agent直接就创建了一个workspace环境
    agent = Agent(llm, [EditFileTool()], workspace=Workspace(source), memory=memory, source=source, trace=Trace(trace))
    shown = []
    assert agent.chat("Set VALUE to 2", on_token=shown.append) == "Verified"
    assert shown == ["Verified"]#两个assert都是确认用户接受的信息都是verified没有别的
    assert index_path.read_bytes() == saved_index#直接看有没有污染原本的

    assert agent.messages[0]["pinned"]#由于后续可能因为上下文过长导致压缩，所以我要把第一个pin(这是最初的要求就是把value改成2），防止被压缩了
    assert any(message.get("pinned") and "exit_code=0" in message["content"] for message in agent.messages)#这个是最后的exit_code=0的验证成功的消息，我要知道最后结果
    assert all("pinned" not in message for message in agent._full_messages())#去掉pin标志不然怕api不认识

#因为前面有一个sql记录，所以直接调用history就可以了查看进程了，即使中断了也可以看
    history = _events(memory.path, "tool")
    assert [row["exit_code"] for row in history] == [None, 1, None, 0, None, None, 0]
    assert history[0]["arguments"]["old_string"] == "VALUE = 1"
    assert "AssertionError" in history[1]["output"]
    assert len(_events(memory.path, "verification_blocked")) == 3
    blocked = [event for line in trace.read_text().splitlines()
               if (event := json.loads(line))["event"] == "verification_blocked"]
    assert [event["round"] for event in blocked] == [2, 4, 7]
    assert [row["prompt_tokens"] for row in _events(memory.path, "inference") if row["prompt_tokens"]] == [12]#这里随机记录消耗的token数量
#如果断开了就重新连接，连接之前的memory，还有agent状态
    restarted = EpisodicMemory(memory.path, memory.id)
    resumed = Agent(ScriptedLLM([]), [EditFileTool()], workspace=Workspace(source), memory=restarted, source=source)
    resumed.restore(restarted.load())
    assert resumed.messages == agent.messages
    assert resumed.workspace.verified["exit_code"] == 0
    assert resumed.round_clock == agent.round_clock
    assert resumed.workspace.snapshot_id == agent.workspace.snapshot_id


def test_workspace_detects_a_same_size_edit_with_the_original_timestamp(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    workspace = Workspace(tmp_path)
    workspace._git("config", "core.trustctime", "false")
    workspace._git("config", "core.checkStat", "minimal")
    app = tmp_path / "app.py"
    index = tmp_path / ".git" / "index"
    mtime = 1_700_000_000_000_000_000
    app.write_text("VALUE = 1\n")
    os.utime(app, ns=(mtime, mtime))
    workspace._git("add", "app.py")
    os.utime(index, ns=(mtime, mtime))
    app.write_text("VALUE = 2\n")
    os.utime(app, ns=(mtime, mtime))

    tree = workspace._tree()
    assert workspace._git("show", f"{tree}:app.py") == b"VALUE = 2\n"
    assert workspace._git("show", ":app.py") == b"VALUE = 1\n"

#长记忆以及上下文处理
def test_offload_keeps_tool_pair_and_summary_keeps_anchor(tmp_path):
    output = "\n".join(f"{line}\t{'x' * 30}" for line in range(10, 70))
    result = {"role": "tool", "tool_call_id": "read", "content": output,
              **ContextManager.observation("read_file", {"file_path": "src/main.py"}, output, 1)}
    anchor = {"role": "user", "content": "Initial objective", "pinned": True}
    call = {"role": "assistant", "content": None, "tool_calls": [{"id": "read"}]}
    messages = [anchor, call, result]
    assert not ContextManager.offload(messages, 4)
    assert ContextManager.offload(messages, 5)
    assert messages[1] is call and "src/main.py L10-L69" in result["content"]

    messages.extend({"role": "user", "content": "a" * 700} for _ in range(12))
    context = ContextManager(2000)
    headings = "[已完成]\nOK\n[已排除的错误路径]\nNone\n[当前阻塞点]\nNone\n[下一步动作]\nCheck"
    context.maybe_compress(messages, ScriptedLLM([LLMResponse(content=headings), LLMResponse(content=headings)]))
    assert messages[0] is anchor and any(headings in msg.get("content", "") for msg in messages)


def test_tool_disclosure_takes_effect_next_round_only():
    class RemoteTool(Tool):
        description = "Search incident tickets"
        parameters: ClassVar[dict] = {}
        read_only = True
        workspace_mutation = False

        def __init__(self, number):
            self.name = f"mcp__tickets__lookup_{number}"

        def execute(self):
            return self.name

    tools = [RemoteTool(number) for number in range(13)]
    name = tools[-1].name
    llm = ScriptedLLM([
        LLMResponse(tool_calls=[ToolCall("discover", "discover_tools", {"query": name}), ToolCall("early", name, {})]),
        LLMResponse(tool_calls=[ToolCall("allowed", name, {})]),
        LLMResponse(content="done"),
    ])
    agent = Agent(llm, tools)
    assert [schema["function"]["name"] for schema in agent._tool_schemas()] == ["discover_tools"]
    assert agent.chat("Find incident") == "done"
    result = {msg["tool_call_id"]: msg["content"] for msg in agent.messages if msg["role"] == "tool"}
    assert "not disclosed" in result["early"]
    assert result["allowed"] == name


def test_readers_share_a_batch_but_writes_are_ordered():
    barrier = threading.Barrier(2, timeout=3)
    log = []

    class Step(Tool):
        parameters: ClassVar[dict] = {}
        description = "test step"

        def __init__(self, name, read_only):
            self.name = name
            self.read_only = read_only

        def execute(self):
            log.append(self.name)
            if self.read_only:
                barrier.wait()
            return self.name

    tools = [Step("left", True), Step("right", True), Step("write_a", False), Step("write_b", False)]
    agent = Agent(ScriptedLLM([]), tools)
    results = agent._exec_tools_parallel([ToolCall(tool.name, tool.name, {}) for tool in tools])
    assert results == ["left", "right", "write_a", "write_b"]
    assert set(log[:2]) == {"left", "right"} and log[2:] == ["write_a", "write_b"]


def test_project_memory_loads_rules_and_existing_repomap(tmp_path):
    area = tmp_path / ".agent"
    area.mkdir()
    (area / "project_rules.md").write_text("Keep the public API stable.")
    (area / "repomap.json").write_text(json.dumps({
        "main.py": [[1, 2, 3, 4], [{"path": "main.py", "name": "run", "signature": "def run():",
                                     "line": 8, "end": 9, "context": ""}]],
    }))
    project = ProjectMemory(tmp_path, RepoMap(tmp_path))
    context = Agent(ScriptedLLM([]), tools=[], project=project)._full_messages()[0]["content"]
    assert "Keep the public API stable." in context and "main.py: run@8" in context


def test_resume_recovers_interrupted_write_without_replaying(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _repo(tmp_path)
    memory = EpisodicMemory(tmp_path / ".git" / "events.sqlite")
    counts = []

    class InterruptedWrite(Tool):
        name = "write_then_interrupt"
        description = "Modify a file and simulate an interrupt"
        parameters: ClassVar[dict] = {}

        def execute(self):
            (tmp_path / "app.py").write_text("VALUE = 2\n")
            counts.append(1)
            raise KeyboardInterrupt

    llm = ScriptedLLM([LLMResponse(tool_calls=[ToolCall("write", "write_then_interrupt", {})])])
    agent = Agent(llm, [InterruptedWrite()], workspace=Workspace(tmp_path), memory=memory, source=tmp_path)
    with pytest.raises(KeyboardInterrupt):
        agent.chat("Update the app")
    resumed_memory = EpisodicMemory(memory.path, memory.id)
    resumed = Agent(ScriptedLLM([LLMResponse(content="done")]), [InterruptedWrite()], max_rounds=1,
                    workspace=Workspace(tmp_path), memory=resumed_memory, source=tmp_path)
    resumed.restore(resumed_memory.load())
    assert resumed.workspace.unverified == ["app.py"]
    assert resumed.messages[-1]["content"] == "[interrupted]"
    assert resumed.chat("Continue").startswith("Verification incomplete")
    assert counts == [1]


def test_repomap_persists_and_refreshes_across_sessions(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    source = tmp_path / "app.py"
    source.write_text("def first():\n    pass\n")
    index = RepoMap(tmp_path, files=lambda: ["app.py"])
    index.refresh()
    assert "first@1" in index.overview()
    restarted = RepoMap(tmp_path, files=lambda: ["app.py"])
    assert restarted.overview() == index.overview()
    source.write_text("def second():\n    return 2\n")
    restarted.refresh()
    assert "second@1" in restarted.overview()
    source.unlink()
    assert restarted.refresh() == {}
    assert RepoMap(tmp_path).overview() == ""


def test_docker_sdk_uses_the_selected_orbstack_context(monkeypatch):
    monkeypatch.setenv("DOCKER_CONTEXT", "orbstack")
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    monkeypatch.setattr("corecoder.sandbox.shutil.which", lambda _: "/usr/local/bin/docker")

    def inspect(command, **kwargs):
        assert command[1:3] == ["context", "inspect"]
        assert command[-1] == "orbstack"
        return subprocess.CompletedProcess(command, 0, "unix:///example/.orbstack/run/docker.sock\n")

    monkeypatch.setattr("corecoder.sandbox.subprocess.run", inspect)
    environment = _docker_env()
    assert environment["DOCKER_HOST"] == "unix:///example/.orbstack/run/docker.sock"
    assert "DOCKER_TLS_VERIFY" not in environment
    assert os.environ["DOCKER_HOST"] == "unix:///var/run/docker.sock"
    monkeypatch.delenv("DOCKER_CONTEXT")
    assert _docker_env()["DOCKER_HOST"] == "unix:///var/run/docker.sock"


def test_project_index_uses_the_copy_after_a_sandbox_edit(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    source = tmp_path / "source"
    work = tmp_path / "work"
    for root in (source, work):
        root.mkdir()
        (root / "app.py").write_text("def original():\n    pass\n")
    source_map = RepoMap(source, files=lambda: ["app.py"])
    copy_map = RepoMap(work, files=lambda: ["app.py"] if (work / "app.py").exists() else [])
    source_map.refresh()
    project = ProjectMemory(source, source_map, copy_map, index_changes=True)
    assert "original@1" in project.render()
    (work / "app.py").write_text("def renamed():\n    pass\n")
    assert "renamed@1" in project.render("edited")
    assert "original@1" in RepoMap(source).overview()
    (work / "app.py").unlink()
    assert "RepoMap" not in project.render("deleted")
    assert copy_map.path.is_file()


def _docker_test_image():
    configured = os.getenv("CORECODER_E2E_IMAGE")
    if configured:
        return configured
    docker = pytest.importorskip("docker")
    from docker.errors import DockerException

    image = "python:3.11-slim"
    try:
        with closing(docker.from_env(environment=_docker_env(), timeout=3)) as client:
            client.ping()
            client.images.get(image)
    except (DockerException, RuntimeError) as exc:
        pytest.skip(f"Docker context or local image {image} unavailable: {exc}")
    return image


@pytest.mark.parametrize("container", [False, True], ids=["host", "docker"])
def test_cli_governance_workflow(tmp_path, monkeypatch, capsys, container):
    image = _docker_test_image() if container else None
    if container:
        class Encoder:
            def passage_embed(self, documents, **_kwargs):
                return ([1, 0] for _ in documents)

            def query_embed(self, queries):
                return ([1, 0] for _ in queries)

        # 容器和 FAISS 都走真实链路，向量固定以便离线复现。
        monkeypatch.setattr("corecoder.tools.code_search._make_encoder", Encoder)
    source = tmp_path / "repo"
    source.mkdir()
    monkeypatch.chdir(source)
    _repo(source)
    (source / "app.py").write_text("def calculate_total():\n    return 1\n\nVALUE = calculate_total()\n")
    (source / "notes.txt").write_text("Project guidance for the calculation.\n" * 80)
    (source / ".agent").mkdir()
    (source / ".agent" / "project_rules.md").write_text("Retain the public function name.\n")
    subprocess.run(["git", "add", "."], check=True)

    class Lookup(Tool):
        description = "Retrieve a billing receipt."
        parameters: ClassVar[dict] = {}
        read_only = True
        workspace_mutation = False

        def __init__(self, name):
            self.name = name

        def execute(self):
            return "receipt clean"

    remote = "mcp__billing__receipt"
    search = ("code_search", {"query": "calculate_total"}) if container else ("grep", {"pattern": "def calculate_total"})
    script = [
        LLMResponse(tool_calls=[ToolCall("read", "read_file", {"file_path": "notes.txt"})],
                    prompt_tokens=11, completion_tokens=2, usage_reported=True),
        LLMResponse(tool_calls=[ToolCall("discover", "discover_tools", {"query": remote}), ToolCall("early", remote, {})]),
        LLMResponse(tool_calls=[
            ToolCall("later", remote, {}),
            ToolCall("read-app", "read_file", {"file_path": "app.py"}),
            ToolCall("edit", "edit_file", {"file_path": "app.py", "old_string": "    return 1", "new_string": "    return 2"}),
        ]),
        LLMResponse(content="Premature completion"),
        LLMResponse(tool_calls=[ToolCall("search", *search)]),
        LLMResponse(tool_calls=[ToolCall("verify", "verify_tests", {"argv": ["python3", "-m", "unittest", "test_app"]})]),
        LLMResponse(content="Verified change"),
    ]
    llms = iter([ScriptedLLM(script), ScriptedLLM([LLMResponse(content="Resumed verified session")])])
    database = tmp_path / "sessions.sqlite"
    trace = tmp_path / "trace.jsonl"
    monkeypatch.setattr(cli, "EpisodicMemory", partial(EpisodicMemory, database))
    monkeypatch.setattr(cli, "load_hooks", lambda: None)
    configured = [remote, "mcp__billing__invoice", "mcp__billing__credit", "mcp__billing__refund"]
    monkeypatch.setattr(cli, "load_mcp_tools", lambda: [Lookup(name) for name in configured])
    monkeypatch.setattr(Config, "from_env", classmethod(lambda cls: cls(api_key="scripted")))
    monkeypatch.setattr(Config, "make_llm", lambda self: next(llms))
    common = ["corecoder", "--yes", "--trace", str(trace)]
    sandbox_dir = tmp_path / "sandbox"
    flags = ["--code-search", "--sandbox", image, "--sandbox-dir", str(sandbox_dir)] if container else []
    monkeypatch.setattr(sys, "argv", [*common, *flags, "-p", "Set calculate_total to 2"])
    cli.main()
    first = capsys.readouterr()
    assert "Verified change" in first.out and "Premature completion" not in first.out
    session_id = EpisodicMemory(database).list_sessions()[0]["id"]
    memory = EpisodicMemory(database, session_id)
    initial = memory.load()
    assert initial["workspace"]["verified"]["exit_code"] == 0
    assert any("[已卸载: notes.txt L1-L80" in (msg.get("content") or "") for msg in initial["messages"])
    outputs = {row["id"]: row for row in _events(database, "tool")}
    assert len(outputs["read"]["output"]) > 1000
    assert "return 1" in outputs["read-app"]["output"]
    assert "not disclosed" in outputs["early"]["output"]
    assert outputs["later"]["output"] == "receipt clean"
    assert "calculate_total" in outputs["search"]["output"]
    assert outputs["verify"]["exit_code"] == 0
    if container:
        assert initial["sandbox_dir"] == str(sandbox_dir)
        assert (source / ".agent" / "repomap.json").is_file()
        assert "return 1" in (source / "app.py").read_text()
        assert "return 2" in (sandbox_dir / "work" / "app.py").read_text()
    else:
        assert "return 2" in (source / "app.py").read_text()

    monkeypatch.setattr(sys, "argv", [*common, "--resume", session_id, "-p", "Summarize the result"])
    cli.main()
    assert "Resumed verified session" in capsys.readouterr().out
    restored = memory.load()
    assert restored["workspace"]["tree"] == initial["workspace"]["tree"]
    assert any(msg.get("pinned") and "exit_code=0" in msg["content"] for msg in restored["messages"])
    assert any(json.loads(line).get("prompt_tokens") == 11 for line in trace.read_text().splitlines())
