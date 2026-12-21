<div align="center">

<img src="src/whale2/web/static/whale_avatar.png" alt="Whale Whale 2.0" width="112" />

# Whale Whale 2.0 · 鲸鲸

**住在熟人小群里的轻量级 AI 群友框架**

零本地 GPU 重模型 · 透明 Markdown 记忆 · 睡眠期离线思考 · 单进程多群隔离 · 无头一体化桌面端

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
| **黑盒记忆** | 向量库里存了什么看不见、改不了，越聊越跑偏 | **100% 透明 Markdown**：人格、群像、群友印象、群梗、范例、习惯全部可读可改可回滚 |
| **听不懂黑话** | 遇到新梗反复追问「这是什么」，尴尬刷屏 | **后台查词典 → 翻群原话 → 免费网搜 → 夜间归纳**，查不到就顺着接或潜水 |
| **千人一面 / 端着** | 难过时发癫玩梗，起哄时端着讲道理 | **5 频道动态温控 + 分人相处尺度 + 真人范例库**，该皮就皮、该暖就暖 |
| **多群串台** | 多个群共用记忆和机器人名单，串记忆又误伤 | **单进程多群平等物理隔离**：独立记忆台 / L0 库 / 节律配置 / 本群机器人卡片 |
| **上手体验** | 改一堆 JSON、开官方 QQ、开多个黑框终端 | **单应用无头一体化桌面端**：内置 QQ 扫码/快捷登录、可视化选群选 Bot、系统托盘常驻 |

---

<a id="features"></a>
## ✨ 核心亮点

### 🧠 睡眠期离线思考（Sleep-time Compute）
- **热路径极速两跳**：实时收到群消息只做「`Planner` 决策（潜水 / 稍等 / 查梗 / 回复 + 频道选择）→ `Replyer` 自然表达」，低延迟、省 Token（也支持一键切换单跳极速模式）。
- **夜间自动固结记忆**：每天定时或手动触发离线整理，按双游标断点续跑把当天群聊消化为 `PEOPLE/*.md`（含**分人相处尺度**）、`DAILY/*.md`（群聊大事记）、`JARGON.md`（黑话挖掘器，单人用例标「待印证」、多人使用升级）与 `STYLE_EXAMPLES.md`（真人神回复范例采矿）。
- **`GROUP.md` 低频周期自动刷新**：默认每 **14 天**在夜间整理后温和增量更新群背景（保留核心定位与原汁原味氛围，淘汰过时旧话题，改前自动快照，失败绝不覆写，平时吃满提示词前缀缓存）。
- **习惯分级把关与时光快照**：群友纠偏或夜间自省提炼的行为规范先进入 `HABITS_PENDING.md` 待审队列，经你一键采纳后生效；每次自动写入前都会留下**时光快照**，随时对比 Diff 或一键回滚。

### 💬 更像真人的群聊节奏、梗感与多模态
- **5 频道动态温控（`ChatVibe`）+ 分人相处尺度**：自动路由 `casual`（日常）/ `absurd`（抽象沙雕）/ `playful`（互损回撩）/ `warm`（走心倾听）/ `hype`（捧场起哄）；代码层硬兜底——倾诉/难过信号强制切 `warm` 停梗，人物卡标明偏敏感的群友绝不互损踩雷。
- **真人神回复范例库（`STYLE_EXAMPLES.md`）**：支持夜间自动采矿 + 零 LLM 历史挖掘（`.\scripts\run.ps1 mine-style`），按频道动态注入本群真人的短句感与嘴替节奏。
- **认人、接梗与动态节奏**：多人并行聊天优先锚定真正点名者；实时统计近 10 分钟群友句长与标点习惯；短防抖聚合（不抢话、不回错楼）、精准引用楼层与图片、自然打字延迟、冷场低频冒泡与防复读物理刹车。[设计依据和离线验证方法](docs/chat-research.md)
- **多模态感知与零成本自动偷图**：
  - **看图缓存 + 自动偷表情包**：多模态模型理解图片按内容哈希缓存（同图不重复花钱），顺手将真正的群表情包/梗图收录到 `workspace/STICKERS/stolen/`（严格过滤截图/自拍/生活照/二维码，强制沉淀 30 分钟防现偷现发，走心模式屏蔽斗图）；
  - **链接 / 合并转发 / 语音条**：自动摘要网页与视频、解析 QQ 合并转发；可选接入 TTS 语音条合成（失败或超时无感降级为文字）。

