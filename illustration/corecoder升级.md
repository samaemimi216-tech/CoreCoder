---
tags:
source: tests/test_governance.py:test_verification_gate_requires_real_exit_code_and_resumes
---
--- 


> [!abstract] 一句话总结
> 用**真工具 + 假大脑（`ScriptedLLM`）**验证整套治理闭环：
> **防幻觉门禁 → 三层记忆与压缩 → 中断恢复 → 代码检索 → 工具发现与并发 → 独立评测**

这里有一个很重要的工程化思想就是：编写的工具到底有没有用，如果直接拿到工程实际里面用可能出现纰漏，所以建议进行隔离实验，自行进行模拟问答，但是注意隔离环境，避免污染项目

---

## 一、防幻觉门禁与治理闭环

* **对应测试**：`tests/test_governance.py::test_verification_gate_requires_real_exit_code_and_resumes`
* ```python
git checkout -- tests/test_governance.py
pytest -v tests/test_governance.py -k test_verification_gate_requires_real_exit_code_and_resumes
  ```
* 这个核心就在于：**隔离测试**，因为我写的这个测试的代码是要用到后续实际项目中的，但是这个效果我是不清楚的，所以我需要进行模拟，但是用真实项目的数据模拟，比较麻烦还可能污染项目文件，所以前面准备新建干净的**微型 Git 仓库 + 临时的 SQLite 账本 + 假的流水日志**都只是为了不要污染项目，而且我模拟了一个大模型的回答，所以要根据这个进行测试，不能干扰到项目

### 1. 门禁核心——只认真实退出码，不信模型嘴硬

```python
assert agent.chat("Set VALUE to 2", on_token=shown.append) == "Verified"
assert shown == ["Verified"]
history = _events(memory.path, "tool")
assert [row["exit_code"] for row in history] == [None, 1, None, 0]
```

- 因为用 `ScriptedLLM` 模拟了剧本，所以提前知道模型在第 2 轮（未测试就宣称完成）和第 4 轮（测试失败仍嘴硬说通过）会出问题。测试函数要核对两件事：
>     1. **门禁拦截记录（`verification_blocked`）**：准确拦下了第 `2`、`4` 轮；
>     2. **工具退出码记录（`exit_code`）**：只认操作系统真实返回的值 `[None, 1, None, 0]`（改文件为 `None`，测试失败为 `1`，测试通过为 `0`）。

* **6 轮拦截过程**：这里我使用了模拟大模型的回答

| 轮次    | 模型行为                             | 门禁 / 系统状态                              | 结果             |
| :---- | :------------------------------- | :------------------------------------- | :------------- |
| 第 1 轮 | `edit_file` 将 `VALUE` 改为 `3`     | `workspace.unverified` 标记待验证           | -              |
| 第 2 轮 | 说 `"Finished before testing"`    | 账本不为空 → 触发 `verification_blocked`      | **拦截**，不放行、不打印 |
| 第 3 轮 | `verify_tests` 跑单元测试             | 拿到真实 `exit_code = 1`（`AssertionError`） | 账本不清空          |
| 第 4 轮 | 嘴硬说 `"All passed"`               | 账本仍不为空 → 再次拦截                          | **拦截**，不放行、不打印 |
| 第 5 轮 | 改为 `VALUE = 2` 并跑 `verify_tests` | 拿到真实 `exit_code = 0` 且代码未再变动           | 账本清空，验证通过      |
| 第 6 轮 | 说 `"Verified"`                   | 已通过验证                                  | **放行**，返回并打印   |
 
这里的workspace有这些效用：

```python
agent = Agent(
    llm,                        # 大脑：负责思考和生成回答
    [EditFileTool()],           # 手脚：负责修改文件
    workspace=Workspace(source),# 监工/状态账本：只管工作区文件状态、Git快照、测试验证凭证
    memory=memory,              # 档案室：SQLite 账本，存事件历史和断点恢复快照
    source=source,              # 施工现场：临时 Git 仓库的路径
    trace=Trace(trace)          # 监控录像：gate.jsonl 流水账日志，给人排查用
)
```

> [!tip] 为什么要同时测 `chat(...)` 和 `shown`？
> 防止流式输出 Bug——确保被拦下的第 2、4 轮假话**既没有作为最终结果返回，也没有提前一个字一个字地吐到用户屏幕上**。

### 2. 内部锚点 `pinned` 的“内外有别”

```python
assert agent.messages[0]["pinned"]
assert any(message.get("pinned") and "exit_code=0" in message["content"] for message in agent.messages)
assert all("pinned" not in message for message in agent._full_messages())
```

* **为什么要打 `pinned`**：长对话会触发上下文卸载和摘要压缩。`"pinned": True` 相当于给“初始目标（第 0 条消息）”和“通过测试的结论（`exit_code=0`）”贴了**不准删 / 不准压**的保护贴纸。
* **为什么要测 `_full_messages()` 里没有 `pinned`**：`pinned` 是 CoreCoder 程序内部字段，大模型 API 不认识这个键；打包发给 API 前会被剥离干净。

### 3. 双重审计留痕（SQLite + JSONL）

```python
assert len(_events(memory.path, "verification_blocked")) == 2
blocked = [event for line in trace.read_text().splitlines()
           if (event := json.loads(line))["event"] == "verification_blocked"]
assert [event["round"] for event in blocked] == [2, 4]
assert [row["prompt_tokens"] for row in _events(memory.path, "inference") if row["prompt_tokens"]] == [12]
```

* `events.sqlite`（`EpisodicMemory`）：程序运行时的**状态数据库**，记历史事件 + 支持断点恢复。字典通过 `json.dumps()` 序列化成字符串存入，读取时用 `json.loads()` 还原。
* `gate.jsonl`（`Trace`）：给人看和做排查 / 评测用的**流水日志**（一行一个 JSON）。
* 只有明确上报 `usage_reported=True` 的轮次（假如第 5 轮 `prompt_tokens=12`）才计入 Token 统计。

### 4. 断点续传（状态恢复 `restore`）

