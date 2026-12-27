# URP 教务助手

基于 Flask、原生 JavaScript 和 HTML/CSS 的教务辅助工具，提供教务账号绑定、课表、成绩、考试、评教、管理员后台，以及可选的微信小程序、实验报告提交和会员支付功能。网页端无需 Node.js 或前端构建步骤。

> **适用范围：面向所有采用 URP 系列教务系统的高校，原则上可通过适配用于各校部署。** 不同学校的 URP 版本、登录认证、验证码、接口路径和页面结构可能不同，部署时需要核对并调整相应配置或解析代码。当前仓库包含学校专用的 VPN、实验站和客户端配置，各校兼容性以实际联调结果为准。

## 1. 部署前准备

- 一台能访问目标学校教务系统的服务器；仅校园网可访问的教务系统，需要先接入学校允许的校园网络或 VPN。
- Python 环境：建议优先使用 Python 3.10 或 3.11。依赖含固定版本的 NumPy、ONNX Runtime 和验证码识别组件，安装前确认目标 Python 版本与系统架构有对应安装包。
- 默认使用 SQLite，无需额外安装数据库；也可在后台配置 MySQL/MariaDB。
- 正式部署准备域名与有效 HTTPS 证书。以下生产示例使用 Linux、systemd、Gunicorn 和 Nginx。

所有启动命令均在包含 `app.py` 的仓库根目录执行。运行数据使用相对路径，工作目录错误会导致读取另一份配置或创建另一份数据库。

## 2. 获取代码与安装依赖

以 Ubuntu 22.04 为例，可先安装 Python 虚拟环境工具、Git、Nginx 和 ONNX Runtime 常用的系统运行库；其他发行版按包管理器调整：

```bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip git nginx libgomp1
```

```bash
git clone https://github.com/dygzn/ZJ_urp_helper_server.git
cd ZJ_urp_helper_server
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Windows 可使用 `py -3 -m venv .venv` 创建虚拟环境，并在 PowerShell 中运行 `.\.venv\Scripts\Activate.ps1`。后续生产部署示例面向 Linux。

## 3. 配置环境变量

| 变量 | 要求与用途 |
| --- | --- |
| `SECRET_KEY` | 生产启动必填；Flask 会话签名密钥，独立生成并固定保存。 |
| `ADMIN_KEY` | 生产启动必填，保留独立的管理员密钥登录。 |
| `ADMIN_USERNAME` | 可选。允许一个教务账号免密进入后台，按学号精确匹配。未设置时读取本机 `data/admin_username`，显式设为空字符串可关闭免密。 |
| `MERCHANT_NUM` | 生产启动必填；当前支付服务商的真实商户号。 |
| `PAY_SECRET_KEY` | 生产启动必填；与支付平台一致的签名密钥。 |
| `URP_CREDENTIAL_KEY` | 保存教务账号所需的 Fernet 加密密钥，应在首次启动前配置。 |
| `URP_PROBE_USERNAME` / `URP_PROBE_PASSWORD` | 可选。学校授权的专用测试账号和密码，用于自动检查和恢复直连线路。 |
| `URP_PROBE_ALLOW_HTTP` | 默认关闭。仅在学校明确允许并确认服务器位于可信网络后设为 `1`，允许服务器专用账号测试 HTTP 线路。 |
| `FLASK_DEBUG` | 生产设置为 `0`；本机开发可设为 `1`。 |
| `HOST` / `PORT` | 直接运行 `python app.py` 时的监听地址与端口，非调试模式默认 `0.0.0.0:5050`。Gunicorn 使用自身的监听参数。 |

分别执行两次以下命令，生成不同的 `SECRET_KEY` 和 `ADMIN_KEY`：

```bash
python -c 'import secrets; print(secrets.token_hex(32))'
```

生成 `URP_CREDENTIAL_KEY`：

```bash
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

在仓库根目录创建 `.env`，填入实际配置。以下尖括号内容均为待替换占位值：

```dotenv
FLASK_DEBUG=0
HOST=127.0.0.1
PORT=5050
SECRET_KEY=<独立生成的随机签名密钥>
ADMIN_KEY=<独立生成的管理员密钥>
MERCHANT_NUM=<支付平台商户号>
PAY_SECRET_KEY=<支付平台签名密钥>
URP_CREDENTIAL_KEY=<生成的Fernet密钥>
```

