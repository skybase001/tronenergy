# TRX 支付：付款地址 + 精确金额

纯 Telegram 交互，无前端签名或支付合约。用户先填写付款地址，再生成付款单；服务器监听固定收款地址的原生 TRX 入账，确认匹配后自动安排租赁。

## 实现边界

- 仅支持入块并执行成功的原生 TRX `TransferContract`。不支持 USDT/TRC20、合约内部转账、分笔累计、交易所提现或第三方代付的自动匹配。
- 付款地址是用户声明，不证明钱包所有权，也不建立永久归属。必须在付款单生成之后付款，不允许拿历史交易哈希直接认账。
- 每个客户最多一张 WAITING 付款单；同一网络的同一付款地址最多一张。填写地址可能被他人恶意暂时占用，需要运营结合限流、全局预占上限管理。
- 系统在基础租金上增加 1～9999 SUN（0.000001～0.009999 TRX）作为识别尾差，用户确认后计入实收，不自动返还。精确金额、尾差和截止时间会明确展示。财务按 `expected_amount_sun` 对账，不只看订单 `price_sun`。
- 相同网络、收款地址的精确金额永久不复用，包括已取消、过期及已完成记录。相同基础价格最多有 9999 个金额槽，且可能与其他价格区间重叠；耗尽返回 `PAYMENT_AMOUNT_EXHAUSTED`，不能删除历史记录来强行复用。长期规模化需扩展编码方案或受控更换收款地址。
- 模块默认关闭，不开启签名/广播，不解除现有主网执行限制。先在 Nile 验收。

## 流程与数据

```text
报价 → 填付款地址 → 刷新报价 → 同意尾差并生成付款单
 → 检查单个资源池容量并事务预占（HELD）
 → 订单 WAITING_PAYMENT，付款单 WAITING
 → 监听到准确的成功入块付款 → 付款单 PAID
 → 复核预占和链上容量，创建唯一 DELEGATE 任务
 → 订单 RESERVED，付款单 FULFILLED
 → 原有 Worker 交付 → ACTIVE → 到期回收
```

`FULFILLED` 表示已安排交付任务，不是已到账；只有订单 `ACTIVE` 表示资源已交付。库存不足时创建事务回滚，不展示可付款信息。当前不跨多个池拆分交付。

已付款订单按上次尝试时间轮转；某张订单的 RPC 查询失败不会一直占据交付队列首位。单次 RPC 仍受超时限制。

新增表：`payment_intents` 保存用户、订单、付款条件；`payment_transfers` 保存真实入账和匹配结果；`payment_scan_cursors` 保存断点、固化区块 ID 和时间。入账和扫描游标在同一事务提交，重复扫描通过主键去重。

核对网络、收款地址、付款地址、资产、整数金额、区块起点、创建/截止时间、付款单和订单状态。最新块中的匹配交易可提前推进交付；后台按 `walletsolidity` 固化块复核。缺失的提前入账标记为 ORPHANED，付款单记录 PAYMENT_REORG 供对账，已发出的委托保留回收流程。同一交易随后固化时补记最终入账。固化扫描遇到区块缺失、执行结果缺失、网络不符、父区块不连续时不推进游标。

## 配置

后端和 payment-worker 必须使用同一业务数据库/schema。配置示例（替换占位值）：

当前 Compose 的 `env_file: .env` 相对于 Compose 文件所在目录解析；请把配置放在 `deploy/compose/.env`（或服务器 Compose 同目录 `.env`），或者调整 `env_file` 为实际路径。命令行 `--env-file` 用于 Compose 变量插值，不会替换服务自身的 `env_file` 路径。

```dotenv
TE_PAYMENTS_ENABLED=true
TE_PAYMENT_RECEIVER_ADDRESS=已激活的个人收款地址
TE_PAYMENT_START_BLOCK=核实的扫描起始区块高度
TE_PAYMENT_TTL_SECONDS=600
TE_PAYMENT_MAX_WAITING=100
TE_PAYMENT_SCANNER_MAX_LAG_SECONDS=180
TE_PAYMENT_MAX_ORDER_SUN=100000000
TE_PAYMENT_POLL_SECONDS=3
TE_PAYMENT_SCAN_CONCURRENCY=4
TE_PAYMENT_SCAN_BATCH_SIZE=16
```

同时正确设置 `TE_NETWORK`、`TE_RPC_URL`、`TE_RPC_API_KEY`、`TE_GENESIS_BLOCK_ID` 和内部服务地址/Token。`TE_PAYMENT_MAX_ORDER_SUN` 限制基础租金，示例为 100 TRX，尾差另加。服务器时钟应同步。

扫描起始高度只用于该网络/地址第一次初始化，重启沿用数据库游标。选择上线前的固化高度或更早高度，先启动监听并追平再收款。游标的区块时间落后超过阈值时拒绝创建新付款单。不要通过修改游标跳过未扫描区块。

