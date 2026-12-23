# logistics-track 物流小助手

后台服务：监听 IM 群里的预报 xlsx / 面单图片 / 文字配对，自动录单、抓 UPS/DHL/FedEx 官网轨迹、按运单新增节点推群并通过 VPS 私信和邮件通知对应销售，并提供受保护的运营工作台。

## 服务端按包裹查件

Docker 默认按包裹排期。群消息录单后，tracking_worker.py 分别领取到期包裹并直接回填。运营后台「查件监控」提供员工电脑补查、核对结果回填和重新排队。见[启用与回退说明](docs/package-tracking-queue.md)。

## 物流节点通知

- 每次成功回填按订单、运单、绑定版本、节点时间、地点和动作去重。新增多个节点时按时间逐条创建任务。同一节点的重复查询、列表重排和 ETA 变化不触发通知。无结构化扫描明细时，只通知已确认的状态变化。新增、配对及换单按实际变更通知，静默配对除外。
- 旧包裹优先用上次保存的轨迹作为基线。没有基线时不批量补发历史，首次确认状态变化或新绑定运单取最新节点。新绑定后有明确发生时间的多个节点逐条发送。任务和运单更新在同一个 SQLite 事务中提交。
- 在服务账号权限内查近 365 天的销售订单，先精确匹配订单号，XSD 数字后缀分单无精确记录才查母单。每位参与销售按销售用户 ID 去重，并在 VPS 在职内部通讯录核验。只发到该 ID 的企业邮箱或主邮箱中的 @vertu.cn 地址。无法唯一确认时保留任务，禁止按姓名猜测。
- 物流追踪群使用物流小助手专家机器人。每次发送批次核验 CHANNEL_ID、群名、BOT_APP_ID 和机器人启用状态。个人 VPS 通知由 BOT_APP_ID 指定的物流小助手发送。部署文件 deploy/.env 需配置 SMTP_HOST、SMTP_PORT、SMTP_USER 和 SMTP_PASS，使用 SMTP over TLS。EMAIL_TO 只用于运维告警。
- 在运营后台「通知回执」查看群通知、匹配订单销售、私聊通知、邮件通知。不同渠道分别重试，最多 10 次。发送后回执不确定的任务保留为 unknown，先核实再处理。邮件回执只表示 SMTP 服务已接收。
- 可用 `python tracking-pipeline.py notify --dry --channel-id "$CHANNEL_ID"` 查看待发任务。预览不发送，也不会触发销售查询。销售匹配成功后才会生成个人私信和邮件任务。

## 原批处理工作流（TRACK_QUEUE_ENABLED=0）

```
群消息 ──► logi-watcher.py ──┬─ xlsx ──► tracking-pipeline.py ingest-forecast
                             ├─ 图片 ──► inbox ──► ocr_label.py(Qwen 多模态) ──► ingest-pair
                             └─ 文字 XSD…==1Z… ──► ingest-pair
                                          │
                                          ▼ 有新料即拉起
                              auto-track.py
                                ├─ track_all_ups.py   按承运商/单号抓 UPS、DHL、FedEx 官网 → SQLite 文档
                                ├─ wire_results.py    按运单版本回填台账
                                ├─ alert.py           海关扣关/退回/异常 推群警告
                                ├─ sync_sheet.py      同步云文档表格
                                ├─ backup.py          台账 zip 上传 V盘
                                └─ tracking-pipeline.py notify   运单新增节点 → 推群 + 私信 + 邮件
```

- 台账唯一：`data/shipments.db`。旧 JSON 在首次启动时幂等迁移。消息、OCR、工作任务和通知均使用持久队列与租约。
- 官网抓取用 `patchright` 有头 Chromium（窗口移出屏幕 / 容器内 Xvfb）拦截官方 JSON 接口。FedEx 与 DHL 使用同一模式，无需 API 凭据；可用 `FEDEX_PROXY` 指定无认证出口。带用户名密码的 SOCKS5 应配置为 Xray 上游（`XRAY_PROTOCOL=socks5`、`XRAY_USER`、`XRAY_PASS`），由本地无认证 SOCKS 端口供浏览器使用。
- 运单绑定带版本，旧运单结果不得覆盖新绑定；承运商未知状态保持未知，不猜测为运输中。
- 一单支持多个包裹；单个包裹签收时订单为“部分签收”，全部包裹签收后才为“签收”。
- 工作台提供订单、详情、异常待办、通知回执和运营日报。所有写操作记录操作者与原因。

