[**English**](README.md) | **简体中文** | [Español](README.es.md)

[English](README.md) | **简体中文**

# Tacit

**这个编码智能体什么都不藏，没有你的允许什么都不会动。**

![license: MIT](site/assets/badges/license.svg)
![runtime: Python 3.10+](site/assets/badges/runtime.svg)
![architecture: Local-First / No DB](site/assets/badges/architecture.svg)
![build: Zero Build Step](site/assets/badges/build.svg)
![privacy: No Tracking](site/assets/badges/privacy.svg)

Tacit 是你在自己机器上运行、在浏览器里使用的编码智能体。它会读你的文件、执行命令、修改代码、搜索网络，也可以连接外部工具。请求只发往你自己配置的模型服务商，其余一切都留在本机。没有账号，没有遥测，也不需要安装任何服务。

整个应用就是一个 Python 程序，直接提供普通网页：没有构建步骤，没有前端工具链，没有数据库。编码框架本该是整条技术栈里你能够读懂的那一部分，而它内部的平台恰恰是读不懂的那一部分。Tacit 属于读得懂的那一类。

> **记住这一个数字。** 在你的问题被读到之前，一个回合就已经有固定开销：1266 个字符的常驻指令，加上本次会话被提供的每一个工具描述。这一对数字是 Minimal 约 841 token、Default 约 2,466 token，而且每次运行测试都会从代码重新推导。

![A turn streaming in the Tacit interface](site/assets/demo.gif)

