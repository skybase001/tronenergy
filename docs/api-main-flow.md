# TronEnergy 主流程 API 接口文档

本文面向调用 TronEnergy 的客户端与管理端，描述当前 V1 对外网关接口。正常调用顺序为：管理员登记资源池 → 客户报价 → 客户下单 → 管理员确认线下结算并批准 → 客户查询交付 → 系统到期回收 → 客户查询完成。

环境启动、私钥与测试网配置见 [全流程测试指南](testing-guide.md)。本文的响应示例为结构示例，不代表真实交易记录或实际报价。

## 1 接入约定

### 1.1 地址与身份

开发环境 Base URL：`http://127.0.0.1:8000`。以下路径都通过 api-service 网关访问。

| 请求头 | 使用方式 |
| --- | --- |
| `X-API-Key` | 所有 `/v1/` 请求必填。客户 Key 映射到租户；管理员 Key 用于 `/v1/admin/` |
| `Content-Type: application/json` | POST 请求必须提交 JSON body |
| `Idempotency-Key` | 本文所有业务 POST 必填；非空，最多 128 字符 |

客户身份由服务端 `TE_API_KEYS` 配置确定，请求中不传 `tenant_id`。客户端不应使用内部的 `X-Tenant`、`X-Admin`、`X-Internal-Token` 或签名凭据来替代 API Key。

管理员查询客户订单使用 `/v1/admin/orders/{order_id}`；普通订单接口仍按调用 Key 的租户身份隔离，管理员 Key 不会自动在普通接口获得客户身份。

### 1.2 幂等与重试

每个新业务操作生成一个唯一键，例如 UUID；同一次操作因网络超时重试，必须使用**相同的键和相同请求体**。

- 同身份、同路由、同键、同请求体：返回原来保存的成功响应。
- 同范围内复用键但修改请求体：409 `IDEMPOTENCY_CONFLICT`。
- 换键表示新操作。创建订单时换键可能创建第二笔订单。
- 获取新报价需要新键；复用原报价键不会延长报价有效期。
- 部分接口在幂等检查前先查询链，因此重试仍可能因 RPC 故障失败。
- POST 的幂等响应可能是旧状态。例如批准重试仍返回 `RESERVED`，即使订单已交付；当前状态以 GET 订单为准。

### 1.3 数据格式

地址使用 TRON Base58Check 格式。请求体拒绝未声明字段。数量使用 JSON 整数，不能传浮点数或数字字符串；报价的两个数量字段范围为 `1`～`9000000000000000`，还会受资源与租期策略限制。

`price_sun` 是租金，`stake_sun` 是委托的质押份额，两者都以 SUN 表示，不能混用。时间使用带时区的 ISO 8601 字符串，未产生的时间字段为 `null`。

POST body 最大 16 KiB。网关按 API Key 限流，默认每自然分钟 120 次，包含查询与写入；没有 webhook，应以合理间隔轮询订单，例如 5 秒一次，并为其他请求留出余量。

### 1.4 主流程接口总览

| 顺序 | 方法与路径 | 身份 | 成功 HTTP 状态 |
| --- | --- | --- | --- |
| 1 | `POST /v1/admin/pools` | 管理员 | 200 |
| 可选 | `GET /v1/admin/pools` | 管理员 | 200 |
| 可选 | `GET /v1/accounts/{address}/resources` | 已认证调用方 | 200 |
| 2 | `POST /v1/quotes` | 客户 | 200 |
| 3 | `POST /v1/orders` | 客户 | 202 |
| 4 | `POST /v1/admin/orders/{order_id}/approve` | 管理员 | 200 |
| 5 | `GET /v1/orders/{order_id}` | 所属客户 | 200 |
| 6 | 到期委托回收 | 后台自动执行，无对外调用接口 | — |
| 查询 | `GET /v1/orders` | 客户 | 200 |
| 查询 | `GET /v1/admin/orders/{order_id}` | 管理员 | 200 |
| 分支 | `POST /v1/orders/{order_id}/cancel` | 所属客户 | 202 |
| 运维 | `POST /v1/admin/pools/{pool_id}/pause` 或 `resume` | 管理员 | 200 |
| 恢复 | `POST /v1/admin/orders/{order_id}/retry` | 管理员 | 200 |
| 退款登记 | `POST /v1/admin/orders/{order_id}/refund` | 管理员 | 200 |
| 审计 | `GET /v1/admin/audit` | 管理员 | 200 |
| 指标 | `GET /v1/admin/metrics` | 管理员 | 200 |