## 文件

| 文件 | 作用 |
|---|---|
| `tracking-pipeline.py` | 核心管线：`ingest-forecast` / `ingest-pair` / `track-update` / `rematch` / `list` / `notify` |
| `logi-watcher.py` | 群监听长驻，拉起 `auto-track.py` |
| `auto-track.py` | 自动闭环编排（`--mode full\|incremental`，`--skip-track`） |
| `ups_track.py` / `dhl_track.py` / `fedex_track.py` | 单票官网抓取，返回 `{ok, stage, status_en, detail}` |
| `track_all_ups.py` / `track_retry.py` | 批量抓取 / 只补抓失败单 |
| `ocr_label.py` | 面单 OCR → 配对入库 |
| `reconcile.py` | 每日对账报告，未匹配单自动重新匹配录单人 |
| `org_refresh.py` | 刷新组织人员快照；同名人员不自动私聊 |
| `proxy-watchdog.py` | 出口代理看门狗，主节点挂自动切备节点，双挂告警 |
| `storage.py` / `robust.py` | SQLite 事务、任务租约、系统级文件锁与安全子进程 |
| `admin_server.py` / `operations.py` | 运营工作台、停滞/抓取失败待办和日报 |
| `backup.py` / `restore_backup.py` | 一致性备份、SHA-256 校验与恢复演练 |
| `deploy/` | Dockerfile、entrypoint、compose、`.env.example` |
| `SKILL.md` | 面向 Agent 的操作手册与踩坑记录 |

## 本地运行

```bash
pip install -r deploy/requirements.txt
python -m patchright install chromium
# vertu-cli 需在 PATH 且已登录
python logi-watcher.py --channel-id <群ID> --bot-app-id <bot> --interval 30
# 单票测试
python ups_track.py 1Z...
python dhl_track.py 9941305430
python fedex_track.py 876543210123
```

## 部署（Docker）

现有生产服务升级先 `git fetch origin master`，再使用 `python deploy/release.py <完整 master SHA> --docker-host <可信管理面地址> --expected-image <当前镜像 ID>` 预检；加 `--execute` 才发布。脚本验证该提交的 CI，通过 `git archive` 导出固定提交（不包含工作区未提交文件）上传构建，保存备份，复用当前配置，保留旧容器，健康失败自动回滚。镜像 OCI revision 与 `/healthz.release` 均可核对实际代码版本。Docker 管理面仅在受信任网络使用，勿公开暴露。

本轮回归与线上验收流程见 [ACCEPTANCE-20261023.md](ACCEPTANCE-20261023.md)。以下命令用于首次创建服务。

发布脚本还在本机下载固定版本的官方 Xray 包，验证仓库内固定 SHA-256 后加入临时构建上下文，避免依赖第三方 GitHub 下载镜像；Docker 构建中再次验证同一摘要。临时文件在构建结束后清理。已有官方 ZIP 时可加 `--xray-bundle <本地文件>` 复用；仍按待发布提交中的固定摘要和大小上限校验，截断或被修改的包会在切换服务前被拒绝。

```bash
cp deploy/.env.example deploy/.env   # 填 Vertu 认证 / XRAY_* 出口节点 / OCR_* 等
docker build -f deploy/Dockerfile -t logistics-track:latest .
docker run -d --name logistics-track --restart unless-stopped \
  --shm-size=1g --memory=1536m --memory-swap=2048m --env-file deploy/.env \
  --log-opt max-size=20m --log-opt max-file=3 \
  -p 127.0.0.1:8080:8080 \
  -e BACKUP_DIR=/app/backups -v logistics-data:/app/data -v logistics-tmp:/app/tmp \
  -v logistics-backups:/app/backups logistics-track:latest
```

自愈：watcher 每轮成功轮询刷新 `data/.watcher-heartbeat`。超过 `WATCHER_STALE_MIN`（默认 10）分钟未更新，入口脚本结束主进程，由 Docker 重启容器；`docker ps` 的 HEALTHCHECK 使用同一阈值，并通过 `/healthz` 检查管理进程和 SQLite。

