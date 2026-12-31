<div align="center">
  <img src="1.jpg" width="96" height="96" alt="HiEQ" style="border-radius:24px">
  <h1>HiEQ · HOME</h1>
  <p><b>个人主页</b> ＋ <b>Dieshot图库</b></p>
  <p>
    <a href="https://hieq-home404.pages.dev/"><b>🌐 在线访问</b></a>
    &nbsp;·&nbsp;
    <a href="CATALOG.md"><b>📚 厂商目录清单</b></a>
    &nbsp;·&nbsp;
    <a href="https://github.com/HiEq"><b>🧑‍💻 我的 GitHub</b></a>
    &nbsp;·&nbsp;
    <a href="https://space.bilibili.com/571650607"><b>📺 我的 Bilibili</b></a>
  </p>
  <p>
    <img alt="Cloudflare Pages" src="https://img.shields.io/badge/Cloudflare%20Pages-Live-brightgreen">
    <img alt="Die Shot" src="https://img.shields.io/badge/Die%20Shot-221%20张-blue">
    <img alt="Vendors" src="https://img.shields.io/badge/厂商-27%20家-orange">
    <img alt="Single file" src="https://img.shields.io/badge/单文件-零依赖-lightgrey">
    <img alt="Live2D" src="https://img.shields.io/badge/Live2D-Cubism%204-pink">
  </p>
</div>

---

## 📖 关于这个站点

| 版块 | 内容 |
| --- | --- |
| 🏠 **首页** | 背景 + 标题与跳转按钮 + Live2D 桌宠 |
| 🔬 **Layout** | **DieShot**：支持搜索与标签筛选 |
| 🖼️ **杂图** | 零散图片墙（滚动墙 / 全部列表两种浏览方式） |
| 🧪 **FPGA** | 开发板工具子页面：SSH 终端（`#/ssh`）、TF 卡文件上传（`#/tf`）、NPU 硬件监测（`#/perfmon`） |

---

## ✨ 功能特性

### 🐱 Live2D 桌宠
- **多模型**：可在编辑模式里一键切换（HEiQ / NULL / Ysh）
- **表情系统**：每个模型各自的表情集，数量不同也能自动适配
- **鼠标拖拽**：编辑模式下直接拖动调整位置，电脑端 / 移动端互不影响
- **大小可调**：50%–180% 滑杆缩放，画布与模型同步重算，放大不糊
- **随机表情**：点按桌宠或每 8 秒随机换取表情
- **贴边折叠**：任何位置、任何尺寸下都能一键藏到屏幕边缘，只留侧边箭头

### 🖼️ Die Shot 图库
- 全文搜索（标题 / 描述 / 标签）＋ 标签侧栏筛选 ＋ 多种排序
- 灯箱浏览（← → 切换、Esc 关闭）、一键下载原图
- **缩略图管线**：720px 缩略图按需懒加载

### 🎛️ 管理模式
- 管理口令解锁后可**上传 / 编辑 / 删除**图片
- 支持拖拽、粘贴截图批量上传，后台逐张生成缩略图
- 改动通过 **Contents API 直接提交仓库**
- 也可离线保存到本机草稿，随时「同步到 GitHub」补交
- 换主页背景、改口令、补齐缩略图、导出 gallery.json

### 🧪 FPGA 工具：SSH 终端 / TF 卡 / NPU 监测
桌面端在顶栏 **FPGA** 下拉菜单进入三个子页面；移动端不额外占用 Dock，进入 **FPGA** 后通过页面顶部标签切换（SSH 终端 / TF 卡 / NPU 监测）。

