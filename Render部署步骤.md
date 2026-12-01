# Render 免费部署：一步步照着点（约 10 分钟）

目标：把工具放到互联网上，得到一个**永久固定**的网址，像
`https://paper-citation-tool.onrender.com` 这样，发给任何人点开就能用。

> 需要注册两个免费账号：GitHub（放代码）和 Render（跑服务）。
> 都不需要信用卡、不花钱。

---

## 第 1 步：注册 GitHub（已有账号跳过）

1. 打开 https://github.com → 点右上角 **Sign up** → 填邮箱、密码、用户名。
2. 邮箱里点验证链接完成注册。

## 第 2 步：把部署文件传到 GitHub（只做这一次）

1. 登录 GitHub 后，点右上角 **+** → **New repository**。
2. Repository name 填 `paper-citation-tool`，选 **Public**，点 **Create repository**。
3. 在新页面点 **uploading an existing file** 链接。
4. 打开电脑上的文件夹
   `C:\Users\Administrator\WorkBuddy\2026-12-01-08-46-04\citation_tool\deploy`，
   **全选里面的所有文件和 examples 文件夹**，拖进 GitHub 的上传框
   （要拖 deploy 文件夹"里面的东西"，不是 deploy 文件夹本身）。
5. 等文件列表显示 8 项左右（含 examples 文件夹），点 **Commit changes**。

## 第 3 步：注册 Render 并一键部署

1. 打开 https://render.com → **Get Started** → 选 **Sign in with GitHub**
   （用刚注册的 GitHub 账号登录最方便）。
2. 登录后点 **New +** → 选 **Blueprint**。
3. 如果提示连接 GitHub 仓库：点 **Connect GitHub** / **Install Render**，
   在弹出的 GitHub 页面选择 **All repositories**（或只勾 paper-citation-tool）→ 安装。
4. 回到 Render，在仓库列表里选 `paper-citation-tool` → 点 **Connect**。
5. 页面会显示识别到的服务 paper-citation-tool → 点 **Apply**（或 Create）。
6. 等待 3~5 分钟构建（能看见日志滚动）。
7. 构建完成后页面顶部出现你的专属网址，形如
   `https://paper-citation-tool-xxxx.onrender.com` —— **这就是可以发出去的网址**。

## 第 4 步：验证

用手机流量（不连家里 WiFi）打开那个网址：
- 页面显示「论文引用小助手」→ 成功。
- 点「🧪 载入示例论文」→ 能看到 7 个句子 → 一切正常。

---

## 使用须知

1. **免费版 15 分钟没人访问会"休眠"**：下次打开要等 40~60 秒才出来，
   不是坏了，等一下就好。
2. **网址固定不变**，随时可以发新同学。
3. **多人同时用完全独立**（每人一个浏览器窗口一个空间，互不干扰）。
4. 免费版每月 750 小时，个人用绰绰有余。
5. 联网检索用的文献数据库配额按服务器 IP 算，部署后是全新配额。
6. 想更新工具（比如以后加功能）：改好文件后在 GitHub 仓库重新上传覆盖，
   Render 会自动重新部署。

## 遇到问题

- 构建失败：把 Render 页面上的日志（Deploy 页面红色报错部分）发给 AI 助手。
- 页面打不开：确认 Deploy 状态是 Live；休眠状态点页面里的 Manual Deploy 没用，
  直接刷新等一分钟。
