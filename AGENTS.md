# AGENTS.md

本仓库的项目说明，与代码保持一致，以此为准（README.md 已过时）。

## 项目简介

反向代理路由门户：登录门 + 用户/路由管理 + 活跃记录 + 机器监控。Flask 后端 + 原生 JS SPA，SQLite 存储。监听 0.0.0.0:80，是所有上游服务（只绑 127.0.0.1）的唯一公网入口；本机 Caddy 收 HTTPS :443 反代到本服务。

代码在本机（联想 M720Q）维护；部署在上海阿里云（sh.ui-chan.cn）和香港（ui-chan.cn）。本机只有代码——venv、config.toml、data/、logs/ 只存在于部署机。

## 启动与运行（在部署机上执行）

```bash
# 直接运行（项目内 venv；默认读 /home/wyw/homepage/config.toml；--debug 开调试；--host/--port 覆盖配置）
/home/wyw/homepage/venv/bin/python web/app.py

# systemd
systemctl restart homepage && journalctl -u homepage -f

# 日志
tail -f /var/log/homepage-web.log   # systemd 重定向的 stdout/stderr
tail -f web/logs/web.log            # logger.py 结构化日志（每日滚动，留 14 天）
tail -f logs/auth.log               # 登录失败记录，fail2ban 读它
```

依赖（需 Python 3.11+，代码用了 tomllib；无 requirements.txt）：`pip install flask flask-sock requests websocket-client`

## 架构

```
web/app.py      Flask 入口：登录/鉴权、管理 API、HTTP/WS 反向代理、监控采样
web/db.py       SQLite schema 与读写（无 ORM）
web/logger.py   单例 logger；ERROR 及以上经集群内网上报告警，地址可用 OPC_ALERT_URL 覆盖
web/templates/  login.html、index.html（SPA）、forbidden/notfound/upstream_error.html
web/static/     app.js（全部前端逻辑）、style.css、PWA 资源
config.toml     启动配置（配置项见 config.toml.example），已 gitignore
data/homepage.db  SQLite，首次启动自动建库种数据
deploy/         homepage 的 systemd 单元与 fail2ban 配置；也存放接入本门户的其他服务单元
doc/add-site.md 接入新服务的操作文档（代理模式选择、curl 示例、权限分配、排障）
```

### 关键设计点