环境文件每行使用 `变量名=值`，不要加 `export`。上面生成的十六进制与 Fernet 密钥可直接填写；包含空格等特殊字符的自定义值需使用引号。

**应用不会自动读取 `.env`。** Linux/macOS 下手动启动时，在当前终端加载：

```bash
chmod 600 .env
set -a
source .env
set +a
```

仅加载自己维护的可信环境文件。systemd 部署时使用下文的 `EnvironmentFile` 注入变量；终端中的变量不会自动传给系统服务。

当前生产启动会校验前四项变量，关闭前端会员入口也不会跳过支付配置校验。尚未接入支付时，可用 `FLASK_DEBUG=1` 在本机进行开发联调；不要用虚构商户配置作为正式支付部署方案。

保管并备份加密密钥。更换或丢失 `URP_CREDENTIAL_KEY` 会导致已有加密密码无法解密；多个实例应使用相同的密钥。

## 4. 设置学校教务地址

首次部署时创建 `data/config.json`。目录不存在时先运行 `mkdir -p data`；已有配置请合并修改，避免覆盖后台设置。

```json
{
  "urp_routing": {
    "transport": "zerotier",
    "direct_urls": [
      {"url": "http://192.168.16.207:9001/", "enabled": true},
      {"url": "http://192.168.16.207:9002/", "enabled": true},
      {"url": "http://192.168.16.207:9003/", "enabled": true},
      {"url": "http://192.168.16.207:9004/", "enabled": true}
    ]
  },
  "server_url": "https://urp-helper.example.com",
  "semester_start": "2026-09-01",
  "grades_require_member": false,
  "member_page_enabled": false,
  "database": {
    "type": "sqlite",
    "sqlite_path": "data/urp_helper.db"
  }
}
```

- 将教务域名替换为学校实际地址，保留真实的应用路径；不要填写账号登录后的功能页面地址。
- 将 `server_url` 改为本服务的公网 HTTPS 根地址，支付通知与返回地址会使用它。
- `semester_start` 是示例日期，请按目标学校校历修改。
- 在后台「系统配置 → 教务登录线路」维护教务地址和线路。连接方式由 `transport` 指定，可用值为 `zerotier`、`v5vpn` 和 `auto`。原有 `urp_urls` 仅用于兼容未配置 `urp_routing` 的部署。
- 新登录按当前并发数和近一分钟的尝试量选择线路。登录成功后，实时教务操作继续沿用对应来源的 Cookie。主动登录共用 3 秒期限，提交前连接失败可换线，提交后不会向其他线路重复发送表单。只有当前模式下所有启用线路都在本次尝试中确认不可用或仍处于故障冷却期，才校验已保存的账号密码。
- 同一台服务器的 worker 默认共享 `data/urp_routing.db`。可通过 `URP_ROUTING_DB_PATH` 指定同机共享的 SQLite 文件。线路使用记录滚动保留两天，统计不保存学号、密码或 Cookie。多台独立服务器上的统计和分配各自计算。
- 上例关闭成绩会员限制并隐藏会员入口，仍需满足生产启动的环境变量要求。

### 适配其他学校的 URP

| 检查位置 | 按学校核对的内容 |
| --- | --- |
| `data/config.json` | 教务系统根地址、可用入口、开学日期与服务公网地址。 |
| `urp/login.py` | 登录表单、验证码、认证跳转、登录状态识别。 |
| `urp/query.py`、`urp/schedule_legacy.py` | 成绩、课表、考试和评教的请求路径、字段及 HTML 解析。 |
| `services/urp_service.py` | 查询流程、学期参数、缓存与业务数据整理。 |
| `services/lab_service.py` | 实验站地址、登录和上传流程；该模块属于独立学校系统，需要单独适配。 |
| `templates/`、`static/`、`miniprogram/` | 学校名称、品牌素材、课程作息、二维码及客户端 API 地址等。 |

### 通过后台切换教务连接

在“系统配置 → 教务登录线路”选择模式并保存。新请求使用保存后的模式，进行中的请求保留原设置。

