# URP 教务助手

基于 Flask、原生 JavaScript 和 HTML/CSS 的教务辅助工具，提供教务账号绑定、课表、成绩、考试、评教、试卷共享、管理员后台，以及可选的微信小程序、实验报告提交和会员支付功能。网页端无需 Node.js 或前端构建步骤。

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
| `URP_PAPER_STORAGE_MB` | 可选。待审核和已发布试卷合计的文件容量上限，默认 5120 MiB。设为 0 可暂停上传，已有试卷仍能审核和下载。多实例应使用同一配置。 |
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

生产启动时会校验前四项变量，包括支付配置。尚未接入支付时，可用 `FLASK_DEBUG=1` 在本机进行开发联调；不要用虚构商户配置作为正式支付部署方案。

保管并备份加密密钥。更换或丢失 `URP_CREDENTIAL_KEY` 会导致已有加密密码无法解密；多个实例应使用相同的密钥。

## 4. 设置学校教务地址

首次部署时创建 `data/config.json`。目录不存在时先运行 `mkdir -p data`；已有配置请合并修改，避免覆盖后台设置。

服务识别到配置文件后，会在同目录保留空标记 `config.json.initialized`。标记不含配置内容，应和配置文件一起备份。配置已存在但无法读取、JSON 损坏，或已有标记却找不到配置时，相关请求会暂停并返回 503。请核对工作目录、文件权限和备份，恢复原配置后重试。若启动时数据库未完成初始化，恢复后重启主服务。只读部署请在部署阶段一并提供该空标记。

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
- 上例允许普通用户查询成绩。会员充值入口始终显示。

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

在“系统配置 → 教务登录线路”选择模式并保存。教务和实验站共用此设置，分别检查授权和连通性。新请求使用保存后的模式，进行中的请求保留原设置。教务线路表和登录统计仍只包含教务端口。

- ZeroTier 直连沿用服务器已有的校园网路由。
- V5VPN 客户端将已授权的校园地址映射至本机受限 Unix 套接字。保存前检查的是已启用的教务端口，实验站还需单独具备 TCP 80 授权并通过登录页检查。强制 V5VPN 时离线不会回退直连。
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

### 评教与选退课的提交保护

同一主机的 Web 进程需共用可写的 `data/course-writes/` 目录和支持文件锁的本地文件系统。按账号互斥，评教与选退课分别加锁，覆盖登录和重登录。运行期间不要清理锁文件或待核对记录。回执文件只保存摘要、时间与结果标志，不保存明文账号、课程列表、问卷内容或 Cookie。状态过期在读取时判断，后续写入时整理文件。

- 评教在提交及续办前重新读取待评名单。问卷已发出但结果不明，或刚确认成功时，同一账号的同一问卷在 60 秒内不重复发送。请先查询最新待评课程。
- 选退课正常完成后，15 秒内可识别相同请求编号。未能确认是否生效的写入不会按这个时限自动解锁，需先成功读取有效的已选课程列表。退课还需核对原课程所在分组。例如退选志愿课程后，若刷新只返回选中课程，系统会继续阻止选退课，直到读到有效的志愿课程表（可以为空）。核对后仍应由用户决定是否重新操作。
- 该机制不提供多台独立服务器间的互斥。首次上线应让运行中的进程全部切换到同一版本，避免旧进程继续使用原有逻辑。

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

### 可选的本地读取进程与静态资源直出

单进程部署仍然可用。应用会自动对网页课表和考试启用按绑定校验的内存复用，按北京时间 04:00 预建已有的空教室索引，并合并同进程内相同的在途成绩页面查询。课表和考试的全量 API 保持兼容。新客户端发送 `X-Calendar-Version: 1` 获取版本，之后携带上次版本，服务端在绑定校验通过、版本相同时返回 `unchanged`。临时会话、导出和按周读取始终走完整路径。

默认每个主进程对同一教务地址允许 8 个在途前台成绩页面请求。可在主服务环境用正整数 `URP_GRADE_MAX_IN_FLIGHT` 调整。上限大于 1 时，辅助查询预留一个名额给主查询。本机等待名额超时不会触发线路隔离。成绩提醒保留独立进程和原有低频预算。

若查分时本地日程也在排队，可按以下步骤在**同一台机器**分流。两项配置可以独立启用。