状态码以网关当前行为为准：创建订单与取消订单均返回 202，其他成功接口返回 200。取消实际上已同步更新数据库；202 不代表取消尚待后台执行。

## 2 登记和查询资源池

### 2.1 登记资源池

`POST /v1/admin/pools`

登记的含义是告诉系统“这个账户是资源供应方”。接口查询地址是否为已激活的普通账户，然后登记到 `pools`；不创建钱包、不转账、不质押，也不立即验证私钥归属或足够的可委托容量。

资源供应账户需要提前完成相应 Stake 2.0 质押，signer 的 owner 私钥需要匹配这个地址。当前 signer 只支持一个 owner 密钥。

| Body 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `address` | string | 是 | 资源供应账户的 Base58Check 地址 |

```json
{"address":"TJRabPrwbZy45sbavfcjinPJC18kjpRTv8"}
```

成功响应：

```json
{"pool_id":"11111111-1111-4111-8111-111111111111"}
```

示例地址仅展示格式，请换成自己控制的测试网地址。再次登记相同地址会返回已有池 ID，不会创建第二个池，也不会自动恢复被暂停的池。账户不存在或为合约账户时返回 422 `INVALID_POOL`。

### 2.2 查询资源池

`GET /v1/admin/pools`，无参数，返回 JSON 数组：

```json
[
  {
    "id":"11111111-1111-4111-8111-111111111111",
    "address":"TJRabPrwbZy45sbavfcjinPJC18kjpRTv8",
    "paused":false,
    "version":0,
    "created_at":"2026-11-28T02:00:00+00:00",
    "resource_type":null,
    "max_delegatable_sun":null,
    "observed_at":null
  }
]
```

`resource_type`、`max_delegatable_sun`、`observed_at` 来自最近容量快照，首次登记可能为空。快照通常在批准订单时刷新，此 GET 不主动刷新链上容量。同一池有 ENERGY 和 BANDWIDTH 两类快照时，会返回两行，客户端应按 `id` 和 `resource_type` 识别，不能把数组长度当池数量。

### 2.3 查询账户资源

`GET /v1/accounts/{address}/resources`

路径参数 `address` 为要查询的 Base58Check 地址，不要求是已登记池。返回：

```json
{
  "account":{},
  "resources":{},
  "observed_at":"2026-11-28T02:00:00+00:00"
}
```

`account` 与 `resources` 为 RPC 返回对象，字段随账户状态而变化；上面的空对象只是结构示意，不表示已激活。客户端应容忍缺失字段。该接口读取资源，不产生租赁或委托。

## 3 客户获取报价

`POST /v1/quotes`

| Body 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `resource_type` | string | 是 | `ENERGY` 或 `BANDWIDTH`，大写 |
| `target_units` | integer | 是 | 所需资源数量，正整数 |
| `duration_seconds` | integer | 是 | 租期秒数，必须在 `TE_DURATION_OPTIONS` 中，默认支持 3600、86400 |

```json
{"resource_type":"ENERGY","target_units":1000,"duration_seconds":3600}
```

成功响应示例：

```json
{
  "quote_id":"22222222-2222-4222-8222-222222222222",
  "price_sun":1000,
  "stake_sun":2000000,
  "expires_at":"2026-11-28T02:00:30+00:00"
}
```

`stake_sun` 按实际网络参数计算，示例值不能用于推算实际容量。`expires_at` 是报价失效时间，默认 TTL 为 30 秒，**包括后续创建订单和等待管理员批准的时间**。手工测试可在服务端增大 `TE_QUOTE_TTL_SECONDS`。

报价不锁库存。常见失败：无未暂停池时 503 `NO_POOLS`；租期不支持时 422 `INVALID_DURATION`；超过配置的质押份额上限时 422 `ORDER_LIMIT`；资源权重不可用时 503 `INVALID_WEIGHT`。

## 4 客户创建订单

`POST /v1/orders`

| Body 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `quote_id` | string | 是 | 当前租户的一份有效报价 ID |
| `receiver_address` | string | 是 | 接收资源的已激活普通账户地址 |