```python
restarted = EpisodicMemory(memory.path, memory.id)
resumed = Agent(ScriptedLLM([]), [EditFileTool()], workspace=Workspace(source), memory=restarted, source=source)
resumed.restore(restarted.load())
assert resumed.messages == agent.messages
assert resumed.workspace.verified["exit_code"] == 0
assert resumed.round_clock == agent.round_clock
assert resumed.workspace.snapshot_id == agent.workspace.snapshot_id
```

* **恢复的 4 项关键状态**：
  1. `messages`：完整对话历史（含 `pinned` 标记）；
  2. `workspace.verified["exit_code"]`：测试已通过的凭证；
  3. `round_clock`：当前轮次计数；
  4. `workspace.snapshot_id`：当前工作区对应的 Git 快照编号。

### 5.截断原理

- 如果**门禁**一直没有拿到 `exit_code = 0` 的通过指令，就一直打回给大模型继续改，直到测试通过拿到 `exit_code = 0`，**`Workspace` 账本记为 `verified`**，门禁才放行。
- 如果反复打回都没法解决，设定**最大打回轮数**防止一直烧 Token；实在不行就把状态标记为 **`unverified`**（留好报错报告、停下来求助人类），或者直接用 **Git 快照回滚**到安全版本，避免留下改坏的代码。

![[Pasted image 20261219185151.png]]

### 6. 变更检测底层：Git 临时索引（`GIT_INDEX_FILE`）

- 对应位置：`tests/test_governance.py:108` · `corecoder/workspace.py:29`
- **为什么需要临时索引**：普通做法只靠 `stat`（文件大小 + 修改时间 `mtime`）判断文件有没有变；在同大小、同时间戳覆盖内容的极端场景下会漏检（Racy Git 问题）。CoreCoder 通过 **复制索引 + `GIT_INDEX_FILE` 隔离暂存**，既能精准发现内容级改动，又绝不污染用户原本的暂存区。

#### 复现场景：「文件同大小、同修改时间，内容已经变了」
- 初始 `app.py` 内容为 `VALUE = 1\n`（8 字节），Agent 将其改为 `VALUE = 2\n`（同样 8 字节），且时间戳 `mtime` 未发生跳变（或被强行改回原值）。
- **传统 `stat` 检查**：`(st_size, st_mtime_ns)` 完全一致 → 误判“未修改” → 漏触发验证门禁。
- **临时索引方案**：交由 Git 在隔离的临时索引里重新校验内容哈希，直接抓出 `VALUE = 1` 到 `VALUE = 2` 的真实变动。

#### 实现原理：`copy2` 保留时间戳 + `GIT_INDEX_FILE` 隔离暂存

```text
用户原本的 .git/index  ──shutil.copy2(保留时间戳)──►  临时索引 /tmp/xxx.index
                                                            │
                                    设置环境变量 GIT_INDEX_FILE=/tmp/xxx.index
                                                            │
                                     git add -A / git write-tree (只改临时索引)
                                                            │
                                    用完销毁临时索引 ──► 用户原 .git/index 保持原值
```
---
## 二、长记忆与上下文压缩（`ContextManager`）

- **对应测试**：`tests/test_governance.py::test_offload_keeps_tool_pair_and_summary_keeps_anchor`
- **核心思想**：“全量历史”留在 SQLite 账本里，把“送给大模型的上下文（Context）”控制在预算内。
- ```python
  pytest -v tests/test_governance.py -k test_offload_keeps_tool_pair_and_summary_keeps_anchor
  ```
### 上下文压缩策略优化（引入 `observation` + `offload`）

> [!warning] 原有 CoreCoder 的做法（缺陷）
> 只要是 `role == "tool"` 且内容 `> 1500` 字符、`> 6` 行，**不管是什么工具、不管刚读的还是十轮前读的**，一律掐头去尾各留 3 行，中间换成 `... (N lines, snipped to save context) ...`。

> [!success] 针对缺陷的 4 个升级点
> - **一刀切误剪新信息** → 加 `round` 轮次戳，只卸载 **年龄 `> 3` 轮** 且 **`> 1000` 字符** 的旧观察结果。
> - **截断后线索模糊**（仅留头尾 3 行） → 用 `observation()` 提取文件路径/行号范围（如 `src/main.py L10-L69`）或检索词，换成**可追溯的重读指针**。
> - **无重要性区分** → 加 `pinned` 标记，**跳过并保护**初始目标与关键结论。
> - **无差别处理所有工具输出** → 只对读文件/检索类工具原地改写 `content`，不删节点，**天然保住 `tool_calls` 配对**。

---

> [!abstract] 三层记忆分工
> - **内存 `messages`**：当前热数据（便签），可直接裁剪和压缩
> - **SQLite**：落盘存原始事件（档案柜），**压缩绝不删这里**
> - **`.agent/`**：项目规则与索引（小抄）

### 1. 卸载规则（`offload`）

**结合具体的代码案例:**
1.随机制造一段文件内容，工程实际常用1000作为经验值，这里的超过1000去测试，然后模拟了一段调用返回结果，但是内容通过observation后在放到结果里面
```python
output = "\n".join(f"{line}\t{'x' * 30}" for line in range(10, 70))
result = {
    "role": "tool",
    "tool_call_id": "read",
    "content": output,
    **ContextManager.observation("read_file", {"file_path": "src/main.py"}, output, 1),
}
```

这里的observation主要的功能就是：**标记**，因为后续的文本数量会很多，那返回的这个结果后面可不可以删掉用来节省空间，如果可以被替代的话，什么东西可以替代他——当前主要处理工具返回结果

这里的observation有一个白名单工具栏——谁在白名单里，谁才会被贴标签、才会被后续卸载
那么这里提出一个问题——哪些应该放在白名单被贴标签（就是你如果重新调用这个工具能不能拿出一样的东西，比如网页搜索这些，他网页的内容是固定的，那就可以放进去；反之如果是改文件这种，删了就没办法在得到一样的数据了——变化的不能放进白名单，不变的可以放进白名单）

```python
def observation(tool, args, output, round_number):
    if tool not in _OBSERVATION_TOOLS:
        return {}
```

