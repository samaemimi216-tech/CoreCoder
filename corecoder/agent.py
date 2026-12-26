
'''
用户输入
   ↓
加入对话历史
   ↓
调用大模型
   ↓
模型是否要求调用工具？
   ├─ 否：返回模型文本答案
   └─ 是：执行工具
             ↓
        把工具结果加入历史
             ↓
        再次调用大模型


笔记说明：
1.如果用户发送要求，不会直接回答而是调用大模型，模型可能会要求调用工具，工具执行后结果会加入对话历史，再次调用大模型，直到模型返回文本答案
2.由于我后续定义了一个agent表示类，这个类里面有自己的状态，比如agent.messages表示对话历史,
通过self.llm=llm就是将传入的llm放到当前agent对象中，使用self.llm.chat()就可以调用大模型

该文件主要核心方法：

Agent 核心 ReAct 循环驱动（chat 方法）   
管理“用户输入 $\rightarrow$ 模型推理 $\rightarrow$ 解析工具调用 $\rightarrow$ 驱动执行 $\rightarrow$ 状态回填 $\rightarrow$ 下一轮推理”的死循环，直到任务完成。   
两阶段安全工具执行器（_exec_tool 方法）   
利用 Python 反射机制（inspect.signature.bind）做参数合法性拦截，隔离模型传参错误与工具代码 Bug。   
多工具并发/并行调度（_exec_tools_parallel 方法）   
基于线程池（ThreadPoolExecutor）并发执行多个独立的工具调用，并妥善维护了线程局部的 Bash 工作路径（CWD）。   
两道防御与拦截机制（_permit 与 Hooks）   
只读规划模式（plan_mode）：在规划状态下直接拒绝所有写操作工具。  
 用户权限确认（permission） 与生命周期钩子（_pre_hooks, _post_hooks）。   
 动态 Prompt 注入装配（_full_messages 方法）每一轮调用动态合并：系统 Prompt + 规划模式提示词 + 最新的待办任务清单（TODO List）+ 历史消息。   
 API 协议异常容灾与断点对齐（_answer_pending_tool_calls 方法）   
 监听 KeyboardInterrupt（Ctrl+C），若用户强行中断执行，自动给未完成的 tool_call 填补 [interrupted] 消息，防止上下文协议损坏。   
 长上下文自动压缩触发（ContextManager.maybe_compress）   每一轮输入和工具大量输出后，自动触发上下文预算检查和修剪/总结压缩。   
 子 Agent 能力绑定（Sub-agent wire up）支持多智能体嵌套：如果注册的工具是 AgentTool，自动将自身实例注入为父 Agent。

'''


import asyncio
import inspect
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace

from .context import ContextManager
from .llm import LLM
from .permissions import Permission
from .prompt import PLAN_MODE_PROMPT, system_prompt
from .tools import ALL_TOOLS
from .tools.agent import AgentTool
from .tools.bash import get_tracked_cwd, set_tracked_cwd
from .tools.discover import DiscoverTools
from .tools.todo import TodoWriteTool
from .tools.verify import TestResult, VerifyTestsTool
from .trace import TraceTurn

_VERIFICATION_PENDING = "Code changes are still unverified. Run verify_tests against the current workspace before finishing."
_INTERNAL_FIELDS = {"pinned", "observation", "round", "test_anchor"}


async def _read_batch(run, calls):
    return await asyncio.gather(*(asyncio.to_thread(run, call) for call in calls), return_exceptions=True)


def _gather_reads(run, calls):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_read_batch(run, calls))
    # 同步接口也能从已经有事件循环的调用方使用。
    with ThreadPoolExecutor(max_workers=1) as bridge:
        return bridge.submit(asyncio.run, _read_batch(run, calls)).result()


