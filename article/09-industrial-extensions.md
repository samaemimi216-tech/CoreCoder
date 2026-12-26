# CoreCoder 的代码检索、沙盒与评测

主循环仍然负责三件事。向模型取一次回复，按工具名路由调用，把结果按原顺序写回消息历史。新增能力通过现有的工具列表和模型接口接入。CLI 的检索和沙盒按需开启，评测脚本固定比较条件。会话恢复、结果卸载、测试门禁和工具披露见[第十篇](10-agent-governance.md)。

```mermaid
flowchart TD
    A["Agent 主循环"] --> B["模型流与上下文压缩"]
    A --> C["工具注册与分发"]
    B --> D["JSONL 追踪"]
    C --> D
    C --> E["代码检索"]
    C --> F["MCP SDK"]
    C --> G["Docker 沙盒"]
    G --> H["Git 快照与补丁"]
```

## 启动

```bash
python -m pip install -e '.[search,mcp,sandbox]'
export CORECODER_EMBED_CACHE="$HOME/.cache/corecoder/embeddings"
python -c 'import os; from fastembed import TextEmbedding; TextEmbedding(model_name=os.getenv("CORECODER_EMBED_MODEL", "BAAI/bge-small-en-v1.5"), cache_dir=os.environ["CORECODER_EMBED_CACHE"])'
docker pull python:3.12-bookworm
corecoder --code-search --sandbox python:3.12-bookworm --trace /tmp/corecoder-trace.jsonl
```

第一次预缓存模型需要访问模型仓库。检索时 FastEmbed 从本地缓存加载模型，在 CPU 上计算向量。默认的 BGE 小模型面向英文查询。可以通过 `CORECODER_EMBED_MODEL` 设置 FastEmbed 支持的其他模型，再用同一模型和缓存目录预缓存。代码搜索与沙盒都从 Git 工作树启动。Docker 镜像需要 Linux、`python3` 和 `/bin/bash`，测试依赖预先装入镜像。默认 Python 镜像适合标准库项目。

macOS 上使用 OrbStack 时，可以先看当前 Docker context 和已有镜像。运行时就绪且镜像列表为空时，才拉取所选镜像。CoreCoder 的 Docker SDK 使用当前 CLI context 的 Unix socket，也接受显式配置的 $DOCKER_HOST。

```bash
docker context show
docker info
docker images python:3.11-slim
```

CLI 会打印独立工作区的宿主路径。交互命令 `/diff` 列出相对初始状态的变更，`/undo` 恢复最近一步。同一个目录可通过 `--sandbox-dir` 重开。SQLite 会话通过 `-r` 恢复时会自动重新关联原沙盒目录。在正常 CLI 模式下，打开沙盒需要 `--sandbox IMAGE`。原 CLI 的宿主机执行模式仍可用于兼容已有脚本。

## 从语法树找定义

`CodeSearchTool` 以 Git 的 tracked 文件和非忽略的新文件为输入，支持 Python、JavaScript、JSX、TypeScript 和 TSX。Tree-sitter 找出声明节点、限定名、签名与起止行。索引保留短注释和函数体开头，供关键词和向量两路检索使用。后续查询通过文件元数据找变化，仅重新解析和编码变化的文件。文件删除时，其符号从索引移除。

BM25 对路径、签名、符号及其拆词召回。FAISS 对归一化向量做内积搜索。两路各取候选，以倒数排名融合去重，再把精确符号命中放在前面。模型拿到的是 `路径:起始行-结束行` 和签名，可以直接用 `read_file` 读结果所在行。索引留在进程内，首次查询承担模型加载和建索引开销。正则搜索适合定位注释、字符串及语法索引覆盖范围之外的内容。

## MCP 从配置进入工具表

默认读取 `~/.corecoder/mcp.json`，也可通过 `CORECODER_MCP_CONFIG` 指定文件。安装 `mcp` 扩展后，可配置 stdio 或 Streamable HTTP。每项配置含 `command` 或 `url`。stdio 支持 `args` 和 `env`，HTTP 支持 `headers`。

```json
{
  "mcpServers": {
    "docs": {
      "url": "http://127.0.0.1:8000/mcp"
    }
  }
}
```

每个连接由一个后台事件循环维护。官方 SDK 完成传输、握手、请求关联与关闭，CoreCoder 负责读取分页工具列表、验证输入 Schema、命名和同步路由。工具以 `mcp__服务器__工具` 进入模型工具表和系统提示词，并沿用计划模式、权限及钩子。配置错误、连接中断、超时与非法 Schema 会抛出明确的错误。MCP 工具返回的业务失败作为工具结果交给模型。`/mcp reconnect <name>` 握手后更新当前 Agent 持有的工具列表。

stdio 进程和用户配置的 hooks 在宿主运行，HTTP 服务在自身运行环境中执行。Docker 边界约束 CoreCoder 的本地终端与文件工具。外部 MCP 服务的文件或网络权限依赖其部署配置。