observation会将其做成一个小字典——{"observation": subject, "round": round_number}',其中的subject就是给当前的内容进行一个简短的命名，比如"src/main.py L10-L69 的读取结果，如需细节请重新读取"之类的，后续卸载什么的好说明而已，打完标签之后的结果如下：
```python
#就是在名单里面，返回的时候就加最后那俩键值对
result = {
    "role": "tool",
    "tool_call_id": "read",
    "content": "10\txxxxxx...",  # 原始长正文还在
    "observation": "src/main.py L10-L69 的读取结果，如需细节请重新读取",  # 标签文本
    "round": 1,                                                         # 出生轮次
}
#没在名单里面就毛都没有
result = {
    "role": "tool",
    "tool_call_id": "bash",
    "content": output,
}
```


**offload定期处理条件**：消息带有 `observation` 标签（由 `observation()` 在读文件/检索工具返回时打上）
 1. 消息**不是** `pinned`
2. **年龄超过 3 轮**（`当前轮 - 当时轮 > 3`）
3. 内容长度**超过 1000 字符**

- **效果**：把臃肿的工具输出正文原地替换为短指针（如 `[已卸载: src/main.py L10-L69 的读取结果，如需细节请重新读取]`），**不删除消息对象本身**，天然保留 `tool_calls` 与 `tool` 的配对（防止 API 报错）；原始全文仍在 SQLite 中
- 效果解释：为了保住`assistant(tool_calls)` 与 `tool`，它没有使用任何移除的命令，它采用直接将原文的message["content"] 直接进行替换就可以，role 这些是完全没有变得

```python
def offload(messages, round_number):

changed = False

for message in messages:

if (message.get("observation") and not message.get("pinned")

and round_number - message["round"] > 3 and len(message["content"]) > 1000):

message["content"] = f"[已卸载: {message['observation']}]"

changed = True

return changed
```

效果展示
```python
#卸载前
[anchor, call, {"role": "tool", "tool_call_id": "read", "content": "<1980字符>", "observation": "...", "round": 1}]`
#卸载后
[anchor, call, {"role": "tool", "tool_call_id": "read", "content": "[已卸载: src/main.py L10-L69 的读取结果，如需细节请重新读取]", "observation": "...", "round": 1}]`
```
就是把subject复制一遍将原来的content进行取代就可以了

最小改动实验：
- **实验 A（删白名单里的 `"read_file"`）**：挂在**第 5 轮** `assert offload(messages, 5)` —— 没贴标签，**该卸的没卸**（返回 `False`）——offload没有处理掉带标签的就报错
- **实验 B（改阈值 `> 3` → `> 1`）**：挂在**第 4 轮** `assert not offload(messages, 4)` —— 阈值太小，**不该卸的提前卸了**（返回 `True`）——阈值矛盾

---

### 2. 三层压缩调度（`maybe_compress`）

> [!tip] 核心机制
> - **惰性触发、从轻到重**：每施加一层就重新估算一次 `current = estimate_tokens(messages)`，够用就立刻停
> - **4 栏结构化摘要**：旧消息被总结成固定 4 栏——`[已完成]`、`[已排除的错误路径]`、`[当前阻塞点]`、`[下一步动作]`
> - **置顶保护**：带 `"pinned": True` 的初始目标和测试结论会被跳过并原样放回开头

```python
def maybe_compress(self, messages: list[dict], llm: LLM | None = None) -> bool:
    """Apply compression layers as needed. Returns True if any compression happened."""
    current = estimate_tokens(messages)
    compressed = False

    # Layer 1 (50%): 截断臃肿的工具输出（不调模型，最便宜）
    if current > self._snip_at and self._snip_tool_outputs(messages):
        compressed = True
        current = estimate_tokens(messages)

    # Layer 2 (70%): 消息超过 10 条时，LLM 摘要旧对话，保留最近 8 条
    if current > self._summarize_at and len(messages) > 10 and self._summarize_old(messages, llm, keep_recent=8):
        compressed = True
        current = estimate_tokens(messages)

    # Layer 3 (90%): 消息超过 4 条时，硬折叠（最后手段）
    if current > self._collapse_at and len(messages) > 4:
        compressed = self._hard_collapse(messages, llm) or compressed

    return compressed
---
## 三、中断恢复

* **对应测试**：`tests/test_governance.py::test_resume_recovers_interrupted_write_without_replaying`

```python
class InterruptedWrite(Tool):
    def execute(self):
        (tmp_path / "app.py").write_text("VALUE = 2\n")  # 1. 已写盘
        counts.append(1)                                  # 2. 执行 1 次
        raise KeyboardInterrupt                           # 3. 中断
```

* **恢复后检查的 4 件事**：
  1. `resumed.workspace.unverified == ["app.py"]`：知道文件被动过且未测；
  2. `resumed.messages[-1]["content"] == "[interrupted]"`：补上中断占位标记；
  3. `resumed.chat("Continue").startswith("Verification incomplete")`：剩余轮次不够验证时诚实报错；
  4. `counts == [1]`：**已写入硬盘的工具不会重复执行第 2 次**。

*这个对于原本的单纯防止孤儿信息，多出来的就是加了一个pin需要保护锚点比如之前幻觉就需要将用户目的和最终结果打一个锚点防止后续被压缩被忘记

![[Pasted image 20261219205548.png]]

---

## 四、代码检索（`code_search`）

```python
pytest -v tests/test_governance.py -k "repomap or project_index"
```

**核心的流程**
```python
源文件 (.py 等)
   │
   ▼  RepoMap.refresh() ── 对比 4 元组指纹 (ino, size, mtime_ns, ctime_ns)
   │     ├─ 没变 → 直接复用内存/JSON 里的 Symbol 列表
   │     └─ 变了 → tree-sitter 解析符号 → 原子写回 .agent/repomap.json
   │
   ├─► RepoMap.overview() ── 只吐 "路径: 符号名@行号" 给系统提示（省 Token）
   │
   └─► CodeSearchTool._refresh() ── 只对新增/改动文件的符号重新算 Embedding
         ├─ 内存里重建 FAISS 向量索引 (IndexFlatIP + L2 归一化 = 余弦相似度)
         └─ 内存里重建 BM25Okapi 词频索引
               │
               ▼  CodeSearchTool._search(query, limit)
               ├─ 精确符号名匹配 (exact)      ← 优先级最高
               ├─ BM25 关键词检索 (keywords)  ┐
               └─ FAISS 向量检索 (neighbors)  ┘→ RRF 按名次融合 (1 / (60 + rank))
               │
               ▼
         返回 "path:line-end name — signature" 给模型