1. 先启动主服务并完成数据库初始化。将 [读取服务](deploy/urp-local-reads.service) 的用户、工作目录和环境文件对齐主服务。示例新增一个进程、两个线程，监听 `127.0.0.1:5051`。仅这个进程设置 `URP_WORKER_ROLE=local`，不要写入共享环境文件。它只接收本地日程读取，不执行迁移、后台日更、线路探测、索引预建或上传任务。实验、登录、主动更新、选退课和支付继续由原主进程处理。

   ```bash
   sudo install -m 0644 deploy/urp-local-reads.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now urp-local-reads
   curl -fsS http://127.0.0.1:5051/api/schedule
   ```

   无设备标识时应返回未绑定的 JSON。把 [读取分流配置](deploy/local-reads.conf) 的地址与维护标志路径改为实际值。若主服务使用 uWSGI，请将回退地址指向其 HTTP 监听端口，原生 uwsgi 协议需配套使用 uwsgi_pass 与相应参数。读取池建连失败或 3 秒没有返回数据时，Nginx 尝试主池。主池仍保留原来的读取时限。

2. 将 [静态资源配置](deploy/static-assets.conf) 中的根目录改为应用目录，确保 Nginx 可读取公共静态文件。希望使用长期缓存时，在主服务配置 `URP_STATIC_RELEASES=1` 并允许服务账号写入 `static/releases/`。主服务启动时按文件内容生成版本目录，ES 模块相对路径保持不变。无法生成时回退到原始静态目录。同步代码时排除 `/static/releases/`，保留旧页面还可能按需加载的版本，按部署周期清理不再使用的目录。未带内容哈希的资源仍须重新验证。

   使用外置的 `scripts/update-server.sh` 时，需单独更新部署机上的脚本，Git 拉取不会更新该文件。**同一 Git 版本只替换脚本或环境文件不会触发自动重启。** 需要立即应用新环境时，请按服务管理器的流程重启并核验。脚本从 Git 索引导出临时源码，目录和可执行文件使用 0755，普通源码使用 0644。私有克隆、临时目录外层、备份和环境文件保留原有访问限制。源码同步和失败回滚共用排除清单，保留 `data`、`user_data`、环境文件、虚拟环境和 Git 元数据。预览、同步、备份与回滚均排除 `/static/releases/`，历史版本在站点原地保留。迁机时请另行保留仍有访问的历史版本。

   环境文件中设置 `URP_STATIC_RELEASES=1` 后，脚本会将开关导出给 uWSGI。普通赋值仅向启动子进程导出已配置的 `SECRET_KEY`、`ADMIN_KEY`、`MERCHANT_NUM`、`PAY_SECRET_KEY`、`URP_CREDENTIAL_KEY` 与静态发布开关。其余配置仍可由服务管理器或 uWSGI 配置提供。请确认服务账号可写版本目录，Nginx 可读其中的文件。已建好的版本父目录保留原权限。若已有同名版本缺文件或内容不符，应用回退到原始资源并记录异常。健康检查根据首页实际引用路径，比对入口脚本与按需评教模块的响应内容。若回退后原始路径可用，服务保持运行并跳过清理。检查通过后还应从站点入口确认 Nginx 提供相同版本。

   部署脚本在停服前读取旧首页实际引用的版本。生成备份后、覆盖源码前，使用 `services/static_release.py --prepare` 将旧首页版本与原始静态文件、备份和版本目录逐一核对，并登记下线保护时间。此阶段不会删除版本，即使更新中断或回滚也能保留历史资源。部署锁由脚本持有，启动的 uWSGI 不继承锁。

   健康检查通过后再次核对新旧首页版本和各自文件，只清理内容匹配的过期版本。保留当前版本、刚下线的版本及另外最近三个版本，至少保留七天，下线时重新计时。若回退到原始资源、旧首页不可用、版本不匹配或备份缺失，脚本会在版本目录内以 `.unconfirmed-handover` 的修改时间记录此次异常，从此时起暂停清理七天。暂停期间新下线的版本仍单独计时。清理失败或健康检查通过后收到中断信号均不会触发脚本停服。

