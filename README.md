# TronEnergy

基于 TRON Stake 2.0 的 Energy / Bandwidth 租赁平台，Python + PostgreSQL + Redis，提供 API 和 Telegram 私聊客户端。

第一版已实现核心 API、报价与订单、事务预占、持久任务、链委托/回收适配、隔离签名、费用估算和日志审计。默认关闭签名和广播，当前为测试网验收版本，主网执行尚未开放。

- [运行、API 和实现边界](docs/implementation-v1.md)
- [系统运行原理与全流程测试指南](docs/testing-guide.md)
- [主流程 API 接口文档](docs/api-main-flow.md)
- [设计文档](docs/design-v1.md)
- [服务说明](services/README.md)
- [Telegram 客户端设计](docs/telegram-client-v1.md)
- [Telegram 配置、部署与验收](docs/telegram-client-operations.md)
- [TRX 支付匹配、自动交付与部署](docs/payments/README.md)

## Telegram 客户端

已实现邀请绑定、中文租赁向导、订单分页/详情/二次确认取消、资源查询、TRX / 白名单 TRC-20 费用估算和订单状态通知。默认仍由运营通过管理员 API 人工审批；开启 `TE_PAYMENTS_ENABLED` 后支持付款地址与精确 TRX 金额匹配、短期资源预占和确认到账后自动交付。Bot 不持有管理员凭据，异常款与退款由运营处理，详见支付 README。

更新版本需先执行数据库迁移 `003_telegram.sql`。新订单默认锁价 30 分钟供人工审批；旧订单沿用原报价截止时间，不自动延长。新增字段与旧写入代码不兼容，部署时先停止旧应用，再迁移和启动新镜像。

准备 BotFather Token、独立 Webhook secret 和 `config/local/telegram-customers.json`（租户 ID → 客户 API Key），然后：

```bash
docker compose --env-file .env -f deploy/compose/compose.yaml --profile telegram up -d --build
docker compose --env-file .env -f deploy/compose/compose.yaml exec telegram-worker \
  python -m tronenergy_telegram.cli invite --tenant customer-001 --user-id 123456789
```

HTTPS 反向代理配置完成后，显式执行 `python -m tronenergy_telegram.cli register-webhook`。服务启动不会自动注册 Webhook。开发环境也支持单实例长轮询，具体命令、凭据隔离和故障处理见 [运行指南](docs/telegram-client-operations.md)。

## 安装

```bash
python -m venv .venv
# 激活虚拟环境后
python -m pip install -r requirements.lock
python -m pip install --no-deps -e .
```

复制 .env.example 为 .env 并设置凭据，按运行说明准备数据库、Redis 和测试网配置。

```bash
python -m tronenergy_storage.migrate
python -m pytest -q
```

也可使用 deploy/compose/compose.yaml 启动开发环境；签名禁用时配置空的 config/local/signer.key 即可。不要提交私钥。

## CI 镜像发布

在 GitHub 仓库的 **Settings → Secrets and variables → Actions → Variables** 中设置 `IMAGE_PUSH_TARGET`：

| 值 | 推送目标 |
|---|---|
| `aliyun` | 仅阿里云 |
| `ghcr` | 仅 GHCR |
| `both`（未设置时默认） | 两个仓库 |

变量值使用小写，其他值会导致 CI 校验失败。每个选中的仓库均发布 `latest` 和 `sha-<提交SHA>`；GHCR 路径为 `ghcr.io/<仓库所有者>/<仓库名>`（小写）。仅独立 CI 的 push 和手动运行发布镜像，PR 不推送。

阿里云使用 `REGISTRY_USERNAME` / `REGISTRY_PASSWORD` Secrets；GHCR 使用内置 `GITHUB_TOKEN`。选择 `ghcr` 时不会登录阿里云，也不需要阿里云仓库凭据。

CD 使用独立仓库变量 `IMAGE_PULL_SOURCE` 选择拉取来源：`aliyun`（默认）或 `ghcr`。登录凭据和镜像地址随来源切换，固定拉取当前提交的 `sha-<提交SHA>`，并在拉取成功后才停止旧服务。GHCR 拉取使用本次工作流的 `GITHUB_TOKEN` 和 `packages: read` 权限，临时登录配置在部署结束后清理。

常用组合：

| `IMAGE_PUSH_TARGET` | `IMAGE_PULL_SOURCE` | 行为 |
|---|---|---|
| `aliyun` | `aliyun` | 推送并从阿里云部署 |
| `ghcr` | `ghcr` | 推送并从 GHCR 部署 |
| `both` | `aliyun` 或 `ghcr` | 两边推送，从指定仓库部署 |

拉取来源必须包含在推送目标中，不匹配时 CI 提前报错。GHCR-only 模式现在也会执行 CD。若 GHCR 包已有独立权限设置，需允许当前仓库的 Actions 读取和写入该包。

### 部署服务器代理

在仓库 Actions Variables 中按需设置以下值，地址必须从最终部署服务器可访问（`127.0.0.1` 指部署服务器自身）：

```text
DEPLOY_HTTP_PROXY=http://127.0.0.1:7890
DEPLOY_HTTPS_PROXY=http://127.0.0.1:7890
DEPLOY_NO_PROXY=内网域名,内网IP
```

`7890` 仅为示例，使用实际 HTTP 代理监听端口；HTTPS 请求通过 HTTP 代理时，地址仍可使用 `http://`。包含代理账号密码时，将 `DEPLOY_HTTP_PROXY` / `DEPLOY_HTTPS_PROXY` 放入同名 Secrets，优先于 Variables。

CD 通过 SSH 标准输入传递这些值，在最终部署服务器的部署 Shell 中导出大小写两套代理环境变量。未配置的 HTTP/HTTPS 代理保留远程已有值；配置代理或 `DEPLOY_NO_PROXY` 时，绕过列表自动包含 `localhost,127.0.0.1,::1`。本机健康检查仍使用 `--noproxy '*'`。这些变量不会自动注入业务容器，也不设置 SSH 跳板代理。

**镜像拉取还需要 Docker daemon 代理。** Shell 中的 `export` 不会改变已运行的 Docker 服务。若服务器尚未配置，普通 Linux systemd Docker 可在 `/etc/systemd/system/docker.service.d/http-proxy.conf` 中设置（保留已有配置，按实际地址修改）：

```ini
[Service]
Environment="HTTP_PROXY=http://127.0.0.1:7890"
Environment="HTTPS_PROXY=http://127.0.0.1:7890"
Environment="NO_PROXY=localhost,127.0.0.1,::1"
```

创建该目录后保存配置，在允许重启 Docker 的维护时间执行：

```bash
sudo systemctl daemon-reload
sudo systemctl restart docker
```

已有 `daemon.json` 的代理配置优先于服务环境变量；Rootless Docker 使用用户级 systemd，路径和命令不同。参见 [Docker daemon 代理配置](https://docs.docker.com/engine/daemon/proxy)。CD 不自动修改或重启 Docker 服务，避免每次部署影响同机其他容器。仅设置 GitHub Variables 不能替代上述 daemon 配置。

## 目录

```text
services/       api、rental、chain、signer、observer、telegram
packages/       domain、storage、observability
migrations/     PostgreSQL 版本化 SQL 迁移
config/         环境配置位置
tests/          单元、数据库集成、测试网验证位置
deploy/         统一容器镜像与 Compose
docs/           设计和运行文档
```