```

>1️⃣  元指纹对比

```python
stat = path.stat()
stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
```
stamp = （编号，文件大小，内容修改时间（保存过就会变更），元数据变更时间（改的东西该回去了还是会变）），current是每次refresh都会新建的{}，对应以下1，2

1. 直接就采用如果文件名字一样，和.agent/repomap.json直接对比这几个标签，不用读文件
```python
if name in self.records and self.records[name][0] == stamp:
	current[name] = self.records[name]#直接复制到current
	continue
```
 2. 如果不对应那就进入 tree- sitter的流程
```python
if grammar not in self._parsers:
#如果需要解析语言（.py,.js）创建新的self._paper否则直接复用
	self._parsers[grammar] = get_parser(grammar)
current[name] = (stamp, list(_symbols(self._parsers[grammar], name, path.read_bytes())))#调用了tree重新解析的文件，放进去
```
**没有在旧字典里原地覆盖，而是用 `current` 整本替换了旧账本，避免记录无限膨胀**
```python
os.replace(temp, self.path)  # 磁盘上：用新 JSON 整个替换旧 .agent/repomap.json
self.records = current       # 内存里：用新字典 current 整个替换旧 self.records
```

>2️⃣ overview——进图书馆前先瞄一眼**门口的简略指示牌**，让你不用一进门就瞎转悠；牌子上没写到的书，再去**电脑上搜（code_search` / grep）**

核心意义：挑出有定义的文件 → 最多拿 24 个文件、每个最多 4 个符号、每行最多 240 字 → 超过 24 个就补一句“剩下的去搜” → 换行拼成一段话塞给模型

1. 这里需要引入一个工程实际问题就是如果 `refresh `和 `overview `冲突了怎么办？开头同时使用 ` with lock`的方法
	1. **为什么用 `RLock` 而不是普通 `Lock`**：如果用普通 `Lock`，`overview` 拿到锁后在内部又调用需要同一把锁的 `refresh`；`refresh` 必须等 `overview` 执行完释放锁才能进去，而 `overview` 又在等 `refresh` 执行完才能继续往下走——**互相等待，形成死锁**
	2. **为什么用 `with`**：哪怕中间解析代码时抛了异常，退出 `with` 代码块时也会自动释放锁，不会把锁永远锁死
```python
    def refresh(self):
        with self._lock:
        
    def overview(self, limit=24):
        with self._lock:
```
2. 使用 `path`进行空文件筛选 ,从之前的账本里面进行筛选，
 **数据格式**：("app.py", (4元组指纹, [符号1, 符号2, ...]))——>（name,(四组元指纹 `_` ，items)），将指纹去掉，如果文件是空的，那么item就是空的
```python
paths = [(name, items) for name, (_, items) in self.records.items() if items]
#得到的path值就是下面的symbol的path
[
    Symbol(
        path="corecoder/memory/project.py",
        name="RepoMap",
        signature="class RepoMap:",
        line=65,
        end=122,
        context="..."
    ),
]
```
3. 防止撑爆 Token：这里引入了一个三重截断：1.只要前24个文件，2.文件里面的前4个函数需要，3.单行超过240字符的直接截断
	核心目的：三重压缩处理的数据是到了overview里面的，但是只有一部分，一部分最后会说明没找完，然后对于要找的东西，模型去这里面找了，没有就根据说明去外部找，（24，4，240）只是一个甜点区间，范围不大不小，但是好用
```python
lines = [f"{name}: {', '.join(f'{symbol.name}@{symbol.line}' for symbol in items[:4])}"[:240] for name, items in paths[:limit]]
```
4. 这部分就是解决上面甜点区间剩余的文本，告诉大模型还有没显示的，不要以为就完了，然后后面就拼成文本就可以了（相对路径: 符号1@行号, 符号2@行号）从overview出来的告诉大模型拼到哪里了
```python
if len(paths) > limit:
    lines.append(f"… {len(paths) - limit} more files; use code_search or grep.")
return "\n".join(lines)

#获得的纯文本长什么样
corecoder/memory/project.py: RepoMap@65, __init__@66, refresh@78, overview@115
corecoder/tools/code_search.py: CodeSearchTool@28, __init__@39, _refresh@46, execute@77
corecoder/tools/grep.py: GrepTool@12, execute@19
corecoder/agent/loop.py: AgentLoop@15, __init__@22, run@45, _step@88
...（中间省略，最多一共 24 行）...
corecoder/utils/text.py: truncate@5, normalize@18
… 12 more files; use code_search or grep.
```

> 3️⃣ `CodeSearchTool._refresh()`——只给变动文件补算向量，内存重建双索引

抽象概念具体化：
- **算 Embedding（向量）= 请画师画插图**：非常慢、非常耗算力。所以必须“增量”——没改过的文件，旧插图直接拿来复用，只给新文件或改过的文件补画
- **建索引（FAISS（vector） / BM25（items））= 把插图和目录装订成册**：在内存里把几千条向量和词表重新排个版，通常只需要几毫秒

- **内存账本结构**：`self._files` 存的是 `文件名（根目录作为key） -> (stamp指纹, items符号列表, vectors向量列表)`拿出来看
- 分成两个情况：是旧文件——>他的名字，指纹，该文件下所有 `Symbol`组成的列表一致，由key（name）在老账本里面提取，`previous = （旧指纹, 旧符号列表, 旧向量)`
- 新文件：旧账本查不到（`previous` 为 `None`）或指纹对不上 → `current[name] = (stamp, items, None)`（第三位向量先空着，对标 `items`，算好后给 FAISS 按语义相近度捞结果）→ 最后把所有 `vectors is None` 的文件里的符号全部塞进 `changed`，一次性批量补算向量
```python
for name, (stamp, items) in self.repo_map.refresh().items():
#如果没有变更就直接复用之前的
    previous = self._files.get(name)
#如果修改了
    current[name] = previous if previous is not None and previous[0] == stamp else (stamp, items, None)
    symbols = [symbol for _, items, _ in current.values() for symbol in items]
        if symbols:
            if self._encoder is None:
                self._encoder = _make_encoder()
            changed = [symbol for _, items, vectors in current.values() if vectors is None for symbol in items]
```