恢复演练必须先停止服务，再运行 `python restore_backup.py <backup.zip> --data-dir data --force`，随后执行 SQLite `PRAGMA integrity_check` 并核对订单计数。

默认备份写入持久卷 `/app/backups`，并按 `BACKUP_RETENTION_DAYS`（默认 30 天）清理过期的 `logistics-backup-*.zip`。配置 `BACKUP_UPLOAD=1` 才额外上传 V 盘；远端身份不可用时本地备份仍会保留，任务返回失败并重试。

备份压缩包完整写入并同步到磁盘后才原子替换目标文件，写入失败不会破坏已有备份。恢复前校验附件路径，拒绝通过符号链接越出指定目录，或把附件写到数据库及其 WAL/SHM/恢复备份路径。

## 运营工作台

设置随机 `ADMIN_TOKEN` 后工作台才启动。端口只发布到服务器 `127.0.0.1`，通过 SSH 隧道访问：

```bash
ssh -L 8080:127.0.0.1:8080 <server>
```

浏览器打开 `http://127.0.0.1:8080/orders`，页面会跳转到可视化登录页。首次使用用户名 `admin`、密码 `ADMIN_TOKEN`。默认登录有效期为 12 小时，可用 `ADMIN_SESSION_HOURS` 调整；退出登录、停用账号、修改密码或角色后，旧会话立即失效，服务重启也会清除已有会话。脚本调用仍兼容 HTTP Basic Auth。经 HTTPS 反向代理访问时设置 `ADMIN_COOKIE_SECURE=1`；只有代理会覆盖并清洗 `X-Forwarded-For` 时才设置 `ADMIN_TRUST_PROXY=1`。当前仅通过 SSH 隧道访问时两项均保持为 `0`。

在 PDCA 物流中心点击“打开运营后台”会进入同域的 `/logistics-admin/orders`。后台提供订单筛选与包裹轨迹、异常待办、通知回执、日报和权限管理；页面只执行现有接口支持的操作。官网无数据或抓取失败会单独标出，不会补造轨迹。PDCA 登录与物流后台登录仍是两层独立校验。

`admin` 是受保护的应急账号；修改 `ADMIN_TOKEN` 并重启服务会同步轮换其密码。管理员可在“权限管理”中新增、停用其他账号或调整角色；密码仅保存 PBKDF2 哈希，操作审计使用已认证账号，且账号变更与审计在同一事务提交。

| 角色 | 权限 |
| --- | --- |
| `admin` | 查看数据、处理订单和异常、管理账号与角色 |
| `operator` | 查看数据、处理订单和异常 |
| `viewer` | 只读查看 |

停滞阈值分别由 `STALL_HOURS_UPS/DHL/FEDEX` 配置，数据过期阈值由 `TRACKING_DATA_MAX_AGE_HOURS` 配置；缺少阈值时显示 `N/A` 且不生成对应结论。

OCR 进程超时、退出异常或返回损坏数据时最多按 `OCR_MAX_ATTEMPTS` 重试，默认 3 次；OCR 正常完成但无法得到完整订单与运单配对时，原件直接进入工作台“人工审核”，不重复消耗识别资源。云表格同步依赖企业成员身份，失败会保留错误日志，但不再回滚已经完成的物流抓取、台账回填、备份和通知。

FedEx、DHL 和 UPS 均从官网页面获取状态，失败时不会猜测结果。UPS 与 FedEx 抓取失败时最多尝试两次。明确要求验证或拒绝访问时交由员工处理。

或 `cd deploy && docker compose up -d`。容器入口自动：Xvfb → xray 代理 → 看门狗 → 定时巡检（`TRACK_TIMES`）/ 每日对账（`RECONCILE_HOUR`）/ 每周日组织刷新 → 前台 watcher。

内存红线：宿主机小内存时务必限死 `--memory` 与 `--shm-size`，浏览器并发固定 2。

## 环境变量

见 `deploy/.env.example`，全部变量均有注释。必填：`VERTU_*` 四项、`CHANNEL_ID`。内置出口代理填写 `XRAY_PASS`；上游为 SOCKS5 时另填 `XRAY_PROTOCOL=socks5` 和 `XRAY_USER`。不启用内置代理时保留外部 `UPS_PROXY` 配置，未配置则直连；能否抓取仍须在实际服务器验证。
