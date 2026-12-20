<div align="center">

<img src="src/whale2/web/static/whale_avatar.png" alt="Whale Whale 2.0" width="112" />

# Whale Whale 2.0 · 鲸鲸

**住在熟人小群里的轻量级 AI 群友框架**

零本地 GPU 重模型 · 透明 Markdown 记忆 · 睡眠期离线思考 · 开箱即用桌面管理台

[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Protocol](https://img.shields.io/badge/Protocol-OneBot%2011-00B4D8?style=flat-square)](https://github.com/botuniverse/onebot-11)
[![GPU](https://img.shields.io/badge/Local%20GPU-Zero%20Required-10B981?style=flat-square)](#architecture)
[![License](https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square)](LICENSE)

[核心亮点](#features) · [架构总览](#architecture) · [快速开始](#quickstart) · [桌面管理台](#console) · [透明记忆体系](#memory) · [常用命令与配置](#advanced)

</div>

---

## 💡 为什么做 Whale Whale 2.0？

很多群聊机器人装起来像在部署一套微服务，真放进熟人小群里又像个「听不懂人话的客服」。Whale Whale 2.0 换了一条极简路线——**把实时热路径做到极薄，把复杂思考留给夜间的睡眠期，把所有记忆摊开成人类能直接改的 Markdown 文件**。

| 常见痛点 | 传统重型群聊机器人 | Whale Whale 2.0 |
| --- | --- | --- |
| **硬件门槛** | 需要本地跑向量库 / Embedding / 重排模型，吃满显存 | **零本地 GPU 占用**：纯 Python 单进程 + SQLite FTS5 中文 bigram 检索 |
| **黑盒记忆** | 向量库里存了什么看不见、改不了，越聊越跑偏 | **100% 透明 Markdown**：人格、群友印象、群梗、习惯全部可读可改可回滚 |
| **听不懂黑话** | 遇到新梗反复追问「这是什么」，尴尬刷屏 | **后台查词典 → 翻群原话 → 免费网搜 → 夜间归纳**，查不到就顺着接或潜水 |
| **日程复读机** | 把作息/小事硬塞进每轮提示词，聊啥都强行提 | **日程物理隔离 + 生活事件提过即焚**，从根源阻断复读与记忆回环 |
| **上手体验** | 改一堆 JSON/YAML、开多个黑框终端、出错难排查 | **一体化玻璃拟态桌面管理台**：可视化配置、实时决策流、系统托盘常驻 |

---

<a id="features"></a>
## ✨ 核心亮点

### 🧠 睡眠期离线思考（Sleep-time Compute）
- **热路径极速两跳**：实时收到群消息只做「`Planner` 决策（潜水 / 稍等 / 查梗 / 回复）→ `Replyer` 自然表达」，低延迟、省 Token（也支持一键切换单跳极速模式）。
- **夜间自动固结记忆**：每天定时或手动触发离线整理，把当天群聊消化为 `PEOPLE/*.md` 群友印象卡、`DAILY/*.md` 群聊日记，并由黑话挖掘器（Jargon Miner）从上下文归纳新梗写入 `JARGON.md`。
- **习惯分级把关与自我进化**：群友纠偏或夜间自省提炼的行为规范不会直接篡改人格，而是先进入 `HABITS_PENDING.md` 待审队列，经你一键采纳后生效；每次自动更新前都会留下**时光快照**，随时对比 Diff 或一键回滚。

### 💬 更像真人的群聊节奏与多模态感知
- **认人和接梗**。多人并行聊天时优先回应点名的群友。翻旧账可按发言人限定，遇到熟悉的群梗还能看到过去怎么接。只有一个人说过的新词先标记为待印证。[设计依据和离线验证方法](docs/chat-research.md)
- **短防抖聚合**：将群友连续刷屏的几条短消息聚合成一次「瞥一眼」，不抢话、不回错楼。
- **拟人化输出**：结合消息长度计算自然阅读/打字延迟、长句智能分段、支持精准引用指定楼层，并内置冷场破冰（长时间静默触发，带每日次数上限）。
- **多模态理解与表达**：
  - **看图与表情包**：支持多模态视觉模型理解群内图片与玩梗意图，按内容哈希持久化缓存，同一张表情包不重复花钱。
  - **链接与卡片摘要**：自动抓取网页/视频标题与正文摘要，支持解析 QQ 合并转发消息。
  - **表情包与语音条**：支持挂载本地表情包库按语境配图；可选接入 TTS 语音条合成（失败或超时自动无感降级为文字）。

### 🛡️ 面向实群的安全护栏
- **影子旁听硬闸（Shadow Mode）**：默认只看、只记、只打草稿到 `data/shadow_log.jsonl`，**绝不外发群消息**；观察满意后一键切换正式发言。
- **防互刷与防刷屏**：内置同群机器人识别（支持普通聊天 Bot 与静音播报 Bot 分类隔离）、自动避让、小时/每日发言上限熔断、防自言自语检查。
- **严格仅绑回环**：本地管理台强制校验并只监听 `127.0.0.1`，API 密钥只写不回传，绝不暴露公网。

---

<a id="architecture"></a>
## 🏗️ 架构总览

```mermaid
flowchart LR
    subgraph Channel["1. 极薄通道层"]
        OB["OneBot 11 正向 WS<br/>(无头托管 LLBot / NapCat)"]
    end

    subgraph HotPath["2. 实时热路径 (零本地 GPU)"]
        L0[("SQLite L0 原话<br/>+ 中文 FTS5")]
        Media["多模态感知<br/>看图缓存 / 链接 / 转发"]
        Debounce["短防抖聚合<br/>5~15s 瞥一眼"]
        Planner{"Planner 决策器"}
        Lookup["后台查梗<br/>词典 / L0 / 免费网搜"]
        Replyer["Replyer 表达器<br/>+ 护栏 / 节律 / 引用"]
    end

    subgraph Memory["3. 透明 Markdown 记忆台 (workspace/)"]
        Cards["SOUL.md · GROUP.md<br/>JARGON.md · HABITS.md<br/>PEOPLE/*.md · DAILY/*.md"]
        Life["life_state.json<br/>(与回复物理隔离)"]
    end

    subgraph Sleep["4. 睡眠期离线整理 (凌晨 / 手动)"]
        Consolidator["Sleep Consolidator<br/>印象更新 · 黑话挖掘 · 习惯自省"]
        Pending["HABITS_PENDING.md<br/>(主人审批后生效)"]
    end

    OB --> L0 --> Media --> Debounce --> Planner
    Planner -->|ignore / wait| Debounce
    Planner -->|lookup| Lookup --> Replyer
    Planner -->|reply| Replyer --> OB
    Cards -. 按需读取 .-> Planner
    Cards -. 按需读取 .-> Replyer
    Life -. 仅问近况/冷场读取 .-> Planner
    L0 -. 增量游标 .-> Consolidator
    Consolidator --> Cards
    Consolidator --> Pending
```

详细模块设计与数据流见 [docs/architecture-v2.md](docs/architecture-v2.md)。

---

<a id="quickstart"></a>
## 🚀 快速开始

> **运行环境**：Windows 11 + PowerShell 7 + Python 3.12+ + [`uv`](https://docs.astral.sh/uv/)，以及支持 **OneBot 11 正向 WebSocket** 的协议端（推荐 [LuckyLilliaBot (LLBot)](https://github.com/LuckyLilliaDev/LuckyLilliaBot)——支持由鲸鲸在后台无头静默托管，**无需打开官方 QQ 窗口**，扫码与快捷登录均在鲸鲸界面内完成）。

### 第一步：克隆并同步依赖

```powershell
git clone https://github.com/shouerlind/whale-whale-v2.git
cd whale-whale-v2
.\scripts\run.ps1 sync
```

### 第二步：启动一体化桌面管理台

直接双击根目录的 **`启动鲸鲸.bat`**，或在终端运行：

```powershell
.\scripts\run.ps1 app
```

首次启动会自动从 `templates/workspace/` 初始化你本地私有的 `workspace/` 记忆台。打开窗口后，点左侧 **「⚙️ 基础设置」**：

1. **大模型接口**：填入任意 OpenAI 兼容地址（DeepSeek 官方、OpenRouter、硅基流动或本机代理）、API Key 和模型名；
2. **QQ 群与身份**：填入目标群号、机器人 QQ 号、主人 QQ 号（可选）及同群其他机器人；
3. **无头 QQ 内核**：确认正向 WebSocket 地址（默认 `ws://127.0.0.1:3001`），填好 `LuckyLillia.exe` 或 `bin/llbot/llbot.js` 路径后，鲸鲸会自动在后台静默无窗口拉起内核（不弹官方 QQ 窗口、不弹黑框），并在鲸鲸主窗口内直接展示 **QQ 二维码 / 一键快捷登录**，退出鲸鲸时自动一并关闭；
4. **外观与快捷方式（可选）**：可直接上传自定义**软件图标**、**侧边栏头像**与**总览立绘**，并点击刷新开始菜单快捷方式；
5. 点击 **「保存并启动」**，再到 **「📚 记忆书架」** 按自己的群氛围微调 `SOUL.md` 和 `GROUP.md`。

### 第三步：先影子旁听，满意后再开麦

> [!TIP]
> 首次运行默认开启 **影子模式（`WHALE2_SHADOW_MODE=true`）**——你可以先在管理台「实时日志」里观察几个小时，看看鲸鲸想说的话分寸是否合适，确认满意后再点一下切换为 **「正式发言」**。

想把鲸鲸固定到 Windows 开始菜单或桌面？运行一次即可：

```powershell
.\scripts\run.ps1 shortcut
```

---

<a id="console"></a>
## 🖥️ 桌面管理台与私聊遥控

### 本地一体化桌面管理台（默认 `http://127.0.0.1:18345`）

支持 Edge/Chrome 无地址栏独立窗口 + Windows 原生系统托盘常驻 + 晨雾（浅色）/ 深海（深色）双主题：

| 页面 | 功能说明 |
| --- | --- |
| **总览控制台** | 引擎健康状态、今日发言配额与耗时统计、最近回复流、快捷开关（影子/正式、闭麦/开麦、立即睡眠整理） |
| **实时日志** | 实时滚动的决策事件流与终端日志，支持按动作筛选及**一键标反例**入离线回归集 |
| **记忆书架** | 直接浏览与编辑 `SOUL.md`、`GROUP.md`、`JARGON.md`、`HABITS.md` 与 `PEOPLE/*.md`（自动显示群友真实昵称并支持检索） |
| **习惯审批** | 集中审阅睡眠期提炼的 `HABITS_PENDING.md` 候选习惯，一键采纳或驳回 |
| **时光快照** | 浏览自动备份的历史记忆快照，可视化查看文件 Diff 并支持一键回滚 |
| **⚙️ 基础设置** | 表单化管理所有 `.env` 配置项，支持上传/重置自定义软件图标（自动生成标准 Windows `.ico`）、头像与总览立绘 |

### 📱 主人 QQ 私聊遥控（零记忆负担）

白名单里的主人 QQ 直接私聊给鲸鲸发任意消息（如 **`?`** 或 **`菜单`**），会弹出快捷遥控卡片，**直接回复数字或中文即可**（陌生人私聊完全静默）：

| 指令 | 作用 | 指令 | 作用 |
| --- | --- | --- | --- |
| `1` / `状态` | 查看运行模式、今日配额、记忆台与健康状态 | `5` / `正式` | 切换为正式发言模式 |
| `2` / `闭麦` | 临时静音（继续记录聊天，不发群消息） | `6` / `整理` | 立即执行一次睡眠期离线记忆整理 |
| `3` / `开麦` | 恢复群内发言 | `7` / `待审` | 查看待审习惯（回 `采纳 h1` / `驳回 h1`） |
| `4` / `影子` | 切换为影子旁听模式 | `记习惯 <内容>` | 直接新增一条生效的相处习惯 |

---

<a id="memory"></a>
## 📂 透明记忆与隐私隔离

本仓库通过 `.gitignore` 将代码与你的个人数据彻底隔离，**你写的群人格、聊天库、API 密钥和上传的图片都不会进入 Git**：

| 路径 | 是否进 Git | 用途说明 |
| --- | --- | --- |
| `templates/workspace/` | 是 | 开源初始模板，首次运行自动复制到 `workspace/`（不覆盖已有文件） |
| `workspace/` | **否** | 你本地私有的 Markdown 记忆台（`SOUL.md`、`GROUP.md`、`JARGON.md`、`PEOPLE/`、`DAILY/`、`HABITS.md`、`assets/`） |
| `.env` | **否** | API Key、群号、QQ 号、协议端路径等私密配置 |
| `data/` & `logs/` | **否** | SQLite L0 聊天库、视觉缓存、影子日志、记忆快照与运行日志 |

---

<a id="advanced"></a>
## 🔧 进阶命令与配置

<details>
<summary><b>📌 常用命令行脚本速查（点击展开）</b></summary>

所有命令统一通过 `.\scripts\run.ps1` 运行（自动处理 Windows 跨盘 `.venv` 路径与无缓冲输出）：

```powershell
.\scripts\run.ps1 sync               # 创建或同步 Python 依赖
.\scripts\run.ps1 app                # 启动一体化桌面管理台 + 系统托盘
.\scripts\run.ps1 run                # 纯命令行模式运行主循环（适合后台挂机）
.\scripts\run.ps1 shortcut           # 创建/刷新 Windows 开始菜单与桌面快捷方式
.\scripts\run.ps1 test               # 运行全量离线单元测试与假 OneBot 端到端测试
.\scripts\run.ps1 regress --offline  # 运行内置离线回归质量门禁
```

</details>

<details>
<summary><b>⚙️ 关键环境变量参考（点击展开，完整列表见 .env.example）</b></summary>

如果不通过网页「基础设置」配置，也可以 `Copy-Item .env.example .env` 后手动编辑：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `WHALE2_LLM_BASE_URL` | `https://api.deepseek.com/v1` | OpenAI 兼容接口地址 |
| `WHALE2_LLM_API_KEY` | — | 模型 API Key |
| `WHALE2_FAST_MODEL` / `WHALE2_SLEEP_MODEL` | `deepseek-chat` | 热路径快模型 / 夜间整理模型 |
| `WHALE2_ONEBOT_WS_URL` | `ws://127.0.0.1:3001` | OneBot 11 正向 WebSocket 地址 |
| `WHALE2_LLBOT_EXE_PATH` | 空 | 无头 QQ 内核路径（`LuckyLillia.exe` 或 `llbot.js`，配置后自动静默后台拉起） |
| `WHALE2_LLBOT_WEBUI_URL` | `http://127.0.0.1:3081` | 本机回环登录桥接地址（用于鲸鲸内直接扫码/快捷登录） |
| `WHALE2_SHADOW_MODE` | `true` | `true` 仅旁听落日志，`false` 正式群发 |
| `WHALE2_GROUP_ID` / `WHALE2_SELF_ID` | — | 主目标 QQ 群号 / 机器人自身 QQ 号 |
| `WHALE2_EXTRA_GROUP_IDS` | 空 | 可选副群 QQ 群号（逗号分隔），单进程多群托管，每群记忆与 L0 数据库完全物理隔离 |
| `WHALE2_OWNER_IDS` | — | 主人 QQ 白名单（逗号分隔，启用私聊遥控与故障告警） |
| `WHALE2_BOT_NICKNAMES` / `WHALE2_BOT_USER_IDS` | — | 同群其他聊天机器人（避让防互刷） |
| `WHALE2_SILENT_BOT_NICKNAMES` / `WHALE2_SILENT_BOT_USER_IDS` | — | 同群工具/播报类机器人（完全忽略不入上下文） |
| `WHALE2_WEB_CONSOLE_PORT` | `18345` | 本机管理台端口（仅绑定 `127.0.0.1`） |

</details>

<details>
<summary><b>🗂️ 源码目录结构（点击展开）</b></summary>

```text
whale-whale-v2/
├── src/whale2/
│   ├── brain/        # Planner、Replyer、单跳模式、睡眠期离线整理、上下文构建
│   ├── channel/      # 极薄 ChannelAdapter 抽象与 OneBot 11 正向 WS 客户端
│   ├── desktop/      # 一体化引擎托管、Windows 原生托盘、设置存储与图标转换
│   ├── eval/         # 离线回归测试、脱敏反例抽取、运行统计与 A/B 评测
│   ├── memory/       # Markdown 记忆台、SQLite L0 + 中文 bigram FTS5、作息隔离
│   ├── runtime/      # 主循环、防抖、同群避让、熔断、私聊遥控、快照与健康告警
│   ├── tools/        # 免费查梗、视觉看图缓存、网页摘要、表情包匹配、可选语音
│   └── web/          # 零依赖本地 HTTP 管理台与单页玻璃拟态前端
├── templates/        # 首次启动自动复制的开源默认记忆模板
├── scripts/          # PowerShell 统一入口、无黑框启动器与守护脚本
├── docs/             # 现行 2.0 架构设计文档
└── tests/            # 100% 离线单元测试与假 OneBot 端到端测试
```

</details>

---

## 🙏 致谢

感谢 OneBot 协议生态与优秀的开源协议端项目 [LuckyLilliaBot (LLBot)](https://github.com/LuckyLilliaDev/LuckyLilliaBot)、[NapCatQQ](https://github.com/NapNeko/NapCatQQ) 以及所有活跃的开源社区贡献者。

## 📄 免责声明与开源协议

- 本项目仅供个人学习与熟人小群娱乐实验使用，请遵守所接入平台的服务条款与社区规范，合理控制发言频率，切勿用于刷屏、骚扰或自动化滥用。
- 本项目基于 [MIT License](LICENSE) 开源。如果这个项目对你有启发，欢迎点个 ⭐ Star！