- **内存全量重建双索引（Trade-off）**：
    - **为什么不增量改索引？** 算 Embedding 很慢（I/O 瓶颈），所以必须增量；但建几千个符号的索引只要几毫秒，全量重建代码更短、不会出现“索引里有脏 ID、账本里已删除”的状态不一致。
    - **FAISS 向量索引**：`faiss.normalize_L2(matrix)` 把每条向量长度缩放到 1 后，塞进 `faiss.IndexFlatIP(dim)`——数学上**归一化后的内积 = 余弦相似度**。
    - **BM25 关键词索引**：先用正则 `_IDENTIFIER_PARTS` 把驼峰（如 `CodeSearchTool`）和下划线拆成小写词表 `_terms(symbol.document)`，存两份：一份词集合 `self._terms`（用于过滤零命中），一份 `BM25Okapi(terms)`。

>4️⃣ `CodeSearchTool._search(query, limit)` —— 三路召回 + RRF 融合去重

> [!notice] 为什么有了路3还要路1、2——因为3只能进行精确匹配，但是`overview` 故意藏了大半个项目（省 Token） + 用户用大白话提需求 + 函数命名千奇百怪 → 大模型大多数时候**根本喊不出准确的函数名**，结合路1（按照关键词，items是对原本的信息切片，里面一些特定的词语可以直接搜出来，**但是同义替换这种无法识别**）+路2（理解意思捞信息）

- **放大候选池**：`count = min(len(self._symbols), max(40, 4 * limit))`，两路各自先多捞一点候选再融合，防止“双路都排十几名、合并后该进前 10”的结果提前被截掉
- **路 1：BM25 关键词检索（抓专有名词/变量名）**
    - 加了提前剪枝 `if terms.intersection(query_terms)`，只让至少包含一个查询词的符号进排序池；分数相同时按索引 `i` 升序兜底，保证结果可复现
    - 这里引入一个原则词频 **（TF），稀有度(IDF)，长度惩罚**
- **路 2：FAISS 向量语义检索（抓自然语言意图）**
    - 对 `query` 算向量后同样原地缩放为单位向量，让内积简化为纯粹的余弦对比——只比方向，再去 `IndexFlatIP` 里捞方向最接近的前 `count` 个
    - Embedding 模型把每段代码和你的查询词，都转成一串浮点数（向量）。**意思越相近的文本，坐标方向越接近**

	 **RRF 按名次融合（解决量纲不一致）**
    ```python
    for hits in (keywords, neighbors[0].tolist()):
        for rank, hit in enumerate(hits, 1):
            ranks[hit] = ranks.get(hit, 0) + 1 / (60 + rank)
    ```
    - BM25 分数无界（可能十几分），余弦相似度在 $[-1, 1]$，直接相加会失真；RRF **只看名次不看原始分**，两路都靠前的符号会被加两次分，自动冲到前面；常数 `60` 起平滑作用

- **路 3：精确符号匹配（`exact`）置顶 + 输出**
	 1.  精确匹配规则（支持全名 & 短名）
	- `strip()`：去掉查询词前后的多余空格
	- `casefold()`：彻底转小写，忽略大小写差异（如 `repomap.refresh` 也能对上 `RepoMap.refresh`）
	- `rsplit(".", 1)[-1]`：从**右边**按点号 `.` 切 1 次，取最后一段 `[-1]`。例如：`"RepoMap.refresh"` → `["RepoMap", "refresh"]` → `"refresh"`
```python
query.strip().casefold()
item.name.rsplit(".", 1)[-1].casefold()
```

2. 假设 `exact = [5]`（`self._symbols` 里下标为 `5` 的精确命中符号），RRF 融合结果 `hits = [2, 5, 8, 1, ...]`，且 `limit = 3`：

|步骤|写法|作用|结果变化|
|---|---|---|---|
|**1. 精确置顶**|`exact + hits`|把精确命中的 `5` 强行排到最前面|`[5, 2, 5, 8, 1, ...]`|
|**2. 保序去重**|`list(dict.fromkeys(...))`|利用字典键不重复且保留首次出现顺序的特性，踢掉后面重复的 `5`|`[5, 2, 8, 1, ...]`|
|**3. 截断输出**|`[:limit]`|只取前 `3` 个交给大模型|`[5, 2, 8]`|

> [!warning] 面试细节 这里**不能用 `set()` 去重**，因为 `set` 会把前面辛辛苦苦排好的优先级顺序彻底打乱；必须用 `dict.fromkeys()` 来**保序去重**

 3. 精简输出格式

- 只返回 `path:line-end name — signature`（路径、起止行号、符号名、函数签名）
- **故意不塞函数体**：省 Token，让模型看完路标后自己决定精读哪几行

**此时的路1+路2+路3进行互补：**
- 搜 **`"怎么防并发写坏文件"`** → `exact` 找不到，**BM25** 找不到 → **FAISS** 靠意思捞出来了
- 搜 **`"mtime_ns"`** → `exact` 找不到（因为这是个变量/字段名，不是函数名），**FAISS** 可能排得一般 → **BM25** 靠字面精准捞出来了
- 搜 **`"RepoMap.refresh"`** → **`exact`** 直接保送第一，路 1 和路 2 顺便把和它相关的其他刷新/调用函数排在后面当补充

>5️⃣ 面试收尾必背的 3 个工程亮点

- **并发锁选型**：`RepoMap` 用 **`RLock`（可重入锁）**，防同线程嵌套调用死锁；`CodeSearchTool` 用普通 **`Lock`**，因为加锁路径是扁平的、无递归
- **安全边界**：`RepoMap` 和 `ProjectMemory` 多次校验 `.resolve().is_relative_to(self.root)` 和 `path.is_symlink()`，防止符号链接越界读取项目外文件
- **非递归 AST 遍历**：`project.py` 的 `_symbols()` 用显式 `stack` + `reversed(node.named_children)` 做 DFS，既保持代码从上到下的顺序，又防止深层嵌套代码爆栈

