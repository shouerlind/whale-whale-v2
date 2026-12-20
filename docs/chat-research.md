# 群聊交互的设计依据和验证方法

更新于 2026-12-20。以下决策采用适合单机 Python 和 SQLite 的实现。各篇研究的实验任务与 QQ 熟人群有差异，鲸鲸的效果单独用群聊回放验证。

## 哪条值得回

多人对话里的回复对象依赖引用和互动结构。口语省略又会让原话变得歧义。鲸鲸用同一组短序号标出新旧消息和窗口内的引用关系，优先锚定明确点名的那一句。对方引用了窗口外的旧消息时，按消息编号补一条原话。查看近况和判断是否要语音，也沿用这个对象。[多人对话诊断研究，EMNLP 2024](https://aclanthology.org/2024.emnlp-main.628/) · [DRCR，ACL 2026](https://aclanthology.org/2026.acl-long.877/)

群友决定插话的时机与发言密度、时效和是否被邀请有关。鲸鲸先跳过明确要求停下、纯连续确认和明确在与他人对接的场景。其余消息结合近期发言次数和时间间隔决定是否开口。被点名且查到资料时，表达器直接回答，省一次重复判断。[Time to Talk，EMNLP 2025](https://aclanthology.org/2025.findings-emnlp.608/) · [LLMafia 源码](https://github.com/niveck/LLMafia)

## 记得是谁说的，也知道群里怎么接

长对话检索需要定位到具体证据。鲸鲸先用 FTS5 查原话，再按词形、说话人、时间和引用关系筛选。问题里有「我上次说的」时，决策器可指定发言人的楼层。检索排除这一波刚入库的消息、鲸鲸自己的台词和已配置的同群机器人。新旧说法按时间呈现。普通接话省去无关的跨天摘要。[LongMemEval](https://arxiv.org/abs/2410.10813) · [MemLoc，EMNLP 2026](https://aclanthology.org/2026.emnlp-main.1211/) · [UtilMem，EMNLP 2026](https://aclanthology.org/2026.emnlp-main.1639/) · [UtilMem 源码](https://github.com/peijunallin/UtilMem)

中文流行语的真实用例能补充词典缺失的语气和意图。夜间提取词条时，鲸鲸检查原文是否出现该词。仅一位群友使用的词标成「待印证」，再次整理出该词并查到另一位群友使用时才能进入回复词典。已确认词条命中时最多取一个旧例，并优先保留当时别人引用它接的那句话。历史实例只帮助理解用法。[CHEER 与 RESS](https://arxiv.org/abs/2505.15071) · [Buzzword 源码](https://github.com/SCUNLP/Buzzword)

风格跟随当场群友的句长和标点习惯。只在同一说话人最近几句中寻找邀请互损、明确叫停、倾诉或庆祝的信号。语气提示是一项启发式规则，反讽和同名昵称仍需人工检查。[MIMIC，EACL 2026](https://aclanthology.org/2026.findings-eacl.141/)

## 怎么检查

- `tests/test_group_conversation.py` 复现并行话题、跨天多人用梗、错误人物归属、同秒续跑、近况隔离和模型调用次数。用模拟回复检查送给模型的原话及最后的拦截结果。
- `tests/test_llbot_bridge.py` 与 `tests/test_desktop_app.py` 离线验证无头 LLBot 静默启动解析、仅限回环的登录桥接鉴权、内置扫码/快捷登录流程及托管生命周期回收。
- `.\scripts\run.ps1 regress --offline` 检查动作、禁词、目标引用及记忆隔离。离线桩可以稳定重现错误，幽默和分寸仍需熟悉这个群的人判断。
- 做自然度对比时，对同一时刻之前的群聊匿名展示两版候选，保留「都应该潜水」选项。分别记录是否插话合适、是否回对人、用梗是否贴合和是否尊重边界。多人会话研究发现，自动评委可能偏好助手腔，判断与人类偏好有差异。[Simple Agents, Biased Judges，ACL 2026](https://aclanthology.org/2026.acl-long.2006/)
