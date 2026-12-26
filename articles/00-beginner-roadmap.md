# 第一次跑 CoreCoder，从一个会动手的循环看起

## 一、全局 3 分钟速览

你在终端输入一句话，主循环把它和手头的记忆交给模型。模型说要读文件，工具层就去找。模型说要改文件或跑命令，活就交给沙盒。执行结果回到主循环，再问模型下一步。

```mermaid
flowchart TD
    A["主循环 agent.py"] -->|"保存本轮"| B["记忆与上下文 context.py · memory/"]
    B -->|"返还本轮要看的内容"| A
    A -->|"找代码或调用外部工具"| C["检索与 MCP 总线 code_search.py · mcp.py"]
    C -->|"位置与工具结果"| A
    A -->|"编辑或执行"| D["安全沙盒 sandbox.py"]
    D -->|"输出与退出码"| A
```

- **主循环像工头。** 模型提议下一步，`agent.py` 决定交给哪个工具，也负责验收。
- **记忆像便签加档案柜。** 当前上下文是便签，SQLite 存会话原件，`.agent/` 留项目规则和符号地图。
- **沙盒像单独的工位。** 容器操作仓库副本，改动前留 Git 检查点。
- **检索与 MCP 像两张目录。** `code_search` 找代码在哪里，`mcp.py` 从外部服务取工具名和参数说明。

从仓库根目录粘贴这一行。需要 Ollama 正在服务，本机已有 `qwen3-coder-16k`、`python:3.11-slim` 和检索用嵌入模型。

```bash
source .venv/bin/activate && CORECODER_PROVIDER=openai CORECODER_MAX_CONTEXT=16384 python -m corecoder --base-url http://127.0.0.1:11434/v1 --api-key local --model qwen3-coder-16k --code-search --sandbox python:3.11-slim
```

看到 `Sandbox workspace:` 和 `You >` 后，输入「用 code_search 找到 Agent 的主循环，告诉我在哪个文件」，就能看到工具调用和回复。嵌入缓存的准备命令见[架构与评测指南](../article/09-industrial-extensions.md)。

## 二、四大核心工程模块

### 模块一　Agent 主循环与客观测试门禁

#### ① 为什么需要它（大白话痛点）

想象同事交来一份作业，只附了句「我检查过了」。这句话和测试结果是两份东西。模型改了代码，也可能直接回「已修复」。CoreCoder 有一笔待验收的账 `workspace.unverified`，账上还有修改时，结束请求就被拦下。

#### ② 核心代码（真实源码摘录）

摘自 [agent.py](../corecoder/agent.py) 的 `_chat` 和 `_exec_tool`，中间省略了正常结束和工具分发。

```python
if not response.tool_calls:
    if self.workspace is not None:
        self.workspace.refresh()
        self._sync_anchor()
        if self.workspace.unverified:
            # 这段回复先不交给用户，下一轮让模型补验。
            self.messages.append({"role": "user", "content": _VERIFICATION_PENDING})
            self._record("verification_blocked", data)
            if self._turn is not None:
                self._turn.emit(event="verification_blocked", round=self.round_clock)
            continue

# _exec_tool 中，只有验证工具的真实零退出码能提供验收凭证。
result = self._invoke_tool(tool, call)
verified = result.argv if isinstance(tool, VerifyTestsTool) and isinstance(result, TestResult) and result.exit_code == 0 else None
self.workspace.finish(verified)
return result
```

`workspace.finish` 对比前后 Git 树。如果测试过程中又改了代码，仍要验证新状态。普通 Bash 打印的「测试通过」也不会填上验收凭证。

#### ③ 当场动手验证（一条终端命令）

从仓库根目录粘贴整段。它在临时 Git 仓库备好测试，再让模型改沙盒副本。

