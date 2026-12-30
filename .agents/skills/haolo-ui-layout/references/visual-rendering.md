<!-- SYNCED COPY: Source of truth is notelab-c/.agents/skills/haolo-ui-layout. Do not edit directly; edit source and run notelab-c/ops/sync-skills.ps1 -->

# UI 绘制质感、色彩令牌与 3D/SVG 规范

本手册定义 Haolo Space 全站统一的色彩系统、光学材质绘制公式以及图表/SVG/WebGL 视觉标准。

---

## 一、统一语义色彩令牌（对齐 `themes.css`）

全站消费端与所有独立子应用（`tools`、`learn`、`community`、`ai-lab`、`notelab-play`）共享同一套语义 CSS 变量，并由 `localStorage.getItem("notelab_c_theme")`（`dark` | `light`）和 `localStorage.getItem("notelab_c_palette")`（默认石墨黑 / `ocean` / `violet`）驱动。

| 语义角色 | CSS 变量 | 职责说明 |
|---|---|---|
| 页面基底 | `--bg` | 最底层画布背景（深 `#121316` / 浅 `#eef2f7`） |
| 侧栏 / 顶栏 | `--sidebar-bg` / `--topbar-bg` | 半透明磨砂导航壳，带 `backdrop-filter: blur(14px–18px)` |
| 卡片表面 | `--surface` / `--surface-hover` | 一级信息卡片表面与悬停抬升面 |
| 浮层 / 抬升 | `--bg-elev` | 下拉菜单、弹窗、Popover、Tooltip 实底 |
| 凹陷输入槽 | `--field-bg` / `--sunken` | 输入框、代码块、内嵌统计槽，制造向内凹陷层次 |
| 边界线 | `--border` / `--border-strong` | 常规发丝边与强调/焦点边框 |
| 文字三阶 | `--text` / `--text-soft` / `--text-faint` | 标题主文 / 正文说明 / 弱辅助元信息 |
| 品牌强调 | `--accent` / `--accent-2` / `--accent-ink` / `--grad` | 主按钮渐变与文字强调色 |
| 光谱四色 | `--tone-cyan` / `--tone-blue` / `--tone-magenta` / `--tone-green` | 模块分类标识色与微光点缀 |
| 环境氛围 | `--glow-a` / `--glow-b` / `--grid-line` | 背景极轻顶/底弥散光晕与 60px 细网格 |

### 首帧防闪烁规则（所有独立 SPA 必配）

在 `index.html` `<head>` 内同步执行极小脚本，避免深色用户打开页面先白屏闪一下：

```html
<script>
  (function () {
    try {
      var t = localStorage.getItem("notelab_c_theme") || "dark";
      var p = localStorage.getItem("notelab_c_palette") || "";
      var el = document.documentElement;
      el.setAttribute("data-theme", t === "light" ? "light" : "dark");
      el.classList.remove("theme-dark", "theme-light");
      el.classList.add(t === "light" ? "theme-light" : "theme-dark");
      if (t !== "light" && p) el.setAttribute("data-palette", p);
    } catch (_) {}
  })();
</script>
```

---

## 二、光学材质与精密组件绘制配方

### 1. 科技面板 3 件套（无额外 DOM 节点）

利用 `box-shadow` + `::before` + `::after` 即可绘出高质感科技卡片：

```css
.haolo-panel {
  position: relative;
  border-radius: var(--r-lg, 12px);
  border: 1px solid var(--border);
  background: var(--surface);
  backdrop-filter: blur(14px);
  -webkit-backdrop-filter: blur(14px);
  /* 1px 顶部内高光 + 柔和环境投影 */
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.12), var(--shadow-md);
  transition: transform var(--dur) var(--ease), border-color var(--dur) var(--ease), box-shadow var(--dur) var(--ease);
}

/* 顶部光谱发丝流光线 */
.haolo-panel::before {
  content: "";
  position: absolute;
  left: 12px;
  right: 12px;
  top: -1px;
  height: 1.5px;
  pointer-events: none;
  background: linear-gradient(90deg, var(--tone, var(--accent-ink)), transparent 78%);
  opacity: 0.8;
}

/* 四角 8px 精密取景框（按需用于 Hero / 悬浮模板 / 大屏卡） */
.haolo-panel-hud::after {
  content: "";
  position: absolute;
  inset: -1px;
  border-radius: inherit;
  pointer-events: none;
  --c: var(--hud, var(--neon-veil));
  --l: 8px;
  background:
    linear-gradient(var(--c), var(--c)) top left / var(--l) 1px,
    linear-gradient(var(--c), var(--c)) top left / 1px var(--l),
    linear-gradient(var(--c), var(--c)) top right / var(--l) 1px,
    linear-gradient(var(--c), var(--c)) top right / 1px var(--l),
    linear-gradient(var(--c), var(--c)) bottom left / var(--l) 1px,
    linear-gradient(var(--c), var(--c)) bottom left / 1px var(--l),
    linear-gradient(var(--c), var(--c)) bottom right / var(--l) 1px,
    linear-gradient(var(--c), var(--c)) bottom right / 1px var(--l);
  background-repeat: no-repeat;
}
```

