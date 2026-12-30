<!-- SYNCED COPY: Source of truth is notelab-c/.agents/skills/haolo-ui-layout. Do not edit directly; edit source and run notelab-c/ops/sync-skills.ps1 -->

# 高级布局原型与 CSS 实战图鉴

本手册提供 Haolo Space 6 大核心空间原型与现代 CSS 高级布局范式。接手新页面或重做旧页面时，先选原型再落代码。

---

## 一、六大标准空间原型

### 原型 1：全视口 App Shell（侧栏导航 + 顶栏 + 独立滚动内容区）

适用于 `learn`、`tools`、`dashboard` 等需要常驻导航的多视图工作站。

```css
.shell {
  display: grid;
  grid-template-columns: var(--sidebar-w, 16.75rem) minmax(0, 1fr);
  width: 100%;
  height: 100vh;
  overflow: clip; /* 禁止使用 hidden，防止焦点滚动切掉顶栏 */
}
@supports (height: 100dvh) {
  .shell { height: 100dvh; }
}

.sidebar {
  display: flex;
  flex-direction: column;
  min-height: 0;
  overflow: hidden;
  background: var(--sidebar-bg);
  border-right: 1px solid var(--border);
}
.sidebar-scroll {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
}

.main {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
}
.topbar { flex: 0 0 auto; min-height: var(--topbar-h, 3.75rem); }
.content-scroll {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  scrollbar-gutter: stable;
  padding: clamp(1rem, 2vw, 1.6rem) clamp(1rem, 2.2vw, 1.9rem) 2.2rem;
}

/* 移动端抽屉降级（<= 900px） */
@media (max-width: 900px) {
  .shell { grid-template-columns: minmax(0, 1fr); }
  .sidebar {
    position: fixed;
    inset: 0 auto 0 0;
    width: min(82vw, 18rem);
    z-index: 40;
    transform: translateX(-100%);
    transition: transform 0.24s var(--ease);
  }
  .sidebar-open { transform: translateX(0); }
}
```

**关键交互细节**：
- 菜单搜索框置于侧栏最顶部（品牌栏下方、所有菜单组上方），支持回车直达首条命中项。
- **侧栏滚动位置守恒**：切路由时不卸载 `<aside>`，不要在点击菜单项后对侧栏执行 `scrollTo(0, 0)`；若由父路由驱动，确保侧栏留在持久 Layout 层。
- **父子多级菜单轨道样式**：子菜单组放进独立微底色缩进框（`margin-left: 0.55rem` + 左侧 `1.5px solid var(--border-strong)` 实线导轨），三级叶子再缩进配 `1px dashed` 虚线导轨，形成一眼可辨的树形节奏。

---

### 原型 2：Bento Grid 非对称信息矩阵 + Subgrid 齐平卡片

适用于数据看板（`/dashboard`）、能力总览、多维度指标聚合页。

```css
/* 12 列语义 Bento 矩阵：允许 Hero、图表与 KPI 自由跨列，杜绝单调平铺 */
.bento {
  display: grid;
  grid-template-columns: repeat(12, minmax(0, 1fr));
  gap: clamp(0.85rem, 1.5vw, 1.2rem);
  width: 100%;
}
.bento-hero   { grid-column: span 8; }
.bento-aside  { grid-column: span 4; }
.bento-half   { grid-column: span 6; }
.bento-third  { grid-column: span 4; }
.bento-quarter{ grid-column: span 3; }
.bento-full   { grid-column: 1 / -1; }

@media (max-width: 1180px) {
  .bento-hero, .bento-aside { grid-column: 1 / -1; }
  .bento-quarter { grid-column: span 6; }
  .bento-third   { grid-column: span 6; }
}
@media (max-width: 680px) {
  .bento > * { grid-column: 1 / -1 !important; }
}
```

**CSS Subgrid 解决同行卡片高度参差不齐**（同一行的所有卡片标题、简介、底栏强制水平对齐）：

```css
.card-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 17.5rem), 1fr));
  gap: clamp(0.85rem, 1.5vw, 1.15rem);
}
.card-subgrid {
  display: grid;
  grid-row: span 3; /* 头部 / 正文 / 底部 三轨道 */
  grid-template-rows: subgrid;
  row-gap: 0.55rem;
}
```

---

### 原型 3：全宽分栏阅读器（Split Reader）

适用于学习路线阅读器（`StudyReader`）、文档与交互课程页。

- **结构**：顶部固定操作条（返回 + 当前章节标题 + 同步状态 + 目录折叠）+ 下方双栏主区。
- **左侧目录必须“成框”**：不能直接漂浮在网格背景上，应使用圆角卡片容器（`border: 1px solid var(--border); background: var(--surface); border-radius: var(--r-lg);`），宽 `clamp(15.5rem, 21vw, 18.5rem)`，内部独立滚动，当前激活课时使用左侧强调条 + `--accent-veil` 高亮底。
- **右侧阅读与练习区占满剩余宽度**：外层不限窄宽（`flex: 1; min-width: 0;`），正文内部仅对纯文字段落应用舒适阅读宽度，代码块、对比表、交互测验卡充分铺展。

---

### 原型 4：双栏工具工作台（Dual-Pane Workbench）