- ZeroTier 直连沿用服务器已有的校园网路由。
- V5VPN 客户端将启用的校园地址映射至本机受限 Unix 套接字，保存前检查对应端口健康状况。离线时不会回退直连。
- 自动模式优先尝试直连。V5VPN 对应端口可用时，直连建连最多等待 0.8 秒。仅在连接失败且尚未发送请求时走备用线路，同一登录会话后续新连接优先沿用已切换的线路。

服务运行与升级见 [V5VPN 部署说明](deploy/urp-v5vpn/README.md)。

### 直连线路自动健康检查

按本文 systemd 示例部署时，在 `/etc/urp-helper.env` 配置专用账号后执行 `sudo systemctl restart urp-helper`。手动启动时，在项目根目录的 `.env` 中配置，按第 3 节重新加载环境并重启应用。

手动恢复时，进入后台「系统配置 → 线路使用情况」，在已隔离的直连线路下点击「验证并恢复」。可自动探测时直接使用服务器上的专用账号。否则请通过 HTTPS 打开后台，核对目标地址，填写仅用于本次验证的专用账号。若目标使用明文 HTTP，还需确认学校授权和网络环境。该确认只对本次填写的账号有效，不会更改服务器的 HTTP 策略。临时账号和密码不会写入配置、线路库或用户资料。后台手动恢复不受探测间隔和账号拒登暂停时间限制。已有探测正在执行时，等它结束即可立即重试。

- 直连线路默认使用健康状态分流。教务登录成功即视为线路可用，不额外请求考试成绩页面。学期列表缺失或解析失败不影响线路状态。登录或实时查询遇到连接超时、断开或网关错误时仍会隔离线路。密码错误、验证码失败不会被视为线路故障。隔离后由专用账号重新登录成功即可恢复。后台停用优先，探测不改变开关。
- 在受保护的服务器环境设置学校授权的专用账号 `URP_PROBE_USERNAME` 和 `URP_PROBE_PASSWORD` 后，应用会逐条自动测试启用的直连线路。每条线路间隔至少约 5 分钟，同机所有 Gunicorn 进程共享 `URP_ROUTING_DB_PATH` 的探测锁，自动和命令行探测距上次验证至少间隔 60 秒。专用账号登录成功后不保存 Cookie。若服务器测试账号被拒绝，自动和命令行探测暂停 15 分钟。可自动探测的线路若连续 15 分钟没有成功证据，将显示待验证并暂不参与新登录。
- 未配置或不能用于特定线路时，不会自动发出专用登录请求。没有已验证的线路时，只对**从未判为故障且无法自动探测**的线路使用正常登录结果建立初始状态，不会用用户登录探测已隔离线路。已配置且可自动探测的线路会先等测试成功。全部已明确故障才允许原有离线回退。
- HTTPS 会校验证书。若要用服务器环境中的账号测试 HTTP 线路，必须先确认服务运行在学校批准的可信网络、学校允许用明文 HTTP 测试该专用账号，再显式配置 `URP_PROBE_ALLOW_HTTP=1`。不要把凭据写进命令行、仓库或聊天。此流程不改变连接模式。
- 运维也可在部署机用与 Gunicorn 相同的工作目录、环境和数据库运行 `python -m services.urp_route_probe '后台配置的完整直连 URL'` 立即申请检查，仍受同机频率限制。

## 5. 首次启动与验证

加载环境变量并配置教务地址后运行：

```bash
python app.py
```

访问用户端 `http://127.0.0.1:5050/` 和后台 `http://127.0.0.1:5050/admin`，后台仍可用 `ADMIN_KEY` 登录。脚本调用管理员接口时通过 `X-Admin-Key` 请求头传递密钥。

### 使用网页教务账号进入后台

在服务器设置 `ADMIN_USERNAME`，或将管理员学号单独写入 `data/admin_username`（本地文件，不随 Git 发布）。修改后重启所有进程。未配置时仅支持密钥登录。该账号具有全部后台权限，只在可信设备上使用长期登录。

