# AGENTS.md — LiveBrain 项目规范

面向在本仓库工作的 AI 代理与新接手者。读完再动手。

## 项目一句话

仿真人直播经营智能体：AI 负责讲解/互动/节奏/合规兜底，人工负责异常接管与策略审核。
**零运行时依赖**（Python 3.9+ 纯标准库；edge-tts/ffmpeg 均可选，缺失自动降级）。

## 硬约束

- **纯标准库**：不引入任何第三方运行时依赖；测试与控制台前端同样零构建链（原生 JS/HTML/CSS）。
- **验证命令**：`python -m pytest -q`（全绿才能提交；ffmpeg FLV 冒烟在本机无 ffmpeg 时自动跳过，属正常）。
- **本机无 node**：JS 语法校验用 vm 方式（或浏览器控制台），不要跑 `node`/`npm`。
- **跨平台**：路径处理三平台（macOS/Linux/Windows）都要过——字体查找、临时文件（macOS 壳约定 `/tmp`，其余平台用 `tempfile.gettempdir()`）、ffmpeg filter 的盘符路径，见 `livebrain/streaming/lowfi.py` 的 `_fontfile_arg`（**实测 ffmpeg 9.1：必须单引号包裹 + `C\:` 转义**，裸拼或只加引号都会在冒号截断；有 ffmpeg 的机器跑 `test_local_flv_smoke` 才算真验证）。
- **ffmpeg stdin 单写者**（V4.6）：`LowFiStreamer` 的音频管道只归内部写入线程碰（可能被 `-re` 节流阻塞，编排器事件循环绝不直接 write）；音频时长靠 MP3 帧级解析推进，不猜。公网推流必须过 AI 标识门禁（`probe_overlay_support`），本地 `.flv` 联调不过门禁——新代码不要绕开这两条。
- **测试时序敏感**：编排器 Clock 的 `now()` 是真实墙钟，`scale=0` 下聚合窗口是否超时取决于机器速度。写断言时**不要 pin 依赖完成顺序的精确值**，pin 语义不变量（存在性/包含性/计数上下界），并注明原因。

## 控制台前端（livebrain/console/static/）

- **配置优先走页面**（V4.5）：开播配置（场景/内容/LLM/B 站推流）在「设置」抽屉完成，`POST /api/setup` 原子热应用；CLI 参数是显式覆盖（脚本化用），不要给页面功能再加 CLI-only 入口。配置持久化在 `config/runtime.json`（gitignore，含 api_key 与串流密钥，**任何接口/日志永不回显明文**——只给 has_key + 尾 4 位；`/api/state` 不携带完整 RTMP 地址）。
- 800ms 轮询渲染：**值守大屏的第一美德是安静稳定**。列表用 `syncStream()` 增量同步（key=ts+text），其余区块用 `memo()` 签名跳过无变化重渲；**任何动画只挂在新增节点上**（`.item.fresh`），严禁全量 `innerHTML` 重写带动画的容器。
- 视觉纪律（Linear 式克制）：中性画布 + 单一强调色；语义色只留给需要人眼立即捕捉的状态（接管橙脉冲/告警红/审计绿）；身份元数据徽章一律中性，不加彩虹；表单主操作用 `.btn.primary` 蓝，`.btn.danger` 红只留给直播中的紧急动作。
- 修改后必须实开浏览器目检：http://127.0.0.1:8765（token 见 `%TEMP%\livebrain-console-<port>.token`，macOS 为 `/tmp/...`），看首屏/接管态/窄屏 720px 三态 + Console 零报错。

## 文档同步（随提交走，不攒批）

- `PROGRESS.md`：唯一进度事实源——每批改动追加变更日志行、更新质量指标。
- `DESIGN.md`：架构/模块/关键决策变更时同步升版。
- `README.md`：面向新人；测试数、启动命令、目录结构保持与实际一致。
- commit 只在本地，不 push（用户明确要求才 push）。
- **先 commit 再约评审**（2026-12-04 四轮评审的流程教训）：修复悬浮在工作区会拉长评审周期、且评审基线漂移；每轮整改落地即本地 commit，评审只针对已入库的提交。
