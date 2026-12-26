# CoreCoder 源码学习大纲

CoreCoder 是一个会调用工具、修改代码并执行验证的 Python CLI Agent。本课程面向 AI Agent 应用工程技术面。读完每课后，用一条可核验的调用链讲清一个项目主张。

源码基线是 `bd64cfe` 加当前本地工作树的扩展。检索、记忆、验证、MCP 与评测按本地实现讲解。项目以开源 CoreCoder 为基础，个人实现或主导范围由你在面试中据实确认。

前置知识包括 Python 函数与异常、JSON Schema、Git 工作树、进程退出码。覆盖 CLI 入口、工具调度、验证和回滚、记忆与恢复、检索、MCP 工具发现、评测。暂缓阅读供应商流式重试、定价、REPL 快捷键及子 Agent 的完整生命周期。

## 公式化学习

| 问题类型 | 口答公式 | 自检 |
| --- | --- | --- |
| 项目介绍 | 场景 → 项目解决什么 → 我的改动 → 可核验结果 | 能指出一处本人改动和一项证据 |
| 实现原理 | 输入 → 状态 → 判断 → 输出 → 失败分支 | 画出一次真实调用，指出状态写在哪里 |
| 设计取舍 | 约束 → 备选 → 选择 → 代价 → 失效边界 | 主动解释一个适用条件和一个反例 |
| 指标 | 基线 → 控制变量 → 分母 → 结果 → 外推范围 | 同时报样本数和可支持的结论 |
| 简历 bullet | 本人动作 → 工程机制 → 适用边界 → 验证证据 | 把形容词换成能复现的行为 |

每课按 25 分钟练习。用 10 分钟走完调用链，5 分钟阅读一条测试断言，5 分钟合上源码口述，再用 5 分钟核对遗漏。复练时换一个输入或失败条件，检查同一机制能否解释新结果。

## 01 Agent 怎样完成一次工具调用

状态：大纲。读完能回答一次 CLI 请求怎样进入模型、通过权限和调度、拿到工具结果并返回。

主链：`corecoder -p` → CLI 装配 → Agent 生成消息和工具描述 → 模型回复 → 批量读或串行写 / 直接结束 → 工具结果回到下一轮或 CLI 返回。

1. `corecoder/cli.py` 中的 `main → _start_session → _run_once` 接收 CLI 参数，组装会话、工具和权限，将任务交给 Agent。
2. `corecoder/agent.py` 中的 `chat → _chat` 追加用户消息，调用模型，按模型是否返回工具调用分支。
3. 同文件的 `_exec_tools_parallel` 固定本批工具可见范围，经 Hook 和权限检查调度相邻只读调用，写调用在前面的读批结束后执行。
4. 同文件的 `_tool_message` 把结果和调用 ID 写回消息，供下一轮使用。
   
验证读写顺序可看 `tests/test_governance.py` 的 `test_readers_share_a_batch_but_writes_are_ordered`。验证门禁归 02，工具可见范围归 05。

## 02 Agent 什么时候可以说修复完成

状态：大纲。读完能解释测试退出码和当前 Git 树怎样共同控制结束条件。

主链：改动工作区 → 记录快照并比较 Git 树 → 进入待验证 → 执行测试 → 成功且树未变时建立验证记录 / 其余情况保持待验证 → 允许结束或继续。

1. `corecoder/agent.py` 的 `_exec_tool` 处理会改变工作状态的调用，调用工作区的前后边界。
2. `corecoder/workspace.py` 的 `begin → _observe → finish` 检查工作树变化，失效旧记录，并在成功命令对应当前树时登记验证。
3. `corecoder/tools/verify.py` 的 `VerifyTestsTool.execute` 检查测试命令、目录和超时，从宿主进程或 Docker 执行器读取退出状态。
4. `corecoder/agent.py` 的 `_chat` 在模型企图结束时再次检查工作区。轮次用完仍待验证时，`corecoder/cli.py` 的 `_run_once` 以状态码 2 结束。
5. 回滚分支读 `corecoder/sandbox.py` 的 `checkpoint` 和 `rollback`，跟踪 Docker 副本内快照和还原范围。

验证读 `tests/test_governance.py` 的 `test_verification_gate_requires_real_exit_code_and_resumes`，回滚读 `tests/test_extensions.py` 的 `test_sandbox_takes_snapshot_before_timeout_and_restores_workspace`。进程中断后的续跑归 03，独立判分归 06。

## 03 长任务怎样卸载观察结果并恢复

状态：大纲。读完能区分当前消息、SQLite 会话和项目知识，并解释中断写入如何处理。

主链：工具回填 → 当前结果与事件入库 → 长旧结果换成引用 / 保留近期或固定消息 → CLI 续跑 → 从 SQLite 恢复并补齐未完成工具回复。

