# ai-lab

AI 知识库问答助手 —— 传统开发工程师转型 AI 工程师的分阶段练习项目。
后端 Python（FastAPI），前端 React + Vite + TypeScript，通过 model-gateway 项目 API 调用模型。

前端为纯静态产物，构建后由 FastAPI 直接挂载，**单进程部署**（不引入独立前端服务、不改 nginx）。

## 阶段路线图

| 阶段 | 内容 | 状态 |
|---|---|---|
| 1 | LLM 聊天服务：SSE 流式输出 + 模型抽象层 + 提示词预设 + 聊天页 | 已完成 |
| 2 | RAG 最小闭环：文档上传、切块、Embedding、向量检索、带引用回答 | 未开始 |
| 3 | 检索质量升级：混合检索、重排、对话历史改写、引用溯源 | 未开始 |
| 4 | 工具调用：Function Calling、工具注册表与 JSON Schema 契约 | 已完成 |
| 5 | Agent 化：ReAct 多步推理工作台（`/#/agent`）、工具观测闭环与轨迹回放 | 已完成 |
| 6 | 工程化：评测集、LLM-as-judge、成本看板、安全护栏 | 未开始 |

## ReAct Agent 工作台（独立应用）

顶部第二个应用（路由 `/#/agent`）：面向复杂多步任务的可视化 ReAct（Reasoning + Acting）工具调用工作台，实时流式展示 `Thought → Tool Call → Observation → Final Answer` 全链路推理树。

- 代码：`app/agent/`（`tools.py` 6 个安全沙箱工具与预设任务、`runner.py` 多步 ReAct 循环引擎、`store.py` 轨迹持久化、`router.py` SSE 与历史接口）
- 内置沙箱工具（零 `eval`、带 DNS 解析级 SSRF 私网拦截）：
  1. `calc_math`：AST 白名单高精度数学计算器
  2. `datetime_calc`：时区感知的时间查询、日期间隔与偏移推算
  3. `notelab_blog_search`：NoteLab 博客 RSS 文章检索
  4. `notelab_public_status`：当前用户 AI Lab 剩余额度与平台公开概览查询
  5. `text_inspector`：精确字符/中文/UTF-8 字节统计、MD5/SHA256/Base64 指纹与正则提取
  6. `http_head_probe`：公开网页状态码、真实响应延迟与 `<title>` 摘要探针（自动阻断内网/环回 IP）
- 数据：SQLite 表 `agent_runs`（按 C 端 `uid` 严格隔离，保存完整 steps 树、工具入参/观测、耗时与 Token 用量，支持一键回放）

## 简历优化（独立应用）

与聊天并列的第二个应用（顶部 tab / 路由 `/#/resume`）：上传 `.docx / .pdf / .txt / .md` 简历 → 提取纯文本（可人工校对）→ LLM 分段优化 → 前端「原文 | 优化后 + 💡理由」并排对比 → 历史记录可回看/删除。

- 代码：`app/resume/`（`parser.py` 解析、`optimizer.py` LLM 优化、`store.py` 持久化、`router.py` 接口）
- 依赖：`python-docx`（docx 段落+表格）、`pypdf`（文字版 pdf 逐页）；pdf 仅支持带文字层的版本，扫描版/加密版会报错
- 数据：SQLite 表 `resume_optimizations`（`id, title, source_name, raw_text, result_json, model, created_at`）
- 优化调用关闭扩展思考（`enable_thinking=false`），避免结构化长输出前长时间思考导致超时

## 命令获取（独立应用）

与聊天、简历优化并列的第三个应用（顶部 tab / 路由 `/#/cmdgen`）：输入自然语言操作意图（如「查看当前目录下的所有文件」）→ LLM 翻译成多系统等价命令 → 前端按操作系统分类卡片展示（命令 + 扩展参数逐项解释 + 注意事项 + 一键复制）→ 历史记录可回看/删除。默认覆盖 Linux（bash/zsh）、macOS（zsh）、Windows CMD、Windows PowerShell。

- 代码：`app/cmdgen/`（`generator.py` LLM 生成、`store.py` 持久化、`router.py` 接口）
- 数据：SQLite 表 `cmdgen_history`（`id, query, intent, result_json, model, created_at`）
- 生成调用同样关闭扩展思考（`enable_thinking=false`），规避结构化输出超时

## 前端（React + Vite + TypeScript）