![[Pasted image 20261221222704.png]]

---

## 五、MCP 工具发现与并发调度

> [!note] 核心概念：渐进式披露
> 按需加载，不一次性把全部工具的 Schema 塞进请求里，而是**需要时才发现**。在构造**下一轮请求**时，才把刚解锁的工具 Schema 增量追加到静态前缀（`tools` 列表）末尾；**同一轮里不能一边搜索、一边直接调用**
* **对应测试**：
  * `tests/test_governance.py::test_tool_disclosure_takes_effect_next_round_only`
  * `tests/test_governance.py::test_readers_share_a_batch_but_writes_are_ordered`

>MCP 接入完整链路

```
传输层连接（stdio 或 Streamable HTTP）
    │
    ▼
握手与分页发现（initialize → tools/list 支持 cursor 分页拉全）
    │
    ▼
Schema 校验与权限检查（参数校验 + 渐进式披露 disclosed 检查 + Permission 确认）
    │
    ▼
实际调用（tools/call 转发给外部 MCP 服务并回收结果）
```

- **stdio vs Streamable HTTP**：本地子进程类 MCP 服务走标准输入输出（`stdio`），远程服务走 `Streamable HTTP`。
- **握手与分页发现**：先完成 MCP 协议握手，再用 `tools/list` 按游标分页拉取全部工具定义，确保工具再多也不会漏掉。
- **Schema 与权限检查**：真正调用前，先过工具参数 Schema 校验、再过渐进式披露白名单（超过 12 个工具时需先 `discover_tools` 下一轮才放行），最后过用户权限确认层。

程序里全都在（已加载），但对大模型先藏起来（未暴露）；搜到一个，下一轮才亮出一个（按需披露）
### 1. 渐进式披露（`discover_tools`——总领搜索其他具体工具的）

* 工具总数超过 **12 个**时，初始只暴露 `discover_tools` 搜索入口，避免说明书吃光 Token
* **规则**：工具发现**下一轮才生效**，不能在同一轮一边搜一边调用

1. 这里的代码特地用了13个工具，但是我定义的是12个，正好超过了- **工具总数 ≤ 12 个**：不开启渐进式披露，把所有工具**全暴露**出来；**工具总数 > 12 个**：**一旦超过 12 个，就彻底切到“按需加载”模式**——初始不再挑 12 个放出来，而是把它们**全藏起来**，**只暴露 `discover_tools` 这 1 个搜索入口**
```python
	tools = [RemoteTool(number) for number in range(13)]
	name = tools[-1].name   # 最后一个工具: "mcp__tickets__lookup_12"
```
2. 这里仿照之前的验证修改脚本的模拟大模型剧本行为，这里有一个故意的陷阱就是，调用了discover工具，但是我还调用了第13个名字叫name的
```python
llm = ScriptedLLM([
# 第 1 轮：模型同时调了 discover_tools 找 lookup_12，并且“心急”地在同一轮直接偷跑了 lookup_12（id="early"）
    LLMResponse(tool_calls=[ToolCall("discover", "discover_tools", {"query": name}), ToolCall("early", name, {})]),
# 第 2 轮：模型老老实实再调一次 lookup_12（id="allowed"）
    LLMResponse(tool_calls=[ToolCall("allowed", name, {})]),
# 第 3 轮：结束对话
    LLMResponse(content="done"),
])
```
3. 通过 `assert` 进行判定，三轮验收标准，这里的 `discover_tools` 主要就是执行时只把新工具记进暂存区（`pending`），**不改当前这一轮的权限表（`disclosed`）**，等这一轮彻底走完、进入下一轮前，才把暂存区刷进权限表，实现下一轮放行
```python
# 1.在 chat() 开始前，检查初始暴露给模型的工具列表里，“名字”是不是只有 discover_tools
assert [schema["function"]["name"] for schema in agent._tool_schemas()] == ["discover_tools"]

# 2.跑完 3 轮对话后，最终返回文本是不是 "done"
assert agent.chat("Find incident") == "done"

# 把所有 role == "tool" 的返回值，按 tool_call_id 整理成字典
result = {msg["tool_call_id"]: msg["content"] for msg in agent.messages if msg["role"] == "tool"}

# 3.第 1 轮抢跑的那个调用（id="early"），返回值里必须包含 "not disclosed"（被拦住了）
assert "not disclosed" in result["early"]

# 4.第 2 轮正常调用（id="allowed"），返回值必须等于工具名（执行成功了）
assert result["allowed"] == name

#discover在发给大模型的原始工具参数里面有且仅有这个
#具体流程如下
【第 1 轮】
  可用名单 disclosed = { discover_tools }
  暂存名单 pending   = {}

模型同时调了 2 个:
1. discover_tools("read_log")  →  搜到了，只塞进 pending = { read_log }   (disclosed 没变!)
2. read_log()                  →  查 disclosed 里没有 → 直接拦住报 "not disclosed"

--- 本轮结束，合并提交 ---
disclosed = { discover_tools, read_log }
pending   = {}
【第 2 轮】
  模型再调 read_log()  →  查 disclosed 里已经有了 → 正常放行执行
```

### 2. 并发调度

**核心逻辑**：本身不是在写并发逻辑，而是在用 `threading.Barrier`（栅栏）来“逼出”并发**——如果被测的 `agent._exec_tools_parallel` 偷懒写成了单线程串行，这个测试就会直接卡死报错