1. `corecoder/agent.py` 的 `_tool_message → _record` 产生消息、观察元数据和保存用状态，将工具参数及原始结果写入事件载荷。
2. `corecoder/memory/episodic.py` 的 `append` 在一个 SQLite 事务中更新版本化会话并追加事件，处理两个进程续写同一版本的冲突。
3. `corecoder/agent.py` 的 `_full_messages` 调用 `corecoder/context.py` 的 `offload`，对指定类别中超过三轮、超过 1,000 字符的未固定结果换成引用，并拼入 `ProjectMemory.render` 提供的项目知识。
4. `corecoder/cli.py` 的 `main` 用 `EpisodicMemory.load` 读取状态。接着 `Agent.restore` 恢复会话和工作区，补齐未完成回复。

验证读 `test_offload_keeps_tool_pair_and_summary_keeps_anchor` 与 `test_resume_recovers_interrupted_write_without_replaying`，均在 `tests/test_governance.py`。RepoMap 的符号解析和向量更新归 04。

## 04 一次代码查询怎样定位到路径和行号

状态：大纲。读完能分清语法解析、关键词召回和向量召回各做什么。

主链：给出查询 → 刷新文件和符号 → BM25 与 FAISS 两路召回 → 按名次融合并优先精确符号 → 返回路径、行号和签名。

1. `corecoder/memory/project.py` 的 `RepoMap.refresh → _symbols` 读取工作区候选文件，用 Tree-sitter 提取符号及范围。
2. `corecoder/tools/code_search.py` 的 `CodeSearchTool.execute → _refresh` 检查输入并复用未变化文件的向量，在数据变化时更新索引；无符号时返回空索引提示。
3. 同文件的 `_search` 从关键词和归一化向量结果取候选，按名次融合、去重并前移精确符号命中，再返回定位信息。

验证读 `tests/test_extensions.py` 的 `test_hybrid_search_exact_semantic_and_incremental_refresh`。模型是否实际选中正确文件的任务级结果归 06。

## 05 MCP 工具为什么要先发现，再调用

状态：大纲。读完能解释 MCP 注册、动态披露、调用授权各自负责什么。

主链：读取 MCP 配置 → 握手并注册远端工具 → 注册表够大时先发少量 Schema → 搜索能力 → 下一轮可见 → 权限检查后发起远端调用。

1. `corecoder/mcp.py` 的 `load_mcp_tools → MCPClient._serve → MCPClient._discover` 从配置建立连接并获取分页工具目录。
2. `corecoder/agent.py` 的 `set_tools → _tool_schemas` 从工具注册表构造模型可见的 Schema，工具数超过 12 时启用动态披露。
3. `corecoder/tools/discover.py` 的 `DiscoverTools.execute` 按名称和描述匹配，设置至多四个匹配项。本批调用仍采用执行前固定的可见范围。
4. `corecoder/agent.py` 的 `_exec_tools_parallel` 检查可见性和权限，通过后进入 `corecoder/mcp.py` 的 `MCPTool.execute`，把结果交回 Agent。

验证读 `test_tool_disclosure_takes_effect_next_round_only` 与 `tests/test_mcp.py` 的 `test_mcp_tools_sit_behind_the_consent_gate`。普通读写调度归 01。

## 06 怎样说明评测结果和它能证明的范围

状态：大纲。读完能交代比较条件、统计分母和可支持的结果表述。

主链：读取任务与基准提交 → 基线和增强版分别尝试 → 导出候选补丁 → 独立判分 → 汇总 Pass@1 和资源消耗。

1. `eval/run_benchmark.py` 的 `main → checkout` 读取数据集和固定提交，为每个任务建立独立工作区。
2. 同文件的 `run_agent` 固定模型与轮次预算，增强组同时启用检索、回滚和验证门禁；产出补丁和推理追踪。
3. 同文件的 `grade_local` 在独立工作区应用候选补丁和评测补丁再跑测试；SWE-bench 数据走 `grade_swebench`。
4. 同文件的 `print_summary` 以每个变体的全部任务计分，汇总轮次、token 与费用。缺失计量数据标为 N/A。

| 模型 | 基线 → 增强版 Pass@1 | 基线 → 增强版平均交互轮次 |
| --- | --- | --- |
| qwen3-coder-16k | 0/5 → 0/5 | 3.4 → 6.4 |
| deepseek-chat | 5/5 → 5/5 | 4.8 → 6.6 |

证据可看仓库 `README.md` 的评测表与 `eval/sample_tasks.jsonl` 的五个本地 Python 任务。两组配置在该样本上的通过率持平，增强组平均交互轮次更高。三项功能同时开启，单项贡献需要单独设置对照实验。此处暂缓阅读官方 SWE-bench harness 内部实现。
