# HANDOFF — livebrain 交接文档

> 更新：2026-12-05 ｜ 代码至 `ffc148d`（本地 commit，未 push）｜ 205 测试全绿
> 面向接手者：当前状态 / 用户环境 / 下一步 / 未解决问题，读完即可续做。

## 项目一句话

仿真人直播经营智能体：AI 负责讲解、互动、节奏与合规兜底，人工负责异常接管与策略审核。
零运行时依赖（Python 3.9+ 纯标准库 + 原生 JS）。验证命令 `python -m pytest -q`。

## 当前状态（按批次）

| 批次 | 内容 |
|---|---|
| M1+M2 / V4.2~V4.4 | 编排器/合规/审计/混播/形象资产/五场景包（详见 PROGRESS §2） |
| V4.5 `d9387e9`~`61aeab8` | 零参数启动 + 全页面配置（设置抽屉原子热应用，runtime.json） |
| V4.6 `cd7439c` | B 站开播：页面配 服务器地址+串流密钥 真推流（音频墙钟时间线/逐句节奏闸/AI 标识公网门禁/密钥不回显） |
| V4.7 `aaeb5ca` | B 站实时弹幕接入：`livebrain/platform/bilibili.py` 纯 stdlib WS 客户端，页面填房间号即接真实弹幕 |
| 实测修复 `80ecbd6` | ffmpeg 9.1 filter 盘符转义（P0，用户推流死的根因）/ edge-tts 无超时挂死循环（P0）/ 连发丢 done / push.error 脱敏上屏 |
| livehime 链路 `0f09635` | 推流看护指数退避永不放弃 + 恢复告警 + ffmpeg 错误码人话化 |
| 首播内容 `4bf23e0` | 同句刷屏（熔断不回切 + mock 冒充 AI 话题 + 思考型模型超时）/ 有声无画（GOP 10s→2s） |
| 主动性 V4.8 `ffc148d` | 暖场时间兜底（3 分钟自动进正题）+ 指标心跳 + 开播开场白（五场景）+ 话题互动化 |

## 用户环境（关键上下文，改功能前必读）

- **开播链路**：B 站网页开播必须指定客户端，拿不到独立推流地址 → **livehime「第三方推流」本机代理（`rtmp://192.168.1.68:1935/livehime`，密钥即路径）是唯一路径**。其收流窗口随状态切换开关（连接会被 -10054 重置），LiveBrain 已做永不放弃自动重连；用户侧操作：livehime 停在"等待接入"界面 → 点「开始直播」才转推 B 站。
- **LLM**：glm-5.3-flash（BigModel coding 端点，思考型）——console 对 bigmodel.cn 自动带 `thinking:{type:disabled}`（实测 4.0s→2.2s）；熔断后能自动回切主链（`CapabilityChain.acquire` 从最高优先级选）。
- ffmpeg 9.1 gyan full（winget）；用户已关模拟数据；弹幕 room_id 未配。
- ⚠ 用户 8765 实例可能仍在跑旧代码——**让用户重启**后 V4.8 行为（开场白/话题多样/3 分钟进正题/画面 2s 起播）才生效。

## 下一步（建议优先级）

1. **用户重启验证 V4.8**：预期开场白 → AI 互动话题句句不同 → 3 分钟进正题 → 画面 2s 内起播；若话题仍重复看 LLM chip 是否 live_llm。
2. **主动性下一批**：欢迎新观众（ENTER 事件）、节目单预告、整点/固定时段节目、按在线变化调策略（涨人上福利/掉人救场已有 valley，缺触发数据时可先做时间型）。
3. **B 站弹幕接入实测**：用户网络首连（本机出口 IP 被 B 站风控未验证）；被风控时页面填登录 Cookie（SESSDATA）。协议行为已由假传输层单测钉死（`tests/test_bilibili.py`）。
4. **M3**：数字人形象画面（MuseTalk/SoulX，GPU），替换 lowfi 的 lavfi 画面源即可，值守/配置面不动。

## 未解决问题 / 诚实边界

- ABoost run `ab-1796386251` 状态机未正式登记（终审 4.0 结论在 PROGRESS.md 注记；如需补登记以其为据）。
- B 站弹幕线上连通性未验证（风险控制：getDanmuInfo 持续 -352、comet 握手后收鉴权包即断；room_init/旧版 getConf 可用）。
- 推流内容为"字幕屏"（深蓝底+AI 标识+字幕+语音），数字人形象属 M3。
- 环境坑：本机无 node（JS 校验用 vm）；**Git Bash heredoc 会吞 `\\x`/反斜杠续行**——含转义的内容用 Write/Edit 工具；IAB 浏览器点击间歇失效用 evaluate 兜底。

## 快速上手

```bash
python -m pytest -q                    # 205 全绿才能提交
python -m livebrain.console            # 运营控制台（127.0.0.1:8765，token 在 %TEMP%\livebrain-console-<port>.token）
python -m livebrain.console --rtmp /tmp/t.flv   # 本地联调（同一条编码链）
```

文档地图：PROGRESS.md（唯一进度事实源）/ DESIGN.md（架构与决策）/ README.md（新人入口）/ AGENTS.md（仓库工作规范，含 ffmpeg filter 转义实测结论）/ docs/USAGE.md（运营手册）/ ROADMAP.md。
