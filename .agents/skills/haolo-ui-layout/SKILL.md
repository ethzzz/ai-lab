---
name: haolo-ui-layout
description: >-
  Haolo Space 统一高级布局技巧与 UI 绘制规范。在任意前端仓（notelab-c 含 apps/portal、apps/tools、
  apps/learn、apps/community、apps/h5，以及 notelab-play、ai-lab、notelab-b、astro-blog-fuwari）
  中新建页面、重构布局、优化响应式排版、设计导航/卡片/看板/阅读器/3D 大屏 HUD、调整深浅色配色与动效时激活使用，
  确保不同 Agent 接手开发都能产出风格统一、结构严谨、高质感的前端界面。
---

<!-- SYNCED COPY: Source of truth is notelab-c/.agents/skills/haolo-ui-layout. Do not edit directly; edit source and run notelab-c/ops/sync-skills.ps1 -->

# Haolo Space 高级布局与 UI 绘制规范

本技能沉淀本项目统一的空间布局方法论、光学视觉语言与工程排雷红线，供所有接手本项目的 Agent 严格遵循。

## 1. 适用域与品牌口径

- **对外品牌唯一口径**：统一使用 **Haolo Space**（禁止在面向用户的标题、Logo、文案、Prompt 或占位符中继续输出旧名 `NoteLab`；底层包名 `@notelab/*`、Cookie、localStorage 键名 `notelab_c_theme` 等技术标识符保持不动）。
- **唯一真源与跨仓同步**：本规范的唯一可编辑真源位于 `notelab-c/.agents/skills/haolo-ui-layout/`；如需修订规范，请只修改真源后运行 `powershell -ExecutionPolicy Bypass -File notelab-c/ops/sync-skills.ps1` 一键分发至全部独立仓库。
- **两套视觉域区分**：
  - **消费端与独立子站**（`notelab-c`、`apps/portal|tools|learn|community|h5`、`notelab-play`、`ai-lab`、`astro-blog-fuwari`）：高对比度冷色科技玻璃拟态体系，共享 `localStorage["notelab_c_theme"]`（`dark` / `light`）与 `themes.css` 语义令牌。
  - **B 端管理后台**（`notelab-b`，`/admin`）：高密度传统 Ant Design 管理台风格，维护 `light` / `dark` 双主题（`localStorage["notelab_b_theme"]` + antd `darkAlgorithm` + Tailwind v4 `@custom-variant dark`），不做毛玻璃或炫光背景。

## 2. 七条不可违背的布局与绘制铁律

1. **先选空间原型，再写组件**：严禁不加思考地套一层 `max-w-3xl mx-auto` 然后竖向堆叠普通卡片。所有页面必须明确归入 6 大原型之一（App Shell / Bento Grid / Split Reader / Dual-Pane Workbench / Full-Bleed 3D HUD / Dense Admin），详见 [高级布局原型图鉴](./references/layout-patterns.md)。
2. **默认全宽响应 + 黄金阅读行宽**：内容区默认 `width: 100%` 撑满可用空间，采用 RAM 弹性网格 `repeat(auto-fit, minmax(min(100%, 17rem), 1fr))`、`@container` 容器查询与 `clamp()` 流体比例尺；仅长文正文区约束 `60ch–75ch` 最佳阅读行宽，容器外壳本身不留无意义的左右大黑边。
3. **独立滚动域与防抖动**：全屏外壳锁死 `height: 100vh` + `@supports (height: 100dvh) { height: 100dvh; }` 与 `overflow: clip`（防移动端地址栏跳动与焦点滚切），滚动只发生在明确的侧栏或内容区；所有 Grid/Flex 子容器必须配 `min-width: 0; min-height: 0;`，并开启 `scrollbar-gutter: stable` 与 `overscroll-behavior: contain`。
4. **光学四层景深与双主题高对比度**：严格用语义令牌区分 `基底(--bg)`、`表面(--surface)`、`浮层(--bg-elev)`、`凹陷输入槽(--field-bg / --sunken)`，禁止在组件内写死 `bg-white` 或浅灰文字。浅色模式文字必须清晰锐利（主文 `#0f172a`、次文 `#334155`、辅文 `#475569`），深色模式主按钮对比度 ≥ 5.5:1。详见 [UI 绘制与视觉令牌规范](./references/visual-rendering.md)。
5. **清晰层级与交互稳定性**：
   - 多级父子导航必须采用「外框/背景微区分 + 左侧竖向轨道线（rail）+ 字号/字重三阶递减」，切换路由时**保持侧栏滚动位置不回顶**。
   - 拖拽、3D 视口、画布区域必须设置 `user-select: none; touch-action: none;`，防止拖动时误选文本。
   - 数字指标与倒计时一律启用 `font-variant-numeric: tabular-nums` 防横向跳动；嵌套圆角遵守 `R_outer = R_inner + padding`。