```json
{
  "quote_id":"22222222-2222-4222-8222-222222222222",
  "receiver_address":"TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7"
}
```

成功响应，HTTP 202：

```json
{"order_id":"33333333-3333-4333-8333-333333333333","status":"PENDING_APPROVAL"}
```

下单后等待管理员批准，没有自动扣款、没有资源预占，也没有广播委托。客户端不传价格、池 ID 或签名，由服务端从报价复制成交条件并在批准时选择池。

常见失败：404 `NOT_FOUND` 表示报价不存在或不属于当前租户；409 `QUOTE_EXPIRED` 表示报价过期；422 `INVALID_RECEIVER` 表示接收账户未激活或为合约账户。使用相同幂等键重试可避免重复订单；`quote_id` 本身没有“一次性消费”限制。

## 5 管理员批准订单

`POST /v1/admin/orders/{order_id}/approve`

仅允许批准 `PENDING_APPROVAL`。管理员在线下核对结算后调用；接口记录结算依据，不验证支付到账，也不发送款项。

| Body 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `reason` | string | 是 | 批准说明，3～500 字符 |
| `settlement_reference` | string | 是 | 线下结算凭据编号，3～200 字符 |

```json
{"reason":"payment checked","settlement_reference":"test-payment-20261128-001"}
```

成功响应：

```json
{"order_id":"33333333-3333-4333-8333-333333333333","status":"RESERVED"}
```

服务端查询新鲜容量，选择未暂停且资源足够的池，创建预占和 DELEGATE 任务。`RESERVED` 表示后台任务已安排，**不表示客户已收到资源**。

常见失败：409 `INVALID_STATE`、`QUOTE_EXPIRED`、`INSUFFICIENT_CAPACITY`、`RESOURCE_CONFLICT`，以及 404 `NOT_FOUND`。容量不足也可能由同池、同接收方、同类资源已有活动订单、池等于接收方、池状态变化或快照过旧导致。

批准后不能通过 cancel 撤销。即使签名或广播关闭，批准仍可能成功，但后台执行无法完成，应检查部署配置与任务状态。

## 6 查询订单与理解异步状态

### 6.1 客户订单详情

`GET /v1/orders/{order_id}`

仅能查询所属租户订单；不存在或不属于当前租户均返回 404 `NOT_FOUND`。成功响应示例：

```json
{
  "id":"33333333-3333-4333-8333-333333333333",
  "tenant_id":"tenant-a",
  "quote_id":"22222222-2222-4222-8222-222222222222",
  "receiver":"TLa2f6VPqDgRE67v1736s7bJ8Ray5wYjU7",
  "resource_type":"ENERGY",
  "stake_sun":2000000,
  "pool_id":"11111111-1111-4111-8111-111111111111",
  "duration_seconds":3600,
  "price_sun":1000,
  "status":"ACTIVE",
  "version":2,
  "expires_at":"2026-11-28T03:00:20+00:00",
  "delivered_at":"2026-11-28T02:00:20+00:00",
  "settlement_reference":"test-payment-20261128-001",
  "refund_status":null,
  "created_at":"2026-11-28T02:00:05+00:00",
  "transactions":[
    {"action":"DELEGATE","status":"CONFIRMED","txid":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
  ]
}
```

注意创建响应使用 `order_id`，详情使用 `id`；请求使用 `receiver_address`，详情使用 `receiver`。`pool_id` 在批准前为空，`delivered_at` 与 `expires_at` 在交付确认前为空；交易尚未构造时 `transactions=[]`。交易数组没有保证排序，应按 `action` 区分。

| 订单状态 | 意义 | 客户端处理 |
| --- | --- | --- |
| `PENDING_APPROVAL` | 等待管理员结算批准 | 可以取消；批准仍受报价 TTL 限制 |
| `RESERVED` | 已预占并安排委托 | 继续轮询，不能当成交付成功 |
| `ACTIVE` | 固化委托成功且关系核验通过 | 展示交付时间与租期终点 |
| `RECLAIMING` | 已到期，正在回收 | 继续轮询 |
| `COMPLETED` | 回收确认成功 | 正常终态 |
| `CANCELLED` | 未批准订单已取消 | 终态，无委托 |
| `FAILED` | 委托明确失败 | 检查退款状态 |
| `RECONCILING` | 结果待核实或回收异常 | 保留原订单和 txid，交由运维核实 |

