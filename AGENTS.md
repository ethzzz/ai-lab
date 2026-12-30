# ai-lab —— AI 试验场（FastAPI + Vite）

> 本文件只写「本仓特有、不知道就会出错」的信息。阶段路线图、完整 API 清单、前端目录树见本仓 `README.md`；全局信息见根 `../AGENTS.md`。
> 🎨 **统一 UI 与高级布局规范**：本仓已同步内置 Skill [`.agents/skills/haolo-ui-layout/SKILL.md`](./.agents/skills/haolo-ui-layout/SKILL.md)（唯一编辑真源在 `notelab-c`，改真源后跑 `notelab-c/ops/sync-skills.ps1` 同步）。修改 `frontend/` 布局、组件样式或深浅色主题前必读（共享 `notelab_c_theme`，对外品牌 **Haolo Space**）。

## 定位
LLM 应用练习场，四个并列工具：**聊天** `/#/chat`、**Agent 工作台** `/#/agent`（可视化 ReAct 工具调用 + 轨迹回放）、**简历优化** `/#/resume`、**命令获取** `/#/cmdgen`。
后端 Python FastAPI，前端 React + Vite + TS——**前端是纯静态产物，构建后由 FastAPI 直接挂载，单进程部署**（不引入独立前端服务、不改 nginx）。

| 项 | 值 |
|---|---|
| 服务器目录 | `/root/ai-lab` |
| pm2 进程 | `ai-lab` |
| 端口 | **127.0.0.1:8002**（只绑本地） |
| nginx | `location ^~ /ailab/`，**剥离前缀**转发，并挂 SSO 门禁 |
| 线上入口 | https://haolo.cloud/ailab/ |
| GitHub | `git@github.com:ethzzz/ai-lab.git`（main） |
| 数据 | SQLite `/root/ai-lab/data/ai-lab.db`（会话 / Agent 轨迹 / 简历 / 命令历史） |

## 启动方式（照抄，别自己拼）
```bash
pm2 start /root/ai-lab/.venv/bin/uvicorn --interpreter /root/ai-lab/.venv/bin/python \
  --name ai-lab --cwd /root/ai-lab -- app.main:app --host 127.0.0.1 --port 8002
```
**必须带 `--interpreter`**，否则 pm2 会用 Node 去执行 Python 脚本，报 SyntaxError。

## 构建与发布（本地改 → 服务器从 git 同步；只有改前端才需要构建）
```bash
# 本地：改完提交推送 → 服务器：同步 +（改了 frontend 才）构建 + 重启
git push origin main
ssh myapp "/root/Notelab/notelab-java/ops/sync-deploy.sh ai-lab"
```
- 脚本按变更路径判断：变更落在 `frontend/` 下才构建前端（`cd frontend && npm install && npm run build` → `../app/static/dist`），否则**只重启**——即"纯后端改动（含访问控制）不需要重新构建前端"这条约定已由脚本自动执行，不用再记。完整行为与参数见根 `AGENTS.md`「开发流程」。
- **不要在 `/root/ai-lab` 里手改代码**——服务器是只读部署目标；脚本发现工作区脏会直接拒绝执行。
- 构建产物 `app/static/dist/` 已入 `.gitignore`，不入库；因此**改了前端若只 `git pull` 不构建，线上不会变**（脚本正是为补齐这一步而存在）。
- 重启后脚本探活 `http://127.0.0.1:8002/`。启动命令**必须带 `--interpreter`**（见上）。

## 四个「改了必炸」的约定
1. **前端必须用 `HashRouter`，不能换成 `BrowserRouter`**。nginx 只把 `/` 交给 FastAPI，真实深层路径（如 `/ailab/resume`）会 404；而 hash 位于 `#` 之后，服务端永远只收到 `/ailab/`，因此无需 SPA 回退、也无需改 nginx。路由表在 `frontend/src/routes.ts`。
2. **`vite.config.ts` 的 `base` 必须为 `'./'`**。nginx 用带尾斜杠的 `proxy_pass http://127.0.0.1:8002/;` 剥离 `/ailab` 前缀，用绝对路径加载资源会 404 白屏。
3. **前端请求一律用相对路径 `api/...`（无前导斜杠）**。写成 `/api/...` 会误命中同机的 notelab-java（:8001）。
4. **顶栏「返回主页」必须是原生锚点 `<a href="/">`**，不能用 react-router 的 `Link`（`Link` 只在 hash 应用内导航，会被重定向回 `/#/chat`）。