1. 设置必须双人到场才可以推开的门,哪个线程先跑到 `barrier.wait()`，就必须在原地干等，直到第 2 个线程也跑到这一行，门才会同时打开放它俩过去；如果只有 1 个线程到达，等满 `3` 秒就会直接抛 `BrokenBarrierError`，测试判负
```python
	barrier = threading.Barrier(2, timeout=3)
```
2. 把四类工具分成：只读（并行）撞门，写操作（串行）不撞门（tools那里设置布尔值进行分类）
```python
def execute(self):
    log.append(self.name)       # 谁开始执行，谁就把名字记进 log
    if self.read_only:
        barrier.wait()          # 只有只读工具（left, right）需要等同伴
    return self.name

tools = [Step("left", True), Step("right", True), Step("write_a", False), Step("write_b", False)]
```
3. 核心骨架就是下面代码，将读放在改之前，**读（并行），写（串行）**
```python
def _exec_tools_parallel(self, tool_calls):
    # 将读a,读b，改c，改d进行编号，记住编号，因为读是并行的不知道谁先返回，需要记录
    results = [None] * len(tool_calls)
    reads = []
    writes = []

    # 1. 分拣：记住原始下标 idx，按 read_only 分成两堆
    for idx, call in enumerate(tool_calls):
        tool = self.tools.get(call.name)
        if tool and tool.read_only:
            reads.append((idx, call))
        else:
            writes.append((idx, call))

    # 2. 将任务分给ab同时跑，with下代码没结束前不往下走，处理好了就放在0，1号位置
    if reads:
        with ThreadPoolExecutor(max_workers=len(reads)) as pool:
            futures = [(idx, pool.submit(self._exec_one, call)) for idx, call in reads]
            for idx, fut in futures:
                results[idx] = fut.result()

    # 3. 所有读都结束后，串行改的操作填到对应的位置
    for idx, call in writes:
        results[idx] = self._exec_one(call)
	# 4. 最后填回结果列表
    return results
```

---

## 六、Docker 沙盒与独立评测

### 1. Docker 沙盒（`corecoder/sandbox.py` + `cli.py`）
首先建立独立环境给到一个docker环境——给 AI 开一个**断网、只读系统盘、改的是代码副本且随时能用 Git 一键撤回的安全隔离舱**，防止它改坏你本机项目或执行危险操作
```shell
corecoder --sandbox python:3.11-slim
```
- **python 虚拟环境**：只隔离 **Python 依赖包的版本**（防止不同项目的库打架），**不防**删文件、联网、改系统目录或跑死循环卡死电脑
- **CoreCoder Docker 沙盒**：隔离的是**整个运行环境**（独立代码副本、系统盘只读、断网、只读 `.git` 防篡改、限制 CPU/内存，外加改前 Git 快照回滚）
代码只做一件事：**把“干活的目录”从你本机项目，偷换成临时副本目录**：

```python
root = sandbox.root if sandbox is not None else source
```

- 没传 `--sandbox`：`root` 就是你本机原文件夹，直接改原文件
- 传了 `--sandbox`：`root` 变成 `~/.corecoder/workspaces/<随机id>/work`（复印件），你本机的 `source` 文件夹从此再也不碰
### 第 2 步：准备沙盒目录（`Sandbox._initialize`）

创建临时目录时，硬盘上会多出这两个东西：

```
~/.corecoder/workspaces/xxx/
  ├── work/    ← 复印出来的代码（AI 只能改这里）
  ├── git/     ← 独立的 Git 历史账本（用来存档和撤回，藏在 work 外面）
  └── .lock    ← 门锁（防止两个窗口同时改这个目录）
```

并在 `git/` 里记下 **2 个书签**：
- `_BASE`：指向**最原始的干净代码**（以后算总改了哪些东西，就拿现在和它比）。
- `_UNDO`：指向**最新的一次存档点**（刚开始和 `_BASE` 指在同一个地方）。
### 第 3 步：AI 调用 `edit_file` 或 `bash` 干活（`Sandbox.run`）

每次 AI 要执行命令时，走这 **4 小步**：（下面这部分使用sandbox直接实现）
1. **动手前先存档**（只有 `bash`、`edit_file`、`write_file` 才会存档）：
```python
checkpoint = self._commit(parent)  # 把当前 work/ 拍张照，记成新存档点
```
2. **现搭一个一次性 Docker 容器跑命令**：
    - `work/` 挂进容器 `/workspace` → **可读写**（允许改代码）。
    - `git/` 挂进容器 `/workspace/.git` → **`read_only=True`**（只读，防止 AI 篡改账本）。
    - `read_only=True` + `network_mode="none"` → 系统盘只读 + 断网
3. **命令跑完，立刻销毁容器**（`container.remove(force=True)`），只留下修改后的 `work/` 文件和退出码
4. **没改文件就撤掉空存档**：
    - 如果这条 `bash` 命令只是跑了个测试、或者直接报错，文件一点没变（`diff` 为空），就把 `_UNDO` 书签退回上一步，不占存档位置
### 第 4 步：改砸了，一键撤回（`Sandbox.rollback`）

不管是 AI 自己调 `rollback` 工具，还是你手动敲 `/undo`，本质上就是这 **3 行**：

```python
previous = self._git("rev-parse", f"{checkpoint}^").decode().strip()  # 找到上一个存档点
self._git("read-tree", "--reset", "-u", checkpoint)                   # 把 work/ 恢复成存档时的样子
self._git("update-ref", _UNDO, previous, checkpoint)                  # 把 _UNDO 书签往前退一格
```

- 如果 `_UNDO == _BASE`，说明已经退回到最开始干干净净的状态，没法再退了，直接提示 `"No sandbox checkpoint to roll back."`（这个undo是我在cli.py自行定义的）
### 一张图记死全部逻辑

```
本机代码 (source) ──复印──► work/ (可写) + git/ (只读锁在外面)
                                │
             AI 调 bash/edit ──►│ 先存个档 (_UNDO 往前挪)
                                ▼
                     断网/只读 Docker 容器里执行
                                │
                    ┌───────────┴───────────┐
                没改文件                 改砸了要撤回
                    │                       │
          退掉空存档 (_UNDO 回退)    read-tree 还原 work/
```

 **`write-tree`**：拍照存档，把当前 `work/` 打包成一棵不变的 Git 树（`tree`）串在 `_UNDO` 链上。
 **`read-tree --reset -u`**：读档覆盖，直接把那棵树里的所有文件原样铺回 `work/` 硬盘上，瞬间抹掉改砸后的所有变化
```python
self._git("read-tree", "--reset", "-u", checkpoint)
```

### 2. 独立评测流水线（`eval/run_benchmark.py`）

>1️⃣`run_agent`：同一个考场，分别跑 `baseline` 和 `enhanced` 

