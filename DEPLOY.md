# 把「论文引用小助手」部署到公网（给 AI 助手看的部署说明）

`deploy/` 目录是一个**自包含**的部署包：

```
server.py        多会话版服务器（Cookie sid 区分用户，互不干扰）
core.py          核心逻辑
index.html       前端页面
terms.txt        中英术语对照
examples/        示例论文与文献库
requirements.txt python-docx / jieba / requests / pypdf
render.yaml      Render Blueprint 定义
```

要点：
- 入口 `python server.py`，监听 **PORT 环境变量**（默认 8800），绑定 0.0.0.0（设置了 PORT 时）。
- 健康检查：`GET /api/state` 返回 200 JSON。
- 会话持久化在 `./sessions/<sid>.pkl`，**3 天不活跃自动清理**；容器重启后磁盘数据会丢（免费档均可接受，用户重新上传即可）。
- 无需数据库、无需 Redis，纯标准库 + 上述四个第三方包。
- 出站需要访问 api.semanticscholar.org / api.openalex.org / api.crossref.org / export.arxiv.org（联网检索）。

## 本地验证部署包

```
cd deploy
python server.py            # 浏览器打开 http://localhost:8800
```

多会话验证方法：两个不同的 Cookie 分别调用 /api/paper_text 与 /api/state，
确认互不干扰（已验证通过）。

## 候选平台

| 平台 | 费用 | 国内访问 | 部署方式 |
|---|---|---|---|
| Zeabur | 有免费额度 | 较好 | CLI 从本目录直接部署（无需 Git） |
| Render | 免费（15 分钟闲置会休眠） | 一般 | 需 GitHub 仓库 + Blueprint |
| 腾讯云/阿里云轻量 | 学生机 ¥10~45/月 | 最好 | 任意方式，IP:PORT 直达 |

用户给出对应平台的 API Token / 服务器 SSH 后，可全程自动完成部署。
