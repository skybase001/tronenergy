# Telegram 客户端 V1 运行指南

本实现对应 [telegram-client-v1](telegram-client-v1.md)，使用现有 httpx 直接调用 Telegram Bot API，不增加 aiogram 依赖。逻辑集中在 `handlers.py`，持久化在 `repository.py`，Webhook 和 Worker 分别运行。未实现自动审批；不提供“已付款”按钮，因此也不新增付款声明接口。当前使用测试网人工演练，不引导真实付款。

## 自动注册（新版）

用户首次私聊发送 `/start`（或其他普通消息）时自动创建独立客户并绑定 Telegram ID，无需邀请、手动生成 Key 或逐个修改 `TE_API_KEYS`。账户与随机客户凭据持久化在 PostgreSQL，重启不重新注册。订单仍需人工审批。

升级前停止应用写入，使用新版本运行 `python -m tronenergy_storage.migrate`，应用新增迁移 `004_telegram_registration.sql` 后再启动 API 和 Telegram Worker。两者必须访问相同的业务数据库/schema；若使用专用数据库角色，Worker 需拥有 `telegram_customers` 的 SELECT/INSERT 权限，API 需拥有该表及 `telegram_bindings` 的 SELECT 权限。新表包含私密 API 凭据，禁止公开或输出到日志。

现有邀请绑定与静态客户 Key 继续兼容；下文邀请命令仅用于旧流程。已停用账户不会自动重新激活。新用户不需要客户凭据 JSON；若沿用本仓库 Compose 的 secret 挂载，仍需保留源文件 `telegram_customers`，纯自动注册部署可以填 `{}`，已有客户则保留原映射。

## 1. 准备配置

通过 BotFather 创建测试 Bot，取得 token；数字 bot ID 是 token 冒号前部分，注册和轮询命令会用 getMe 核对。独立生成 Webhook secret，例如 `python -c "import secrets; print(secrets.token_urlsafe(32))"`。

| 环境变量 | 用途 |
|---|---|
| TE_TG_BOT_ID | Bot 的数字 ID，必须正确 |
| TE_TG_BOT_TOKEN | BotFather 提供的凭据，不可写入源码 |
| TE_TG_WEBHOOK_SECRET | Webhook 请求鉴别，32–256 位字母数字、下划线或连字符 |
| TE_TG_WEBHOOK_PUBLIC_URL | 完整 HTTPS URL，例如 https://bot.example.com/telegram/webhook |
| TE_TG_MODE | webhook（默认）或 polling，不能同时接收 |
| TE_TG_API_BASE_URL | 客户 API 网关地址；Compose 内固定为 http://api-service:8000 |
| TE_TG_CREDENTIALS_FILE | JSON 凭据文件路径，只给 Worker 挂载 |
| TE_TG_DATABASE_URL | Compose 可选的 Bot 专用数据库 DSN；本地进程使用 TE_DATABASE_URL |
| TE_TG_SUPPORT_USERNAME | 客服账号或说明 |
| TE_TG_INVITE_TTL_SECONDS | 邀请有效期，默认 900 秒 |
| TE_TG_SESSION_TTL_SECONDS | 草稿/按钮有效期，默认 900 秒 |
| TE_TG_ORDER_POLL_SECONDS | 每租户轮询间隔，默认 15 秒，最低 15 秒 |
| TE_TG_LOG_LEVEL | Worker 日志级别，默认 INFO，DEBUG 可查看幂等回放 |
| GitHub Actions 变量 DEPLOY_TELEGRAM_ENABLED | CD 是否包含两个 Bot 服务，默认 false；本地启动使用 --profile telegram |
| TE_APPROVAL_TTL_SECONDS | 后端新订单人工审批窗口，默认 1800 秒 |
| TE_TOKEN_METADATA | 后端代币目录：symbol、contract_address、decimals；地址必须在 TE_TOKEN_CONTRACTS 中 |

