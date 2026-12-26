# 不动主循环的三种加法：MCP、钩子与计划模式

第七篇结束时，你已经有了一个能跑的 Agent。工具注册表还能接收 MCP 外部服务，钩子能观察工具调用，计划模式能暂时收紧权限。

## MCP SDK 接入工具表

每个配置项用官方 Python SDK 建立 stdio 或 Streamable HTTP 连接。客户端分页取回工具，校验 Schema，注册为 `mcp__服务器__工具`。SDK 管理协议和并行请求关联。CoreCoder 继续使用原有的工具权限和钩子。连接断开会直接报错，REPL 可以用 `/mcp reconnect <name>` 重新握手。

配置和传输边界见[架构与评测指南](09-industrial-extensions.md)。

## 钩子：能否决，但永远杀不死循环

MCP 给 agent 加能力，钩子（hooks）改的是已有工具的行为。定义放在 `~/.corecoder/hooks.json`：

```json
{"PreToolUse":  [{"matcher": "bash", "command": "python check.py"}],
 "PostToolUse": [{"matcher": "*",    "command": "./log.sh"}]}
```

每个钩子是一条 shell 命令，内核把这次工具调用以 JSON 喂到它的标准输入。PreToolUse 钩子的退出码是 2 就表示否决这次调用，它的 stderr 会作为否决理由原样回给模型：

```python
if out is not None and out.returncode == 2:
    reason = out.stderr.strip() or "no reason given"
    return "Blocked by hook: " + reason
```

注意这个理由的去向：它不是打印给用户看的，是塞回给模型当工具结果的。模型读到「这次调用被钩子拦了，因为什么」，然后自己决定换个写法还是换个路径。钩子拦的不是人，是模型接下来的行为，所以理由一定要回到模型的上下文里才有意义。

PostToolUse 钩子只能观察，退出码是什么都不管。还有一个很要紧的兜底：钩子本身也是不可信的外围，它报错、它挂住，怎么办？

```python
TIMEOUT = 10  # seconds; a hung hook must not hang the agent
```

超时跳过，打一条警告继续跑。文件末尾那句注释把整个设计一句话说完了：hooks assist the loop, they never get to kill it。钩子可以否决单次调用，但没有任何一个钩子能让整个 agent 停摆。钩子超时的策略和 MCP 传输错误的处理各自独立。

## 计划模式：五十行的布尔量压住整个权限层

第三件事最少代码。`agent.py` 里就这一个状态：

```python
self.plan_mode = False  # toggled by /plan; while on, mutating tools are refused
```

用户敲 `/plan` 把它翻成 True，此后所有写操作类工具一律拒绝，而且它的优先级被 explicitly 放在最顶上：

```python
# plan mode outranks consent, even --yes: while it's on nothing mutates
if self.plan_mode and tc.name not in Permission.READ_ONLY:
```

第二篇讲过权限层的 `--yes` 一键放行，在这里照样被压住：计划模式高于用户自己的「全部同意」。这是一个挺反直觉的排序，但想想就对：用户开 `--yes` 是想少点几次确认，不是想放弃「先让 agent 把方案讲清楚」这个权利。约束的可信度恰恰来自它连最方便的那个后门都没有。

拒绝时的返回值也是花了心思的，它同样是一段写给模型的指令：

```python
"Plan mode is on, so this call was refused: plan mode is "
"read-only tools, then present the plan and stop. The user can "
'approve it by typing "approve", or exit plan mode with /plan.'
```

模型读到这个，就知道正确的动作是改用只读工具继续调研，然后把方案摆出来停住，等用户敲 approve 或者敲 /plan 解除。一个布尔值加一段精心措辞的拒绝文案，就把「先方案后动手」这个工作流完整逼出来了，不用状态机，不用审批队列。

## 压轴：为什么这三种加法都不用碰内核

把三块放在一起看，会发现它们挂在同一个契约上，这个契约第一到第六篇其实一直在铺：

1. 工具同形。不管什么来源（内建、MCP 远程），工具在内核里都是「名字、参数、字符串结果」三件套，所以权限、钩子、计划模式能一刀切地管到所有工具。
2. 错误是普通返回值。MCP 服务死了、钩子超时了、调用被拒了，全都是回给模型的一个字符串，没有任何一条以异常形式上涌到主循环。
3. 循环不被外围杀死。server 挂了不杀循环，钩子挂了不杀循环，计划模式也只是把「不许做」变成模型看得懂的下一步指令。

这三条合起来，就是「不动主循环也能加东西」的结构原因：外围能力想挂进来，只要遵守这个契约，内核根本不用知道它存在。第七篇结尾让你照着造一个自己的 agent，第八篇想说的是：等你真想给它加东西的时候，先想清楚你的东西属于哪一层——是加工具（MCP 的位置）、改行为（钩子的位置）、还是立规矩（计划模式的位置），然后守住同一条契约。守住了，你的内核也可以一直不胖。

系列到这里就先收尾了。从主循环到这层外围，51 万行 Claude Code 拆出来的最核心一课其实不是哪个具体机制，而是这条反复出现的主线：好内核都是小气的，它只认很少的契约，然后把整个世界挡在外面。
