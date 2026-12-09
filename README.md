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