class Agent:
    def __init__(self, llm: LLM, tools=None, max_context_tokens=128_000, max_rounds=50,
                 permission=None, hooks=None, trace=None, sandbox=None, parent_turn=None, *,
                 memory=None, project=None, workspace=None, record_child=None, source=None):
        self.llm = llm
        self.permission = permission
        self.hooks = hooks
        self.trace = trace
        self.sandbox = sandbox
        self.parent_turn = parent_turn
        self.memory = memory
        self.project = project
        self.workspace = workspace
        self.record_child = record_child
        self.source = source
        self._turn = None
        self.messages = []
        self.context = ContextManager(max_tokens=max_context_tokens)
        self.max_rounds = max_rounds
        self.plan_mode = False
        self.round_clock = 0
        self.goal = ""
        self._discovery = None
        self.set_tools(tools if tools is not None else ALL_TOOLS)

    def set_tools(self, tools):
        self.tools = list(tools)
        if self.workspace is not None and not any(t.name == "verify_tests" for t in self.tools):
            self.tools.append(VerifyTestsTool(self.workspace))
        self._tool_by_name = {tool.name: tool for tool in self.tools}
        if len(self._tool_by_name) != len(self.tools) or "discover_tools" in self._tool_by_name:
            raise ValueError("Duplicate or reserved tool name in registry")
        active = self._discovery.active if self._discovery else ()
        self._discovery = DiscoverTools(self.tools, active) if len(self.tools) > 12 else None
        if self._discovery is not None:
            self._tool_by_name[self._discovery.name] = self._discovery
        for tool in self.tools:
            if isinstance(tool, AgentTool):
                tool._parent_agent = self
        self._todo = next((tool for tool in self.tools if isinstance(tool, TodoWriteTool)), None)

    def _visible(self):
        return self._discovery.visible() if self._discovery else self.tools

    def _full_messages(self):
        self.context.offload(self.messages, self.round_clock)
        system = system_prompt(self._visible(), sandbox=self.sandbox)
        revision = self.workspace.tree if self.workspace is not None else None
        if self.project is not None and (project := self.project.render(revision)):
            system += "\n\n" + project
        if self.plan_mode:
            system += "\n\n" + PLAN_MODE_PROMPT
        if self._todo is not None and (rendered := self._todo.render()):
            system += "\n\n# Current task list\n" + rendered
        if self.workspace is not None:
            system += "\n\nAfter changing code, use verify_tests to verify the current workspace before finishing."
            if self.workspace.unverified:
                system += "\nPending verification: " + ", ".join(self.workspace.unverified[:20])
        messages = [{key: value for key, value in message.items() if key not in _INTERNAL_FIELDS} for message in self.messages]
        return [{"role": "system", "content": system}, *messages]

    def _tool_schemas(self):
        return [tool.schema() for tool in self._visible()]

    def _record(self, kind="state", payload=None):
        if self.record_child is not None:
            self.record_child(kind, {"child_turn": self.parent_turn, "event": payload})
        if self.memory is None:
            return
        state = {
            "messages": self.messages, "model": self.llm.model, "round": self.round_clock, "goal": self.goal,
            "prompt_tokens": self.llm.total_prompt_tokens, "completion_tokens": self.llm.total_completion_tokens,
            "plan_mode": self.plan_mode, "todo": self._todo._tasks if self._todo is not None else [],
            "active_tools": self._discovery.active if self._discovery is not None else [],
            "workspace": self.workspace.state() if self.workspace is not None else None,
            "source": str(self.source) if self.source is not None else None,
            "sandbox_dir": str(self.sandbox.directory) if self.sandbox is not None else None,
            "sandbox_image": self.sandbox.image if self.sandbox is not None else None,
            "code_search": "code_search" in self._tool_by_name,
            "bash_cwd": get_tracked_cwd(),
        }
        self.memory.append(state, kind, payload)

    def restore(self, state):
        self.messages = state["messages"]
        self.llm.model = state["model"]
        self.llm.total_prompt_tokens = state["prompt_tokens"]
        self.llm.total_completion_tokens = state["completion_tokens"]
        self.plan_mode, self.round_clock, self.goal = state["plan_mode"], state["round"], state["goal"]
        if self._todo is not None:
            self._todo._tasks = state["todo"]
        if self._discovery is not None:
            self._discovery.active = [name for name in state["active_tools"] if name in self._discovery.hidden]
        if self.workspace is not None and state["workspace"] is not None:
            self.workspace.restore(state["workspace"])
        set_tracked_cwd(state["bash_cwd"])
        # 恢复未完成的工具批次时补齐协议消息，不重复执行有副作用的调用。
        pending = []
        for message in reversed(self.messages):
            if message["role"] == "assistant":
                pending = [SimpleNamespace(id=call["id"]) for call in message.get("tool_calls", [])]
                break
            if message["role"] != "tool":
                break
        self._answer_pending_tool_calls(pending)
        self._sync_anchor()
        self._record("resume")

    def _model(self, kind, **kwargs):
        turn = self._turn or (TraceTurn(self.trace, self.llm, self.parent_turn) if self.trace else None)
        response = None
        try:
            response = turn.chat(kind=kind, round_number=self.round_clock, **kwargs) if turn else self.llm.chat(**kwargs)
        finally:
            if response is None:
                self._record("inference_error", {"round": self.round_clock, "kind": kind})
        if kind == "compact":
            self._record("inference", self._inference_data(response, kind))
        return response

    def _inference_data(self, response, kind="round"):
        return {"round": self.round_clock, "kind": kind, "message": response.message,
                "tool_calls": [vars(call) for call in response.tool_calls],
                "prompt_tokens": response.prompt_tokens if response.usage_reported else None,
                "completion_tokens": response.completion_tokens if response.usage_reported else None,
                "usage_complete": response.usage_reported and response.usage_complete}

    def chat(self, user_input: str, on_token=None, on_tool=None, on_reasoning=None) -> str:
        self._turn = TraceTurn(self.trace, self.llm, self.parent_turn) if self.trace else None
        try:
            return self._chat(user_input, on_token, on_tool, on_reasoning)
        finally:
            self._turn = None

    def _chat(self, user_input, on_token, on_tool, on_reasoning):
        message = {"role": "user", "content": user_input}
        if not self.goal:
            self.goal = user_input
            if self.workspace is not None or self.memory is not None:
                message["pinned"] = True
        self.messages.append(message)
        self._record("user", message)
        for _ in range(self.max_rounds):
            self.round_clock += 1
            if self.workspace is not None and self.workspace.running is not None:
                self.workspace.refresh()
                self._sync_anchor()
            self.compact()
            buffer_text = self.workspace is not None and self.workspace.tree is not None
            response = self._model("round", messages=self._full_messages(), tools=self._tool_schemas(),
                                   on_token=None if buffer_text else on_token, on_reasoning=on_reasoning)
            data = self._inference_data(response)
            if not response.tool_calls:
                if self.workspace is not None:
                    self.workspace.refresh()
                    self._sync_anchor()
                    if self.workspace.unverified:
                        self.messages.append({"role": "user", "content": _VERIFICATION_PENDING})
                        self._record("verification_blocked", data)
                        if self._turn is not None:
                            self._turn.emit(event="verification_blocked", round=self.round_clock)
                        continue
                self.messages.append(response.message)
                self._record("inference", data)
                if buffer_text and on_token and response.content:
                    on_token(response.content)
                return response.content

            self.messages.append(response.message)
            self._record("inference", data)
            try:
                self._exec_tools_parallel(response.tool_calls, on_tool, record=self._tool_message)
            except BaseException:
                self._answer_pending_tool_calls(response.tool_calls)
                raise
            self._sync_anchor()
        if self.workspace is not None and self.workspace.unverified:
            return "Verification incomplete: the round limit was reached before tests passed."
        return "(reached maximum tool-call rounds)"

    def compact(self):
        offloaded = self.context.offload(self.messages, self.round_clock)
        compressed = self.context.maybe_compress(self.messages, SimpleNamespace(chat=partial(self._model, "compact")))
        if offloaded or compressed:
            self._record("compaction", {"round": self.round_clock})
        return offloaded or compressed

    def _sync_anchor(self):
        if self.workspace is None:
            return
        verified = self.workspace.verified
        current = next((msg for msg in self.messages if msg.get("test_anchor")), None)
        if current is not None and (verified is None or current["test_anchor"] != verified["tree"]):
            self.messages.remove(current)
            current = None
        if current is None and verified is not None:
            argv = " ".join(verified["argv"])
            paths = ", ".join(verified["paths"][:20])
            self.messages.append({"role": "user", "pinned": True, "test_anchor": verified["tree"],
                                  "content": f"[已通过测试] {argv} (exit_code=0)\n已验证修改: {paths}"})
            self._record("verification_state", verified)

    def _pre_hooks(self, call):
        error = getattr(call, "argument_error", None)
        if error is not None:
            return f"Error: bad arguments for {call.name}: {error}"
        return self.hooks.run_pre(call.name, call.arguments) if self.hooks is not None else None

    def _permit(self, call):
        tool = self._tool_by_name.get(call.name)
        if self.plan_mode and call.name not in Permission.READ_ONLY and (tool is None or not tool.read_only):
            return ("Plan mode is on, so this call was refused: plan mode is read-only. Do not retry it. "
                    "Present the plan and stop. The user can approve it by typing \"approve\" or exit with /plan.")
        return self.permission.check(call.name, call.arguments) if self.permission is not None else None

    def _exec_tool(self, call):
        tool = self._tool_by_name.get(call.name)
        if tool is None:
            return f"Error: unknown tool '{call.name}'"
        try:
            inspect.signature(tool.execute).bind(**call.arguments)
        except TypeError as exc:
            return f"Error: bad arguments for {call.name}: {exc}"
        if self.workspace is not None and tool.workspace_mutation:
            if self.sandbox is None and call.name in {"edit_file", "write_file"}:
                target = Path(call.arguments["file_path"]).expanduser().resolve()
                if not target.is_relative_to(self.workspace.root):
                    return f"Error: file is outside the managed workspace: {target}"
            self.workspace.begin(call.name, tool.sandbox_snapshot)
            self._record("tool_started", {"id": call.id, "name": call.name, "arguments": call.arguments})
            result = self._invoke_tool(tool, call)
            verified = result.argv if isinstance(tool, VerifyTestsTool) and isinstance(result, TestResult) and result.exit_code == 0 else None
            self.workspace.finish(verified)
            return result
        return self._invoke_tool(tool, call)

    @staticmethod
    def _invoke_tool(tool, call):
        if tool.fail_fast:
            return tool.execute(**call.arguments)
        try:
            return tool.execute(**call.arguments)
        except Exception as exc:  # noqa: BLE001
            # 保留旧工具的文本错误协议。
            return f"Error executing {call.name}: {exc}"

    def _run_tool(self, call):
        started = perf_counter()
        status = "error"
        try:
            result = self._exec_tool(call)
            code = getattr(result, "exit_code", None)
            failed = result.startswith("Error") or "[exit code:" in result
            if code is not None:
                failed = code != 0
            status = "error" if failed else "ok"
            return result
        finally:
            if self._turn is not None:
                self._turn.emit(event="tool", tool_call_id=call.id, name=call.name, status=status,
                                latency_ms=round((perf_counter() - started) * 1000, 3))

    def _tool_message(self, call, result, blocked=False):
        message = {"role": "tool", "tool_call_id": call.id, "content": str(result)}
        if not blocked:
            message.update(self.context.observation(call.name, call.arguments, result, self.round_clock))
        self.messages.append(message)
        self._record("tool", {"id": call.id, "name": call.name, "arguments": call.arguments,
                              "output": str(result), "blocked": blocked, "exit_code": getattr(result, "exit_code", None)})

    def _exec_tools_parallel(self, calls, on_tool=None, record=None):
        names = {tool.name for tool in self._visible()}
        results = []
        readers = []

        def finish(call, result, blocked=False):
            if record is not None:
                record(call, result, blocked)
            results.append(result)
            if blocked and self._turn is not None:
                self._turn.emit(event="tool", tool_call_id=call.id, name=call.name, status="blocked", latency_ms=None)
            if not blocked and self.hooks is not None:
                self.hooks.run_post(call.name, call.arguments, result)

        def flush():
            if readers:
                failure = None
                for call, result in zip(readers, _gather_reads(self._run_tool, readers)):
                    if isinstance(result, BaseException):
                        failure = failure or result
                        if record is not None:
                            record(call, "[interrupted]", True)
                    else:
                        finish(call, result)
                readers.clear()
                if failure is not None:
                    raise failure

        for call in calls:
            if on_tool:
                on_tool(call.name, call.arguments)
            tool = self._tool_by_name.get(call.name)
            if call.name not in names:
                flush()
                result = (f"Error: tool '{call.name}' is not disclosed. Use discover_tools first." if tool
                          else f"Error: unknown tool '{call.name}'")
                finish(call, result, True)
                continue
            if not tool.read_only:
                flush()
            blocked = self._pre_hooks(call) or self._permit(call)
            if blocked is not None:
                flush()
                finish(call, blocked, True)
            elif tool.read_only:
                readers.append(call)
            else:
                finish(call, self._run_tool(call))
        flush()
        return results

    def _answer_pending_tool_calls(self, calls):
        answered = set()
        for message in reversed(self.messages):
            if message["role"] != "tool":
                break
            answered.add(message["tool_call_id"])
        for call in calls:
            if call.id not in answered:
                self.messages.append({"role": "tool", "tool_call_id": call.id, "content": "[interrupted]"})
                self._record("interrupted", {"id": call.id})

    def reset(self):
        self.messages.clear()
        self.round_clock, self.goal = 0, ""
        if self._todo is not None:
            self._todo._tasks = []
        if self._discovery is not None:
            self._discovery.active = []
        if self.memory is not None:
            self.memory.reset()
            self._record("reset")