后端网关配置 `TE_API_KEYS={"独立客户密钥":"customer-001"}`，Bot 文件内容：

```json
{"customer-001":"与网关相同的独立客户密钥"}
```

保存为 `config/local/telegram-customers.json`，已加入 gitignore。限制文件读取权限，确保容器 UID 10001 可以读取挂载 secret。不要将管理员 Key 放入这个文件。每个客户独立 tenant；禁止多个客户共享一个 tenant。修改凭据文件后后续请求重新读取，网关静态映射改变需要重启网关。

代币目录示例结构：`[{"symbol":"TEST","contract_address":"运营核验的该网络合约地址","decimals":6}]`。没有核验元数据的代币不会出现在菜单中；TRX 固定 6 位。所有显示金额精确转整数，超出精度拒绝，不截断。

## 2. 数据库和部署

先备份数据库，停止旧应用写入，运行 `python -m tronenergy_storage.migrate`，再启动新版本。不要修改已经执行的 001/002 迁移。003 增加订单审批截止时间和资源数量，并创建 `telegram_*` 表；旧订单截止时间回填原报价有效期，过期未审批订单由 rental-worker 转为 EXPIRED，保留审计记录。

Compose 的 Bot 服务不继承后端 `.env` 全部内容，不注入管理员、内部服务、签名 token 或私钥；Webhook 不挂载客户凭据文件。开发默认共享数据库账号，部署前建议建立专用 PostgreSQL 角色，并将 `TE_TG_DATABASE_URL` 指向它。该角色只需连接目标数据库、使用业务 schema，以及 `telegram_*` 表的 SELECT/INSERT/UPDATE/DELETE 和 `telegram_audit_id_seq` 的 USAGE。不得授予 orders/reservations/chain_operations 的写权限。迁移仍由原迁移角色执行。

```bash
docker compose --env-file .env -f deploy/compose/compose.yaml --profile telegram up -d --build
```

将 HTTPS 反向代理转发到 `127.0.0.1:8004/telegram/webhook`，保留 `X-Telegram-Bot-Api-Secret-Token` 请求头，限制 body ≤64 KiB，在代理层设置合理请求速率。只有提交 Inbox 成功后才返回 200，DB 故障返回失败供 Telegram 重试。

```bash
docker compose --env-file .env -f deploy/compose/compose.yaml exec telegram-worker \
  python -m tronenergy_telegram.cli register-webhook
```

CD 在 GitHub Actions 变量 `DEPLOY_TELEGRAM_ENABLED=true` 时将 telegram-service、telegram-worker 加入部署集合，先拉取镜像、停应用、运行迁移，再启动应用。服务器 Compose 文件需要同步此版本；CD 不自动复制该文件，也不自动注册 Webhook。数据库和 Redis 必须预先运行。健康检查默认访问容器内 8000 端口，如使用自定义 Compose 端口需同步修改检查地址。

## 3. 邀请客户

```bash
docker compose --env-file .env -f deploy/compose/compose.yaml exec telegram-worker \
  python -m tronenergy_telegram.cli invite --tenant customer-001 --user-id 123456789
```

命令只在操作者终端输出一次性 `/start <token>`。让指定客户在 Bot 私聊发送它，也可私密发送 `https://t.me/<bot用户名>?start=<token>`。数据库只存 token 哈希。省略 --user-id 时，持有邀请者可消费它；建议预绑定。V1 每个 Bot 的一个 tenant 只绑定一个用户。

停用访问：`python -m tronenergy_telegram.cli revoke --user-id 123456789`。不会取消已有订单或中断回收。V1 停用绑定保留占位，换账号需运营审计处理旧绑定及凭据，不提供自动覆盖。

## 4. 客户操作