三个 agent（聊天 / 简历优化 / 命令获取）共用一套工程，各自拥有**独立 URL 路由**，顶部 tab 即路由导航。
运行时依赖只有 `react` / `react-dom` / `react-router-dom`：Markdown 渲染、SSE 解析、剪贴板复制
均为自实现轻量工具，不引入 UI 库 / 状态库 / markdown 库。

### 前端路由（HashRouter，四工具独立路由）

| 路由 | 工具 | URL 示例 |
|---|---|---|
| `/#/chat` | 💬 聊天 | `https://haolo.cloud/ailab/#/chat` |
| `/#/agent` | 🧠 Agent 工作台 | `https://haolo.cloud/ailab/#/agent` |
| `/#/resume` | 📄 简历优化 | `https://haolo.cloud/ailab/#/resume` |
| `/#/cmdgen` | 🖥️ 命令获取 | `https://haolo.cloud/ailab/#/cmdgen` |
| `/`（根） | 重定向到 `/#/chat` | — |
| 其它未匹配路径 | 重定向到 `/#/chat` | — |

- **必须用 `HashRouter`，不用 `BrowserRouter`**：nginx `location ^~ /ailab/` 只把 `/` 交给 FastAPI
  返回 `index.html`，真实深层路径（如 `/ailab/resume`）会 404；hash 位于 `#` 之后，服务端永远
  只收到 `/ailab/`，因此**无需 SPA fallback、无需改 nginx / 后端**。`vite.config.ts` 的
  `base:'./'` 与相对路径 `fetch('api/...')` 在 hash 路由下同样无需改动。
- 路由表定义在 `frontend/src/routes.ts`（`ROUTES` / `DEFAULT_VIEW` / `viewFromPath`），
  `App.tsx` 只负责声明路由与重定向。
- **切换工具不丢状态**：`AppLayout.tsx` 是无路径布局路由渲染的**常驻**组件，三个 hook
  （`useChat` / `useResume` / `useCmdgen`）与 `model` / `template` 状态都挂在这一层；三个 `.view`
  与三个 `.side-pane` **始终全部挂载**，路由只通过 `hidden` 决定谁可见。因此聊天消息与当前会话、
  输入框草稿、简历/命令的当前结果与选中历史，在 `/chat ↔ /resume ↔ /cmdgen` 之间来回切换时
  全部保留（等价原 tab 行为）；浏览器前进/后退同样有效（tab 点击 = push 一条历史记录）。
- 进入 `/resume`、`/cmdgen` 时触发对应 `reloadHistory()`，用 ref 记住上次视图去重，
  **每次进入只请求一次**，视图内重渲染不会重复拉历史。
- `body[data-view]` 机制保留：由当前路由派生 `view` 并写入 `document.body.dataset.view`，
  CSS `body:not([data-view="chat"]) #modelName,#template{display:none}` 继续生效
  （只有聊天视图显示模型名与提示词预设下拉）。
- 顶栏 tab 是 react-router 的 `<Link to="/chat">`（渲染为 `<a href="#/chat">`），`.tab.active`
  高亮由当前路由派生的 `view` 决定。

### 顶栏「🏠 主页」返回入口

`Header.tsx` 最左侧提供返回 home 门户的入口，**必须是原生锚点 `<a href="/">`**（整页跳出 SPA），
不能用 react-router 的 `Link`（`Link` 只会在 hash 应用内导航到 `/` 并被重定向回 `/#/chat`）。
样式类 `header a.home-btn` 复用 `header button` 观感（透明底 + `1px solid var(--border)` +
6px 圆角 + hover 变 `var(--accent)`），并去掉锚点默认下划线与链接蓝色。

### 布局高度（始终占满整个屏幕）

React 化后所有内容都渲染在 `<div id="root">` 内，而 `body{height:100vh;display:flex;flex-direction:column}`
的直接子元素正是 `#root`；若不显式给高度/flex，`#root` 只按内容撑开 → 页面不占满屏幕。
`global.css` 里补齐高度链路：

```css
html, body, #root { height: 100%; }
#root { flex: 1; min-height: 0; display: flex; flex-direction: column; }
```

`#layout` / `#main` / `.view` 原本已有 `flex:1;min-height:0`，链路贯通后：页面无外层滚动条，
header 固定顶部、footer / 输入区固定底部，中间 `#chat` 与简历/命令结果区内部滚动，
浏览器窗口任意高度都占满。

### 目录结构

