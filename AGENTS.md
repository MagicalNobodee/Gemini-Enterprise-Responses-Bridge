# Repository Agent Instructions

向用户交付改动前，必须实际运行相关自动化测试确认功能正常，不要仅停留在静态修改。

## 核心约定与默认配置

- **本机网关与鉴权**：网关默认监听 `http://127.0.0.1:8000/v1`，本地回环默认无需 API Key（可在 `.env` 中按需配置）；未经用户要求，不要擅自更改用户已选定的默认模型或鉴权策略。
- **通用 Codex 模型分流**：需要让 Codex 在同一模型菜单中同时保留原有供应商模型与本地网关（或其他自定义上游）模型时，使用 `codex_model_router/`（支持任意模型 ID 与通配符前缀规则，默认监听 `http://127.0.0.1:18001/v1`）。详细指南见 `docs/CODEX_MODEL_ROUTER.md`，通用搭建与协作指示模板见 `codex_model_router/AGENTS.global.example.md`。
- **严禁泄露敏感配置**：任何真实的 `.env`、`settings.json`、`config-before-router-*.toml`、私人上游地址或 API 密钥均不得写入提交记录或回复文本。

## 多会话并行协作与服务安全

- **局部精准修改**：同一工作区可能同时存在多个活跃 Codex 会话。编辑前先读取目标文件的最新上下文，使用 `apply_patch` 仅修改与当前任务直接相关的行或函数，绝不整文件覆盖或回滚其他会话的未提交改动。
- **网关与扩展重启闭环（暂停 → 排空重启 → 验活 → Codex 层面恢复）**：需要重启 `127.0.0.1:8000`（或副实例）网关、重载 `extension/` 浏览器扩展或重启 `127.0.0.1:18001` 分流器以应用更改时，若存在其他正在调用网关的活跃 Codex 主会话，不要直接强杀或被动死等全部跑完，统一按四步执行：① 先记录待恢复会话并通过桌面控制接口（`interrupt-thread`，默认保留活跃 `/goal` 状态）安全暂停其他在途主会话；② 等待被暂停会话退出运行态且 `/api/status` 中 `in_flight_requests`、`queued_requests`、`active_slots_busy` 全部归零后，同步导出扩展、调用 `/api/extension/reload` 并重启服务；③ 连续验证 `/health`、`/api/status`（浏览器已连接且工作席位就绪）与 `/v1/models` 恢复健康；④ 从 Codex 层面恢复刚才暂停的会话（`resume-thread --mode native` 原生无气泡继续，等同点击继续按钮；仅当窗口未挂载或未完成 `/goal` 已被锁为暂停/受阻态时改发附带原目标的续跑提示词）。
- **按需调度子代理**：复杂且可解耦的多模块任务可由主控会话按需派发子代理（互不重叠写入范围），子代理完成后由主控统一审查并运行回归测试。

## 验证要求

- 修改 Python 网关、协议栈或分流器后，运行 `./.venv/bin/pytest -q`（或针对性单测如 `pytest -q test_codex_model_router.py`）。
- 修改浏览器扩展、`page-driver.js` 或控制台前端脚本后，同步导出 `extension/` 并运行对应的 `node test_*.mjs` 脚本验证。