- **路由分发**：URL 为 `/<machine>/<key>/<rest>` 两级结构，catch-all 取前两段按 (machine, key) 查 routes 表（唯一约束同），每次请求实时查库，路由改动即时生效。查不到 404，无权限渲染 forbidden.html 返回 403。
- **机器 slug**：固定在 machines 表，种子清单见 db.py `DEFAULT_MACHINES`（INSERT OR IGNORE 只补缺失）。没有机器管理 API——新增机器改 `DEFAULT_MACHINES` 或直接 INSERT 进库。doc/add-site.md 里的机器清单已过时，以 db.py 为准。
- **strip_prefix**：普通路由原路径透传（上游应用挂在 `/<machine>/<key>` 前缀下）；`strip_prefix=1` 剥掉两段前缀再转发，用于 code-server 等根路径服务。选模式见 doc/add-site.md。
- **身份头注入（auth proxy）**：转发前剥掉客户端带来的 `X-Forwarded-User` / `X-Forwarded-User-Id` / `X-Forwarded-Admin` / `X-Memory-Actor-*`（防伪造），再注入当前登录用户的真实值。上游只监听内网、唯一入口是本门户，可直接信任这些头，无需自建登录。ai-memory 路由还可在 `[memory_actor_proxy."<machine>/<key>"]` 配置 `bearer_token_file` 与 `issuer`，Homepage 会覆盖 `Authorization` 并注入 `X-Memory-Actor-Issuer/Sub/User`，实现 Trusted Proxy Identity；ai-memory 的 `root_issuer` 与 `root_subject=<Homepage用户名>` 决定 root 映射。
- **真实客户端 IP**：只对回环对端（本机 Caddy）信任 `X-Forwarded-For` 首段，其余用对端 IP——盲目信任 XFF 会让攻击者伪造 IP 绕过 fail2ban。
- **HTTP 反代**：响应流式逐块转发（64KB 原始字节流，连接 5s / 单次读 300s 超时，保留 Range 的 206/Content-Range 语义）。转发前强制 `Accept-Encoding: gzip`，上游的 gzip 字节连同 Content-Encoding/Content-Length 原样透传给浏览器。上游 3xx 不透传 Content-Length（改由 Werkzeug chunked），指向内网地址的 Location 改写成相对路径。流式只针对响应——请求体一次性读入内存，大文件上传会先进内存。
- **WebSocket 反代**：flask-sock 接浏览器，websocket-client 连上游，双向 pump 保留 text/binary 帧型，透传客户端子协议（兼容 ttyd 的 `tty`），与 HTTP 同前缀共存。同样注入身份头，但不记活跃记录。
- **活跃记录**：记录首页 `/` 和 HTTP 代理流量（WS 不记），过滤 `/api/`、`/static/` 前缀、静态资源后缀及 `/login`、`/logout`、`/health`、`/favicon.ico`，只存路径前两段。username+path+ip+method 四元组相同且距最新一条 start_ts ≤60 秒则合并（累加 count、推进 end_ts），单条最长只覆盖 60 秒。封顶 10 万条，超出删最旧。
- **卡片点击排序**：首页按近 72 小时点击数降序，相同按 `routes.sort_order`。点击只统计前端点卡片动作（`POST /api/track-click`，仅接受当前用户可见的 key）。记录按 username 分桶存纯内存（`_CLICKS`），刻意不落库，重启清零。
- **会话时长**：存 settings 表（默认 30 天，取值 1~3650 天），`/api/settings` 改后立即生效，无需重启。
- **机器监控**：守护线程每 10 秒直接读 `/proc/stat`、`/proc/meminfo`、`statvfs('/')`（刻意不依赖 psutil）写 metrics 表，保留 7 天。`/api/metrics?window=...`（1m~7d，见 `METRICS_WINDOWS`）按桶取均值降采样到 ≤400 点，仅 admin 可见。debug 模式靠 `WERKZEUG_RUN_MAIN` 判重避免重载子进程双采。
- **admin 密码**：以 config.toml 的 `admin_initial_password` 为唯一来源，每次启动 `init_db` 同步覆盖到库；admin 通过 UI/API 改密会被拒绝（403），改 config.toml 后重启生效。
- **管理约束**：用户名限 `[A-Za-z0-9_.-]{2,32}`；路由 key 限 `[A-Za-z0-9_-]{1,40}` 且避开 db.py `RESERVED_ROUTE_KEYS`，port 1~65535；非 admin 密码须超 8 位且含大小写、数字、特殊符号（改密需验旧密码）；admin 不可创建/删除/分配路由；编辑路由（PUT）不可改 key，machine 可改。
- **/health**：无需登录返回 "ok"，供探活用。

### SQLite 表

users / machines（slug 主键）/ routes（UNIQUE(machine, key)）/ user_routes / settings / active_log / metrics。授权按服务 key：授予某 key 即授予它在所有机器上的路由行；admin 恒有全部路由，不走 user_routes 表。旧库迁移幂等，逻辑见 db.py `init_db`（含 `HOST_TO_MACHINE` 回填与 active_log 重建）。

## fail2ban

```bash
deploy/homepage-auth.conf  → /etc/fail2ban/filter.d/
deploy/homepage-jail.local → /etc/fail2ban/jail.d/homepage.local
systemctl restart fail2ban
```

规则：1 小时内登录失败 5 次 → 封该 IP 的 443 端口（TCP+UDP，iptables-multiport）24 小时。config.toml 的 `paths.auth_log` 必须与 jail 的 logpath（`/home/wyw/homepage/logs/auth.log`）一致，否则 fail2ban 读不到日志。

## 注意事项

- `config.toml.example` 里的 `/root/...` 路径与「首次启动据此创建 admin 账号」注释均已过时：实际部署在 `/home/wyw/homepage`，admin 密码每次启动都同步。以 web/app.py 的 `DEFAULT_CONFIG` 和 deploy/homepage.service 为准。
- 上游服务绑 `127.0.0.1`；直接对公网监听会绕过登录门。
- `routes_repo/` 是未接入的半成品，没有任何加载器引用它；app.py 末尾的 `sys.modules["app"]` 别名为其动态加载预留，保留即可（无副作用）。

## 操作文档

接入新服务：优先用项目技能 `add-site-to-homepage`（`.claude/skills/`）；详细步骤见 [doc/add-site.md](doc/add-site.md)。

## 验证方式

无测试套件、无 lint。改动后用 `--debug` 模式跑起来，curl 验证路由/API（登录接口 JSON 和表单提交都接受），观察 `journalctl -u homepage -f` 与 `web/logs/web.log`。