```
frontend/
├── index.html                 Vite 入口（<div id="root"> + /src/main.tsx）
├── vite.config.ts             base:'./'、build.outDir:'../app/static/dist'
├── tsconfig.json              strict + jsx:react-jsx
└── src/
    ├── main.tsx               挂载入口，导入三份 CSS
    ├── App.tsx                HashRouter + 路由表（三工具独立路由 + 根/未匹配重定向）
    ├── AppLayout.tsx          常驻布局：三个 hook + 模型/预设 + Header/Sidebar，按路由 hidden 显隐视图
    ├── routes.ts              路由表（ROUTES / DEFAULT_VIEW / viewFromPath）
    ├── styles/                global.css(含 html/body/#root 高度链路 + .home-btn) / resume.css(.rz-*) / cmdgen.css(.cg-*)
    ├── api/                   client.ts(fetch 封装) + types.ts + chat/sessions/resume/cmdgen
    ├── lib/                   markdown.ts(renderMd) / sse.ts(streamChat) / copy.ts
    ├── hooks/useHistory.ts    三个侧栏复用的历史列表 load/delete
    ├── components/            Header(返回主页 <a href="/"> + tab Link) / Sidebar / HistoryList / StatusText
    └── features/
        ├── chat/              useChat + ChatView + MessageBubble + ChatInput
        ├── resume/            useResume + ResumeView + ResumeUploader + ResumeSegments
        └── cmdgen/            useCmdgen + CmdgenView + PlatformCard
```

### 构建部署

```bash
cd frontend && npm install      # 首次；国内可加 --registry=https://registry.npmmirror.com
npm run build                   # tsc --noEmit && vite build -> ../app/static/dist
pm2 restart ai-lab              # 单进程：uvicorn 同时服务 API 与静态产物
```

- 产物落 `app/static/dist/`（`index.html` + `assets/`），已入 `.gitignore`，不入库
- `app/main.py` 把 `/` 指向 `dist/index.html`，并在所有 API 路由注册之后挂载
  `/assets` → `StaticFiles(dist/assets)`；`dist/assets` 不存在时跳过挂载
- `vite.config.ts` 的 `base` **必须为 `'./'`**：nginx `location ^~ /ailab/` 用带尾斜杠的
  `proxy_pass http://127.0.0.1:8002/;` 会剥离 `/ailab` 前缀，绝对路径资源会 404 白屏
- 前端所有请求用**相对路径 `api/...`（无前导斜杠）**：写成 `/api/...` 会误命中同机的
  notelab-java(:8001)
- 本地开发可用 `npm run dev`（Vite dev server）或 `npm run preview` 预览产物；
  深链（如 `/#/resume`）在 dev / preview / 生产下行为一致，因为路由信息全在 `#` 之后
- 运行时依赖仅 `react` / `react-dom` / `react-router-dom`（新增路由能力时**只**加了 react-router-dom）

## 本地开发

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt        # Windows: .venv\Scripts\pip
cp .env.example .env                              # 填入 MODEL_GATEWAY_BASE_URL / MODEL_GATEWAY_PROJECT_KEY
.venv/bin/uvicorn app.main:app --port 8002
```

打开 `http://127.0.0.1:8002/` 即可对话（需先 `cd frontend && npm install && npm run build`
生成 `app/static/dist`，否则根路径会因缺少产物返回 404）。

## 环境变量

| 变量 | 说明 | 默认值 |
|---|---|---|
| `MODEL_GATEWAY_BASE_URL` | model-gateway 项目 API 地址，路径以 `/v1` 结尾（本机部署建议 `http://127.0.0.1:4178/v1`） | 无 |
| `MODEL_GATEWAY_PROJECT_KEY` | model-gateway 项目密钥，需获授权访问 `MODEL_GATEWAY_MODEL` 对应路由 | 无 |
| `MODEL_GATEWAY_MODEL` | model-gateway 路由别名（如 `ai-chat`、`glm-4.7-flash`） | `ai-chat` |
| `ACCESS_CODE` | 静态访问码（请求头 `X-Access-Code`），为空则不校验 | 空 |
| `RATE_LIMIT_RPM` | 每 IP 每分钟最多 API 请求数 | 20 |
| `DB_PATH` | SQLite 数据库文件路径 | `data/ai-lab.db` |

## 访问控制

- **强制 C 端登录态**：所有业务功能（聊天 / 简历优化 / 命令获取）只允许 C 端登录用户使用——后端消费 nginx
  `location ^~ /ailab/` 透传的 `X-Auth-User` 头，仅认 `c:<id>` 前缀（`app/security.py:get_c_user`）；
  头缺失/为空/`b:<id>`（B 端管理员）/畸形一律 **401**（非 403，前端 `apiJson`/`sse` 收到 401 会自动跳
  `/login?next=/ailab/`）。**fail-closed，无任何绕过开关**；该头由 nginx `proxy_set_header` 显式覆盖，
  客户端伪造无效，且 uvicorn 只绑 127.0.0.1。会话、简历和命令历史按 C 端用户隔离。
  启动时为旧表补充归属字段。旧记录保留在数据库中，核实归属后才能分配给对应账号。