- **免手动打开本地网页**：线上主站是 HTTPS，浏览器会拦截页面直接访问本机 `127.0.0.1` / `ws://`（混合内容 + Local Network Access）。在线上主站点击 FPGA 任一子页面时，会自动跳转到本机桥页面（同一份 `index.html`）`http://127.0.0.1:8765/#/...`，并带上 `?auto=1` 自动建立 SSH/监测连接。
- **本机桥运行与开机自启**：已配置当前用户登录后自动在后台启动（注册表 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 的 `HiEQSSHBridge` → `wscript.exe` 静默运行 `tools\ssh-bridge\start-ssh-bridge-hidden.vbs`，日志追加到 `%LOCALAPPDATA%\Temp\opencode\bridge.out.log`）。也可以手动启动：
  ```bat
  cd C:\Users\wwwmt\Desktop\html
  node tools\ssh-bridge\server.js
  rem 或双击 tools\ssh-bridge\start-ssh-bridge.bat
  ```
  首次运行依赖：`cd tools\ssh-bridge && npm install`（已安装则忽略）。桥只监听 `127.0.0.1:8765`，并校验 Origin 只允许本机页面访问 SSH 与上传接口。
- **SSH 终端（`#/ssh`，兼容旧 `#/serial`）**：浏览器 → WebSocket → 本机桥 → SSH → 开发板 PTY；默认 `root@192.168.31.132:22`，页面可改地址 / 端口 / 用户 / 密码；本地打包 **xterm.js 5.5.0** ＋ WebGL 渲染器（`vendor/xterm/`，MIT）真彩显示；离开页面自动断开，不自动对时。终端支持自定义背景图片（本机选择，存浏览器 IndexedDB；缩放方式可选保持比例裁剪填满 / 保持比例完整显示 / 原始大小居中 / 平铺，另有独立的不透明度、模糊和水平/垂直位置滑杆；有背景图时自动切到 DOM 渲染保证文字不透明清晰）和配色方案（共 15 套：经典暗色 / 黑白反色 / Solarized 暗色与亮色 / Dracula / Nord / One Dark / Gruvbox 暗色与亮色 / Monokai / Tokyo Night / Catppuccin Mocha 与 Latte / GitHub Dark 与 Light，包含前景色与 16 色 ANSI 调色板；选项菜单使用站内同款 LiquidGlass WebGL 液态玻璃折射效果，而不是普通高斯模糊毛玻璃）。
- **TF 卡文件传输（`#/tf`）**：选择或拖拽电脑文件 → 本机桥流式 POST → SSH/SFTP 写入板子 `/mnt/tf`；支持多文件串行队列、进度/速度、取消、子目录（如 `uploads`）、自动重命名或覆盖同名文件；界面实时显示 TF 卡挂载状态、容量和文件列表。FAT32 单文件上限 4 GB。
- **NPU 监测（`#/perfmon`）**：页面已更名为 **平台监测**，分两部分：
  - **平台实时遥测（公网）**：从 Cloudflare D1 `/api/telemetry` 读取板端定时上报的 NPU2 / VPU1 / HDMA / CPU / 内存 / 温度 / 运行时间，并绘制最近 20 分钟历史曲线；无需本机桥也能看
  - **本机 SSH 实时监测**：通过本机 SSH 桥投放 `npu_perf.py --stream` 获取 0.5s 级实时数据和 60 秒曲线
  - 板端上报脚本在 `tools/telemetry/`，配置说明见 `DEPLOY.md` 的 D1 章节
- **站点流量统计**：整体流量用 Cloudflare Web Analytics；页脚「总访问 / 近 15 分钟访客」由 Pages Function `/api/stats` + D1 计数（不再依赖已失效的 CountAPI）

### 🌗 其它
- 夜间 / 日间双主题（跟随系统，可手动切换）
- 中文 / English 双语即时切换
- 移动端自适应：底部 Dock、刘海安全区、点按高亮优化
- 访问统计：总访问量 / 当前在线人数

---

## 📊 图库一览

| 厂商 | 数量 | 厂商 | 数量 |
| --- | --: | --- | --: |
| Intel | 45 | MediaTek | 6 |
| AMD | 33 | Microsoft | 5 |
| Apple Silicon | 31 | Sony | 5 |
| NVIDIA | 24 | Google | 4 |
| Qualcomm | 21 | Xiaomi | 3 |
| Hisilicon | 15 | IBM | 2 |
| Samsung | 12 | Baikal / MCST-Elbrus | 各 2 |