扫描采用**并行读取区块、按高度顺序入库**。`TE_PAYMENT_SCAN_CONCURRENCY` 控制同时读取的 RPC 数量（默认 4，范围 1～16）；`TE_PAYMENT_SCAN_BATCH_SIZE` 控制每批最多获取的区块数（默认 16，范围 1～64），不会请求超过本轮已固化链头的高度。两个值均设为 1 可恢复逐块串行扫描。

每个区块单独提交事务，校验父区块、记录入账、处理到期并推进游标。后面的区块即使先返回，也必须等待前面的区块提交；遇到 RPC、区块校验或数据库错误，仅保留成功提交的连续前缀，下轮从失败高度恢复。预取但未入库的区块不会触发订单过期。多个扫描实例仍通过数据库锁和游标检查去重，不会将同一区块重复入账。

每批处理后尝试交付一张已付款订单，再短暂等待进入下一批；追平后按 `TE_PAYMENT_POLL_SECONDS` 等待。并发不是每秒请求限额，RPC 出现限流时应调低并发和批大小。此次升级无需新增迁移，部署新镜像并重建 `payment-worker` 即可沿用现有游标，勿清空或手动跳过历史高度。

收款地址必须预先激活且不是合约地址。监听不需要收款私钥，不负责归集或自动退款。原 signer 服务继续负责租赁交付签名。

自动交付还需要原有 rental-worker、chain-service、signer-service 和 observer-worker 正常运行，并在测试网配置 `TE_SIGNING_ENABLED=true`、`TE_BROADCASTING_ENABLED=true` 及正确的资源池私钥。仅开启支付监听不等于启用了链上交付；当前代码仍禁止主网签名和广播。

## 迁移与部署

备份数据库，确保 `TE_IMAGE` 指向包含新模块的镜像，停止旧应用写入后迁移。不要只重启旧镜像。

```bash
docker compose --env-file .env -f deploy/compose/compose.yaml --profile payments pull
docker compose --env-file .env -f deploy/compose/compose.yaml --profile payments stop
docker compose --env-file .env -f deploy/compose/compose.yaml run --rm --no-deps -T api-service python -m tronenergy_storage.migrate
docker compose --env-file .env -f deploy/compose/compose.yaml --profile payments up -d
```

新增迁移 `004_payments.sql`，不修改旧迁移。应用账号需要支付表及现有订单、库存、任务、审计表的相应读写权限；Telegram 仍走客户 API，不需要管理员凭据。

CD 新增仓库变量 `DEPLOY_PAYMENTS_ENABLED=true`，并要求服务器 `TE_PAYMENTS_ENABLED=true`，已恢复启动前迁移。同步服务器 Compose 文件。CD 的镜像 pull 保留原来的注释设置，因此必须保证目标镜像已经存在。

停用前先暂停新单，再处理待付款和已付款任务。不要停止扫描后遗忘迟到入账。单个 worker 配置只扫描一个收款地址；更换地址必须保持旧地址监听并单独对账，不可直接覆盖配置后忽略旧地址。

## Telegram 与 API

Telegram Energy 下单套餐由实时 `GET /v1/pricing` 的 `tiers` 生成：展示 65,000、131,000 Energy 中估价非空且租期包含在 `TE_DURATION_OPTIONS` 内的套餐。支持 `m`、`h`、`d` 租期转换为秒；例如开放 15 分钟需配置 `900`，开放一天需配置 `86400`。点击时再次校验可用性，并把套餐数量、租期传给正式报价；修改地址、重新报价、再租一单使用同一套餐列表。没有可用套餐时提示稍后重试。Bandwidth 仍使用 65K / 1h、131K / 1h 两个套餐。实际结算仍使用本系统报价，并未改为 Tenergy 市场参考价。

首页菜单保持现有排版，实时展示 Tenergy 的 Energy / Bandwidth 一小时参考单价，以及 65k、131k Energy 的一小时套餐估价。`fetch_prices` 通过公开 `GET /prices` 获取所有 tier 的单价，再以最多 4 个并发请求调用 `GET /estimate`，获取各 tier 下 65k、131k Energy 套餐总价（包含上游适用的服务费，不直接用单价相乘）。完整结果保存在 `result["tiers"][tier]`，包括 `energy_unit_trx`、`bandwidth_unit_trx` 和以 SUN 为单位的 `totals`；顶层保留 1h 数据供现有菜单使用。未供应或数量超限的套餐不请求估价，结果为 `None`。未传接收地址，因此不包含地址激活费，也不含本系统付款识别尾差。参考文档：https://tenergy.me/llms-full.txt 。若未开放 3600 秒租期，会标记这些价格仅供参考。