- 校验统一收敛在 `app/security.py:guard`（单点，三处路由共用）：C 端登录 → 访问码 → 限流，顺序执行。
- 配置 `ACCESS_CODE` 后，`/api/chat`、`/api/models` 需携带正确访问码（否则 401）；聊天页首次打开需输入访问码（存浏览器 localStorage）
- 每 IP 滑动窗口限流（超限 429）；`/api/health` 保持开放供探活（匿名可访问，每日巡检依赖）；会话接口与简历优化接口同样需访问码

## 服务器部署（生产）

- 目录：`/root/ai-lab`，进程：pm2 `ai-lab`，端口：8002
- 发布流程：`cd frontend && npm install && npm run build` → 产物 `app/static/dist` → `pm2 restart ai-lab`
- 启动：`pm2 start /root/ai-lab/.venv/bin/uvicorn --interpreter /root/ai-lab/.venv/bin/python --name ai-lab --cwd /root/ai-lab -- app.main:app --host 127.0.0.1 --port 8002`（必须指定 --interpreter，否则 pm2 会用 Node 执行 Python 脚本报 SyntaxError）
- `.env` 仅存在于服务器，不入库
- 登录门禁在上游：nginx `/ailab/` 已做 SSO（`auth_request` → Java `/api/auth/verify`，未登录直接 302 到
  `/login`），后端再强制校验 C 端身份；本次改造为**纯后端**，无需重新构建前端
  ⚠️ 登录页是 `/login`，不是 `/games/login`（后者 404）。前端 401 回调也在 `frontend/src/api/client.ts:gotoLogin`。

## API

- `POST /api/chat`：body `{"messages": [{"role": "user", "content": "..."}], "template": "default", "session_id": 1}`，SSE 逐块返回 `data: {"delta": "..."}`，结束 `data: [DONE]`，出错 `data: {"error": "..."}`；携带 `session_id` 时用户/助手消息自动落库（助手回复在流结束后保存）
- `GET /api/models`：模型名 + 提示词预设列表
- `GET /api/health`：探活
- `GET /api/sessions`：会话列表（按更新时间倒序，最多 100 条）
- `POST /api/sessions`：新建会话，可选 `{"title": "..."}`
- `GET /api/sessions/{id}/messages`：会话全部消息（按时间正序）
- `PUT /api/sessions/{id}`：重命名 `{"title": "..."}`
- `DELETE /api/sessions/{id}`：删除会话及其全部消息
- `POST /api/resume/parse`：multipart `file`，返回 `{ok, title, text, chars}`；格式/大小/空文本错误 400
- `POST /api/resume/optimize`：body `{"text", "title", "source_name"}`，返回 `{id, summary, segments}` 并落库；LLM/解析失败 502/422
- `GET /api/resume/history`：历史列表 `{items:[{id, title, source_name, model, created_at, segment_count}]}`
- `GET /api/resume/history/{id}`：详情（含 `raw_text` / `summary` / `segments`）
- `DELETE /api/resume/history/{id}`：删除记录
- `POST /api/cmdgen/generate`：body `{"text": "操作意图"}`，返回 `{id, intent, platforms:[{os, shell, command, params:[{flag, desc}], note}]}` 并落库；描述为空 400、LLM/解析失败 502/422
- `GET /api/cmdgen/history`：历史列表 `{items:[{id, query, intent, model, created_at, platform_count}]}`
- `GET /api/cmdgen/history/{id}`：详情（含 `query` / `intent` / `platforms`）
- `DELETE /api/cmdgen/history/{id}`：删除记录
- `GET /api/agent/tools`：可用沙箱工具清单（含 OpenAI JSON Schema）与预设多步演练任务
- `POST /api/agent/run`：body `{"task", "enabled_tools", "max_steps", "system_prompt"}`，SSE 流式推送 `run_start / step_start / thought / tool_call / tool_result / final_answer / answer_delta / done` 事件并按 `uid` 持久化轨迹
- `GET /api/agent/history`：当前用户 Agent 历史轨迹列表
- `GET /api/agent/history/{id}`：单次运行完整推理树详情回放
- `DELETE /api/agent/history/{id}`：删除运行轨迹
