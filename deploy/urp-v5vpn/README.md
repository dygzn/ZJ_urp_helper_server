# URP 的 V5VPN 后台服务

适用于当前 Ubuntu x86_64 部署。服务只为网站提供学校授权的教务和实验站 HTTP 连接，不创建网卡，不配置防火墙转发、系统代理或 ZeroTier 路由。两类连接共用一个 V5VPN 登录会话。网站的 Flask 进程无需取得客户端的会话 Cookie。

## 构建与发布

在构建机使用 Go 1.27.1 或更高兼容版本，在此目录运行 `./build.sh`。脚本从 [V5VPN REA Client 固定提交](https://github.com/hygkui/v5vpn-rea-client/tree/f0171e6e07453574a837054819e4123b3a856f78) 选取协议包，使用本站的 TLS 校验及定向转发代码。可设置 `V5_SOURCE` 指向已有上游 Git 仓库。测试、依赖校验和 Linux vet 通过后，`dist/` 包含可执行文件、服务单元、许可和声明。构建目录无需部署到 Web 根目录。

将 `dist/` 中除服务单元外的文件发布至 root 所有的 `/opt/urp-v5vpn/`，二进制权限 0755，许可文件 0644。将服务单元放入 `/etc/systemd/system/urp-v5vpn.service`，权限 0644。固定外联目的地为学校网关，依赖 systemd、cgroup v2 和 BPF 地址过滤。网站服务组为 www。运行目录权限 0750，四个教务套接字和一个实验站套接字权限 0660，同组进程可以访问。

服务通过 systemd LoadCredential 读取站点现有的受限文件 `/www/server/python_project/vhost/urp-vpn/gateway.ini`。使用 uWSGI 格式，每行一个 `env = NAME=value`。需要 VPN_AUTH_USERNAME、VPN_AUTH_PASSWORD、VPN_CERT_SHA256。凭据文件仅由 root 读取，网站通过本地套接字访问已授权的服务。指纹为核实过的网关叶证书 SHA-256。更换证书后先核实新指纹。修改文件后重启客户端。网站进程不加载该文件。

```sh
systemctl daemon-reload
systemctl enable --now urp-v5vpn.service
systemctl is-active urp-v5vpn.service
systemctl is-enabled urp-v5vpn.service
systemctl show urp-v5vpn.service -p NRestarts -p MemoryCurrent
cat /run/urp-v5vpn/status.json
cat /run/urp-v5vpn/lab.json
```

## 验收与恢复

服务只打开 Unix 域套接字。约每分钟刷新一次授权，并分别通过 V5VPN 请求登录页，校验表单，不提交教务或实验站账号。超过 150 秒的探活结果不能用于新连接。

| 服务 | 授权目标 | 状态与验收 |
|---|---|---|
| 教务 | `192.168.16.207` 上已授权的 TCP 9001 至 9004 | `status.json` 的 `ports` 和 `port_details` 只包含教务端口。 |
| 实验站 | 单一地址 `192.168.16.235` 的 TCP 80，网关启用的实验类资源 | `lab.json` 的 `authorized` 和 `online` 都为真，`validation_level` 为 `strict_form`，且 `lab.sock` 存在。 |

可在服务器上验证实验站本地转发。此命令只检查登录页 HTTP 状态，表单由守护进程校验。

```sh
runuser -u www -- curl --noproxy '*' --unix-socket /run/urp-v5vpn/lab.sock \
  --max-time 15 --silent --show-error --output /dev/null --write-out '%{http_code}\n' \
  http://192.168.16.235/gzc_index/index.aspx
```

实验站独立限制为 8 条并发转发连接。单次实验探活失败时暂停接收新连接，保留授权未变化的在途上传。撤销或变更某一服务的授权会关闭该服务原有的连接。只要有服务通过探活，就继续使用当前会话并按轮次复测其他服务。连续两轮无法刷新授权或所有服务均不可用时重建会话，重试间隔从 30 秒增加至最多 10 分钟。认证被拒绝、无可用授权或缺少配置时以 78 退出。可通过 `journalctl -u urp-v5vpn.service` 查看不含账号、密码和会话的状态消息。

网站通过 `services/urp_transport.py` 接入。后台选定的模式同时作用于教务和实验站，两个服务的健康结果独立。强制使用客户端之前，检查已启用的教务端口和实验站授权、探活及套接字。自动模式优先直连，只在请求尚未发出且建连失败时换线。若已选用的实验站套接字拒绝新连接，可在写入前改走直连。上传后如遇读超时、断开或响应不完整，先核实原站状态，避免重复提交。

网站代码和守护进程分别发布。升级或回滚前先确认直连可用，切到 ZeroTier，并等待正在进行的实验报告上传结束。保留原二进制和服务单元，更新守护进程后再检查两个状态文件，确认新网站代码生效后恢复自动切换。旧版守护进程没有实验站状态时，自动模式继续直连。回滚时恢复原程序和网站代码并重启相应服务，保留最新业务数据。