## 容器与 Git 快照

沙盒把 Git 跟踪文件和未忽略的新文件复制到独立工作区。源仓库的 Git 元数据、索引和工作树留在原位置。容器可写挂载副本，只读挂载独立 Git 元数据和工具输入。容器使用非 root 用户和只读根文件系统，禁网、去掉 Linux capabilities 并限制 CPU、内存和进程数。每次命令从 `/workspace` 启动。容器内计时器和 Docker SDK 等待上限共同约束超时。宿主随后强制清理容器及其子进程。

写入、编辑和 bash 前都会生成临时 Git commit，并更新回滚引用。一次批量工具调用按模型给出的顺序执行，从而使 Git 快照覆盖对应的写操作。没有改变快照范围内文件的命令不增加回滚记录。失败命令仍可能留下文件变化，可用 `rollback` 恢复最近一次操作前的快照。Git 覆盖已跟踪文件与非忽略的新文件。忽略的缓存、构建产物和容器临时目录不进入快照。Git 数据留在沙盒目录内，可以用标准 Git 命令导出补丁。

```bash
git --git-dir="$SANDBOX_DIR/git" --work-tree="$SANDBOX_DIR/work" add -A
git --git-dir="$SANDBOX_DIR/git" --work-tree="$SANDBOX_DIR/work" diff --cached --binary HEAD
```

## 本地端到端验证

本机 Docker context 可用且已有 python:3.11-slim 时，CLI 工作流测试会自动运行容器用例。脚本化模型在临时仓库里触发 MCP 工具发现、精确编辑、测试门禁和 SQLite 恢复。Docker 用例执行真实容器命令，使用真实的 BM25 和 FAISS 检索、固定的测试向量，并检查 JSONL 追踪。显式设置 CORECODER_E2E_IMAGE 后，Docker 连接或镜像错误会直接使测试失败。

```bash
CORECODER_E2E_IMAGE=python:3.11-slim python -m pytest tests/test_governance.py -k cli_governance_workflow -q
```

## 追踪与 Pass@1

`--trace` 追加 JSONL。每次模型请求记录模型名、耗时、首段可见文本的到达时间、服务商返回的 prompt 和 completion token，以及该轮请求的工具列表。推理文本流有独立的首段时间字段。纯工具轮的 `ttft_ms` 为 `null`。工具事件用 `tool_call_id` 与模型请求关联，并记录状态和耗时。上下文压缩另记为 `compact`，子 Agent 带父轮标识。日志省略提示词、工具参数和工具输出。服务商缺失 usage 时计数为 `null`。流中断重试后，最后一次服务商返回的计数会保留，并标记当轮 usage 不完整。

```bash
python -m pip install -e '.[search,sandbox,eval]'
python -m eval.run_benchmark tasks.jsonl --image python:3.12-bookworm \
  --output /tmp/corecoder-benchmark --limit 5
```

脚本读取 SWE-bench JSON 数组或 JSONL，从同一 `base_commit` 创建两份独立工作区。基线用原有定位工具，增强版加上 `code_search`、`rollback` 和测试验证门禁。两侧使用相同的模型、轮次预算、镜像和沙盒，外部 MCP 和用户配置的 hooks 不参与对比。Agent 只接收问题描述和工作区。正式判分将候选补丁交给 SWE-bench 官方 harness，由其运行测试补丁和回归测试。未产生补丁的实例计入 Pass@1 分母。

本地任务可以指定 `--repos-dir` 从 `owner/repo` 目录取源码，并用 `--grader local` 运行任务的 `test_command`。如提供 `test_patch`，脚本只在独立判分工作区应用它。输出目录保存逐实例追踪、两套预测补丁、判分结果和汇总。平均交互轮次包括主、子 Agent 的工具循环轮次，token 和 USD 成本还覆盖上下文压缩。用量不全或缺少模型单价时，对应均值显示 `N/A`。

### 本地微基准

`eval/sample_tasks.jsonl` 内嵌五个多文件 Python 仓库的原始源码和独立判分补丁。评测器根据源码重建并核对每个 Git 提交，自动选择本地判分。判分使用 Python 标准库 `unittest`，在候选补丁之后应用隐藏测试。

```bash
.venv/bin/python -m eval.run_benchmark eval/sample_tasks.jsonl --image python:3.11-slim --output eval/results
```

- [MCP Python SDK v2 迁移指南](https://py.sdk.modelcontextprotocol.io/migration/)
- [Tree-sitter Python API](https://tree-sitter.github.io/py-tree-sitter/)
- [FAISS 内积与余弦相似度](https://github.com/facebookresearch/faiss/wiki/MetricType-and-distances)
- [SWE-bench harness](https://github.com/SWE-bench/SWE-bench/blob/main/docs/reference/harness.md)
- [OrbStack Docker context 与 socket](https://docs.orbstack.dev/docker/#docker-context-socket)