3. 在站点 `server` 中按需加入下列行，放在其它扩展名正则之前。沿用站点的代理头、维护和脱敏配置。如站点在上级配置了 HSTS 等 `add_header`，需要在静态 location 同步保留。保持 API 关闭代理缓存。

   ```nginx
   include /opt/urp-helper/deploy/local-reads.conf;
   include /opt/urp-helper/deploy/static-assets.conf;
   ```

   用 `sudo nginx -t && sudo systemctl reload nginx` 应用。验证已绑定用户的日程、换号、更新、考试、导出和访客权限。发布时同步重启主服务和读取进程。回退时先移除对应 include，检查并重载 Nginx，再停用读取进程或移除静态版本开关。主服务可直接承接原路径。

### 本地性能对照

使用同一虚拟环境分别运行以下命令。脚本接受可选的旧版源码目录，只使用临时 SQLite、合成课表和模拟上游，不读取真实账号或启动生产服务。

```bash
python tests/bench_read_paths.py /path/to/previous/web
python tests/bench_read_paths.py
```

先比对每组 `data_digest`，再比较接口耗时、正文大小与上游调用数。计时覆盖 Flask 测试客户端、身份、业务数据和序列化，未计网络或浏览器渲染。脚本中的 8 路并发对照分别使用相同账号和不同账号，只统计模拟上游调用量。

#### 首页、考试、自习、试卷和反馈

下面用上一版 `7b90ebc` 作对照。两版运行相同的基准脚本。请在项目根目录激活虚拟环境。首页测试另需 Node.js、Playwright 和 Chromium，可用 `PLAYWRIGHT_MODULE` 指向已有的 Playwright 安装。所有输入均为合成数据。

```bash
PREVIOUS=$(mktemp -d)
git archive 7b90ebc | tar -xf - -C "$PREVIOUS"
python tests/bench_study_transfer.py "$PREVIOUS"
python tests/bench_study_transfer.py
python tests/bench_feedback.py "$PREVIOUS" --rounds 15
python tests/bench_paper_download.py "$PREVIOUS" --iterations 21
python tests/bench_paper_download.py --iterations 21
export URP_PYTHON="$(python -c 'import sys; print(sys.executable)')"
node tests/bench_web_startup.cjs "$PREVIOUS" 11
BIND_DELAY_MS=300 node tests/bench_web_startup.cjs "$PREVIOUS" 11
CHAT_ENABLED=1 node tests/bench_web_startup.cjs "$PREVIOUS" 11
GRADE_INTENT_MS=250 node tests/bench_web_startup.cjs "$PREVIOUS" 7
```

- 首页测试交替打开两版，每次用新的浏览器上下文。回环 HTTP 服务对 HTML、JS、CSS 使用 gzip 6，模拟 40 毫秒延迟、下载 4 Mbps。`BIND_DELAY_MS` 仅给绑定接口增加等待时间。记录从导航到首次内容绘制、发起绑定检查及首页空日程出现的时间，单独统计 JS、CSS 请求和字节。考试读取使用 Flask 生成的当日空表响应，更新和成绩等上游响应使用固定样本。成绩首开等待从进入页面开始算，不含提前聚焦的时间。
- 自习对照须核对每个场景的 `data_digest`。反馈脚本会遍历全部页面核对内容、回复、筛选和顺序，仅计首批响应时间。网页端按组每批 20 条，首批每帖预览最近 3 条回复。无分页参数的旧接口保留完整列表。后台待跟进会扫描判断所需的元数据，文件型 SQLite 在提交版本不变时可复用结果。
- 试卷脚本在临时 SQLite 中分别测量审核发布和完整下载，按摘要核对内容。耗时和单次请求的 Python 分配峰值分开测量。
- 反馈与试卷命令均可追加 `--mysql-socket /tmp/独立临时实例/test.sock` 测试本机专用 MySQL 兼容实例。反馈将切换到指定实例，试卷会同时测量 SQLite 与指定实例。只允许已关闭 TCP、数据目录位于该套接字所在临时目录内的实例。脚本会创建并清理随机命名的独立测试库。

### 成绩提醒、未读提示和管理统计