数据库还允许 `DELEGATING`、`EXPIRED`，但当前正常代码不会主动进入这两个状态。客户端应容忍未知状态，不要将其自动映射为成功。

`transactions[].status` 是链操作状态，与订单状态不同，可能为 `PREPARED`、`SIGNED`、`BROADCASTING`、`PENDING`、`CONFIRMED`、`FAILED`、`RECONCILING`。有 txid 不等于已交付，最终业务判断仍看订单状态。

租期从委托交易区块时间起算；到期后 rental-worker 自动安排回收，当前没有对外的“立即回收”接口。正常路径为：

```text
PENDING_APPROVAL → RESERVED → ACTIVE → RECLAIMING → COMPLETED
```

### 6.2 客户订单列表

`GET /v1/orders?limit=50&offset=0`

| Query 字段 | 默认 | 范围 |
| --- | --- | --- |
| `limit` | 50 | 1～100 |
| `offset` | 0 | 0～10000 |

返回当前租户订单对象数组，按 `created_at` 降序。对象字段与详情的订单字段一致，但**没有 `transactions`**。没有 `total` 包装，也不支持状态过滤参数。空结果为 `[]`；偏移分页期间新增订单可能影响分页位置。

### 6.3 管理员订单详情

`GET /v1/admin/orders/{order_id}`

可跨租户查询。返回订单对象，字段同客户详情但**不附带 `transactions`**。链操作排查可使用审计接口与测试指南中的只读 SQL。当前没有单独的管理员全量订单列表接口。

## 7 取消 暂停 重试与退款

### 7.1 取消未批准订单

`POST /v1/orders/{order_id}/cancel`

```json
{"reason":"customer no longer needs resources"}
```

`reason` 必填，3～500 字符。成功响应 HTTP 202：

```json
{"order_id":"33333333-3333-4333-8333-333333333333","status":"CANCELLED"}
```

只允许客户取消自己的 `PENDING_APPROVAL` 订单。其他状态返回 409 `INVALID_STATE`；不属于客户或不存在返回 404。报价过期后，取消旧待批准订单，再获取新报价创建新订单。

### 7.2 暂停或恢复资源池

`POST /v1/admin/pools/{pool_id}/pause`

`POST /v1/admin/pools/{pool_id}/resume`

两者请求体均为：

```json
{"reason":"pool maintenance"}
```

成功响应：

```json
{"pool_id":"11111111-1111-4111-8111-111111111111","paused":true}
```

resume 返回 `paused:false`。暂停阻止该池新的分配及委托执行，不停止已有订单回收，也不会撤销已经广播的交易。不存在的池返回 404。

### 7.3 重排阻塞任务

`POST /v1/admin/orders/{order_id}/retry`

```json
{"reason":"dependency restored"}
```

成功响应：

```json
{"order_id":"33333333-3333-4333-8333-333333333333","status":"RETRY_QUEUED"}
```

这里的 `RETRY_QUEUED` 是操作结果，不是 `orders.status`。接口将该订单的 BLOCKED 任务重新排队，并重置尝试次数。没有阻塞任务时返回 409 `NOT_RETRYABLE`，包括传入不存在订单且没有任务的情况。

此接口不会删除原 txid、重建过期交易或把链上结果强行改为成功。对 `RECONCILING` 订单反复调用不一定解决问题，应先核实原交易。

### 7.4 登记已完成的人工退款

`POST /v1/admin/orders/{order_id}/refund`

```json
{"reason":"manual refund completed","settlement_reference":"refund-20261128-001"}
```

字段限制同批准接口。只允许 `refund_status=PENDING_MANUAL` 的订单，成功响应：

```json
{"order_id":"33333333-3333-4333-8333-333333333333","refund_status":"MANUALLY_REFUNDED"}
```

退款应先在线下实际完成，再调用登记。接口本身不转账，也不把订单改成 `COMPLETED`。不符合退款条件或订单不存在时，当前实现返回 409 `INVALID_STATE`。

## 8 审计与运行指标

### 8.1 查询审计

`GET /v1/admin/audit?target={target}&limit=50`