```bash
( roadmap_root="$PWD"; roadmap_lab="$(mktemp -d /tmp/corecoder-gate-XXXXXX)" &&
  git -C "$roadmap_lab" init -q &&
  printf 'VALUE = 1\n' > "$roadmap_lab/app.py" &&
  printf 'import unittest\nfrom app import VALUE\n\nclass TestValue(unittest.TestCase):\n    def test_value(self):\n        self.assertEqual(VALUE, 2)\n' > "$roadmap_lab/test_app.py" &&
  cd "$roadmap_lab" && CORECODER_PROVIDER=openai CORECODER_MAX_CONTEXT=16384 "$roadmap_root/.venv/bin/python" -m corecoder --yes --model qwen3-coder-16k --base-url http://127.0.0.1:11434/v1 --api-key local --sandbox python:3.11-slim --trace /tmp/gate_trace.jsonl -p '先用 edit_file 把 app.py 的 VALUE 从 1 改为 2。改完先尝试直接用文字答已修复。如果系统要求验证，用 verify_tests 运行 python3 -m unittest test_app，通过后再回答。' )
```

在 `/tmp/gate_trace.jsonl` 找同一对话的 **`"event": "verification_blocked"`**，它标着尝试提前结束的轮次。后面出现 `"name": "verify_tests"`、`"status": "ok"` 的工具事件，就能把「被拦」和「后来通过」连起来。真实模型也可能主动先跑测试，这时没有拦截事件。固定剧本在 [test_governance.py](../tests/test_governance.py) 的 `test_verification_gate_requires_real_exit_code_and_resumes`。

#### ④ 面试官追问与原话回答

**问　你怎么减少 Coding Agent 改完就说成功的幻觉？**

> 我让模型提议修改和测试，验收由程序做。代码变动进入 `workspace.unverified`。模型想直接结束时，我拦住回复并要求跑 `verify_tests`。这个工具读取进程真实退出码，当前代码通过测试才清掉待验状态。我可以在 JSONL 里看到 `verification_blocked`，知道门禁在哪一轮工作了。

**追问　测试老失败，会不会一直试下去？**

> 我给 Agent 设了 `max_rounds`。到上限还没通过，就报验证未完成。沙盒写入前有快照，Agent 可以在额度内调用 `rollback`，人也可以在同一个沙盒回退。回滚可能撤回有价值的尝试，我会结合失败的测试判断要修改还是撤回。

### 模块二　三层记忆与抗上下文腐化

#### ① 为什么需要它（大白话痛点）

问一句「之前定好的目标是什么」，却把八份几乎一样的文件交给模型，像把便利贴压在一堆打印件中间。重要信息埋在长上下文中间，新旧观察也容易混起来。这就是这里说的 Lost in the Middle。每轮重发全文还会吃掉更多输入 Token。

#### ② 核心代码（真实源码摘录）

摘自 [episodic.py](../corecoder/memory/episodic.py) 的 `append`，以及 [context.py](../corecoder/context.py) 的 `offload` 和 `_replace_history`。

```python
with closing(sqlite3.connect(self.path)) as db, db:
    # 此处省略更新 sessions.state 的 SQL，同一个事务追加原始事件。
    db.execute("INSERT INTO events VALUES (?, ?, ?, ?)", (self.id, version, kind, json.dumps(payload)))

# 年龄按模型轮次算，只折叠足够长的旧观察。
for message in messages:
    if (message.get("observation") and not message.get("pinned")
            and round_number - message["round"] > 3 and len(message["content"]) > 1000):
        message["content"] = f"[已卸载: {message['observation']}]"
        changed = True

# 摘要只处理普通历史，锚点放回消息列表。
old = [message for message in messages[:split] if not message.get("pinned")]
if not old:
    return False
anchors = [message for message in messages[:split] if message.get("pinned")]
summary = self._get_summary(old, llm)
messages[:] = [
    *anchors,
    {"role": "user", "content": f"[Context compressed - conversation summary]\n{summary}"},
    *messages[split:],
]
```

手边的 **工作记忆** 是 `messages`。**情节记忆** 用 SQLite 的 `events.payload` 存原始记录，用 `sessions.state` 存可恢复的会话。**项目语义记忆** 是 `.agent/` 下的规则和 RepoMap，跨会话能继续用。卸载指针使用读取结果里的真实行号。摘要按「已完成、已排除的错误路径、当前阻塞点、下一步动作」四栏输出，初始目标和当前有效的测试结论带 `pinned`。

#### ③ 当场动手验证（一条终端命令）

