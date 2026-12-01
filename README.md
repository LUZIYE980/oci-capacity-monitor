# OCI Capacity Monitor

给甲骨文云（OCI）A1 实例做定时创建和公网监控的自托管项目。支持现有资源栈，以及直接创建 `VM.Standard.A1.Flex` 实例。默认重试间隔 20 分钟，每套部署管理一个当前任务。

公网首页显示服务状态、作业结果、倒计时、任务目标和脱敏日志。管理页支持创建任务、只读检查、启动、暂停、重置和修改间隔。只有管理账号能提交操作。暂停仅停止本工具的下一轮调度，已提交给甲骨文的作业由甲骨文继续处理。

## 在新 VPS 部署

建议使用 Ubuntu 24.04 LTS 或同类 64 位 Linux，安装 [Docker Engine 和 Compose 插件](https://docs.docker.com/engine/install/ubuntu/)。容器运行 Python 3.12，使用 OCI Python SDK、Flask 和 Waitress，公网 HTTPS 由 Caddy 提供。

### 1. 下载和设置管理台

在新 VPS 的终端执行：

```bash
git clone https://github.com/LUZIYE980/oci-capacity-monitor.git
cd oci-capacity-monitor
umask 077
cp .env.example .env
openssl rand -hex 24
nano .env
```

把 `MONITOR_DOMAIN` 改成自己的监控域名，把 `MONITOR_ORIGIN` 改成对应的 `https://域名`，末尾不加斜杠。把上一条命令生成的随机值填入 `MONITOR_PASSWORD`。管理用户名默认为 `monitor`。在 [Caddy 公网 HTTPS](https://caddyserver.com/docs/automatic-https#overview) 的要求下，让域名的 `A` 记录指向 VPS 公网 IPv4，并在服务器防火墙和云服务商安全组放行 TCP 80、443。只有公网 IPv6 可用时使用 `AAAA` 记录。

### 2. 配置甲骨文认证

按 [Oracle API 签名密钥说明](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm) 在甲骨文账号登记公钥。将配对的签名私钥通过安全文件传输放到 VPS，再执行下面的命令。把 `/安全目录/oci_api_key.pem` 换成实际位置。

```bash
sudo install -d -o 10001 -g 10001 -m 0700 secrets
sudo install -o 10001 -g 10001 -m 0600 /安全目录/oci_api_key.pem secrets/oci_api_key.pem
sudo install -o 10001 -g 10001 -m 0600 deploy/oci-config.example secrets/config
sudo nano secrets/config
```

填写 `user`（用户标识）、`tenancy`（账户标识）、`fingerprint`（密钥指纹）和 `region`（区域）。`key_file` 使用容器内的 `/run/oci/oci_api_key.pem`。推荐使用专用 OCI 身份，只授予该创建方式需要的访问权限。Git 和镜像构建都会排除 `.env`、`secrets`、数据和常见私钥文件。

应用仅在执行只读检查或调度任务时，从 VPS 对选定区域的甲骨文官方 HTTPS 接口发出认证请求，读取相关资源及作业或提交指定任务。连接超时 5 秒，读取超时 10 秒，由后台分类安排下一轮。浏览器资源由本项目提供。公网首页只返回分类后的状态、时间、实例规格和脱敏日志。

### 3. 启动，创建任务

```bash
sudo docker compose up -d --build
sudo docker compose ps
```

看到 `monitor` 为 `healthy` 后，打开 `https://你的域名/healthz`，应显示 `{"status":"ok"}`。首页可从外网打开，点击「管理操作」进入登录页。

1. 展开「新建任务」。资源栈模式填区域和资源栈标识。直接创建模式填区间、可用域、子网、ARM 镜像、实例名称、规格和 SSH **公钥**。
2. 点击「只读检查」，通过后点击「保存新任务」。页面应显示任务已创建。
3. 如果旧 Box 或其他服务器仍为同一目标提交作业，先暂停旧任务。点击新管理台「启动或继续」，确认日志出现检查或提交记录。

任务示例见 [`examples/stack-task.json`](examples/stack-task.json)，其中使用示例标识。直接创建模式允许 1–2 个 OCPU、1–12 GB 内存、50–200 GB 启动盘，使用 `VM.Standard.A1.Flex`、10 VPU/GB。实例公网 IP 默认关闭，可按需开启。提交前请核对帐户剩余免费配额和镜像是否收费。规格上限按单台实例校验，整个账户的其他资源会共同占用 [Oracle 免费额度](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)。

## 复查、重试和停止

- 资源栈模式先看排队、运行和取消中的作业，再读最近一次应用结果。作业已经成功时停止提交。
- 直接创建模式先找本任务的已创建实例，发现同名实例时暂停请你核对。实例进入 `RUNNING`（运行中）后停止提交。
- 容量不足按设定间隔重试。限流至少等待 30 分钟，临时服务异常逐步延长等待。认证、权限、配置或未分类的作业失败需要核对。
- 提交前把防重令牌写入 SQLite（本地数据库）。网络结果不明时先查甲骨文，再用同一令牌恢复。超过安全时限仍查不到结果时暂停。
- 已提交作业或实例进入短周期的状态检查。状态检查和下一次创建是两件事。更换任务前请确认旧任务没有待核对的请求。
- 「再次执行」立即按以上规则复查，仍会查重。「重置计时」从当前时间重新计算等待。保存间隔在下一轮等待生效。

## 运维

| 操作 | 命令或说明 |
|---|---|
| 健康检查 | `curl -fsS https://你的域名/healthz` |
| 看服务日志 | `sudo docker compose logs --tail=80 monitor gateway` |
| 重启 | `sudo docker compose restart` |
| 停止 | `sudo docker compose stop` |
| 更新 | 先备份，再执行 `git pull --ff-only` 和 `sudo docker compose up -d --build`，核对健康检查和原任务状态 |
| 回退 | 从新的工作目录检出已验证版本，复用原 `.env` 和 `secrets`，以原项目名重建容器。涉及数据结构变化时按该版本的备份恢复步骤执行 |

用 SQLite 在线备份功能保存任务状态和日志。以下命令在仓库目录运行：

```bash
umask 077
mkdir -p backups
sudo docker compose exec -T monitor python -c 'import os,sqlite3; s=sqlite3.connect(os.environ["MONITOR_DB"]); d=sqlite3.connect("/tmp/monitor-backup.sqlite3"); s.backup(d); d.close(); s.close()'
sudo docker compose cp monitor:/tmp/monitor-backup.sqlite3 ./backups/monitor.sqlite3
```

另行安全备份 `.env` 和 `secrets`。恢复数据会替换当前任务状态。先用控制台核对未完成作业，确认备份属于同一套部署，再执行：

```bash
sudo docker compose stop monitor
sudo chmod 0640 backups/monitor.sqlite3
sudo chgrp 10001 backups/monitor.sqlite3
sudo docker compose run --rm --no-deps -T -v "$PWD/backups/monitor.sqlite3:/backup/monitor.sqlite3:ro" monitor python -c 'import os,sqlite3; s=sqlite3.connect("file:/backup/monitor.sqlite3?mode=ro",uri=True); d=sqlite3.connect(os.environ["MONITOR_DB"]); s.backup(d); d.close(); s.close()'
sudo docker compose up -d
```

### 常见问题

- 域名打不开，先检查域名解析、80/443 端口及 `gateway` 日志。
- 管理台返回 403，核对 `.env` 中的 `MONITOR_ORIGIN` 是否和浏览器地址栏的协议、域名、端口完全一致，然后重建容器。
- 只读检查失败，核对签名密钥、区域、权限和文件属主。特别检查容器内 `key_file` 路径和挂载目录权限。
- 持续报告容量不足，表示甲骨文当前缺少相应主机容量。更新镜像或切换脚本不会增加该区域的实际库存。

## 本地验证

Python 3.12 或更新版本可运行自动化测试。测试使用合成标识和模拟甲骨文请求。

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
node --check monitor/static/monitor.js
```

项目采用 MIT 许可证。界面内置 [Pico CSS 2.1.1](https://github.com/picocss/pico/tree/v2.1.1)，保留其 [MIT 许可证](monitor/static/pico.LICENSE.md)。项目参考了资源栈模式、错误分类和任务管理功能，后台为独立实现。参考项目包括 [oci-arm-kit](https://github.com/Circumsized/oci-arm-kit)、[oci-arm-catcher](https://github.com/deeplabua/oci-arm-catcher)、[oci-helper](https://github.com/Yohann0617/oci-helper) 和 [oci-start](https://github.com/doubleDimple/oci-start)。