6. **克制高级感与无硬边绘制**：用 1px 顶部内高光（`inset 0 1px 0`）、顶部光谱发丝线、`color-mix()` 与羽化渐变塑造精密质感；禁止刺眼霓虹光污染、禁止无羽化矩形硬边、禁止在沉浸式 3D/大屏上叠放遮挡画布的普通列表（改用投影热点 + 边缘避让悬浮卡片）。
7. **Monorepo 工程红线**：
   - `apps/*` 子应用内**一律使用相对路径导入**，严禁使用 `@/` 别名（防止触发 ArchGuard `no-app-to-src` 违规）。
   - 跨独立子应用跳转一律使用原生 `<a href="...">`，绝不用 SPA 路由器软跳。
   - 新增独立 Tailwind v4 入口时必须显式声明 `@source` 与 `@custom-variant dark`。

## 3. 标准 UI 开发与重构工作流

执行任何布局或界面开发任务时，严格按以下 5 步推进：

1. **定型与拆解**：确认页面所属视觉域（C 端 / 独立静态站 / B 端），从 [layout-patterns.md](./references/layout-patterns.md) 选定空间原型与断点策略（`1440` / `1280` / `900` / `680` / `390`）。
2. **对齐令牌与层次**：对照 [visual-rendering.md](./references/visual-rendering.md) 复用既有 CSS 变量与表面材质，确定深/浅双色与交互态（hover / focus-visible / active / disabled / loading / empty / error）。
3. **编写高阶布局样式**：优先使用 CSS Grid + `subgrid` + `@container` + `clamp()` + `color-mix()`；动效统一使用 `--ease: cubic-bezier(0.22, 0.61, 0.36, 1)` 且仅动画 `transform` / `opacity`，同时尊重 `prefers-reduced-motion`。
4. **排雷自检**：对照 [anti-patterns-and-qa.md](./references/anti-patterns-and-qa.md) 逐项核查 Flex/Grid 截断、深浅双色可读性、嵌套 `<a>`、侧栏滚动保持、3D 资源释放与跨站硬跳转。
5. **编译与视觉验收**：
   - 跑对应工作区的 `tsc --noEmit` 与 ArchGuard（`notelab-c/archguard/src/index.js`）；
   - 涉及复杂布局、配色或 3D 改造时，通过真实浏览器或无头 Chrome 在宽屏与窄屏、深色与浅色下目视截图验收，严禁“只看代码盲猜好看”。

## 4. 按需深入参考（Progressive Disclosure）

仅在当前任务涉及对应领域时读取以下参考手册，节省上下文：

- **布局结构、网格公式、容器查询、分栏与 HUD 定位**：阅读 [references/layout-patterns.md](./references/layout-patterns.md)
- **配色令牌、玻璃拟态、光效边界、ECharts / SVG / Three.js 绘制与动效**：阅读 [references/visual-rendering.md](./references/visual-rendering.md)
- **12 个高频布局踩坑排雷与上线前多视口 QA 清单**：阅读 [references/anti-patterns-and-qa.md](./references/anti-patterns-and-qa.md)
