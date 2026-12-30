<!-- SYNCED COPY: Source of truth is notelab-c/.agents/skills/haolo-ui-layout. Do not edit directly; edit source and run notelab-c/ops/sync-skills.ps1 -->

# 布局反模式排雷与多端验收清单

本手册汇总本项目中真实发生过的高危 UI/布局陷阱，以及每次前端界面改动上线前必须执行的验收步骤。

---

## 一、12 个高频布局与绘制致命坑（严禁再犯）

| # | 症状 / 反模式 | 根因 | 唯一标准解法 |
|---|---|---|---|
| 1 | Grid / Flex 子元素被长文本或代码块撑爆横向溢出 | Grid 轨道默认 `minmax(auto, 1fr)`、Flex 子项默认 `min-width: auto` | 轨道写 `minmax(0, 1fr)`；所有可能包含截断文本、表格或图表的 Flex/Grid 子项必加 `min-width: 0` |
| 2 | 嵌套 Flex 容器里的内容区滚不动，把整页撑长 | Flex 纵向子项默认 `min-height: auto` | 从根壳到滚动容器的每一层 Flex 子容器都加 `min-height: 0` |
| 3 | 点面板底部按钮时顶栏莫名被向上切掉 10px | `overflow: hidden` 仍是可编程滚动容器，浏览器为把焦点滚入视口会偷滚外壳 | 非滚动外壳一律改用 **`overflow: clip`** |
| 4 | 移动端打开全屏应用，底部操作栏被 Safari/微信地址栏遮挡 | `100vh` 按地址栏收起后的最大高度算 | 先写 `height: 100vh;`，再写独立 `@supports (height: 100dvh) { height: 100dvh; }`（防压缩器误删回退） |
| 5 | 滚轮在侧栏/弹窗滚到底后把背后主页面一起带滚 | 滚动链穿透 | 独立滚动容器统一加 `overscroll-behavior: contain;` |
| 6 | 切换内容长度不同的 Tab 时整页左右抖动 8px | 纵向滚动条出现与消失改变视口宽度 | 滚动容器或 `html` 声明 `scrollbar-gutter: stable;` |
| 7 | 侧栏点击菜单项后，整个左侧菜单瞬间滚回顶部 | 路由切换导致侧栏组件重挂载或被父级状态重置 | 保持侧栏位于持久外层 Shell；切勿用变化的 `key` 包裹侧栏 |
| 8 | CSS 模块按钮样式莫名失效，背景与内边距全没了 | 全局重置写了 `.root button` `(0,1,1)` 压过了模块类 `.btn` `(0,1,0)` | 局部外壳基础重置必须包进 **`:where(.root) button`**，把特异度压到 `(0,0,1)` |
| 9 | 卡片里放了讨论/快捷按钮，结果 DOM 结构错乱、点击失效 | 整卡是 `<a>`，内部又嵌套了另一个 `<a>`（非法 HTML） | 用外层 `<div className="cardWrap">` 包裹，整卡 `<a>` 与右下角快捷按钮作为**兄弟节点**定位 |
| 10 | 拖拽 3D 星球/画布时把满屏文字蓝底选中 | 拖拽期间未屏蔽文本选择与触控手势 | 画布与外层 Shell 设 `user-select: none`；拖拽开始给 `body` 加 `dragging` 类，结束移除；画布加 `touch-action: none` |
| 11 | Tailwind v4 写的类名构建后无样式（静默丢失） | ① `apps/*` / `packages/*` 不在自动扫描路径内；② 漏写 `@custom-variant dark` | 每个 Tailwind v4 入口 CSS 显式声明 `@source` 扫描范围与 `@custom-variant dark (&:where([data-theme=dark], ...))` |
| 12 | `apps/*` 子应用里写了 `import ... from "@/..."` | ArchGuard 将 `@/` 映射到根 `notelab-c/src/`，触发 `no-app-to-src` 构建门禁报错 | `apps/*` 内部**一律使用相对路径** `./`、`../`，不配置也不使用 `@/` |

---

## 二、上线前 UI 与布局验收清单（必查）

每次新建或重构页面后，按顺序完成以下核验：

### 1. 四档视口布局核验
- [ ] **宽屏桌面（`1440 × 900`）**：内容区充分铺满无多余留白黑边，Bento / 多栏网格比例协调，无单行过长文字（正文 ≤ 75ch）。
- [ ] **标准笔记本（`1280 × 720`）**：首屏核心功能与主行动按钮（CTA）可见，顶栏不折行、不挤压。
- [ ] **平板临界（`768 × 1024`）**：侧栏平滑收起为抽屉，工具双栏不互相挤压成窄条。
- [ ] **手机竖屏（`390 × 844`）**：**0 横向滚动条**，触控热区 ≥ `36px × 36px`，底部安全区不遮挡主按钮。

### 2. 双主题与状态完整性核验
- [ ] **深色模式（默认）**：文字、边框、输入槽、禁用按钮、图表坐标轴与 Tooltip 全部清晰可读，无硬编码白底刺眼块。
- [ ] **浅色模式（`data-theme="light"`）**：无淡灰字发虚、无白字落白底、无阴影脏黑；切换后刷新页面无首帧闪烁。
- [ ] **完整状态覆盖**：加载骨架屏 / 空态引导 / 报错重试态 / 禁用态均已设计，不留裸空白。
- [ ] **品牌一致性**：页面 `<title>`、Logo、页脚、空态与提示文案均为 **Haolo Space**，无旧 `NoteLab` 文本残留。

### 3. 架构与跨站链路核验
- [ ] 对应工作区 `tsc --noEmit` 0 报错。
- [ ] 运行 `node notelab-c/archguard/src/index.js` 通过（`error 0`）。
- [ ] 跨子应用链接（`/`、`/tools`、`/learn`、`/community`、`/h5`、`/games`、`/ailab/`、`/blog`、`/dashboard`、`/admin`）均使用原生 `<a>` 硬跳转。
- [ ] 复杂视觉改动优先用浏览器实看或无头 Chrome 截图复核（截图产物只落工作区 `.agent/tmp/`，严禁进 Git 仓库）：

```powershell
# 示例：用系统 Chrome 无头截图做宽屏与窄屏双视口目视验收（产物落 .agent/tmp/shots/）
& "C:\Program Files\Google\Chrome\Application\chrome.exe" --headless=new --disable-gpu `
  --hide-scrollbars --window-size=1440,900 --virtual-time-budget=3000 `
  --user-data-dir="E:\code\NoteLab\.agent\tmp\cdp-profile" `
  --screenshot="E:\code\NoteLab\.agent\tmp\shots\verify-desktop.png" "https://haolo.cloud/..."
```