### 2. 用 `color-mix()` 动态派生柔和色调（严禁散落硬编码 rgba）

当卡片/徽标通过局部 `--tone` 区分模块时，背景、边框和强调字全部由 `color-mix()` 派生，自动适配深浅双色：

```css
.badge {
  background: color-mix(in srgb, var(--tone, var(--accent)) 14%, transparent);
  border: 1px solid color-mix(in srgb, var(--tone, var(--accent)) 32%, transparent);
  color: color-mix(in srgb, var(--tone, var(--accent)) 78%, var(--text));
}
```

### 3. 文字可读性与对比度铁律

- **浅色模式防发灰**：白底上禁止使用低对比度的默认 `zinc-400` 做正文或说明。标准阶梯：`#0f172a`（标题）→ `#334155`（正文）→ `#475569`（次要）→ `#64748b`（仅极弱时间戳/占位符）。
- **深色模式防眩光**：实心主按钮使用 `#0284c7 → #1d4ed8` 蓝阶配纯白文字（对比度 > 5.5:1），禁止亮青色底配白字导致字迹糊成一片。
- **表单控件显式样式**：浅色边框不浅于 `rgba(15, 23, 42, 0.14)`，深色输入框用 `--field-bg`（比 `--surface` 更深一档），聚焦态切换 `--accent-ink` 边框。

---

## 三、数据可视化、SVG 与 3D/GLSL 绘制准则

### 1. 纯 CSS 精密圆环与刻度表盘

用 `conic-gradient` + `mask-image: radial-gradient(...)` 绘出零像素锯齿的矢量表盘（不引入重图表库就能做轻量 KPI 环）：

```css
.dial-ring {
  background:
    conic-gradient(from 225deg, var(--accent-2), var(--accent) var(--sweep), transparent var(--sweep)),
    conic-gradient(from 225deg, var(--dial-track) 0 270deg, transparent 270deg);
  mask-image: radial-gradient(circle, transparent 57%, #000 58% 66%, transparent 67%);
}
```

### 2. ECharts 统一接入规范

- **动态取色**：初始化与主题切换时通过 `getComputedStyle(containerEl)` 读取 `--text`、`--text-soft`、`--border-strong`、`--bg-elev`、`--accent`，严禁写死黑字或白底。
- **容器自适应**：必用 `ResizeObserver` 监听图表 DOM 尺寸并调用 `chart.resize()`，组件卸载时必须 `observer.disconnect(); chart.dispose();`。
- **按需加载**：重型 ECharts 页面必须通过 `React.lazy` + `Suspense`（或 Vite `codeSplitting`）拆出独立 chunk，绝不污染首屏包。

### 3. Three.js / WebGL / GLSL 品质红线

- **拒绝低精度粗糙几何**：核心主体使用高分段几何或 GLSL 片元着色器程序化塑形（FBM 噪声星云、衍射星芒、高斯点光、菲涅耳大气）；像素比封顶 `Math.min(window.devicePixelRatio || 1, 2)`，启用 `THREE.ACESFilmicToneMapping`。
- **无硬边羽化红线**：
  - 任意星云面片、光柱、光晕必须在片元着色器或 CSS 中做径向/横向平滑羽化（`1.0 - smoothstep(0.8, 1.0, r)` 或 `mask-image`），彻底杜绝矩形切边。
  - 深色底上的节点圆盘外圈亮度必须高于底层渐变在**最不利 y 坐标处**的亮度（用 WCAG 相对亮度线性化验证）。
- **零重渲染 3D↔DOM 联动**：3D 节点投影到 2D 屏幕坐标时，每帧直写 DOM 节点的 `style.transform = translate3d(x, y, 0)`，**严禁在 `requestAnimationFrame` 里调用 React `setState`**。
- **完整资源清理**：`useEffect` cleanup 必须取消 `rafId`、解绑全部窗口事件、逐个 `dispose()` 所有 Geometry / Material / Texture 与 Renderer。

---

## 四、动效物理与微交互节律

- **统一缓动曲线**：`--ease: cubic-bezier(0.22, 0.61, 0.36, 1)`（快启柔刹，利落不拖沓）。
- **时长分级**：
  - 按钮点击/悬停微反馈：`140ms–180ms`（按压 `active:scale-[0.98]`）
  - 面板、悬浮卡片、抽屉展开：`220ms–260ms`
  - 卡片矩阵入场 stagger：`320ms–380ms`，单项延迟 `min(index, 10) * 28ms`（必须设上限防列表过长时后面卡片等太久）
- **合成层纪律**：动画只驱动 `transform` 与 `opacity`，不动画 `width` / `height` / `top` / `left`。
- **无障碍退化**：全局提供 `@media (prefers-reduced-motion: reduce)` 降级规则，3D 场景自动暂停持续旋转漂移。