- 后台提现审核使用 `GET /api/admin/withdrawals?status=all&page_size=20`。状态可选 `all`、`pending`、`approved`、`rejected`，每页 1 至 50 笔。响应中的 `data` 保留原申请字段，`total` 按筛选范围计数，`cursor` 和 `next` 分别用于重读本页和查询下一页。将游标原样作为 `cursor` 查询参数传回，末页的 `next` 为 null。不带分页参数时兼容仍在运行的旧页面。
- 本轮翻页不插入新申请。「全部」按本轮开始时的分组排列，先显示最早提交的待审申请，再显示最近提交的其他申请。单状态筛选会随审核结果变化。每页在同一数据库快照内按本页涉及的账号核对完整历史佣金、奖励、已占用及当前可提现金额。不保留跨请求数据库事务。首次初始化会为提现的状态、申请时间和审核时间创建查询索引。
- 成绩提醒仍由独立进程调度。每轮核对课表修改时间、学期和旧课程索引，仅需同步时进入写事务并复核租约和订阅版本。选择教学班轮换账号时按额度逐个取候选，保留原轮换顺序、未通过资格校验时的补位和邮件投递规则。发布时同步重启已启用的提醒进程。
- 网页前台每 60 秒刷新未读提示。聊天和公告同时需要更新时，向 `/api/chat/unread` 发送 `X-Announcement-Summary: 1`，聊天仍独立鉴权。单查时使用 `/api/announcements` 加同一请求头。打开弹窗才读取完整公告。无该请求头的旧客户端继续使用原接口。聊天内容轮询周期不变。
- 登录后，同一轮检查带上 `X-Feedback-Summary: 1` 获取反馈未读数量和最新回复编号，不传输反馈正文。管理员或其他同学回复时，在同一事务写入 `feedback_unread_replies`。只给原发帖账号提醒，自己追问和启用前的历史回复不产生提醒。首次升级由 `init_db()` 建表，同一账号的不同设备共享已读状态。
- `GET /api/feedback/unread` 返回本人最新一条未读回复和对应反馈。阅读后，`POST /api/feedback/<id>/read` 在请求体中提交 `reply_id`，只清除匹配的未读标记。提醒为站内功能，关闭网页期间收到的回复在下次登录后可见。
- 管理概览按原始数据分块复用首次绑定、支付和返佣小计。文件型 SQLite 另用每进程一条只读连接比较提交版本，数据变化、北京时间跨日、未来记账时间到达或会员到期都会触发对应复核。MySQL、内存库、已有事务或监视连接不可用时仍读取当前数据。变更后仍需扫描输入字段，只重新计算未命中的分块。不会在支付、登录或反馈事务中写入统计表。

以下对照以含上一轮优化的旧源码为基线。脚本使用临时目录与模拟账号，成绩提醒脚本禁用实际查分和发信。比较前应先确认完整名单摘要、已读状态和后台响应校验均通过。管理统计分别测量首次读取、无变化刷新与每次写入后的刷新。

```bash
PREVIOUS=/path/to/previous/web
RESULTS=$(mktemp -d)
python tests/bench_grade_scheduler.py "$PREVIOUS" > "$RESULTS/alerts.json"
python tests/bench_grade_scheduler.py --compare "$RESULTS/alerts.json"
python tests/bench_indicator_poll.py "$PREVIOUS"
python tests/bench_admin_reads.py "$PREVIOUS" > "$RESULTS/admin.json"
python tests/bench_admin_reads.py --compare "$RESULTS/admin.json"
```

### 访问日志脱敏

启用试卷共享、聊天室或成绩邮件提醒前，在 Nginx 的 `http` 层定义访问日志规则，并在该站点的 `server` 中使用 `access_log /var/log/nginx/urp-access.log urp if=$urp_log_access;`。成功轮询不写访问日志。过滤试卷检索词、管理员聊天室查询参数和解禁路径中的学号。退订链接是持有者凭据，退订路径不得记录查询参数或 Referer。Gunicorn 和开发服务器会过滤退订参数。检查上游代理和运维采集器也使用脱敏规则，并移除重复的默认访问日志。

```nginx
map "$request_method:$uri:$status" $urp_log_access {
    ~^GET:/api/chat/(messages|unread):2[0-9][0-9]$ 0;
    default 1;
}

map $uri $urp_log_uri {
    ~^/api/grade-alerts/unsubscribe/?$ /api/grade-alerts/unsubscribe;
    ~^/api/admin/chat/mutes/ /api/admin/chat/mutes/hidden;
    ~^/api/admin/chat/ $uri;
    ~^/api/(admin/)?papers(/mine)?/?$ $uri;
    default $request_uri;
}

log_format urp '$remote_addr [$time_local] "$request_method $urp_log_uri $server_protocol" '
               '$status $body_bytes_sent $request_time';
```