> 完整清单（含目录路径、体积、跳转锚点）见 **[CATALOG.md](CATALOG.md)**

---

## 🧩 技术栈

| 层 | 选型 |
| --- | --- |
| 页面 | 原生 HTML / CSS / JS |
| Live2D | Cubism 4 Core ＋ PixiJS ＋ pixi-live2d-display |
| 终端 | xterm.js（`vendor/xterm/`）＋ 本机 SSH-over-WebSocket 桥（`tools/ssh-bridge`，Node + ws + ssh2） |
| 字体 | Qualcomm Next（打包在 `fonts/`，Regular / Medium） |
| 部署 | Cloudflare Pages + Pages Functions（后端鉴权，`hieq-home404.pages.dev`） |
| 内容 | GitHub Contents API（管理后台直接写 `gallery.json` 与图片） |

---

## 📁 目录结构

```
index.html              页面本体（HTML + CSS + JS 全部内嵌）
gallery.json            图片清单（标题 / 描述 / 标签 / 图片路径 / 管理口令哈希 / 接口设置）
misc.json               杂图清单（与 Dieshot 完全分开）
CATALOG.md              按厂商分组的目录清单（自动生成，页脚有入口）
1.jpg                   站点图标（favicon / apple-touch-icon）
fonts/                  Qualcomm Next 字体（Regular / Medium）
live2d/                 Live2D 运行库与模型（lib/ ＋ model/）
vendor/xterm/           xterm.js 5.5.0 ＋ fit 插件（FPGA 终端用，MIT）
images/dieshot/         Die Shot 图库（4096px JPEG ＋ 720px 缩略图，按厂商分子目录）
images/misc/            杂图
tools/                  工具脚本：import-dieshot.js / build-catalog.js / verify-ratio.js / ssh-bridge/（本机 SSH 桥）
.nojekyll               让 GitHub Pages 原样输出文件（兼容保留）
```

---

## 🗂️ gallery.json 格式

```jsonc
{
  "version": 1,
  "site": {
    "title": "Layout",
    "brand": "HiEq",
    "avatar": "https://github.com/HiEq.png?size=64",
    "bg": "images/home-bg.jpg"
  },
  "config": {
    "adminHash": "SHA-256",
    "github": { "token": "", "owner": "your-name/your-repo", "branch": "main", "dir": "images/dieshot", "manifest": "gallery.json" }
  },
  "items": [
    {
      "id": "唯一 ID",
      "title": "标题",
      "desc": "描述（可空）",
      "tags": ["标签1", "标签2"],
      "src":  "images/2026-03/xxx.jpg",        // 页面里显示的图片地址（相对路径最佳）
      "thumb": "images/2026-03/xxx.thumb.jpg", // 预览用缩略图（没有则回退到 src）
      "file": "images/2026-03/xxx.jpg",        // 仓库内路径，删除时用
      "name": "xxx.jpg",                       // 下载时的文件名
      "size": 123456,
      "w": 6000, "h": 4000,
      "addedAt": "2026-03-01T00:00:00.000Z"
    }
  ]
}
```

---

## 🛠️ 工具脚本

| 脚本 | 作用 |
| --- | --- |
| `tools/import-dieshot.js` | 导入压缩：原图 → 4096px JPEG q45 ＋ 720px 缩略图，按标签分目录 |
| `tools/build-catalog.js` | 依据 `gallery.json` 生成 `CATALOG.md` 厂商目录 |
| `tools/verify-ratio.js` | 校验缩略图与原图长宽比一致 |

---

## 🙏 图片来源

Die Shot 图片主要来源于 B 站 UP 主：

- [@万扯淡](https://space.bilibili.com/374034429)
- [@硬件趣玩](https://space.bilibili.com/1862917461)

以及其它等作者的公开分享，仅作学习与收藏整理，版权归原作者及厂商所有。

---

<div align="center">
  <sub>Layout 与全部代码由 <a href="https://github.com/HiEq">HiEq</a> 完成 · 如有错误欢迎提 Issue</sub>
</div>