`target` 必填，1～200 字符；`limit` 默认 50，范围 1～100。返回按 event_id 降序的数组，没有 offset 参数。

| target | 查询内容 |
| --- | --- |
| `{order_id}` | 创建、批准、业务状态迁移、重试、退款登记 |
| `{order_id}:DELEGATE` | 委托交易准备、签名、广播、观察 |
| `{order_id}:RECLAIM` | 回收链操作 |
| `{pool_id}` | 池登记、暂停、恢复 |
| `{quote_id}` | 报价审计 |

```json
[
  {
    "event_id":10,
    "actor":"observer",
    "action":"ACTIVE",
    "target":"33333333-3333-4333-8333-333333333333",
    "details":{"txid":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
    "request_id":null,
    "occurred_at":"2026-11-28T02:00:40+00:00"
  }
]
```

`details` 随事件类型变化，后台事件的 `request_id` 可能为空。只查 order_id 不会得到所有链操作审计，需要分别查询两个动作 target。

### 8.2 查询指标

`GET /v1/admin/metrics`

```json
{
  "orders":[{"status":"ACTIVE","count":1}],
  "tasks":[{"status":"DONE","count":1}],
  "overdue_orders":0,
  "oldest_task_seconds":0
}
```

`orders` 和 `tasks` 是当前存在状态的聚合，不保证每种状态都有一行。`overdue_orders` 统计租期已过且不是 COMPLETED、FAILED、CANCELLED 的订单，正在正常回收的订单也会计入。`oldest_task_seconds` 按 PENDING/BLOCKED 任务的 `available_at` 计算；任务安排在未来时可能为负数，不能直接理解为非负的实际故障持续时间。

## 9 错误响应与处理

典型业务错误：

```json
{
  "code":"QUOTE_EXPIRED",
  "message":"request a new quote",
  "retryable":false,
  "request_id":"44444444-4444-4444-8444-444444444444"
}
```

网关响应头也提供 `X-Request-ID`，排查时保存响应体、状态码、请求 ID、业务 ID 和幂等键，不记录 API Key 或私钥。

| HTTP 状态 | 常见 code | 建议处理 |
| --- | --- | --- |
| 401 | `UNAUTHORIZED` | 检查 Key |
| 403 | `FORBIDDEN` | 使用正确角色调用 |
| 404 | `NOT_FOUND` | 检查 ID 与所属租户 |
| 409 | `QUOTE_EXPIRED` | 新键获取新报价，重新创建订单 |
| 409 | `IDEMPOTENCY_CONFLICT` | 检查是否错误复用键；不要盲目换键重下单 |
| 409 | `INVALID_STATE`、`NOT_RETRYABLE` | 查询订单和任务，确认操作条件 |
| 409 | `INSUFFICIENT_CAPACITY`、`RESOURCE_CONFLICT` | 检查容量、池状态及重复活动委托 |
| 413 | `BODY_TOO_LARGE` | 缩小 body，最多 16 KiB |
| 422 | `INVALID_JSON`、`INVALID_INPUT`、`INVALID_IDEMPOTENCY_KEY` | 修正请求 |
| 422 | `INVALID_DURATION`、`ORDER_LIMIT`、`INVALID_POOL`、`INVALID_RECEIVER` | 检查业务配置与账户 |
| 429 | `RATE_LIMITED` | 降低频率并退避 |
| 502/503 | `RPC_REJECTED`、`RPC_UNAVAILABLE`、`DEPENDENCY_UNAVAILABLE` 等 | 排查依赖；重试写操作保留原幂等键 |
| 503 | `RATE_LIMIT_UNAVAILABLE` | Redis 限流依赖不可用 |

`retryable` 是当前错误分类提示，不保证直接重试一定成功。网关会重新封装下游错误，不保证透传其全部附加字段，例如输入校验的逐字段 `errors`；客户端至少应按 `code`、`message`、`request_id` 处理。

上述是业务错误约定，框架产生的未知路由等错误可能使用 `detail` 格式，不能假设所有非 2xx 响应都拥有同一组字段。

## 10 可复制的主流程示例

在测试网资源、签名、广播和服务都准备好后执行。示例使用默认支持的 3600 秒租期；手工操作前建议将报价 TTL 调大，默认 30 秒包含批准等待时间。需要 Bash、curl、jq、Python。