- `/rent`：选择 Energy / Bandwidth → 地址 → 资源数量 → 租期 → 查看报价 → 确认下单。
- `/orders`：每页 5 条，查看完整订单、租期、北京时间、交易链接、退款登记；未审批订单可二次确认取消。
- `/resources`：查看地址激活情况、可用 Energy / Bandwidth。
- `/estimate`：选择资产 → 发送地址 → 接收地址 → 人类金额；按单签名估算，不发送交易。
- `/cancel`：退出输入草稿，不取消订单。`/help` 显示客服。

创建订单仍是 PENDING_APPROVAL；运营按已有管理员 API 流程核实、批准。审批窗口内锁价但不预占库存。只有 ACTIVE 才提示到账。超时订单不自动重新下单或加价；如果客户在线下进行了付款，运营单独核实处理。

## 5. 开发长轮询

设 `TE_TG_MODE=polling`，停止 Webhook 接收器；保持 Worker 运行。在具备 Bot token 的同一环境中：

```bash
python -m tronenergy_telegram.cli delete-webhook
python -m tronenergy_telegram.cli poll
```

Compose 可用 `docker compose ... run --rm --no-deps telegram-worker python -m tronenergy_telegram.cli poll` 启动额外的前台接收进程。每 Bot 仅一个 poller，数据库 advisory lock 阻止重复接收实例。offset 仅在持久化后推进，重启重复投递通过 Inbox 主键去重。本地 Telegram 专用配置从进程环境读取，不自动加载 .env；Compose 已显式注入变量。

## 6. 恢复、通知和观测

用户动作使用 PostgreSQL 会话 advisory lock 串行；事务不跨网络调用。会话版本拒绝陈旧写入，持久 operation_id 保护外部 POST。进程死亡释放锁，后继 Worker 读取原动作并沿用原幂等键；不依赖 Redis 保存会话。UNKNOWN 请求会阻塞该用户后续输入直至恢复，避免误认为失败而再下单。数据库断连时会话版本与 API 幂等共同防重。

通知通过 Outbox 发送。发送成功但保存 message_id 前崩溃可能重复消息；消息重复不重复下单。V1 采用发送新消息，不编辑旧消息；旧按钮通过会话版本失效。429 遵守 retry_after；403 标记不可达，停止该用户通知。其他发送错误最多重试 10 次后进入 BLOCKED，运营检查后可重置通知任务，但不要重置业务动作或幂等键。

每租户每轮查询一笔订单，轮转分摊请求量；订单多时单笔通知延迟随数量增加。人工退款未完成的终态继续跟踪。长租在轮询捕获到距到期 5 分钟内时提醒；短租不提醒，繁忙租户可能错过提醒，订单回收不受影响。

`python -m tronenergy_telegram.cli status` 查看待处理更新、UNKNOWN 动作和通知状态；`cleanup` 清理完成超过 7 天的 Inbox、过期邀请及可安全清除的回调。动作、跟踪、通知与审计按运营数据保留策略归档。常规日志不含消息正文、邀请、API Key 或 Bot token；可用错误码、update_id、operation_id、request_id 定位。

`/health/live` 是存活，`/health/ready` 只验证数据库；不代表 Telegram 出口、网关、RPC 或资源池可用。外部可用性应结合 status、重试日志及只读验收监控。

## 7. 菜单按钮重复点击分类（第一轮已实施）

第一轮已实现导航与查询按钮重复点击；部署新版 Worker 后生效。流程选择和业务提交按钮仍校验有效期及会话版本。旧回调记录存在且用户、聊天和消息归属一致时，7.1 的按钮不受旧会话版本或按钮 TTL 限制。当前 cleanup 会清理过期超过 7 天且没有该用户待处理消息的回调，已清理按钮会提示重新打开菜单。

### 7.1 允许重复点击的导航与查询按钮

这些按钮可放宽对旧会话版本的限制，每次点击重新读取最新数据或明确开启新流程，不复用旧页面的业务结果。