首次启用时，服务器为该账号已有的网页设备绑定和有效临时登录保存一次性摘要（`admin_login_upgrades` 表）。在原浏览器使用 HTTPS，点击首页“更多”中的“管理后台”（平板在侧栏），或直接打开 `/admin`，即可自动领取凭证，无需解绑或重新登录。升级不更改原有绑定及临时登录期限。每份旧登录仅可领取一次，领取前请妥善保管设备标识。旧版 IP/UA 指纹和非网页 UUID 的设备无法自动领取，仍可用管理员密钥登录。

启用后的新登录在首页在线验证成功时签发管理凭证。离线登录不会签发。后台业务请求同时核对当前设备、账号绑定或临时会话以及服务端签发的专用 Cookie。临时凭证随本次登录到期，长期凭证最多有效 365 天。解绑、换号或重新登录都会使本次凭证失效。后台的“返回首页”保留主账号登录，要撤销本机免密权限请在首页退出或解绑。

程序会尝试初始化数据库和执行迁移。若日志出现数据库初始化失败，应先解决配置或权限问题；首页能够打开不代表数据库与教务登录已经正常。

首次联调依次确认：后台配置可读写、本人教务账号可绑定、课表/成绩/考试可查询，再验证评教、实验、支付等所需功能。部分 URP 页面差异需要真实账号与学校网络环境才能验证。