这是初始 HTTP 代理配置。正式向用户开放前，通过服务器面板或证书工具配置有效 HTTPS 证书，并将 HTTP 跳转到 HTTPS。应用只监听本机 `5050`，外部流量由 Nginx 的 `80/443` 端口进入。不要将整个项目目录配置为静态站点根目录。

默认登录限流信任本机代理。若使用 Docker、CDN 或独立代理，需将 `LOGIN_RATE_LIMIT_TRUSTED_PROXIES` 配置为实际可信代理的 IP/CIDR，并保证源站访问边界可信。代理需传递 `X-Device-ID`、`X-Paper-Account`、`X-Admin-Key` 与小程序的 `Authorization` 请求头，保留 API 的 JSON 错误和 HTTP 429 响应。

## 8. 可选功能

### 网页体验

1. 在管理后台打开「内容与互动 → 网页体验」，点「上传网页」，选择单个 UTF-8 编码的 `.html` 或 `.htm` 文件（最多 2 MiB）。标题默认取文件名，可以修改或补充简介。上传时须选择一个分类，现有「观景」「小游戏」「趣味测试」「实用工具」「其他」五种。
2. 点「保存草稿」，用「预览」检查排版和交互。预览时如有加载或运行错误，页面上方会出现提示。确认后点「发布」。长期或临时登录的用户均可从「更多 → 网页体验」进入，无需会员。手机入口在「快捷访问」中，平板入口在侧栏的「更多」分组。
3. 网页标题旁标明分类。多个分类有已发布的网页时，可在列表顶部筛选。打开后网页铺满当前窗口，左上角的「返回首页」可以拖动，避免遮挡网页控件。浏览器后退或按 Esc 可回到刚才的分类。
4. 升级前的网页自动归入「其他」。在后台点「编辑」即可更改分类、标题或简介，已发布网页的改动直接生效，无需重新上传。替换文件会转回草稿，需再次发布。下架后可以重新发布，确认删除后会移除网页和文件。已经在浏览器中打开的内容不会被远程关闭。