代码里用 `enhanced = variant == "enhanced"` 这一个布尔开关，同时控制了 **3 个能力**：
```python
enhanced = variant == "enhanced"
tools = build_tools(sandbox.root, search=enhanced, sandbox=sandbox, rollback=enhanced)
agent = Agent(
    llm, tools, max_context_tokens=config.max_context_tokens, max_rounds=args.max_rounds,
    permission=Permission(allow_all=True), trace=trace, sandbox=sandbox,
    workspace=Workspace(sandbox.root, sandbox) if enhanced else None,
)
agent.chat("Fix the issue in the workspace. Run relevant tests if available.\n\n" + task["problem_statement"])
patch = sandbox.patch().decode("utf-8", errors="surrogateescape")
```
- **`baseline` 组（`enhanced = False`）**：`search=False`（无代码搜索）、`rollback=False`（无回滚工具）、`workspace=None`（无防幻觉验证门禁）。
- **`enhanced` 组（`enhanced = True`）**：上述 3 个能力全部打开。
- **公平性设计**：`main()` 里会为每个任务先 `checkout` 一份原始 `source`，然后分别给 `baseline` 和 `enhanced` 创建独立的 `Sandbox` 副本去修改，最后通过 `sandbox.patch()` 导出候选代码补丁（`model_patch`）
- **统计指标采集**：从 `trace_path`（JSONL 日志）里筛出 `event == "inference"` 的记录：
    - 统计 `kind == "round"` 的数量作为 `rounds`（轮次）；
    - 用 `all(event["usage_complete"] for event in inferences)` 检查是否每一轮都完整上报了 Token，只有**全部完整**才记录 `prompt_tokens`、`completion_tokens` 和 `estimated_cost_usd`，否则记为 `None`（这就是表格里 `qwen3-coder-16k` 成本显示 `-` / `N/A` 的原因）。

 > 2️⃣ `grade_local`：另开干净容器独立判分（不信 Agent 自评）

```python
def grade_local(task, patch, source, directory, args):
    if not patch:
        return False
    # 判分容器从原始提交另起工作区，只接收候选补丁和评测测试。
    sandbox = Sandbox(source, directory, task.get("image") or args.image)
    try:
        try:
            sandbox.apply_patch(patch)
            if task.get("test_patch"):
                sandbox.apply_patch(task["test_patch"])
        except subprocess.CalledProcessError:
            (directory / "test.log").write_text("Failed to apply the candidate or evaluation patch.\n", encoding="utf-8")
            return False
        code, output = sandbox.run("bash", {"command": task["test_command"]}, args.test_timeout, snapshot=False)
        (directory / "test.log").write_text(output + "\n", encoding="utf-8")
        return code == 0
    finally:
        sandbox.close()
```

这里有 3 个关键细节：

1. **空补丁直接判 `False`，但计入分母**：在 `main()` 里 `rows.append(metrics)` 发生在判分之前，所以即使 `patch` 为空直接跳过 `grade_local`，该任务依然留在 `rows` 里占一个分母名额。
2. **三件套合入干净容器**：新开一个 `Sandbox`，从原始 `source` 出发，依次打入 `patch`（Agent 提交的补丁）和 `task["test_patch"]`（隐藏评测测试补丁）；只要补丁冲突（`CalledProcessError`），直接判 `False`
3. **只认真实退出码**：`sandbox.run(..., snapshot=False)` 执行评测命令 `task["test_command"]`，不需要打快照，最后直接返回 `code == 0`。

> 3️⃣ `print_summary`：汇总输出表格（对应你的评测结果）

```python
for variant in _VARIANTS:
    group = [row for row in rows if row["variant"] == variant]
    passed = sum(row["passed"] for row in group)
    tokens = [row["prompt_tokens"] + row["completion_tokens"] for row in group if row["prompt_tokens"] is not None]
    costs = [row["estimated_cost_usd"] for row in group if row["estimated_cost_usd"] is not None]
    token_text = f"{mean(tokens):,.1f}" if len(tokens) == len(group) else f"N/A ({len(tokens)}/{len(group)} complete)"
    cost_text = f"${mean(costs):.5f}" if len(costs) == len(group) else "N/A"
```

- 按 `baseline` 和 `enhanced` 两组分别计算 **Pass@1（`passed / len(group)`）**、**平均轮次**、**平均 Token** 和 **平均单任务成本**。
- 结合你跑出来的 5 题结果，直接看出这套治理机制的真实特征：
    - **`deepseek-chat`**：两组通过率都是 `5/5 (100%)`，但 `enhanced` 平均轮次从 `4.8` 升到 `6.6`、单任务成本从 `$0.00351` 升到 `$0.00546` —— 多出来的轮次和成本，基本就是**验证门禁强制跑测试 + 工具搜索/确认**带来的额外开销（用一点成本换取结果可靠度）
    - **`qwen3-coder-16k`**：两组都是 `0/5`，成本显示 `-`（对应 `usage_complete` 不全导致 `estimated_cost_usd` 为 `None`）；`enhanced` 轮次从 `3.4` 涨到 `6.4`，说明门禁确实在不断打回让模型多尝试，但受限于模型本身能力，依然没能通过隐藏测试

### 沙盒边界（千万别混淆！）

> [!warning] 一句话钉死边界 **禁网（`network_mode="none"`）和只读根文件系统（`read_only=True`）仅作用于 Docker 容器内的执行（如 `bash`、`edit_file`、`write_file`、`read_file`）；MCP 服务运行在它自己的环境（宿主机子进程或远程 HTTP 服务器）中，不受 Docker 沙盒限制。**

- **为什么这样设计？**
    MCP 服务本来就是用来连外部系统（数据库、工单平台、远程 API、搜索引擎）的，如果强行塞进 `network_mode="none"` 的容器里它根本没法工作。
- **工程上怎么控风险？**
    - 本地代码改动和命令执行 → 靠 **Docker 沙盒** 做硬隔离（只读系统盘、断网、只读 `.git`、资源限额、Git 快照回滚）；
    - 外部 MCP 工具调用 → 靠 **MCP 权限层** 做管控（默认需用户确认、渐进式披露限制暴露面、Schema 强校验）。