### 🏘️ 单进程多群平等托管与安全护栏
- **2~N 群平等物理隔离**：共享一条 OneBot 连接与模型/视觉缓存同时守护多个 QQ 群；每群独立目录、独立 SQLite L0 原话库、独立 `group_profile.json`（备注名、影子/正式、闭麦、发言节律、能力开关全部热生效不重启）；默认共用核心 `SOUL.md`，也可按群单独覆盖。
- **按群隔离的可视化群与机器人管理**：管理台支持从在线 QQ 一键选取加入群聊、从本群成员列表一键选为「工具静默」或「聊天避让」Bot，**绝不跨群共享机器人名单**。
- **影子旁听硬闸与掉线自愈**：默认影子模式（只看不发）；每 3 分钟探活 `get_status.online` 消除假绿灯，检测无头 QQ 签名卡死时支持自动重启内核自愈；管理台严格仅绑 `127.0.0.1`，密钥只写不回传。

---

<a id="architecture"></a>
## 🏗️ 架构总览

```mermaid
flowchart LR
    subgraph Channel["1. 极薄通道层（无头一体化）"]
        OB["OneBot 11 正向 WS<br/>(无头托管 LLBot / NapCat)"]
    end

    subgraph HotPath["2. 实时热路径 (单进程多群 · 零本地 GPU)"]
        L0[("按群独立 SQLite L0<br/>+ 中文 bigram FTS5")]
        Media["多模态感知<br/>看图缓存 / 自动偷表情包 / 链接转发"]
        Debounce["短防抖聚合 + 动态节奏"]
        Planner{"Planner 决策器<br/>+ 5 频道 Vibe 路由"}
        Lookup["后台查梗<br/>词典 / L0 / 免费网搜"]
        Replyer["Replyer 表达器<br/>+ 尺度护栏 / 范例 / 引用"]
    end

    subgraph Memory["3. 按群透明 Markdown 记忆台 (workspace/)"]
        Cards["SOUL.md · GROUP.md · JARGON.md<br/>HABITS.md · STYLE_EXAMPLES.md<br/>PEOPLE/*.md · DAILY/*.md"]
        Profile["group_profile.json<br/>(分群节律与本群 Bot 热生效)"]
        Life["life_state.json<br/>(与回复物理隔离)"]
    end

    subgraph Sleep["4. 睡眠期离线整理 (凌晨 / 手动)"]
        Consolidator["Sleep Consolidator<br/>印象/尺度 · 黑话 · 范例 · 习惯自省<br/>+ GROUP.md 14天周期刷新"]
        Pending["HABITS_PENDING.md<br/>(主人审批后生效)"]
    end

    OB --> L0 --> Media --> Debounce --> Planner
    Planner -->|ignore / wait| Debounce
    Planner -->|lookup| Lookup --> Replyer
    Planner -->|reply| Replyer --> OB
    Cards -. 按需读取 .-> Planner
    Cards -. 按需读取 .-> Replyer
    Profile -. 热覆写 .-> Planner
    Life -. 仅问近况/冷场读取 .-> Planner
    L0 -. 增量双游标 .-> Consolidator
    Consolidator --> Cards
    Consolidator --> Pending
```

详细模块设计与数据流见 [docs/architecture-v2.md](docs/architecture-v2.md)。

---

<a id="quickstart"></a>
## 🚀 快速开始