不要在仍存在未决订单时重复执行整个示例；网络超时应重试对应一步并复用该步幂等键。

```bash
BASE=http://127.0.0.1:8000
read -rsp '客户 API Key: ' CUSTOMER_KEY; echo
read -rsp '管理员 API Key: ' ADMIN_KEY; echo
read -rp '资源池地址: ' POOL_ADDRESS
read -rp '客户接收地址: ' RECEIVER_ADDRESS
RUN_ID=$(python -c 'from uuid import uuid4; print(uuid4())')

post() {
  curl --fail-with-body -sS "$BASE$3" \
    -H "X-API-Key: $1" -H "Idempotency-Key: $2" \
    -H 'Content-Type: application/json' --data "$4"
}

# 1 登记资源供应账户
POOL_BODY=$(jq -nc --arg address "$POOL_ADDRESS" '{address:$address}')
POOL_RESULT=$(post "$ADMIN_KEY" "$RUN_ID-pool" /v1/admin/pools "$POOL_BODY")
printf '%s\n' "$POOL_RESULT" | jq .
POOL_ID=$(printf '%s' "$POOL_RESULT" | jq -er '.pool_id')

# 2 获取报价
QUOTE_BODY='{"resource_type":"ENERGY","target_units":1000,"duration_seconds":3600}'
QUOTE_RESULT=$(post "$CUSTOMER_KEY" "$RUN_ID-quote" /v1/quotes "$QUOTE_BODY")
printf '%s\n' "$QUOTE_RESULT" | jq .
QUOTE_ID=$(printf '%s' "$QUOTE_RESULT" | jq -er '.quote_id')

# 3 创建订单
ORDER_BODY=$(jq -nc --arg quote "$QUOTE_ID" --arg receiver "$RECEIVER_ADDRESS" \
  '{quote_id:$quote,receiver_address:$receiver}')
ORDER_RESULT=$(post "$CUSTOMER_KEY" "$RUN_ID-order" /v1/orders "$ORDER_BODY")
printf '%s\n' "$ORDER_RESULT" | jq .
ORDER_ID=$(printf '%s' "$ORDER_RESULT" | jq -er '.order_id')

# 4 管理员核对结算后批准；测试凭据仅用于测试环境
APPROVE_BODY=$(jq -nc --arg ref "test-payment-$RUN_ID" \
  '{reason:"testnet acceptance",settlement_reference:$ref}')
post "$ADMIN_KEY" "$RUN_ID-approve" "/v1/admin/orders/$ORDER_ID/approve" \
  "$APPROVE_BODY" | jq .

# 5 查询订单，后续可每 5 秒执行一次
curl --fail-with-body -sS "$BASE/v1/orders/$ORDER_ID" \
  -H "X-API-Key: $CUSTOMER_KEY" | jq .

# 6 查询订单审计
curl --fail-with-body -sS --get "$BASE/v1/admin/audit" \
  -H "X-API-Key: $ADMIN_KEY" --data-urlencode "target=$ORDER_ID" | jq .
```

逐步执行，每一步出现非 2xx 或未提取出 ID 时停下排查，不要用空 ID 继续请求。`ACTIVE` 表示交付完成，`COMPLETED` 表示租期结束并回收完成；不要在刚批准时就向客户显示“资源到账”。

## 11 接口范围与实现入口

当前没有自动支付回调、自动退款转账、对外签名、强制完成订单、立即回收或自动重建未知交易接口。后台 `/internal/` 路由用于服务协作，不属于客户调用协议。

转账费用估算 `/v1/estimates/transfers` 是独立只读能力，不参与租赁主流程，其使用方式见 [测试指南](testing-guide.md)。存活与数据库就绪接口为 `/health/live`、`/health/ready`，不要求 API Key，但不能代表链写入可用。

接口实现参见 [rental/main.py](../services/rental/src/tronenergy_rental/main.py)、[输入模型](../packages/domain/src/tronenergy_domain/models.py)、[网关](../services/api/src/tronenergy_api/main.py)。网关 `/docs` 使用通用代理路由，不列出完整业务模型；详细业务 OpenAPI 位于内部 rental-service，但请求身份与成功状态码仍应按本文的网关约定接入。