**先装再看：** [在线演示](https://sebsilent.github.io/Tacit/demo.html) 会在你的浏览器里跑一遍脚本化的回合，[网站](https://sebsilent.github.io/Tacit/) 用支撑每个决策的那行代码记录每个决策。不要把演示当作证据。

---

## 概览

| | |
|---|---|
| **运行** | 在你自己的机器上、你的浏览器里；唯一要求是 Python 3.10+ |
| **存储** | `~/.tacit` 下的普通文件，没有数据库 |
| **发送** | 只发往你配置的 provider，别无其他 |
| **成本** | 每回合前言约 841 到约 2,691 token，已测量并公开 |
| **隐藏** | 没有；每个决策都落到一个你能读的文件里 |

---

## 快速开始

**macOS、Linux、WSL**

```sh
curl -fsSL https://raw.githubusercontent.com/SebSilent/Tacit/HEAD/install.sh | bash
```

**Windows（PowerShell）**

```powershell
irm https://raw.githubusercontent.com/SebSilent/Tacit/HEAD/install.ps1 | iex
```

**Windows（cmd）**

```bat
powershell -NoProfile -c "irm https://raw.githubusercontent.com/SebSilent/Tacit/HEAD/install.ps1 | iex"
```

安装脚本会拉取源码、创建私有虚拟环境，并写入一个 `tacit` 启动器。重复执行即为更新；`--no-browser` 可跳过可选的浏览器自动化步骤。

```sh
tacit          # 或 ./run.sh，或 run.bat
```

打开 **http://localhost:8550**，在 **Settings > Providers** 里添加一个 provider，你的密钥会写入 `~/.tacit/.env`。若从 clone 出发：

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt   # Windows: .venv\Scripts\python.exe
./run.sh                                              # 或 run.bat
```

完整说明（包括迁移与卸载）见：[Install](https://sebsilent.github.io/Tacit/install.html)。

---

## 它有什么不同

**回合的固定成本被测量、被展示，并由你设定。** 多数框架从不说明常驻指令与工具 schema 的成本。Tacit 按回合、按配置档给出这个数字，且由实际配置计算得出，而不是手填进表格。在 8K 的模型上，2,466 token 的前言意味着还没开工就占掉四分之一窗口；解法是换一个更小的配置档。

**回合是进程，所以停止就是停止。** Python 里线程无法被杀死，回合可以。每个回合运行在自己的 worker 子进程中（`backend/turn_worker.py:11-21`），停止分两段：先协作式取消，关闭模型流并杀掉该回合的 shell 进程树；宽限期后再做一次进程树终止。会话以 id 为键，因此繁忙的会话会拒绝来自任何窗口的第二个提示，中止也无法越过会话边界。

**能力首次使用才加载。** 技能与知识只按名字列出，被请求时才取回（`backend/skills.py:50`）。MCP 服务器的工具描述在被激活前不进入提示词；没有配置任何服务器时，连辅助工具的 schema 也会被撤下（`backend/agent.py:1159-1189`）。一个有 50 个工具的服务器，在有人用到之前成本为零。

**长会话按固定预留额度管理。** 压缩在模型窗口减去约 33,000 token 时触发，因为下一回合需要的空间大致恒定（`backend/config.py:192`）。尾部按 token 预算保留，体积大的工具输出在摘要器看到之前就被清掉，折叠区里的图片会写盘并留下具名引用而不是被摘要吞掉，摘要失败仍会留下确定性的摘要件，常驻提示词与任务被钉住不被省略。

**可选的东西默认全关，没有你它不学任何东西。** 默认值集中在一个字典里，`backend/providers.py:22-38`：sandbox `none`、memory `off`、learning `learn-off`。记忆的预算施加在渲染出的块上（`backend/memory_modes.py:120-126`）。学习只提议不行动；一份提案会带上触发它的那句原话，只有你批准后才成为规则（`backend/proposal_pass.py:52`）。

**撤销是人的工具。** 每回合在第一次改动之前打一次快照，而智能体永远拿不到 `restore`：一个能回滚自己工作成果的模型，就能把刚做过的事藏起来。

[架构](https://sebsilent.github.io/Tacit/architecture.html) ·
[成本与配置档](https://sebsilent.github.io/Tacit/cost-and-profiles.html) ·
[记忆与学习](https://sebsilent.github.io/Tacit/memory-and-learning.html)

---

## 一个回合的成本，与替代品对照

在同一台机器上、按同一条规则测量：字符数除以四，也就是没有精确分词器时 Tacit 自己使用的回退启发式。每个数字统计的都是框架发出的内容，不是账单。

| 系统 | 系统提示词 | 工具 | 工具 schema | 每回合固定成本 |
|---|---|---|---|---|
| **Tacit, Minimal** | **1266 字符** | **7** | **2.0 KB** | **约 841 token** |
| Pi | 1,352 字符 | 7 | 4.5 KB | 约 1,600 |
| **Tacit, default 配置档** | **1266 字符** | **22** | **8.4 KB** | **约 2,466** |
| little-coder | 7,747 字符 | ~29 | 10.4 KB | 约 4,600 |
| DSH | 6,195 字符 | 25 | 26.7 KB | 约 8,390 |
| Hermes Agent | 23,370 字符 | 32 | 51.3 KB | 约 18,970 |

Tacit 出现两次，因为配置档才是变量；这两行是同一个程序：Minimal 841 token，Default 2,466 token。Minimal 那一行在两侧比较的是同样七项能力：read、write、edit、shell、grep、list、glob。

| 同样七项能力 | Tacit | Pi |
|---|---|---|
| 工具 schema | **2,001 字符** | 4,626 字符 |
| 系统提示词 | **1266 字符** | 1,352 字符 |
| **每回合固定成本** | **约 841 token** | 约 1,600 |

> **这不能证明什么。** 更小的固定成本不等于更低的 API 账单，也不等于更高的解题率。总花费是前言乘以步数再加上对话记录；一个每步发得少但步数更多的框架可能反而更贵。它是人可以控制的那一项，所以才被测量并公开，而不是被断言。

### 内置配置档

| 配置档 | 工具 | 沙箱 | 记忆 | 学习 | 固定成本 |
|---|---|---|---|---|---|
| **minimal** | 7 | none | off | off | 约 841 token |
| **default** | 22 | none | off | off | 约 2,466 token |
| **safe** | 23 | tacit-micro | explicit | off | `default` + 记忆工具 + 预算 |
| **power-isolation** | 23 | tacit-micro | explicit | off | `default` + 记忆工具 + 预算 |
| **power-memory** | 24 | none | full, budgeted | off | `default` + 记忆工具 + 预算 |
| **full** | 24 | tacit-micro | full, budgeted | off | `default` + 记忆工具 + 预算 |

**Bonsai** 是一个条件配置档：只在 Bonsai 插件启用时出现，启用该插件会自动选中它。所有默认工具仍然启用且可调用，但线上只广播核心工具加 Bonsai 的紧凑 schema，配合更小的常驻提示词，因此总成本低于 Minimal。停用插件会隐藏该配置档并恢复标准提示词。

**工具数量随记忆模式变化，** 因为记忆是配置档选择的一项能力，而不是它启用的一个插件：`explicit` 只提供 propose 工具，`jit` 与 `full` 还会拿到 search 工具。

**没有任何配置档会打开学习，连提议模式也不打开：** 配置档设定的是成本与约束，不决定 Tacit 被允许自己记住什么。

### 缓存，因为长会话才是账单的全部

智能体循环每一步都会重发记录，因此 Tacit 使用端点真正支持的缓存策略。

| 端点 | 策略 | 发送内容 |
|---|---|---|
| Anthropic (`api.anthropic.com`) | 原生 Messages API | 在 tools、system 与最后一条消息上设断点 |
| OpenRouter | OpenAI 形态，透传 | 在 system 块上设一个断点 |
| 其他任意 OpenAI 兼容服务器 | 服务商侧自动缓存 | **什么都不加** |

最后一行最关键：从未见过 `cache_control` 的服务器可能直接拒绝请求体，所以那里什么都不加。若被拒绝，会在任何事件开始流式输出之前去掉标记重试一次（`backend/config.py:1260-1264`）。某次在 OpenAI 兼容端点上的实测报告：**71.1%** 的提示 token 由缓存提供。

---

## 证据：OpenBench

所有行同一个模型：fp8 端点上的 GLM 5.2，用 OpenBench 自己的 runner 运行，其 `checker.sh` 文件未做任何改动。三个任务、每任务三次、同一个构建、覆盖两个操作系统。token 按未命中缓存的输入加输出计，缓存读取不计入。所有行都是 Tacit v1.0.0。

**Linux**

| 配置档 | 解出题数 | 每题 token | 每格墙钟秒数 |
|---|---|---|---|
| Default | 9/9 | 156,466 | 705 |
| Minimal | 9/9 | 133,881 | 648 |

**Windows**

| 配置档 | 解出题数 | 每题 token | 每格墙钟秒数 |
|---|---|---|---|
| Default | 6/6 | 106,522 | 530 |
| Minimal | 5/6 | 82,841 | 418 |

Schemelike 目前只在 Linux 上评分：它的 checker 读取 `os.O_NONBLOCK`，而 Windows 的 Python 不提供。

**与已公布的各分支对照，同一模型、同样三题**

| 分支 | 解出题数 | 出错的格子 |
|---|---|---|
| Tacit, Linux, default | 9/9 | 0 |
| Tacit, Linux, minimal | 9/9 | 0 |
| Pi | 8/9 | 3 |
| OpenCode | 7/9 | 3 |
| Claude | 5/9 | 5 |
| Grok | 5/9 | 6 |
| Codex | 4/9 | 5 |

一个出错的格子意味着这一轮是该分支自己的管道决定了结果，而它的 token 照样花掉了。那一列正是一张 token 表显示不出来的东西。

> **读结论要连着读适用范围。** 一个模型、一个端点、一台机器、二十个格子。每任务三次足以暴露管道故障，但不足以在难题上给框架排名。表中已经印有反例：Windows Minimal 那行是 5/6。

**有三个框架行为改变了这些分数，把它们写在这里，是为了让你能够自行折价。**

- **交付保证** 默认开启：当回合已经开始一次写入、却要在磁盘上什么都没有的状态下结束时，它会把这个写入完成；给抢救阶段三轮而不是一轮；并把最后几分钟的墙钟预算用在落盘上（`backend/config.py:681-696`、`backend/agent.py:1057-3023`）。开启时，一个失败的格子仍会留下可评分的产物；`TACIT_DELIVER_GUARANTEE=0` 是交互回合的原始模式，自主模式与基准策略仍保持开启（`backend/policy.py`）。
- **重复守卫** 在第三次相同调用时以缓存应答，并在四次被拦截的重复后结束回合（`backend/agent.py:1041-1047`），因为有一个格子把 29 次 shell 调用中的 26 次花在被关闭的重复上，最后什么都没写。
- **不设上限的重试** 会重新询问被本框架自己的输出上限毁掉的那一轮，因此思考内容不会被当作浪费计费；这一项不属于交付开关。

**自己跑一遍，这才是公开它的意义。** 单任务三次跑完，用不了一杯咖啡的时间。这张表接下来想要的格子：kimi 与 qwen 的任意一方路由或 fp8 路由、以 DeepSeek 与 Qwen 作为模型、Apple silicon 一条线、用你手上任何东西重跑我们这几行，以及把 schemelike 的 checker 移植到 Windows。调参也欢迎，其他分支都是按各自模型调过的，而 Tacit 的配置档与偏好就是调参面。请通过 pull request 或附上 jsonl 的 issue 把你的行发回来，你那一行会带着你的名字进表。

方法学、逐题拆解，以及每一行如何被审计：
[测试与基准](https://sebsilent.github.io/Tacit/testing-and-benchmarks.html)。

---

## 安全、隐私与控制

**它报告自己强制了什么。** 一条命令要么在你选择的后端下运行，要么就不运行；不存在静默降级（`backend/sandbox.py:9-10`）。Windows 的基础操作系统没有隔离原语，因此结果会直说文件系统与网络隔离并未生效。`tacit-micro` 使用当前 OS 能给出的最强原语（Linux 上 bubblewrap，macOS 上 `sandbox-exec`）；可选的 `container` 后端在有 Docker 或 Podman 的地方加上网络命名空间、项目挂载、私有 `/tmp`、资源上限与 PID 限制。

**超时是被强制的。** 整个进程树会被杀掉，排空过程有界，因此即使有包装进程让孙进程占住管道，超时也会在大致等于所声明的时间内返回。

**每个决策都在你能读的文件里。** 工具调用、沙箱判定、记忆注入与学习审批都会追加写入 `~/.tacit/audit.jsonl`，凭据在任意层级都被脱敏。内容不会被编辑或删除；*clear* 会轮转文件并记录这次轮转。

**默认关闭：** 智能体的版本控制、插件、外部工具服务器、记忆、沙箱、学习，以及每回合 token 上限。新的 MCP 服务器以禁用状态开始；看起来具破坏性的工具会先询问。Tacit 不会自行安装任何东西。

**网络方面。** 没有遥测、没有统计、没有追踪。对外连接只有：你配置的 provider、可选的更新检查、GitHub 面板、被要求时使用的 `fetch` 与 `browser` 工具，以及你自己添加的 MCP 服务器。`TACIT_HOST` 交给你；系统内没有登录机制，要请自带。

[隔离与审计](https://sebsilent.github.io/Tacit/isolation-and-audit.html) ·
[数据与隐私](https://sebsilent.github.io/Tacit/data-and-privacy.html)

---

## 文档

README 说明 Tacit 是什么、成本多少；网站说明它如何工作、每个设置在哪里、哪一行代码做这个决定，并且有测试逐条打开引用。从[文档](https://sebsilent.github.io/Tacit/)开始，或直接跳到
[Install](https://sebsilent.github.io/Tacit/install.html)、
[Configuration](https://sebsilent.github.io/Tacit/configuration.html)、
[Tools](https://sebsilent.github.io/Tacit/tools.html)、
[Architecture](https://sebsilent.github.io/Tacit/architecture.html)。

本 README 中出现的每个 `TACIT_*` 名称，都是在 `backend/config.py` 里按名字从环境读取的；没在那张表里的名字就不是设置。当某个环境变量与 **Settings** 能设置的东西重复时，以环境为准，界面上也会说明这一点。

---

## 贡献与测试

```sh
python -m unittest discover -s tests -t .
python scripts/check_prose.py
```

测试套件离线运行：不联网、不调用真实模型、不需要容器守护进程、不需要基准运行器，Tacit 也不会安装这些。数量以套件报告为准，而不是手工维护的数字。守架构而不是守特性的几个文件是 `test_turn_worker.py`、`test_session_isolation.py`、`test_isolation.py`、`test_engine.py`、`test_docs.py`、`test_frontend_weight.py` 与 `test_claims.py`，最后这个强制执行本 README 声称的每一项行为，包括端到端跑一遍智能体循环。

有两条规则是可执行的，而不是编辑约定：文档就是规格说明（每个 `path:line` 引用必须指向真实存在且非空的一行），以及文字有一份黑名单（不用长破折号、不用空洞形容词、不用清嗓子式开场）。指不出那一行，就别写那句话。

[CONTRIBUTING.md](CONTRIBUTING.md) 说明目录结构与内部规矩。

---

## 状态与已知限制

**可用且有测试覆盖：** 针对任意 OpenAI 兼容端点的智能体回合、子智能体、plan 模式、技能、压缩、后台进程、带恢复的快照、终端、providers、会话、token 计量、能力配置档、会话隔离、可终止的 turn worker、带惰性激活的 MCP、插件、隔离、有预算的记忆、先批准的学习、按会话的 Assistant，以及 Brain Surgeon（线上记录，可见可编辑）。

**尚未完成：**

- **Windows 没有隔离原语。** 那里真正强制的只有超时加变更报告。
- **没有 `tiktoken` 时 token 数只是估算。** 估算值会以 `~` 标注。
- **默认 shell 超时是 180 秒。** 想更快失败就调低 `TACIT_SHELL_TIMEOUT`。
- **容器隔离需要你自己安装运行时**，靠手工验证，没有随附测试。
- **检索只基于关键词**，任务条是只读的。
- **Anthropic 的缓存断点只覆盖稳定前缀与最后一条消息。**
- **没有正式发布。** 默认分支就是产品，这也是更新器存在的原因。

---

## 许可

MIT。见 [LICENSE](LICENSE)。

---

如果这个项目有用，可以在 Ko-fi 上支持：https://ko-fi.com/sebsilent

[![Ko-fi](https://img.shields.io/badge/Ko--fi-support-FF5E5B?logo=ko-fi&logoColor=white)](https://ko-fi.com/sebsilent)

> 中文内容由翻译工具协助整理，技术表述以英文 README 为准。