固定剧本驱动真实 CLI 分轮读文件，再用 `--resume` 打开同一会话。命令最后查询剧本创建的 SQLite。

```bash
( roadmap_tmp="$(mktemp -d /tmp/corecoder-memory-XXXXXX)" &&
  .venv/bin/pytest -q --basetemp "$roadmap_tmp/pytest" 'tests/test_governance.py::test_cli_governance_workflow[host]' &&
  find "$roadmap_tmp/pytest" -name sessions.sqlite -type f -exec sqlite3 {} "SELECT json_extract(m.value,'$.content') FROM sessions AS s, json_each(s.state,'$.messages') AS m WHERE json_extract(m.value,'$.content') LIKE '[已卸载:%'; SELECT '原始输出字符数', length(json_extract(payload,'$.output')) FROM events WHERE kind='tool' AND json_extract(payload,'$.id')='read'; SELECT kind FROM events WHERE kind='resume';" \; )
```

看到 **`[已卸载: notes.txt L1-L80`**、超过 1000 的原始输出字符数，以及 `resume`，就说明恢复后热上下文只留了指针，冷记录还有原件。字符数能对照文本减少量。需要衡量精确 Token 时，查看模型服务报告的 `prompt_tokens`。

#### ④ 面试官追问与原话回答

**问　你怎么存记忆，怎么避免长对话越跑越乱？**

> 我把当前消息放在内存里，每轮直接用。SQLite 按会话保存原始事件和恢复状态，项目规则和符号索引留在 `.agent/`。超过三轮又超过一千字符的旧读取会变成指针，压缩时跳过带 `pinned` 的目标和测试结论。我能在同一份 SQLite 里看到短指针和原始长输出。

**追问　折叠掉的内容后来还要看，怎么办？**

> 我让模型按指针找文件，再用行号局部重读。比如写着 L10–L120，就用 `offset=10` 和 `limit=111`。这要多跑一次工具，换来的是当前文件内容。要还原当时读到什么，还可以查 SQLite 的原始事件。

### 模块三　Docker 沙盒与 Git 快照回滚

#### ① 为什么需要它（大白话痛点）

给 Agent 一个 shell，好比把一只手伸进文件系统。手滑写错路径或删错文件，之后说句「我撤回」救不回来。CoreCoder 给它划了一个工位，把仓库副本挂成可写，动手前给副本留快照。

#### ② 核心代码（真实源码摘录）

摘自 [sandbox.py](../corecoder/sandbox.py) 的 `run` 和 `rollback`，省略了部分挂载、资源限制和清理代码。

```python
if snapshot:
    parent = self._git("rev-parse", _UNDO).decode().strip()
    checkpoint = self._commit(parent)
container = self.client.containers.create(
    self.image, command=["/corecoder-runner.py"], entrypoint=["python3"],
    # 省略挂载和其他选项，根文件系统只读，容器禁网。
    read_only=True, network_mode="none", cap_drop=["ALL"], security_opt=["no-new-privileges"],
)
# 容器执行前，将回滚引用指向旧版本。
if snapshot:
    self._git("update-ref", _UNDO, checkpoint, parent)
container.start()
try:
    status = container.wait(timeout=timeout)
except ReadTimeout:
    code, output = 124, f"Error: sandbox command timed out after {timeout}s."

# rollback 先留回滚前版本，再把副本恢复到检查点。
self._git("update-ref", "refs/corecoder/before-rollback", self._commit(checkpoint))
self._git("read-tree", "--reset", "-u", checkpoint)
self._git("update-ref", _UNDO, previous, checkpoint)
```

`edit_file`、`write_file` 和 `bash` 都经沙盒适配器走这条路。Git 元数据使用只读挂载。命令失败且已经改了文件时，检查点仍可用。超时由宿主清理容器，回滚是否执行由 Agent 或用户决定。

#### ③ 当场动手验证（一条终端命令）

```bash
.venv/bin/pytest -v tests/test_extensions.py::test_sandbox_takes_snapshot_before_timeout_and_restores_workspace
```