| 按钮 | 点击旧按钮时的预期行为 |
|---|---|
| 帮助 / 客服、首页、返回首页 | 展示最新帮助或首页 |
| 我的订单、上一页、下一页 | 查询当前订单列表；列表变化后允许展示空页并提供返回入口 |
| 查看订单、订单详情、刷新、返回详情 | 根据订单 ID 查询最新状态，同时校验订单归属 |
| 租赁资源、重新租赁 | 开始新的租赁流程，明确提示替换未提交草稿 |
| 查询资源 | 重新进入地址输入步骤 |
| 费用估算、重新估算 | 重新进入资产选择步骤 |
| 再租一单 | 读取原订单信息创建新草稿，重新选择租期并报价，不直接下单 |
| 取消订单 | 查询订单最新状态；仅当仍可取消时展示新的二次确认页面，不直接执行取消 |

“取消订单”是打开确认页，“确认取消”才是业务提交，两者不能采用相同的放行规则。

### 7.2 依赖草稿的流程选择按钮

这些按钮暂不直接放开旧页面。若要支持重复点击，必须明确重启流程或绑定完整的草稿上下文，不能只跳过版本校验。

| 按钮 | 约束及可选改进 |
|---|---|
| Energy / Bandwidth | 依赖租赁步骤；可以改成重新开始该资源的租赁，但不能悄悄修改另一份当前草稿 |
| TRX / USDT 等资产选择 | 依赖估算步骤；可改成重新开始该资产的估算。当前代币回调用目录数组下标，放开旧按钮前需改为稳定的网络及合约标识，并重新校验白名单，避免配置顺序变化后选错代币 |
| 租期选择 | 依赖资源、数量和地址，只允许匹配当前有效草稿的选择 |
| 修改地址 | 必须明确对应哪份草稿，旧页面不能修改新的订单草稿 |
| 重新报价 | 依赖原租赁参数；仅用于有效草稿，或基于完整参数快照重新开始流程 |

### 7.3 必须严格保护的业务提交按钮

| 按钮 | 重复点击的预期行为 |
|---|---|
| 确认下单 | 首次提交校验草稿及报价有效期；已成功则展示原订单，不能再次创建订单；结果未知时沿用原操作及幂等 Key 恢复 |
| 确认取消 | 校验订单归属和最新状态；已取消则提示已取消，不重复执行副作用；旧确认页不得绕过当前状态检查 |

### 7.4 配套交互规则

- 旧按钮失效提示不推进会话版本，避免连带使最新菜单失效；提供“打开菜单”按钮。
- 帮助、首页、订单列表及详情查询保留草稿、会话版本和原有效期，不延长已有报价或草稿寿命。开始新租赁、查询资源、估算或再次租赁时替换草稿；`/cancel` 明确退出输入。
- 可重复点击不代表绕过认证：仍需校验 Bot、用户、聊天、消息归属及账户状态；订单操作还需校验 tenant 归属。
- 回调记录已清理或无法识别时，提供重新打开菜单的入口，不猜测或执行旧动作。回调保留周期需与可重复点击策略协调。
- 未知下单结果的恢复保护继续保留，不允许通过旧导航按钮覆盖正在恢复的业务请求。
- 第一轮已开放 7.1 的导航与查询按钮，7.2 的流程按钮及 7.3 的业务提交按钮继续严格校验。7.3 中“旧确认下单按钮展示原订单”属于后续体验改进；当前旧确认按钮仍提示使用最新页面，不会重复创建订单。

## 8. 验收

安装依赖后执行 `python -m pytest -q`。设置 `TE_TEST_DATABASE_URL` 可运行隔离 schema 的 PostgreSQL 集成测试，覆盖邀请、Webhook 重投、按钮隔离、重复确认、未知结果重试、审批窗口、429/403。

部署验收依次检查：邀请绑定 → /resources → TRX/白名单代币估算 → 两类资源下单 → 人工审批 → ACTIVE → 到期回收 → COMPLETED → 消息通知。真实 Telegram 和测试链验收需要运营配置 token、HTTPS 和已激活测试地址；本地自动测试不会发送真实 Telegram 消息或广播链上交易。
