# AGENTS.md

本文件给在这个仓库里工作的 agent / 贡献者阅读。

## 项目概览

**Whale Whale 2.0（鲸鲸 2.0）**：一个面向熟人 QQ 小群的轻量化 AI 群友框架。采用 **零本地 GPU 重模型、全 Python 单进程（`uv`）+ 透明 Markdown 记忆 + 睡眠期离线整理** 架构。

完整架构设计见 `docs/architecture-v2.md`。

## 新会话开机自检

开始开发前，先做两步：

1. 读 `docs/architecture-v2.md`（如本机存在 gitignored 的 `HANDOFF.md` 也一并阅读）了解当前架构与进度。
2. 跑一次 `.\scripts\run.ps1 test` 确认所有单元测试与假 OneBot 端到端测试全绿。

## 开发与提交规矩

- **严禁提交隐私文件**：绝不 `git add` `.env`、`HANDOFF.md`、`data/`、`eval_data/`、`logs/`、`workspace/`，绝不在源码、测试或文档中硬编码真实 QQ 号、群号、密钥、本机绝对路径或群友隐私。
- **测试必须 100% 离线**：所有单测必须不依赖外网、真实 QQ 或本机 `.env`（构造 `Settings(...)` 时请显式传 `_env_file=None`）。完工前运行 `.\scripts\run.ps1 test` 与 `.\scripts\run.ps1 regress --offline` 确认全绿。
- **保持主循环精简**：`src/whale2/runtime/runner.py` 维持 `<= 350` 行，新能力拆到独立模块，不引入重型第三方依赖。

## 语言与沟通规矩

- **语言**：简体中文。代码、命令、路径、变量名、API 名称保持英文。
- **一次只问一个问题**：需要用户拍板时，拆成一次一问；用户答完再问下一个。
- **说人话**：不直接甩没解释的英文术语，要用先用一句中文说清。
- **每个决策提问给四样**：① 要定的是什么（一句话）；② 背景（三五句）；③ 至少两个选项及利弊；④ 你的推荐和理由。

## 核心架构红线（不可违背）

1. **零本地 GPU 重模型**：不引入本地 Ollama / llama-server 向量与重排服务；远期回忆使用 SQLite L0 原话 + 中文 bigram FTS5。
2. **日程与回复物理隔离**：`workspace/life_state.json` 默认绝不注入回复提示词，仅当群友明确问起近况时按需读取；一次性生活事件严格「提过即焚 + 防 Recall-loop」。
3. **听不懂不连环追问**：遇到不懂的黑话/梗走 `JARGON.md` → L0 FTS5 → 免费查梗 / 夜间 `Jargon Miner` 归纳；查不到默认潜水或顺着情绪接。
4. **影子模式硬闸**：实时运行默认 `WHALE2_SHADOW_MODE=true`，只落 `data/shadow_log.jsonl` 与终端打印，绝不外发群消息；显式设为 `false` 才允许发送。
5. **只读保护历史归档库**：读取可选历史 SQLite 归档库时永远只允许 `mode=ro&immutable=1` + `PRAGMA query_only = ON` 打开，严禁写入。

## 关键环境与踩坑清单

- **运行环境**：Windows 11 + PowerShell 7 + Python 3.12 + `uv`。统一通过 `.\scripts\run.ps1` 运行（已处理 Windows 跨盘 `.venv` 路径问题并开启 `PYTHONUNBUFFERED=1`）：
  - `.\scripts\run.ps1 sync` — 重建并同步依赖
  - `.\scripts\run.ps1 test` — 跑全量测试（含假 OneBot WS 端到端测试）
  - `.\scripts\run.ps1 regress --offline` — 跑离线回归检查
  - `.\scripts\run.ps1 app` — 启动一体化桌面管理台（含托盘与可视化设置）
  - `.\scripts\run.ps1 shortcut` — 创建/刷新 Windows 快捷方式
  - `.\scripts\run.ps1 run` — 启动纯命令行实时主循环（默认影子模式）
- **OpenAI 兼容接口 / 本地网关避坑**：
  - **严禁发送 `response_format={"type": "json_object"}`**：部分上游兼容网关开启后会损坏采样或死循环超时；一律靠提示词约束 JSON + `extract_json_object()` 提取。
  - **复杂任务必须留足 `max_tokens`**：带思考链的模型推理过程会消耗输出 token，离线睡眠整理必须设 `max_tokens >= 4096`，热路径决策至少 `512`。
- **协议端**：默认目标 OneBot 11 正向 WebSocket（`ws://127.0.0.1:3001`，兼容 LuckyLilliaBot / NapCat），通道层保持 `ChannelAdapter` 极薄接口以便随时切换其他协议。