> **运行环境**：Windows 11 + PowerShell 7 + Python 3.12+ + [`uv`](https://docs.astral.sh/uv/)，以及支持 **OneBot 11 正向 WebSocket** 的协议端（推荐 [LuckyLilliaBot (LLBot)](https://github.com/LuckyLilliaDev/LuckyLilliaBot)——支持由鲸鲸后台无头静默托管，**无需打开官方 QQ 窗口**，扫码与一键快捷登录均在鲸鲸界面内完成）。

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

首次启动会自动从 `templates/workspace/` 初始化你本地私有的 `workspace/` 记忆台。打开窗口后，点左侧 **「⚙️ 群与系统设置」**：

1. **🔌 模型与引擎**：填入任意 OpenAI 兼容接口地址（DeepSeek 官方、OpenRouter、硅基流动或本机代理）、API Key、模型名、机器人 QQ 号与主人 QQ；展开高级连接区填好 `LuckyLillia.exe` 或 `bin/llbot/llbot.js` 路径后，鲸鲸会自动静默拉起无头 QQ 内核并在主窗口内提供 **二维码 / 一键快捷登录**（退出鲸鲸时自动回收）；
2. **🏘️ 群聊与机器人**：上线后可直接点击 **「从已加 QQ 群选取」** 一键添加托管群，再点 **「从本群成员挑选」** 标记同群其他机器人（工具静默 / 聊天避让，严格按群隔离），并按需微调各群独立节律（热生效无需重启）；
3. **🎨 外观与快捷方式（可选）**：可直接上传自定义**软件图标**、**侧边栏头像**与**总览立绘**，并一键刷新桌面与开始菜单快捷方式；
4. 到 **「🧠 记忆书架」** 按你的群氛围微调 `SOUL.md` 和 `GROUP.md`。

### 第三步：先影子旁听，满意后再开麦

> [!TIP]
> 首次运行默认开启 **影子模式（`WHALE2_SHADOW_MODE=true`）**——先在管理台观察决策流与草稿分寸，满意后点击顶栏的 **「● 影子旁听」** 即可对当前群热切换为 **「● 正式发言」**（不影响其他群）。

想把鲸鲸固定到 Windows 开始菜单或桌面？运行一次即可：

```powershell
.\scripts\run.ps1 shortcut
```

---

<a id="console"></a>
## 🖥️ 桌面管理台与私聊遥控

### 本地一体化桌面管理台（默认 `http://127.0.0.1:18345`）

采用原生桌面端定高外壳（吸顶顶栏 + 滚轮护栏 + 海盐浅色 / 深海暗色双主题 + Windows 原生系统托盘常驻）：

| 分组 | 页面 | 功能说明 |
| --- | --- | --- |
| **运行观测** | **✨ 总览控制台** | 多群平等速览卡片（点卡切群、下滑后吸顶顶栏自动浮现群胶囊）、立绘与核心配额、可折叠 7 天趋势图与体感明细、带语义色条的实时决策流（支持**一键标反例**入离线回归集） |
| **运行观测** | **📟 实时日志** | 全高终端流日志，支持按群过滤、标签筛选与关键字搜索 |
| **记忆与调教** | **🧠 记忆书架** | 双栏独立滚动，左侧按「核心记忆 / 群友印象 / 群聊大事记」可折叠分组并支持检索，右侧编辑器带 `Ctrl+S` 保存与未保存防误丢提醒 |
| **记忆与调教** | **🌸 习惯审批** | 审阅睡眠期提炼的 `HABITS_PENDING.md` 候选习惯，一键采纳/驳回或手动直接新增 |
| **记忆与调教** | **🕰️ 时光快照** | 浏览自动备份的按群历史快照，可视化逐行 Diff 对比并支持单文件或整批回滚 |
| **配置中心** | **⚙️ 群与系统设置** | 拆分为 **群聊与机器人 / 全局默认节律 / 模型与引擎 / 外观与快捷方式** 4 个子页，按作用域隔离保存，高频前置、低频折叠 |

### 📱 主人 QQ 私聊遥控（零记忆负担）

白名单里的主人 QQ 直接私聊给鲸鲸发任意消息（如 **`?`** 或 **`菜单`**），会弹出快捷遥控卡片（多群时自动支持按群切换遥控），**直接回复数字或中文即可**（陌生人私聊完全静默）：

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
| `workspace/` | **否** | 你本地私有的 Markdown 记忆台（`SOUL.md`、`GROUP.md`、`JARGON.md`、`STYLE_EXAMPLES.md`、`PEOPLE/`、`DAILY/`、`STICKERS/`、`group_profile.json`、`GROUPS/<群号>/`、`assets/`） |
| `.env` | **否** | API Key、群号、QQ 号、协议端路径等私密配置 |
| `data/` & `logs/` | **否** | 按群隔离的 SQLite L0 聊天库、视觉缓存、影子日志、记忆快照与运行日志 |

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
.\scripts\run.ps1 mine-style         # 从历史 L0 原话零 LLM 挖掘本群真人神回复范例
.\scripts\run.ps1 test               # 运行全量离线单元测试与假 OneBot 端到端测试
.\scripts\run.ps1 regress --offline  # 运行内置离线回归质量门禁
```

</details>

<details>
<summary><b>⚙️ 关键环境变量参考（点击展开，完整列表见 .env.example）</b></summary>

如果不通过网页「群与系统设置」配置，也可以 `Copy-Item .env.example .env` 后手动编辑：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `WHALE2_LLM_BASE_URL` | `https://api.deepseek.com/v1` | OpenAI 兼容接口地址 |
| `WHALE2_LLM_API_KEY` | — | 模型 API Key |
| `WHALE2_FAST_MODEL` / `WHALE2_SLEEP_MODEL` | `deepseek-chat` | 热路径快模型 / 夜间整理模型 |
| `WHALE2_ONEBOT_WS_URL` | `ws://127.0.0.1:3001` | OneBot 11 正向 WebSocket 地址 |
| `WHALE2_LLBOT_EXE_PATH` | 空 | 无头 QQ 内核路径（`LuckyLillia.exe` 或 `llbot.js`，配置后自动静默后台拉起） |
| `WHALE2_LLBOT_WEBUI_URL` | `http://127.0.0.1:3081` | 本机回环登录桥接地址（用于鲸鲸内直接扫码/快捷登录） |
| `WHALE2_SHADOW_MODE` | `true` | 全局默认模式：`true` 仅旁听落日志，`false` 正式群发（可按群在管理台覆写） |
| `WHALE2_GROUP_ID` / `WHALE2_SELF_ID` | — | 主目标 QQ 群号 / 机器人自身 QQ 号 |
| `WHALE2_EXTRA_GROUP_IDS` | 空 | 额外托管群号（逗号分隔，推荐在管理台「群聊与机器人」可视化增删） |
| `WHALE2_OWNER_IDS` | — | 主人 QQ 白名单（逗号分隔，启用私聊遥控与故障告警） |
| `WHALE2_GROUP_REFRESH_DAYS` | `14` | 每隔 N 天在夜间整理后温和自动刷新一次 `GROUP.md`（`0` 关闭） |
| `WHALE2_WEB_CONSOLE_PORT` | `18345` | 本机管理台端口（仅绑定 `127.0.0.1`） |

</details>

<details>
<summary><b>🗂️ 源码目录结构（点击展开）</b></summary>

```text
whale-whale-v2/
├── src/whale2/
│   ├── brain/        # Planner、Replyer、5 频道路由、范例库、单跳模式、睡眠整理与群像周期刷新
│   ├── channel/      # 极薄 ChannelAdapter 抽象与 OneBot 11 正向 WS 客户端
│   ├── desktop/      # 一体化无头内核托管、内置 QQ 登录桥接、Windows 托盘与设置存储
│   ├── eval/         # 离线回归测试、脱敏反例抽取、运行统计与 A/B 评测
│   ├── memory/       # Markdown 记忆台、SQLite L0 + 中文 bigram FTS5、作息隔离
│   ├── runtime/      # 主循环、多群路由器、分群独立配置、防抖、同群避让、熔断与快照
│   ├── tools/        # 免费查梗、视觉看图缓存、自动偷表情包、网页摘要与可选语音
│   └── web/          # 零依赖本地 HTTP 管理台与原生桌面感前端
├── templates/        # 首次启动自动复制的开源默认记忆模板
├── scripts/          # PowerShell 统一入口、无黑框启动器与守护脚本
├── docs/             # 现行 2.0 架构设计文档与群聊设计依据
└── tests/            # 100% 离线单元测试与假 OneBot 端到端测试
```

</details>

---

## 🙏 致谢

感谢 OneBot 协议生态与优秀的开源协议端项目 [LuckyLilliaBot (LLBot)](https://github.com/LuckyLilliaDev/LuckyLilliaBot)、[NapCatQQ](https://github.com/NapNeko/NapCatQQ) 以及所有活跃的开源社区贡献者。

## 📄 免责声明与开源协议

- 本项目仅供个人学习与熟人小群娱乐实验使用，请遵守所接入平台的服务条款与社区规范，合理控制发言频率，切勿用于刷屏、骚扰或自动化滥用。
- 本项目基于 [MIT License](LICENSE) 开源。如果这个项目对你有启发，欢迎点个 ⭐ Star！