## 访问控制（fail-closed，别加绕过开关）
- nginx `location ^~ /ailab/` 用 `auth_request` 调 Java `GET /api/auth/verify`，未登录 302 到 `/login?next=`；通过时透传 `X-Auth-User` 头。
  ⚠️ 登录页路径是 `/login`（C 端顶层路由）。**`/games/login` 是 404** —— `/games` 只是 notelab-c 的 basePath，
  C 端并没有 `/login` 子路由。两处都要用 `/login`：nginx `@ailab_login`（2026-09-27 已修）和前端 401 回调
  `gotoLogin()`（2026-10-09 才修，之前漏改导致会话过期时跳 404）。
- 后端消费该头，**只认 `c:<id>` 前缀**（`app/security.py:get_c_user`）；头缺失 / 为空 / `b:<id>`（B 端管理员）/ 畸形一律返回 **401**（非 403）。该头由 nginx `proxy_set_header` 显式覆盖，客户端伪造无效；uvicorn 又只绑 127.0.0.1，无法绕过。
- 校验收敛在 `app/security.py:guard` 单点：C 端登录 → 访问码 → 限流，顺序执行。**新增业务路由必须挂这个 guard**。
- `/api/health` 保持开放（匿名可访问），每日巡检依赖它探活。
- **数据按 C 端用户 `uid` 严格隔离**（2026-12-05 补齐）：`sessions` / `resume_optimizations` / `cmdgen_history` 均含 `uid` 列（`init_db` 幂等迁移补列），所有读写删均校验 `uid`；历史无主记录（`uid=''`）自动不可见。
- `ACCESS_CODE` 为空即不校验访问码（服务器已置空，登录态由 nginx SSO 负责）。

## AI 每日额度（2026-11-06）
- 聊天 / 简历优化 / 命令生成三个 LLM 入口**共用**一份日额度：每 C 用户 20 次、10 万 tokens；全站 300 次、200 万 tokens。
- 账本在 SQLite `llm_usage_daily`（`uid='*'` 是全站汇总行）：请求在调用前预占（失败也计一次），token 在流结束后按 provider usage 累加，拿不到 usage 时按字符估算。
- 超限返回 **429** + 中文原因（`今日 AI 对话次数已用完…明天 0 点恢复`）；`GET /api/quota` 返回当前用户/全站的限额、今日用量与剩余。
- 调整额度只改服务器 `.env` 的 `DAILY_REQUESTS_PER_USER` / `DAILY_TOKENS_PER_USER` / `DAILY_REQUESTS_GLOBAL` / `DAILY_TOKENS_GLOBAL`，重启 ai-lab 生效；0 表示该维度不限制。
- 已知边界：token 上限是「调用前检查」，单个超长回复可能让当日用量略超上限一次；不做中途截断。

## 纪律与禁区
- `.env` **只存在于服务器**，不入库；`MODEL_GATEWAY_PROJECT_KEY` 严禁硬编码或提交。
- 模型调用统一走 `app/llm/gateway.py`。网关地址以 `/v1` 结尾，路由别名由 `MODEL_GATEWAY_MODEL` 指定（默认 `ai-chat`），AI Lab 项目密钥需获授权访问该路由。路由需支持工具调用、SSE 和结构化长输出所用的 `enable_thinking=false`。
- 不动 `notelab-java` / `notelab-b` / `notelab-c` / `myapp` / 旧 Python 版 `notelab`。
- 本目录是本地工作副本，**改这里**；服务器 `/root/ai-lab` 是只读部署目标（由 `ops/sync-deploy.sh ai-lab` 从 git 拉取）。别去服务器上改。