适用于 JSON / Diff / 正则 / 编解码 / 3D 建模台 / AI 对话等高频生产力界面。

```css
.workbench {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 1rem;
  align-items: stretch;
  min-height: min(68vh, 42rem);
}
/* 带右侧属性检查器的 3D/设计工具台 */
.studio {
  display: grid;
  grid-template-columns: minmax(0, 1fr) clamp(17rem, 22vw, 21rem);
  gap: 0.85rem;
  height: calc(100dvh - var(--topbar-h) - 2.6rem);
  min-height: 32rem;
}
@media (max-width: 960px) {
  .workbench, .studio { grid-template-columns: minmax(0, 1fr); height: auto; }
}
```

---

### 原型 5：沉浸式全屏 3D / 大屏 HUD（Full-Bleed Stage + Floating HUD）

适用于 Haolo Space 宇宙主页（`apps/portal`）与 3D 数据可视化大屏（`/tools/dataviz`）。

- **分层原则**：
  - `z-index: 1`：全视口 WebGL/Canvas 画布（`position: fixed; inset: 0; touch-action: none; cursor: grab;`），绝不被普通卡片列表压扁。
  - `z-index: 10`：与 3D 世界坐标实时投影同步的交互热区层（`pointer-events: none` 容器 + 局部 `pointer-events: auto` 节点，位置通过 `ref.style.transform = translate3d(...)` 60fps 直写，避免 React 重渲染）。
  - `z-index: 20`：四角极简浮空 HUD（品牌、视角/模式切换、底部遥测条），主体容器 `pointer-events: none`，仅按钮区开启 `pointer-events: auto`，保证任意空白处可自由拖拽旋转 3D 场景。
  - `z-index: 30`：悬停/点击触发的全息介绍悬浮卡片，带自动边缘避让算法（优先右侧展开，空间不足翻转左侧，窄屏自动吸底居中）+ SVG 虚线引导线连接目标点与卡片。

---

### 原型 6：B 端高密度控制台（Dense Admin）

适用于 `notelab-b`（`/admin/*`）：
- 统一采用 `AdminPage` 骨架：顶部标题 + 一句话业务说明 + 右上操作按钮组 → 筛选/统计条 → `antd Table` / `Card` / `Form`。
- 禁止强行塞入深空渐变或毛玻璃装饰；表格支持横向滚动兜底（`scroll={{ x: 'max-content' }}`），主键 ID 放首列且用等宽字体 `font-mono`。

---

## 二、高阶 CSS 布局技法速查

### 1. 容器查询 `@container`（让组件随父容器而非屏幕变形）

同一个组件放进宽区（2/3 宽）和窄区（侧栏/1/3 宽）时，用容器查询自动换排，彻底避免写死多套 media query：

```css
.panel-host {
  container-type: inline-size;
  container-name: panel;
}

.metric-row {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 0.75rem;
}

@container panel (max-width: 540px) {
  .metric-row { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@container panel (max-width: 280px) {
  .metric-row { grid-template-columns: 1fr; }
}
```

### 2. RAM 弹性网格防溢出公式

永远在 `minmax()` 内层套 `min(100%, <理想最小宽>)`，保证在 320px 极窄屏幕上也不会产生横向滚动条：

```css
/* 推荐：auto-fit 在条目少时撑满整行；auto-fill 保持列宽一致不拉伸过宽 */
grid-template-columns: repeat(auto-fill, minmax(min(100%, 16.5rem), 1fr));
```

### 3. 流体比例尺（Fluid Typography & Spacing）

用 `clamp()` 替代繁琐的多断点字号/内边距覆盖，保持大屏大气、小屏紧凑：

| 层级 | 推荐表达式 | 用途 |
|---|---|---|
| Hero 主标题 | `clamp(1.75rem, 3.2vw, 2.75rem)` | 门户 / 看板主标题 |
| 分区标题 | `clamp(1.05rem, 1.4vw, 1.3rem)` | 面板标题 / 顶栏标题 |
| 核心 KPI 数字 | `clamp(1.6rem, 2.6vw, 2.35rem)` | 指标卡主数值（必配 `tabular-nums`） |
| 卡片内边距 | `clamp(0.9rem, 1.8vw, 1.4rem)` | 面板与卡片容器 |
| 网格间距 | `clamp(0.75rem, 1.4vw, 1.15rem)` | 栅格与区块间距 |

### 4. 光学对齐与视觉几何铁律

- **同心圆角公式**：`外层圆角 = 内层圆角 + 内边距`。例如外卡片 `border-radius: 16px`、内边距 `6px` 时，内部胶囊/按钮应设 `border-radius: 10px`，绝不都写 `12px` 导致四角厚度不均。
- **数字等宽防抖**：所有 KPI、版本号、耗时、倒计时、坐标一律声明 `font-variant-numeric: tabular-nums; font-feature-settings: "tnum" 1;`。
- **视觉重心补偿**：含右箭头或三角形播放图标的圆形按钮，需将图标向右微移 `1px–2px` 以达到光学居中。
- **单行与多行截断组合**：Flex 内部单行省略元素必须同时具备 `min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;`（缺 `min-width: 0` 必失效）。
