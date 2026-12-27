# 小雅全能助手 (Personal Secretary)

个人多模态 AI 秘书 / 知识库：自动记录、归类文字、语音、图片、灵感。

**当前版本：v0.9.39**（51 个版本记录，见 `CHANGELOG.md`）

## 功能

- **今日日报**（首页）：今日提醒 + 天气（城市 / 当前温度 / 温度区间 / 农历 / 当天节气节日）+ 行情（上证 / 恒生 / 黄金 / 白银）+ 热点新闻（21 个类目可选）+ NAS 状态 + 项目进度 + AI 洞察 + AI 复盘
- **多模态捕获**：文字 / 语音（真录音 + 实时转文字）/ 照片，一键录入
- **AI 自动归类**：自动判断内容归入 随想 / 记账 / 工地项目 等分类，高置信度自动落盘
- **待办提醒**：优先级（紧急 / 普通 / 稍后）+ 重复任务（每天 / 每周 / 每月，完成时自动排下一次）+ 到点推送（企业微信 / Server酱 / Bark / Webhook）
- **记账**：收支汇总、按月统计、纯 CSS 柱状图
- **项目管理**：进度、照片墙、往来账
- **定位**：照片 EXIF GPS + 设备定位 → 反查中文地址
- **PWA**：手机可添加到桌面
- **Cloudflare 隧道**：内网穿透公网可达

## 快速开始

### 冒烟测试（每次改完必跑）

```bash
python3 smoke_test.py                 # 默认打 127.0.0.1:18765
python3 smoke_test.py http://host:port
```

31 项检查：服务存活、认证、安全响应头、gzip、静态资源、核心接口、待办增删改闭环、简报数据、首页区块。
退出码 0 = 全过，1 = 有失败项。

### 部署

Docker 容器运行，宿主机挂载：

```
/vol1/1000/personal-secretary/server.py -> /app/server.py
/vol1/1000/personal-secretary/data      -> /data
/vol1/1000/personal-secretary/web       -> /web
```

环境变量：
- `SECRETARY_TOKEN` — API 认证 Token
- `AI_API_KEY` — sensenova API Key
- `PORT` — 监听端口（默认 8080）

### 发版流程

```bash
# 改完代码 → 跑冒烟 → 升版本号（server.py 三处）+ CHANGELOG + tag
python3 smoke_test.py
git add -A && git commit -m "..." && git tag -a v0.9.40 -m "..." && git push origin master --tags
docker restart personal-secretary-api
curl -s http://127.0.0.1:18765/api/health -H "Authorization: Bearer $TOKEN"   # 确认版本号
```

## 安全

- Bearer Token 认证（`hmac.compare_digest` 恒时比较）
- 登录失败限流：同 IP 连续失败 5 次 → 锁 60 秒（认证成功即清零）
- 安全响应头：CSP / X-Content-Type-Options / X-Frame-Options / Referrer-Policy / Permissions-Policy
- CORS 白名单
- 静态资源路径穿越防护（`resolve().is_relative_to()`）

## 性能

- 文本响应按需 gzip（首页 371KB → 85KB）
- 行情 / 天气 / 新闻多源容灾 + 缓存
- 新闻并发抓取（8 线程）+ 每类目各取前 15 条

## 技术栈

Python 3 (stdlib HTTPServer) + 原生 HTML/JS (PWA) + sensenova API + Cloudflare Tunnel
无第三方框架依赖（农历用 `cnlunar`，装在 `data/vendor` 挂载目录）

## 目录

```
server.py          后端（~3100 行）
web/index.html     前端单页（~7300 行）
web/sw.js          Service Worker
smoke_test.py      冒烟测试（31 项）
CHANGELOG.md       51 个版本记录
data/              数据目录（挂载）
  inbox/ projects/ accounting/ ideas/ logs/
  vendor/          cnlunar（农历库）
```