`python app.py` 用于首次验证和本机开发；生产使用 WSGI 服务。开发调试会强制监听本机地址。[Flask 部署说明](https://flask.palletsprojects.com/en/stable/deploying/)

## 6. Linux 生产运行：systemd + Gunicorn

下例约定代码已按前述步骤放在 `/opt/urp-helper`，虚拟环境为 `/opt/urp-helper/.venv`。若使用其他目录，请同步修改服务文件中的两处路径。

在虚拟环境中额外安装 Gunicorn，它不包含在当前 `requirements.txt` 中：

```bash
python -m pip install gunicorn
```

创建专用运行用户，并将项目交给该用户管理。已有服务账号时替换为实际账号：

```bash
sudo useradd --system --home-dir /opt/urp-helper --shell /usr/sbin/nologin urp-helper
sudo chown -R urp-helper:urp-helper /opt/urp-helper
sudo install -o root -g root -m 600 .env /etc/urp-helper.env
```

创建 `/etc/systemd/system/urp-helper.service`：

```ini
[Unit]
Description=URP Helper
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=urp-helper
Group=urp-helper
WorkingDirectory=/opt/urp-helper
EnvironmentFile=/etc/urp-helper.env
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/urp-helper/.venv/bin/gunicorn --config /opt/urp-helper/gunicorn.conf.py --workers 1 --worker-class gthread --threads 8 --bind 127.0.0.1:5050 --timeout 120 --access-logfile - --error-logfile - app:app
Restart=on-failure
RestartSec=5
UMask=0077

[Install]
WantedBy=multi-user.target
```

先使用一个 worker：实验站会话等状态仍保存在进程内，直接增加 worker 可能使连续操作落到不同进程而丢失上下文。扩容前应先解决这些状态的共享问题；仅将业务数据库切换到 MySQL 不会共享全部运行状态。

启动并查看日志：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now urp-helper
sudo systemctl status urp-helper
sudo journalctl -u urp-helper -n 100 --no-pager
```

修改环境变量后，更新 `/etc/urp-helper.env` 并运行 `sudo systemctl restart urp-helper`。Gunicorn 的地址和端口由 `--bind` 控制。[Flask 的 Gunicorn 配置说明](https://flask.palletsprojects.com/en/stable/deploying/gunicorn/)

## 7. Nginx 反向代理与 HTTPS

在 Nginx 已加载的站点配置中添加以下服务，将域名替换为自己的域名：

```nginx
server {
    listen 80;
    server_name urp-helper.example.com;

    client_max_body_size 25m;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 150s;
    proxy_buffering off;

    location = /api/lab/upload {
        client_max_body_size 41m;
        proxy_pass http://127.0.0.1:5050;
    }

    location / {
        proxy_pass http://127.0.0.1:5050;
    }
}
```

```bash
sudo nginx -t
sudo systemctl reload nginx
```

网页 `/api/lab/upload` 的 `41m` 限额容纳各 20 MB 的报告和附件及 multipart 表单开销。

启用聊天室或成绩邮件提醒前，在 Nginx 的 `http` 层定义访问日志规则，并在该站点的 `server` 中使用 `access_log /var/log/nginx/urp-access.log urp if=$urp_log_access;`。成功轮询不写访问日志，管理员聊天室请求的查询参数和解禁路径中的学号会被过滤。退订链接是持有者凭据，退订路径不得记录查询参数或 Referer。Gunicorn 和开发服务器会过滤退订参数。检查上游代理和运维采集器也使用脱敏规则，并移除重复的默认访问日志。

```nginx
map "$request_method:$uri:$status" $urp_log_access {
    ~^GET:/api/chat/(messages|unread):2[0-9][0-9]$ 0;
    default 1;
}

map $uri $urp_log_uri {
    ~^/api/grade-alerts/unsubscribe/?$ /api/grade-alerts/unsubscribe;
    ~^/api/admin/chat/mutes/ /api/admin/chat/mutes/hidden;
    ~^/api/admin/chat/ $uri;
    default $request_uri;
}

log_format urp '$remote_addr [$time_local] "$request_method $urp_log_uri $server_protocol" '
               '$status $body_bytes_sent $request_time';
```

这是初始 HTTP 代理配置。正式向用户开放前，通过服务器面板或证书工具配置有效 HTTPS 证书，并将 HTTP 跳转到 HTTPS。应用只监听本机 `5050`，外部流量由 Nginx 的 `80/443` 端口进入。不要将整个项目目录配置为静态站点根目录。

默认登录限流信任本机代理。若使用 Docker、CDN 或独立代理，需将 `LOGIN_RATE_LIMIT_TRUSTED_PROXIES` 配置为实际可信代理的 IP/CIDR，并保证源站访问边界可信。代理需传递 `X-Device-ID`、`X-Admin-Key` 与小程序的 `Authorization` 请求头，保留 API 的 JSON 错误和 HTTP 429 响应。

## 8. 可选功能

### 从网站导入 WakeUp 课程表

1. 在「日程表」点「导入 WakeUp」，手机端先点右上角「更多」。周课表和按天视图默认「仅课程」，考试安排视图默认「仅考试」。想放进同一张课表，选择「课程和考试」。
2. 点「生成并复制链接」。在 WakeUp 选择「从教务导入 → URP 系统」，使用普通 URP 入口。用复制的链接替换顶部地址栏里的原网址并打开，点「显示课表」，核对后点应用中的「导入」。仅导入考试时建议新建课表，避免覆盖原有课程。
3. 如果当前版本未能识别网页，可在同一弹窗下载 CSV，按 [WakeUp 的 CSV 说明](https://www.wakeup.fun/doc/import_from_csv.html) 使用「Excel 导入」。两种方式都只导出所选的本学期安排，导入后请核对开学日期和作息。

考试以只在考试当周出现的课表项导入，标题注明准确起止时间，地点包含考场及已有的座位号。节次取考试与本校区作息重叠的部分，课表提醒时间可能与开考时间不同。周次、星期或起止时间不完整，以及完全落在节次以外的考试会跳过并提示。请到「考试安排」核对，时间明确的考试也可以通过「导出日历」按实际钟点保存。

链接最多有效 5 分钟，临时登录到期时同步失效。打开确认页不占用次数，点「显示课表」后即失效。关闭网站弹窗不会撤销已复制的链接，重新生成会作废同设备的旧链接。拿到链接的人可以先行查看选中的内容，包括考试的考场与座位，请勿转发。

服务启动时自动创建临时授权表 `wakeup_links`。使用手机可访问的 HTTPS 站点，保留 `/wakeup` 和 `/wakeup/xkAction.do` 到 Flask 的转发，勿缓存这两页或记录表单正文。网页格式参考[公开旧版 URP 解析器](https://github.com/xianfei/WakeupSchedule_BUPT/blob/918b3311213ddb56b02b573d6e8aac776fff9a63/app/src/main/java/com/suda/yzune/wakeupschedule/schedule_import/parser/UrpParser.kt)，新版动态适配规则可能变化。

### 微信小程序

1. 服务端配置 `WECHAT_MINIPROGRAM_APPID`、`WECHAT_MINIPROGRAM_SECRET`，并确保 `URP_CREDENTIAL_KEY` 已配置。
2. 在微信开发者工具中导入 `miniprogram/`，将 `project.config.json` 中的 AppID 替换为自己的 AppID。
3. 将 `miniprogram/utils/config.js` 的 `apiBaseUrl` 替换为本服务的 HTTPS 根地址；仓库中的地址属于原部署环境。
4. 在微信公众平台配置请求合法域名；使用实验 PDF 的网页上传入口时，还需核对 `web-view` 业务域名及小程序主体资格，并验证真机上传。[微信 web-view 说明](https://developers.weixin.qq.com/miniprogram/dev/component/web-view.html)
5. 重启服务后验证微信登录、教务绑定及查询功能。AppSecret 仅保存在服务端。

### 实验报告提交

实验站登录成功后，服务按学号和设备将 Cookie 保存在 `data/lab-cookies/`。服务重启或列表缓存到期后，会先用 Cookie 读取实验列表。实验站确认会话过期后，已绑定密码的账号会自动重新登录，其他账号需要输入密码。解除实验站密码绑定会清理该学号的 Cookie。十分钟临时登录的实验站 Cookie 仅保存在内存中。

生成并配置独立的 `LAB_CREDENTIAL_KEY`，格式与 `URP_CREDENTIAL_KEY` 相同。确认服务器可以访问目标实验站，并适配 `services/lab_service.py` 中的固定地址、安全跳转校验及 WebForms 流程。实验系统独立于 URP，各学校需分别核对；仅修改教务 URL 无法完成实验站适配。

### 会员支付

当前支付接口地址和协议位于 `constants.py`、`services/member_service.py` 与 `routes/member_routes.py`。更换支付服务商需要同步适配下单、签名、通知和金额校验。设置正确的 `server_url`，确保公网可访问 `/api/member/pay_notify` 和 `/api/member/pay_return`。联调完成后按需在后台开启会员入口及成绩会员限制。

### 会员出成绩邮件提醒

面向有效会员的主动授权出成绩邮件提醒后台，默认关闭（未配置安全 SMTP 时 `/api/grade-alerts` 返回 `state: "unavailable"`）。

若站点将 503 统一替换为维护页，在 Nginx 的 `server` 中引入 [提醒接口配置](deploy/grade-alerts-api.conf)，按部署环境调整维护标记文件和上游地址。该配置保留设置接口的 JSON 错误，退订链接仍须单独脱敏。更新代码后同时重启独立提醒进程。

1. **环境变量配置**（仅通过环境文件注入，禁止写入 `data/config.json` 或仓库）：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `GRADE_ALERT_ENABLED` | `0` | 设为 `1` 开启功能。 |
| `GRADE_ALERT_SMTP_HOST` | 空 | SMTP 服务器主机名（开启后必填）。 |
| `GRADE_ALERT_SMTP_PORT` | `465` (`ssl`) / `587` (`starttls`) | SMTP 端口。 |
| `GRADE_ALERT_SMTP_SECURITY` | `ssl` | 传输加密模式，生产仅允许 `ssl` 或 `starttls`；明文 `none` 默认拒绝（仅本地测试配合 `GRADE_ALERT_SMTP_ALLOW_INSECURE=1`）。 |
| `GRADE_ALERT_SMTP_USER` / `GRADE_ALERT_SMTP_PASSWORD` | 空 | SMTP 登录账号与授权码/密码。 |
| `GRADE_ALERT_FROM_EMAIL` / `GRADE_ALERT_FROM_NAME` | 同 `SMTP_USER` / `URP 教务助手` | 发件人邮箱与显示名。 |
| `GRADE_ALERT_SMTP_TIMEOUT` | `15` | 单次 SMTP 超时秒数（2–60）。 |
| `GRADE_ALERT_CODE_SECRET` | 兼容 `GRADE_ALERT_UNSUBSCRIBE_SECRET`，再回退 `SECRET_KEY` | 验证码 HMAC 密钥。 |
| `GRADE_ALERT_PUBLIC_URL` | 回退 `server_url` | 必须为 HTTPS 多级域名根地址，不能含凭据、IP、路径或查询参数。 |
| `GRADE_ALERT_RETENTION_DAYS` | `30` | 终态投递和复查任务保留天数，超期清除待对账内容及基线明文成绩。 |
| `GRADE_ALERT_MIN_MEMBER_LEVEL` | `basic` | 最低会员等级（`basic` / `advanced`），独立于 `grades_require_member`。 |
| `GRADE_ALERT_TICK_SECONDS` / `GRADE_ALERT_LEASE_SECONDS` | `300` / `240` | 后台轮询周期与数据库跨进程租约锁时长（秒）。 |
| `GRADE_ALERT_MAX_CHECKS_PER_TICK` / `GRADE_ALERT_MIN_REQUEST_INTERVAL` | `12` / `1.5` | 单轮最大查分账号数与相邻查询最小间隔（秒）。 |
| `GRADE_ALERT_SENTINEL_INTERVAL_SECONDS` / `GRADE_ALERT_PERSONAL_TTL_SECONDS` | `900` / `21600` | 教学班哨兵抽查间隔（15 分钟）与个人兜底间隔（6 小时）。 |
| `GRADE_ALERT_NIGHT_START_HOUR` / `GRADE_ALERT_NIGHT_END_HOUR` / `GRADE_ALERT_NIGHT_MULTIPLIER` | `0` / `7` / `3` | 北京时间夜间降频窗口及间隔倍率。 |

2. **独立低并发 Worker 部署**（不占用 Gunicorn 前台请求线程，也不触发前台线路隔离）：
   - 单轮执行（适合 cron / systemd timer）：`/opt/urp-helper/.venv/bin/python -m services.grade_alert_worker --once`
   - 常驻 systemd 服务示例（`/etc/systemd/system/urp-grade-alert-worker.service`）：

```ini
[Unit]
Description=URP Grade Alert Worker
Wants=network-online.target
After=network-online.target urp-helper.service

[Service]
Type=simple
User=urp-helper
Group=urp-helper
WorkingDirectory=/opt/urp-helper
EnvironmentFile=/etc/urp-helper.env
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/urp-helper/.venv/bin/python -m services.grade_alert_worker
Restart=on-failure
RestartSec=10
UMask=0077

[Install]
WantedBy=multi-user.target
```

3. **安全与运维策略**：
   - 仅持久绑定且有效会员可显式授权开启，临时登录不支持；查分前与发信前均实时复核绑定、授权与会员有效性，解绑/退订/到期自动停查停发，密码错误或锁号单次立即熔断为 `relogin`。同账号在线重登成功后显示暂停，需重新授权。离线校验不会清除熔断。关闭后不再发起新的教务请求，已发出的网络请求无法撤回，过期结果不写入。
   - 默认脱敏（不展示分数、学分或学号），仅用户自选 `include_scores` 时展示分数；每封邮件带 `List-Unsubscribe` 与 `List-Unsubscribe-Post` 不透明随机令牌一键退订，令牌有效期 90 天，数据库仅保存摘要，换绑或授权版本变化后失效（`GET` 展示确认页防扫描器误触发，`POST` 执行退订）。
   - 首次投递失败后最多再重试 3 次，依次等待 5、15、45 分钟。发信端认证、连接与系统策略错误不计入用户退信。明确的收件人硬退信立即暂停，连续 3 封软退信耗尽重试后暂停。处理外部回执时调用 `record_external_bounce(email, delivery_uid=...)`，必须传入原邮件的 `X-Grade-Alert-Delivery-ID` 核对授权版本，同一投递仅计一次退信。仅管理员明确要停用共享邮箱全部订阅时才调用 `block_bounced_email(email)`。
   - 投递使用稳定的 Message-ID 与 120 秒租期。任务进程重启时可安全重试仅已认领的记录。SMTP 交接中宕机、响应丢失或旧记录阶段不明时转入 `unknown_outcome`，绝不自动重发。根据邮件服务器日志核对 Message-ID 后调用 `services.grade_alert_service.reconcile_unknown_delivery(id, outcome=..., note=...)`。确认送达用 `confirmed_sent`，确认未发送且仍保留内容用 `confirmed_unsent`，无法确认或放弃用 `abandoned`。重发仍须通过当前授权检查。
   - SMTP 建连、TLS、认证、发送和退出均不持数据库写锁。认证成功后，在调用 send_message 前以短事务复核租约、学期、绑定、会员及授权版本并提交 smtp_dispatched。这次提交为不可撤回点。此前关闭可取消发送，此后关闭立即生效，但已经交接的这一封仍可能送达。交接后进程崩溃按结果未知处理。调度器独立续租，丢租停止查询和发信。数据库迁移跳过验证码、登录限流、退订令牌与租约，保留目标库已有订阅与已发记录。投递 ID 与 UID 不一致时整批回滚，需核实冲突后再导入。迁移前备份并停止旧 worker，迁移后旧邮件链接需改用成绩页退订。
   - 按配置的开学日期确定学期。若本学期入口未开放、成绩总览尚未列出本学期，允许提前开启，等待本学期首批成绩。开通前已公布的课程不补发。网页、小程序和后台首次查到本学期新成绩时共用同一投递队列，同一门课只提醒一次，改分只更新记录。前台查询不推进后台检查时间或切换后台来源。后台跨学期或在已有成绩时切换来源会先静默校准。
   - 教学班序号缺失时先按本人唯一匹配补齐，否则只在同班学号前缀内回退，仍由本人查分确认。升级和迁移时使用与验证码相同的密钥对旧短摘要按账号、学期和课程做 HMAC 分域转换，保留去重键。个人保底、定向复查和轮换哨兵共用低并发预算。
   - 离线验证（不连真实教务、不外发真实邮件）：`python -m unittest tests/test_grade_alerts.py`。

### MySQL / MariaDB

可在管理员后台配置数据库并进行连接测试；从 SQLite 切换时，使用后台提供的迁移功能，并先备份原库。数据库切换不会自动迁移 `user_data/` 中的文件缓存，也不会将进程内会话转换为跨实例共享会话。

## 9. 更新与备份

每次更新前备份以下内容：

- `data/`：配置、默认 SQLite 数据库及线路状态等运行文件；外部 MySQL 需单独备份。
- `user_data/`：用户 Cookie、课表和考试等缓存。
- 实际使用的环境文件，尤其是 `URP_CREDENTIAL_KEY` 和 `LAB_CREDENTIAL_KEY`；与公开源码分开保管。

SQLite 文件备份应在服务停止时进行，或使用 SQLite 的在线备份机制，避免直接复制正在写入的数据库文件。

以专用运行用户在项目目录更新代码和依赖，再重启服务：

```bash
sudo -u urp-helper git -C /opt/urp-helper pull --ff-only
sudo -u urp-helper /opt/urp-helper/.venv/bin/python -m pip install -r /opt/urp-helper/requirements.txt
sudo systemctl restart urp-helper
sudo journalctl -u urp-helper -n 100 --no-pager
```

`data/`、`user_data/` 和环境文件应保持不被 Git 追踪。网站设计规范见 [DESIGN.md](DESIGN.md)。

## 10. 常见问题

| 现象 | 优先检查 |
| --- | --- |
| 启动提示“安全配置缺失或不安全” | 四项生产必填变量是否被实际服务进程读取，是否仍为占位值。 |
| 首页正常，但绑定账号失败 | `URP_CREDENTIAL_KEY`、数据库权限、学校网络、真实教务地址和登录页面适配。 |
| 提示密码无法解密 | 是否更换了加密密钥，环境文件是否与原数据库配套。 |
| 验证码组件安装失败 | Python 版本、CPU 架构、固定依赖版本是否有可用安装包；避免直接改用最新 Python。 |
| Nginx 返回 502 | systemd 日志、Gunicorn 是否启动、代理端口是否与 `--bind` 一致。 |
| 教务连接或 VPN 失败 | 服务器网络连通性、后台线路状态和独立 V5VPN 服务健康检查。 |
| 实验操作偶发要求重新登录 | 是否启用了多个 worker、会话是否过期，以及实验站网络是否正常。 |
| 小程序请求或上传失败 | AppID/AppSecret、客户端 API 地址、HTTPS 证书、请求合法域名及网页入口的业务域名。 |
| 支付回调失败 | 真实商户配置、签名协议、订单金额、`server_url` 和公网回调地址。 |
