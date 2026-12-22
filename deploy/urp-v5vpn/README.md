# URP 的 V5VPN 后台服务

适用于当前 Ubuntu x86_64 部署。服务只为网站提供学校授权的教务 HTTP 连接，不创建网卡，不配置防火墙转发、系统代理或 ZeroTier 路由。网站的 Flask 进程无需取得客户端的会话 Cookie。

## 构建与发布

在构建机使用 Go 1.27.1 或更高兼容版本，在此目录运行 `./build.sh`。脚本从 [V5VPN REA Client 固定提交](https://github.com/hygkui/v5vpn-rea-client/tree/f0171e6e07453574a837054819e4123b3a856f78) 选取协议包，使用本站的 TLS 校验及定向转发代码。可设置 `V5_SOURCE` 指向已有上游 Git 仓库。测试、依赖校验和 Linux vet 通过后，`dist/` 包含可执行文件、服务单元、许可和声明。构建目录无需部署到 Web 根目录。

将 `dist/` 中除服务单元外的文件发布至 root 所有的 `/opt/urp-v5vpn/`，二进制权限 0755，许可文件 0644。将服务单元放入 `/etc/systemd/system/urp-v5vpn.service`，权限 0644。固定外联目的地为学校网关，依赖 systemd、cgroup v2 和 BPF 地址过滤。网站服务组为 www。运行目录权限 0750，四个套接字权限 0660，同组进程可以访问。

服务通过 systemd LoadCredential 读取站点现有的受限文件 `/www/server/python_project/vhost/urp-vpn/gateway.ini`。使用 uWSGI 格式，每行一个 `env = NAME=value`。需要 VPN_AUTH_USERNAME、VPN_AUTH_PASSWORD、VPN_CERT_SHA256。凭据文件仅由 root 读取，网站通过本地套接字访问教务服务。指纹为核实过的网关叶证书 SHA-256。更换证书后先核实新指纹。修改文件后重启客户端。网站进程不加载该文件。

```sh
systemctl daemon-reload
systemctl enable --now urp-v5vpn.service
systemctl is-active urp-v5vpn.service
systemctl is-enabled urp-v5vpn.service
systemctl show urp-v5vpn.service -p NRestarts -p MemoryCurrent
cat /run/urp-v5vpn/status.json
```

## 验收与恢复

服务只打开 Unix 域套接字。教务目标须同时满足网关返回的已启用 TCP 教务资源和网站内置的四个端口。健康检查每轮从网关读取授权，并对已映射端口取教务首页、核对登录表单。间隔约一分钟。后台显示最近一轮可用端口及平均耗时，超过 150 秒视为离线。该检查不提交教务密码，不保证全部教务业务都可用。

连续两轮无法刷新授权或全部端口不可用时停止分配旧连接并重建会话，重试间隔从 30 秒增加至最多 10 分钟。认证被拒绝、无授权或缺少配置时以 78 退出，需查明原因后恢复，避免错误口令循环。可通过 `journalctl -u urp-v5vpn.service` 查看不含账号、密码和会话的状态消息。

网站通过 `services/urp_transport.py` 接入，在后台选择模式并保存。强制使用客户端之前，先检查所有已启用的端口均在线。网站只在自动模式下对尚未发送数据的直连建连失败进行备用切换。用户名密码登录、验证码及后续业务的实际可用性还取决于学校服务。

升级或回滚前在网站后台保存 ZeroTier 直连，并确认直连可用。回滚服务可用 `systemctl disable --now urp-v5vpn.service`，恢复已备份的程序、单元及网站代码后重新加载对应服务。不要用旧数据目录覆盖期间发生的业务变动。
