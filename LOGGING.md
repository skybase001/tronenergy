# 日志输出配置

应用日志默认写 stdout（此前 logging.StreamHandler 默认写 stderr）。所有服务共用：

```dotenv
TE_LOG_OUTPUT=file
TE_LOG_DIR=logs
TE_LOG_MAX_BYTES=10485760
TE_LOG_BACKUP_COUNT=5
```

TE_LOG_OUTPUT 只允许 stdout 或 file，默认 stdout，不同时写两份。文件模式自动创建目录，写入 UTF-8 JSON Lines；每个进程使用自己的服务名作为文件名。目录不可写或配置非法时启动失败，不会静默丢弃日志。

文件包括 api-service.log、rental-service.log、chain-service.log、signer-service.log、telegram-service.log、rental-worker.log、observer-worker.log、payment-worker.log、telegram-worker.log。Telegram 运维命令/轮询使用 telegram-cli.log。

每个文件默认 10 MiB，保留 .log.1 至 .log.5，总量约每服务 60 MiB。TE_LOG_LEVEL（Telegram worker 使用 TE_TG_LOG_LEVEL）继续控制级别。JSON 中 service 字段仍表示原 logger 名，文件名表示所属服务进程。

## Docker Compose

在实际部署使用的 deploy/compose/.env 配置：

```dotenv
TE_LOG_OUTPUT=file
TE_LOG_HOST_DIR=./logs
TE_LOG_MAX_BYTES=10485760
TE_LOG_BACKUP_COUNT=5
```

Compose 将宿主机目录挂载到容器 /var/log/tronenergy，并固定容器 TE_LOG_DIR 为该路径。默认宿主机位置为 deploy/compose/logs；可用绝对路径如 /var/log/tronenergy。确保容器运行用户有写权限。部署新版镜像后重建服务，使环境变量和挂载生效；单纯 restart 不会更新容器配置。

```bash
docker compose -f deploy/compose/compose.yaml up -d
# 从仓库根目录查看默认路径
tail -F deploy/compose/logs/telegram-worker.log
```

恢复控制台输出：设置 TE_LOG_OUTPUT=stdout 后重建对应容器。已有日志保留，不会被自动删除。

Uvicorn 在应用导入完成后的运行和访问日志会使用相同目标。Python print、CLI 命令结果、应用配置生效前的启动失败，以及第三方直接写标准流的输出不属于 Python logging，仍可能出现在容器控制台。此功能不会重定向整个进程的 stdout/stderr。

RotatingFileHandler 适用于每个文件一个写入进程（当前 Compose 每服务单进程）。同一服务多副本或 Uvicorn 多 worker 时，应为各实例配置不同日志目录，避免同时轮转同一文件。