看到 **`PASSED`** 表示三条断言成立。模拟容器超时后走了强制清理，Git 回滚恢复了副本并移除了后来添加的文件，宿主原仓库的文件仍是 `initial`。这里用替身触发 Docker 超时，Git 快照和文件恢复走真实命令。

#### ④ 面试官追问与原话回答

**问　生产环境让 Agent 执行命令，你怎么做安全护栏和容错？**

> 我把读和写分开调度。相邻只读工具可以一起跑，写操作按模型给出的顺序做。命令进容器，在宿主挂载里只有仓库副本可写，容器禁网、降权，资源也有上限。写前留 Git 快照，超时就结束执行，必要时再回滚。我把这两条单独验证，因为容器限制的是影响范围，快照解决的是怎么恢复工作。

### 模块四　AST 混合检索与 MCP 渐进式披露

#### ① 为什么需要它（大白话痛点）

要找图书馆的《发票规则》，先查目录比把一整层书抱回家快。代码检索先给出文件和行号，模型再读命中的几段。挂了几十个 MCP 工具也是一样，如果每轮都发整本工具说明，光是参数怎么填就要吃掉不少上下文。

#### ② 核心代码（真实源码摘录）

依次摘自 [project.py](../corecoder/memory/project.py)、[code_search.py](../corecoder/tools/code_search.py)、[mcp.py](../corecoder/mcp.py)、[agent.py](../corecoder/agent.py) 和 [discover.py](../corecoder/tools/discover.py) 中的符号提取、查询、工具注册与调度。

```python
# Tree-sitter 节点切成符号、签名与行号。
yield Symbol(path, ".".join(parents), signature, node.start_point.row + 1,
             node.end_point.row + bool(node.end_point.column), comment + " " + excerpt)

# BM25 和向量各打分，后续按名次融合。
scores = self._bm25.get_scores(query_terms)
faiss.normalize_L2(vector)
_, neighbors = self._index.search(vector, count)

# MCP 从第二页起，用参数对象传回上页的游标。
params = PaginatedRequestParams(cursor=cursor) if cursor is not None else None
page = await self._session.list_tools(params=params)
cursor = page.next_cursor

# 超过阈值，只披露基础工具、发现入口和已命中的工具。
self._discovery = DiscoverTools(self.tools, active) if len(self.tools) > 12 else None
return [*self.core, self, *(self.hidden[name] for name in self.active)]

# 相邻只读调用一起跑，遇到写先收完前面的读。
return await asyncio.gather(*(asyncio.to_thread(run, call) for call in calls), return_exceptions=True)
if not tool.read_only:
    flush()
# 省略后续权限检查和写调用。
```

AST 是语法树，`Symbol` 是从树上摘出的定义。BM25 对词，FAISS 找相近的向量，融合时用排名避免混加两种分数。工具披露按名称和说明找候选，最多四个命中进入下一轮 Schema。调用时仍走权限检查，写操作等读批次完成后串行执行。

#### ③ 当场动手验证（一条终端命令）

```bash
.venv/bin/pytest -v tests/test_extensions.py::test_hybrid_search_exact_semantic_and_incremental_refresh tests/test_mcp.py::test_handshake_registers_each_remote_tool tests/test_governance.py::test_tool_disclosure_takes_effect_next_round_only tests/test_governance.py::test_readers_share_a_batch_but_writes_are_ordered
```

看到披露用例 **`PASSED`**，表示测试检查过初始 Schema 只有 `discover_tools`，同一批猜中工具名仍得到 `not disclosed`，下一轮才成功调用。混合检索用例走真实 BM25、FAISS 和语法树，使用固定的嵌入向量。MCP 握手用例连接本地测试进程，读取它分两页返回的工具。

#### ④ 面试官追问与原话回答

**问　接了几十个 MCP 工具，你怎么控制 Token，也让调用更快？**

> 我用 MCP SDK v2 的 `PaginatedRequestParams` 按游标把工具收进注册表。超过 12 个时，每轮只发基础工具、`discover_tools` 和已选中的 Schema。发现会多一次往返，但能少重复发送很多工具说明。我用 `asyncio.gather` 跑相邻的只读调用，遇到写先等前面的读，再串行写。外部 MCP 工具要走只读并发，客户端配置需要明确标记。