只上传已经检查过的可信内容。后台预览和用户端都通过 [iframe 沙箱](https://developer.mozilla.org/zh-CN/docs/Web/HTML/Reference/Elements/iframe) 运行网页，支持内嵌 CSS、JavaScript、SVG 和 data URL 图片。不要依赖 CDN、外部接口、其他文件、浏览器存储或向服务器提交表单。不要在网页中放入密钥，也不要收集账号、密码等个人信息。文件保存在业务数据库的 `webpages` 表，随数据库备份和迁移，主服务启动时自动建表。

让 AI 生成页面时，可以附上这段要求。

> 请输出一个可以离线打开的 UTF-8 单文件 HTML，适配手机和电脑，总大小不超过 2 MB。把 CSS、JavaScript 和图片都内嵌，图片可使用 SVG 或 data URL。不要用外部库、网络请求、浏览器存储或新窗口。所有交互和结果都在当前页面完成。

### 网页试卷共享

学生从首页「常用工具 → 试卷共享」或「更多 → 试卷共享」进入。长期或临时登录均可使用，无需会员。可以按课程、试卷名称和年份搜索，多个关键词用空格分隔。「我的上传」按教务账号保存，在其他设备或临时登录结束后重新登录也能查看。

1. 点击「上传试卷」，选一份 PDF，或选择 JPG、PNG 图片在浏览器中按顺序合成一份 PDF。填入名称和课程，可补充年份。确认有分享权限、没有姓名学号等个人信息或未公开试题后提交。每份 PDF 最多 200 页、20 MiB，每个账号同时最多 5 份待审，滚动 24 小时最多提交 10 份。待审或已发布的相同文件不能重复上传。
2. 管理员从「概览 → 试卷审核」或「内容与互动 → 试卷共享」进入，点击「下载核对」，确认内容可分享，修改发布名称、课程或年份，再点击「审核通过并发布」。只有已发布的试卷可供其他登录用户下载。公开列表不提供上传者学号或原文件名，下载文件名跟随发布名称。发布后仍可改名。
3. 不符合要求的试卷可退回。上传者能查看原因，选择新文件后再次提交审核。发现缺页、隐私或授权问题时，登录用户可举报，每个账号对每份试卷限一次。管理员可选择下架或保留试卷，保留只处理当前展示的最多 5 条举报。遇到并发操作提示时，刷新核对最新记录后再决定。
4. 上传者可撤回待审或已发布试卷。撤回、退回或下架会删除在线文件、释放配额并停止后续下载，保留状态、投稿资料和审核记录。已下载的副本、已开始的传输和历史备份不受影响。

**部署注意事项**

- 更新依赖并重启主服务。首次初始化将自动建表。主服务需要能通过当前 Python 解释器启动 PDF 处理进程，并能使用系统临时目录。Nginx 示例的 `25m` 请求体限制足够容纳文件和表单。保持上述访问日志脱敏配置，禁止代理缓存试卷接口。
- 服务端用 `pikepdf` 校验、重写 PDF，拒绝加密或含脚本、嵌入附件的文件，清理常见文档元数据、批注作者字段和外部链接动作。请使用可信阅读器人工核对内容，特别是图片、批注、正文和标题。文件检查无法替代病毒扫描或个人信息核查。
- `exam_papers`、`exam_paper_chunks`、`exam_paper_reports`、`exam_paper_storage` 分别保存记录、文件分块、举报和容量。文件随业务库备份和迁移，无需公开文件目录。SQLite 导入 MySQL/MariaDB 时会校验源文件的大小和摘要，目标库已有试卷数据时会停止导入，避免覆盖或混用审核记录。
- 审核发布按块校验顺序、大小和摘要。下载时不超过 1 MiB 的文件留在内存，较大的文件写入系统临时目录。校验通过并释放数据库连接后才发送，响应关闭时释放临时文件。请按并发大文件下载数预留临时空间，每个请求最多约 20 MiB。临时目录使用内存文件系统时也要计入内存预算。
- 后台显示当前文件用量。容量以处理后的 PDF 字节数计，数据库索引、日志、临时空间、历史备份占用需另外预留。删除记录后数据库文件可能不会立即缩小。按服务器空间调整 `URP_PAPER_STORAGE_MB`，变更后重启服务。

### 从网站导入 WakeUp 课程表

课表更新会在替换本地缓存前核对表格完整性、学期和本次查询的先后顺序。查询失败时保留上次有效结果。当前课表与历年参考课表共用账号目录下的 `.schedule.generation`，备份用户目录时请保留隐藏文件。学期无法确认的历史数据只作参考。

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

实验站使用独立的 `lab.sock` 和 `lab.json`。自动模式优先走 ZeroTier，实验站 V5VPN 可用时，直连建连失败才切换。登录、验证码、查询、Cookie 恢复和后台上传共用这套规则。未部署新版守护进程、未获授权或探活已过期时，自动模式继续直连。请求发出后超时或断开不会自动重传报告。

后台任务排队满 30 分钟即过期，尚未发出的文件不会再提交。收到上传响应后，服务会核对本次提交前后的主报告和原站状态。若只看到了旧文件、原站已退回或无法确认本次提交，页面提示「待核实」。请先用对应报告的「刷新核实」查看原站结果，该操作不会再次发送文件。

网页主报告支持一份 PDF、一份 Word（Word 97–2003 的 `.doc` 或 `.docx`）或多张 JPG、PNG。PDF 可直接预览并确认提交。图片在浏览器内按顺序合成 PDF。Word 选中后上传本站排队转换。图片和 Word 转换后需要先打开成品预览，再确认提交；也可以取消或更换主报告。只有确认后才会向学校发送这份 PDF 和选中的附件。Word、成品 PDF、附件各限 20 MB。小程序的独立上传入口仍使用 PDF。

实验站登录成功后，服务按学号和设备将 Cookie 保存在 `data/lab-cookies/`。服务重启或列表缓存到期后，会先用 Cookie 读取实验列表。实验站确认会话过期后，已绑定密码的账号会自动重新登录，其他账号需要输入密码。解除实验站密码绑定会清理该学号的 Cookie。十分钟临时登录的实验站 Cookie 仅保存在内存中。

生成并配置独立的 `LAB_CREDENTIAL_KEY`，格式与 `URP_CREDENTIAL_KEY` 相同。适配其他学校时需分别核对 `services/urp_transport.py` 的实验站地址、`services/lab_service.py` 的安全跳转和 WebForms 流程，以及 `deploy/urp-v5vpn/lab.go` 的授权与表单校验。

#### 网页 Word 转 PDF 的部署

下列配置适用于 Ubuntu 24.04 amd64、systemd 和 Python 3.12。示例按生产机的 `www` 用户部署。使用其他站点账号时，请同步调整 [安装脚本](deploy/lab-word/install.sh)、套接字的 `SocketUser`、队列服务的 `User` 和 `Group`。Web 进程与队列位于同一台机器。反向代理需允许 `POST /api/lab/word-conversions` 至少 21 MB 的请求体，并允许同路径下的 GET 与 DELETE。现有 PDF 和图片流程不依赖转换服务。

从可信的发布副本安装。脚本会从 Ubuntu 的 `texlive-lang-chinese` 包单独提取 Fandol 仿宋和许可，复制独立运行代码，启用队列和本机套接字，并通过合成文档验证中文字体、分式及清理流程。

```bash
sudo apt-get update
sudo apt-get install --no-install-recommends libreoffice-core-nogui libreoffice-writer-nogui \
    libreoffice-math-nogui fontconfig fonts-noto-cjk fonts-arphic-ukai fonts-liberation2 \
    fonts-crosextra-carlito fonts-crosextra-caladea fonts-texgyre-math fonts-stix \
    python3-defusedxml python3-olefile poppler-utils
sudo sh deploy/lab-word/install.sh
```

更新 `services/lab_word_*.py` 或 `deploy/lab-word/` 后应在队列空闲时重新运行安装脚本。仅更新网站不会刷新 `/opt/urp-lab-word` 的隔离副本。空闲时 `urp-lab-word.service` 自行退出属正常情况。日常核验可运行以下命令。

```bash
systemctl is-active urp-lab-word.socket
systemctl is-active urp-lab-word-queue.service
cd /opt/urp-lab-word
sudo -u www /usr/bin/python3 -B -m smoke
```

- 网页接口沿用基础会员权限，结果绑定账号、设备和当前绑定或临时会话。每个账号同一时间只能有一个有效任务，全站最多 6 个处理中或等待的任务。私有队列位于 `/var/lib/urp-lab-word`，原稿领取后即移出队列。网页取回成品或取消时请求删除。没有收到删除请求的结果在 120 秒后由队列或下次请求清理，停服期间积压的文件在恢复后检查。
- 转换进程每次只处理一份文件，使用临时用户、独立根目录、私有临时内存盘和隔离网络。禁用宏，限制为 768 MiB 内存、一个 CPU 核的配额和 60 秒转换预算。systemd 在 65 秒时执行超时兜底。不要把网站数据目录或凭据挂载到转换进程。
- 宋体、黑体和微软雅黑使用 Noto 简体中文衬线或无衬线字体，楷体使用文鼎楷体，仿宋使用 Fandol 仿宋。常见西文字体按 [字体映射](deploy/lab-word/fonts.conf) 替换。Word 与 LibreOffice 的换行、分页和嵌入对象可能有差异，请在预览中核对。加密文件、含宏的文件或含外链图片的 DOCX 请先在本地导出 PDF。

### 会员支付

当前支付接口地址和协议位于 `constants.py`、`services/member_service.py` 与 `routes/member_routes.py`。更换支付服务商需要同步适配下单、签名、通知和金额校验。设置正确的 `server_url`，确保公网可访问 `/api/member/pay_notify` 和 `/api/member/pay_return`。联调完成后可按需在后台设置成绩查询是否需要会员。

升级时先备份数据库，停止旧版下单进程，再启动新版主服务。初始化会为 `orders` 增加可空字段 `checkout_active` 和唯一索引 `idx_orders_checkout`。已有订单保留原状态。确认初始化成功后再恢复接单，避免新旧下单逻辑同时运行。

同一账号、会员方案和支付方式在五分钟内复用待付订单。服务先在数据库预留订单，提交事务后才请求网关。网关明确拒绝时可以立即重试。超时或返回不完整时，订单会保留到原五分钟期限，用户可查看支付记录。已付款但未收到确认时应核对原订单，避免再次支付。迟到的有效回调仍按原订单结算，同一订单只增加一次会员时长。

从支付记录继续付款时，网页会在 `/api/member/create_order` 的请求中携带原 `order_no`。这种请求仅复用原订单。若另一台设备已经完成付款，服务器返回 `paid=true`，网页会刷新权益。原订单已失效或不匹配时，需要重新核对支付记录。升级前已打开的页面请刷新后再操作。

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

普通 MySQL 业务事务按进程使用有上限的连接池。环境变量 `URP_MYSQL_POOL_SIZE` 默认值为 `8`，设为 `0` 并重启进程可恢复逐事务建连。该设置只影响 MySQL 系列数据库。主服务、读取进程、提醒进程分别计数，规划连接总额时还应给初始化、显式配置、迁移和其它服务留出余量。

- 连接按需建立，等待空闲名额最多 3 秒。借用时淘汰已空闲超过 60 秒的连接，复用前重新选择目标库。切换配置会隔离旧连接，派生进程使用独立的池。不要跨进程或在 `with get_db()` 之外持有连接或游标。
- 每个调用块独立提交。异常时回滚并关闭连接，业务 SQL 和结果不明的提交都不会自动重放。成功后清理会话，恢复字符集与关闭自动提交，重置失败时丢弃连接。重置适配当前固定的 PyMySQL 1.1.1，升级驱动时需复测。协议见 [MySQL 会话重置](https://dev.mysql.com/doc/c-api/26.7/en/mysql-reset-connection.html) 和 [MariaDB COM_RESET_CONNECTION](https://mariadb.com/docs/server/reference/clientserver-protocol/2-text-protocol/com_reset_connection)。
- 建表、配置测试和导入固定本次操作的数据库目标，使用独立连接。首次更新会按原初始化流程创建任务领取索引及 SQLite 的清理索引。大表建索引可能暂时阻塞写入，建议在低峰期更新。

### SQLite 读写与检查点

保留业务库已有的日志模式。首页读取自习计划时可借用本请求中配置完全相同的空闲连接，嵌套事务仍独立。实验上传回收成功提交后再清理相应暂存目录。提醒复查按候选账号批量读取基线，已清空的过期分数不会重复写入。

如果实测长读事务阻塞写入，可在同机的本地文件系统上测试 WAL。切换前先备份并停止访问该业务库的主服务、读取池和后台进程。命令只针对指定的已有文件，执行 `wal` 和 `delete` 会检查完整性并改变持久日志模式，`delete` 用于切回回滚日志模式。不要对运行中的数据库直接删除 `-wal` 或 `-shm` 文件。

```bash
python -m services.sqlite_maintenance status --path data/urp_helper.db
python -m services.sqlite_maintenance wal --path data/urp_helper.db
python -m services.sqlite_maintenance checkpoint --path data/urp_helper.db
python -m services.sqlite_maintenance delete --path data/urp_helper.db
```

按需选择上述命令。状态中的同步级别和自动检查点阈值对应工具自身连接。显式 `checkpoint` 执行一次 PASSIVE 检查点，可对比 `wal_frames`、`checkpointed_frames` 和文件大小。若差距持续增大，先排查过长的读事务。一般短请求保留当前模式即可。

### P3 数据库性能对照

使用已含 P0 至 P2 的源码作为旧版本。在同一虚拟环境运行，SQLite 脚本使用临时数据库并校验结果。下列命令中的 `--wal` 只切换基准自己创建的文件。

```bash
PREVIOUS=/path/to/previous/web
RESULTS=$(mktemp -d)
python tests/bench_sqlite_requests.py --source "$PREVIOUS" > "$RESULTS/requests.json"
python tests/bench_sqlite_requests.py --compare "$RESULTS/requests.json"
python tests/bench_sqlite_concurrency.py --source "$PREVIOUS" --rounds 5 > "$RESULTS/sqlite.json"
python tests/bench_sqlite_concurrency.py --rounds 5 --compare "$RESULTS/sqlite.json"
python tests/bench_sqlite_concurrency.py --rounds 5 --wal --compare "$RESULTS/sqlite.json"
python tests/bench_grade_sql.py "$PREVIOUS" --rounds 30
```

MySQL 对照只使用本机专用临时实例，数据库名与用户均为 `bench`，密码从测试环境变量 `URP_BENCH_MYSQL_PASSWORD` 读取。设置 `BENCH_PORT` 为临时实例在 127.0.0.1 的高位映射端口。脚本创建随机命名的测试表，核对最终行、回滚和会话隔离后清理该表。

```bash
python tests/bench_mysql_pool.py "$PREVIOUS" --port "$BENCH_PORT" > "$RESULTS/mysql.json"
python tests/bench_mysql_pool.py --port "$BENCH_PORT" --compare "$RESULTS/mysql.json"
```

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