数据源随 `TE_NETWORK` 选择：`mainnet` 使用 `https://api.tenergy.me/v1`，`nile` 使用 `https://api-nile.tenergy.me/v1`；Shasta 不回退到其他网络。无需 API Key 或新增环境变量。网络不匹配、行情过期、接口失败或资源未供应时，相应项目显示“暂不可用”，不会冒用本地固定价。更新时间取行情的 `as_of`。部署环境需允许 rental-service 出站 HTTPS 访问对应域名。

本次仅更换首页展示数据源，不向 Tenergy 创建订单或付款。实际客户报价、收款和租赁仍按本系统 `TE_PRICE_PER_MILLION_UNIT_HOUR_SUN` 计算，可能与首页市场参考价不同；没有改为按 Tenergy 价格结算。

菜单通过客户接口 `GET /v1/pricing` 获取价格。每次打开首页，从当前配置网络读取 `getEnergyFee`，计算完全没有可用能量时消耗 65k / 131k Energy 的燃烧 TRX 费用；这是消耗成本，不是每小时费用，也不是 USDT 转账的固定费用，不含带宽和其他费用。不使用固定主网价格。链上失败时保留 Tenergy 参考价并显示燃烧价格暂不可用，价格接口失败也不会阻止菜单导航。

开启后 `/v1/catalog` 返回 `payments_enabled=true`。现有注册/邀请/客户认证逻辑不变。机器人引导用户填写付款地址并确认尾差，创建付款单后显示准确金额；`/orders` 可查询付款信息和状态，到账及租赁进度沿用订单通知。

创建接口仍为 `POST /v1/orders`，需客户 `X-API-Key` 与 `Idempotency-Key`：

```json
{"quote_id":"报价ID","receiver_address":"资源接收地址","payer_address":"TRX付款地址"}
```

重试保持同一请求体和幂等 Key，返回原付款单。`GET /v1/orders/{id}` 返回当前客户订单及 `payment` 信息，不允许跨客户查询。WAITING 可取消并释放预占；PAID 后不可取消。取消和到账匹配由订单行锁串行化。

## 异常处理

| 情况 | 行为 |
|---|---|
| 少付、多付、没有精确金额候选 | REVIEW / NO_EXACT_PAYMENT，不累计补款、不自动交付 |
| 付款地址不符 | REVIEW / WRONG_PAYER，不影响原付款单，防止他人转账恶意使其失效 |
| 历史付款 | REVIEW / BEFORE_PAYMENT |
| 超时到账 | REVIEW / LATE_PAYMENT；匹配原付款人且原单未完成时转 PAYMENT_REVIEW |
| 取消后付款、重复付款 | REVIEW，不重复交付 |
| 付款后池暂停或容量不足 | PAYMENT_REVIEW，释放预占并设置 PENDING_MANUAL 退款核查 |
| RPC 故障、快照版本变化 | 保留付款记录重试 |
| 未付款到期 | 游标完整扫过截止时间后才过期并释放预占 |

由于过期基于已扫描区块时间，监听停机时可能暂时占住库存；不要直接按本机时间释放，以免漏掉按时付款。

管理员核查接口：`GET /v1/admin/payments/review?limit=50`，返回异常入账、异常付款单和扫描游标：

```bash
read -rsp '管理员 Key: ' ADMIN_KEY; echo
curl --fail-with-body -sS -H "X-API-Key: $ADMIN_KEY" \
  'http://127.0.0.1:18000/v1/admin/payments/review?limit=50'
unset ADMIN_KEY
```

接口只读，普通客户无权访问。不能只凭交易哈希或截图人工认账，尤其 WRONG_PAYER 不代表该用户的款。异常款由运营核实并线下处理退款，保留审计凭证；本版不提供自动退款或强制匹配。已有管理员退款登记接口只是记账，不发送退款。不要直接改幂等记录或创建重复交付任务。

迟到付款对应的旧订单可能已停止 Telegram 跟踪，运营必须监控核查接口，不能仅依赖机器人通知。

## 日志与验收

```bash
docker compose --env-file .env -f deploy/compose/compose.yaml logs --since 10m payment-worker
python -m pytest tests/unit tests/integration/test_payments.py -q
```

日志事件：`payment_block_scanned`、`payment_block_retry`（含失败高度 `block_number` 和错误码）、`payment_scan_retry`、`payment_fulfillment_retry`。审计事件：`PAYMENT_CREATED`、`PAYMENT_CONFIRMED`、`PAYMENT_REVIEW`。

数据库测试设置 `TE_TEST_DATABASE_URL` 到专用 PostgreSQL，每项测试使用独立 schema，不发送交易。覆盖预占、幂等、容量不足、地址/金额/网络不符、历史付款、重复扫描、过期、取消和付款后库存变化。

上线前在 Nile 验收真实付款、自动委托、到期回收，以及错付、迟到、重复付款、断点恢复和并发抢占库存。主网开放和自动退款不在本次范围内。

参考：[TRON 确认语义](https://developers.tron.network/docs/confirmation-semantics)、[执行结果](https://developers.tron.network/docs/errors)。
