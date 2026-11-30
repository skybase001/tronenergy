# TronEnergy Telegram 客户端第一版设计

实现状态（2026-11-30）：已落地邀请制客户 Bot，保留人工审批。实际配置、命令和实现取舍见 [运行指南](telegram-client-operations.md)。实现使用 httpx；采用数据库会话锁与版本比较防止并发，而非租约字段；通知发送新消息；不提供付款声明按钮。

版本：0.1（待评审）  
日期：2026-11-30  
依赖：[后端设计](design-v1.md)、[现有实现及限制](implementation-v1.md)。本文为新增设计，不表示所列能力已实现。

## 1. 产品定位与范围

通过 Telegram Bot 私聊向客户提供 Energy / Bandwidth 租赁、订单查询、资源查询和转账费用估算。用户不用接触 API Key、sun 或服务部署细节；机器人不托管客户钱包，不请求助记词或私钥，不替客户转账。

默认中文，第一版采用邀请制和人工结算。客户完成付款后，运营通过已有管理 API 核实并批准；机器人提供客户入口，不提供管理员审批按钮。测试网使用独立 Bot，界面持续显示“测试网演练，无真实收费”，不得与主网付款说明混用。

纳入：身份绑定、租赁向导、订单列表/详情/取消、状态通知、资源查询、TRX 与白名单 TRC-20 估算、联系客服。

不纳入：Telegram Mini App、群组下单、客户余额、自动收款核销、自动退款、Telegram 内钱包签名、推荐返佣、多语言和完整运营后台。实际收款前需另行评审支付方式及适用平台规则；本设计不默认接入 Telegram Payments。

## 2. 服务划分

```mermaid
flowchart LR
    U[客户私聊] --> T[Telegram Bot API]
    T --> G[telegram-service 接收更新]
    G --> P[(PostgreSQL Inbox / 会话 / 通知)]
    P --> W[telegram-worker]
    W --> A[现有 API 网关]
    A --> R[租赁服务及链服务]
    W --> T
    W --> C[(Redis 限流 / 缓存)]
```

新增一个逻辑服务、两个进程：`telegram-service` 接收 Webhook；`telegram-worker` 处理持久任务、会话和通知。Python 实现，建议使用 aiogram 3 的 Bot API/消息模型能力与 FastAPI Webhook 入口；具体版本在实现阶段验证并锁定。不采用仅内存保存的默认会话状态。

PostgreSQL 保存身份、会话、更新、操作及通知；Redis 仅缓存和限流。共享数据库集群时使用独立 schema/角色，Bot 不直接修改 orders、reservations 或 chain_operations。所有订单动作经 API 执行，沿用租赁事务和链上保护机制。

## 3. 客户身份与权限

### 3.1 第一版采用邀请绑定

当前后端通过静态 `TE_API_KEYS` 映射租户，不支持客户自助注册。因此 V1 不把所有 Telegram 用户映射到同一个租户，也不让用户在聊天中提交长期 API Key。

1. 运营先建立客户 tenant_id，配置独立客户 API Key，并让 API 网关加载生效。
2. Bot 的服务端凭据映射保存 tenant_id → credential_ref，实际密钥来自部署 secret，不进入回调参数或消息。
3. 运营生成短期、一次性邀请，建议 15 分钟有效，使用高熵 URL-safe 随机串；数据库只存 token 哈希。链接形如 `https://t.me/<bot>?start=<opaque_token>`。
4. 客户点击链接并发送 /start，服务端原子消费邀请，将 Telegram 数字 user_id 绑定到 tenant_id。
5. 使用 from.id 作为身份依据，不使用可变的 username、显示名或用户提交的 tenant_id。

V1 默认一个租户绑定一个 Telegram 用户；更换账号需运营撤销旧绑定后重新邀请。邀请可选预绑定预期 user_id；未预绑定的链接属于持有者凭据，必须私密交付。邀请过期、已消费或用户已绑定其他租户时拒绝绑定，不自动覆盖。

解绑仅撤销 Bot 访问权限，不删除订单，也不停止履约或回收；对应 API Key 是否撤销由运营另行处理。暂停租户必须在每次动作时核验，不只在 /start 检查。

Bot 仅持有客户 API Key，不持有管理员 Key、内部服务 Token、签名 Token 或资源池私钥。所有订单查询都以绑定租户的凭据调用客户接口；显示订单前再次校验 Bot 侧归属。

### 3.2 Telegram 边界

仅接受 private chat；群组内不显示地址、报价或订单信息，引导用户私聊。用户必须先与 Bot 建立会话，Bot 无法主动向从未交互的用户发起私聊。[Telegram Bot 官方介绍](https://core.telegram.org/bots)

## 4. 菜单与会话

| 命令 | 功能 |
|---|---|
| /start | 绑定邀请或展示首页 |
| /rent | 租赁向导 |
| /orders | 我的订单 |
| /resources | 查询地址资源 |
| /estimate | 转账费用估算 |
| /cancel | 退出当前输入流程；不取消已创建订单 |
| /help | 使用帮助、网络说明、客服联系方式 |

首页按钮：租赁资源、我的订单、查询资源、费用估算、联系客服。首页显示当前网络与绑定状态。未绑定用户仅能查看说明和客服入口。

会话状态：`IDLE → SELECT_RESOURCE → ENTER_ADDRESS → ENTER_AMOUNT → SELECT_DURATION → REVIEW → SUBMITTING → ORDER_CREATED`。查询和估算使用独立分支；一个用户同一时间只保留一个活跃输入流程，切换时提示草稿将被替换。

每次状态转移校验预期状态和 version；旧按钮提示“页面已更新，请使用最新按钮”。建议草稿闲置 15 分钟失效；不会因会话过期取消订单。处理顺序按用户串行，跨用户并行，数据库事务内不调用外部 API。

## 5. 租赁交互

1. 选择 Energy 或 Bandwidth。
2. 输入接收地址；校验 Base58Check 格式，再通过后端核验激活状态和地址类型。粘贴的地址始终以纯文本处理。
3. 输入资源数量或选择配置化套餐。数量单位直接显示为 Energy/Bandwidth，禁止把质押 TRX 份额当作资源数量。
4. 选择后端允许的租期；测试环境可显示 2 分钟，正式套餐只展示已批准的期限。
5. 获取报价，显示资源、数量、完整接收地址、租期、租金、网络和报价截止时间。
6. 点击“确认下单”，冻结本次请求参数，持久化操作 ID，再调用创建订单接口。
7. 返回订单详情与人工处理说明。审批后显示“资源预占，正在交付”；只有 ACTIVE 才显示“资源已到账”。

报价卡示例：

```text
确认租赁 · Nile 测试网
资源：Energy
数量：65,000
租期：1 小时（交付确认后开始）
接收地址：T…完整地址…
租金：0.065 TRX（示例，实际以后端报价为准）
报价有效至：18:30:00（北京时间）

[确认下单] [修改地址] [返回]
```

最后确认必须显示完整地址，不以省略地址代替确认。报价过期后禁用原确认动作，重新报价并让用户再次确认；不能悄悄替换价格或自动创建新订单。

## 6. 人工结算与报价过期：上线前必须解决

现有代码创建订单和管理员审批时都检查报价有效期，默认仅 30 秒。它不适合“下单后付款，再等待人工审批”的客户流程。只做 Bot 页面而忽略这个约束，会产生已付款却无法审批的问题。

### 6.1 第一版建议方案：订单锁价窗口

后端新增 `approval_expires_at`（建议默认 30 分钟，可配置）。客户必须在短期报价有效时创建订单；创建后锁定该订单价格，在审批窗口内允许管理员按原价审批，审批仍重新检查库存。订单锁价不是库存预占，界面明确写出“等待核实与资源分配”。

审批改为检查订单审批截止时间，不再要求原 quote.expires_at 未过期。审批与超时处理锁定同一订单行，避免超时和批准同时成功。新增用户已付款声明只作为待核实记录，绝不能直接视作结算确认。

审批超时且已声明付款：进入人工核验队列，不自动认定未付款；客户收到“订单已超时，联系客服核实付款”。实际已付款而不能履约时由运营退款或另行取得新价格确认，不得自动加价。未声明付款仍可能发生迟到转账，超时订单需保留人工处理入口。

上线前需确定付款渠道、收款地址来源、核实标准、退款时限。Bot 收款说明只能来自运营审核的服务端配置，不能由客户输入。交易哈希只能作为线索，重复提交同一支付凭据不得重复结算。

### 6.2 不修改后端时的联调模式

只开放测试网或“运营已核实付款后立即协助下单审批”的邀请客户流程；可以延长报价 TTL，但这是临时联调手段，不等同于完整支付闭环。不开放自动付款引导，也不宣称已实现自动收款。

## 7. 订单查询与通知

| 后端状态 | 客户文案 | 可用操作 |
|---|---|---|
| PENDING_APPROVAL | 待人工确认 | 刷新、取消订单、联系客服 |
| RESERVED / DELEGATING | 已预占，正在交付 | 刷新、联系客服 |
| ACTIVE | 租赁中 | 查看到期时间、查看委托交易 |
| RECLAIMING | 租期已结束，正在回收 | 刷新 |
| COMPLETED | 已完成 | 再租一单 |
| RECONCILING | 正在核验链上结果 | 刷新、联系客服；不鼓励重复下单 |
| FAILED | 交付失败，请查看处理进度 | 查看人工退款状态、联系客服 |
| CANCELLED / EXPIRED | 已取消 / 已过期 | 重新报价 |

详情包括短订单号、完整订单 ID、地址、资源数量、租金、租期、交付时间、到期时间、交易链接和退款登记状态。时间显示北京时间并标注时区。当前订单响应缺少 target_units，应由后端补充，不反向估算资源量。

订单列表调用客户分页接口，默认每页 5 条。订单操作使用不可猜测的短回调令牌，服务端解析订单 ID 并验证租户。

取消订单需二次确认；仅 PENDING_APPROVAL 可取消，收到状态冲突时刷新详情，不展示虚假的取消成功。“再租一单”只复制草稿，重新报价，不直接审批。

通知包含交付成功、回收完成、失败/核验和临近到期（建议提前 5 分钟，短租可关闭）。优先编辑已存在的订单消息；关键变化发送新消息。用户屏蔽 Bot 时标记通知不可达并停止无意义重试，不影响后台回收。

V1 轮询本服务持久化跟踪的订单 ID，使用对应租户凭据查询，默认 15 秒一次，加入抖动并遵守网关每 Key 限流。多订单租户采用批次查询或降低频率，不能每笔固定轮询导致超额。终态仍需按较低频率跟踪待人工退款订单，直到退款状态完成。

通知去重键包含 bot_id、user_id、order_id、业务版本/退款状态与通知类型。当前后端 version 已用于订单状态，但退款状态更新未必增加 version，因此不能只依赖 version。后续可增加统一租户事件接口替代轮询。

## 8. 资源查询与费用估算

资源查询输入地址，展示激活状态、可用 Energy、可用 Bandwidth、查询时间和网络；不展示内部资源池库存或私钥信息。

费用估算向导选择 TRX 或已配置代币，输入发送地址、接收地址、显示金额。USDT 在后端仍使用 kind=TRC20，Bot 根据服务端白名单填入对应网络的 contract_address。

代币精度来自后端维护并核验的目录，不能根据符号假定所有测试代币都有 6 位 decimals。金额使用 Decimal 转为最小单位整数；输入小数位超出精度时明确拒绝，不截断或使用 float。TRX 使用 6 位精度。

展示预计燃烧 TRX、Bandwidth、Energy 和估算时间。标明这是网络费，不含转账本金，也不含租金；估算不会发送交易。模拟失败时解释余额、地址或节点问题，不显示零手续费。

## 9. Webhook、幂等与失败恢复

生产采用 HTTPS Webhook，校验 `X-Telegram-Bot-Api-Secret-Token`，限制消息体大小、允许的更新类型和请求频率。Webhook 与 getUpdates 不同时启用；开发使用单实例长轮询，offset 只在更新已持久化后推进。[Bot API](https://core.telegram.org/bots/api)、[接收更新说明](https://core.telegram.org/bots/faq)

接收端验证后将 update 以 `(bot_id, update_id)` 唯一键写入 PostgreSQL Inbox，提交成功才返回 2xx；重复更新直接确认。数据库不可用返回非 2xx，让 Telegram 重试。不能将所有小于最大 update_id 的更新一律丢弃，多连接可能乱序送达。

Worker 按会话版本处理更新，使用数据库领取任务和租约 fencing；同一会话的业务动作串行处理。Callback 尽快调用 answerCallbackQuery，复杂业务异步完成；回调确认失败不能触发业务重复提交。[回调响应说明](https://core.telegram.org/bots/api#answercallbackquery)

callback_data 只放短动作码和随机令牌，控制在官方 1–64 字节限制内；不携带 API Key、租户权限、价格或完整可信业务参数。令牌绑定 user_id、chat_id、message_id、会话版本、过期时间和一次性动作。不能仅因消息原本由 Bot 发出就信任回调数据。

客户双击确认、Telegram 重投和网络重试都复用同一个已持久化 operation_id 和 Idempotency-Key；幂等键以业务动作生成，不只使用每次 callback_query.id，因为两次点击会产生不同回调 ID。

调用创建订单超时：保持 SUBMITTING，使用相同请求及键重试；不能立即生成新键。后端当前在部分接口执行幂等回放前先访问 RPC，需要调整为优先查询已完成幂等结果，避免已成功订单因 RPC 故障无法恢复响应。

数据库事务与 Telegram sendMessage 不具有原子性。发送超时可能已送达，不承诺消息 exactly-once；使用消息 ID 编辑、可识别订单号和有限重试降低重复通知。消息重复绝不能导致业务重复下单。

429 遵守 retry_after，网络错误指数退避加抖动；不可达用户停止发送，超出重试阈值进入人工检查队列。业务状态不因通知失败回滚。

## 10. 存储设计

| 表 | 主要字段和约束 |
|---|---|
| telegram_bindings | bot_id、user_id BIGINT、chat_id BIGINT、tenant_id、credential_ref、status；bot_id+user_id 唯一，V1 tenant 绑定唯一 |
| telegram_invites | token_hash 唯一、tenant_id、expected_user_id、expires_at、consumed_by、consumed_at |
| telegram_updates | bot_id+update_id 唯一、user_id、payload、status、lease_until、claim_version、attempts |
| telegram_sessions | bot_id+user_id 唯一、state、version、draft JSONB、expires_at |
| telegram_actions | operation_id 主键、user_id、action、request_hash、idempotency_key 唯一、status、order_id、response |
| telegram_callbacks | token_hash 主键、owner、session_version、message_id、action、expires_at、consumed_at |
| telegram_order_tracking | bot_id+user_id+order_id 唯一、last_state、last_refund_state、next_poll_at、message_id |
| telegram_notifications | dedupe_key 唯一、payload、status、telegram_message_id、attempts、next_attempt_at |

会话转移、动作创建和相应通知意图在短事务中提交，外部调用在事务外。订单动作状态 UNKNOWN 保留待恢复，不因进程重启变为失败或重发新单。

建议原始 update 保留 7 天、已过期草稿 24 小时后清理；订单关联和审计按平台策略保留。payload 只保存必要字段，不长期保留用户发送的任意文本或附件；用户误发敏感信息时不转发、不写常规日志，并尽力删除消息，但不承诺 Telegram 端已彻底清除。

## 11. 后端接口适配清单

| 能力 | 当前接口/状态 | 第一版处理 |
|---|---|---|
| 地址资源 | GET /v1/accounts/{address}/resources | 直接复用 |
| 费用估算 | POST /v1/estimates/transfers | Bot 做显示金额到整数的换算 |
| 报价 | POST /v1/quotes | 复用；建议响应补充网络、资源量和租期 |
| 下单 | POST /v1/orders | 复用；增加订单审批窗口 |
| 查询/列表 | GET /v1/orders、/{id} | 补充 target_units、approval_expires_at |
| 取消 | POST /v1/orders/{id}/cancel | 复用，仅未批准订单 |
| 人工批准/退款 | 现有 /v1/admin/... | 仅运营使用，不向客户 Bot 暴露 |
| 产品配置 | 当前无接口 | 新增 GET /v1/catalog，提供网络、租期、数量范围、代币地址/精度、客服说明 |
| 付款声明 | 当前无接口 | 如提供“已付款”按钮，新增客户付款声明接口并做审计；不自动审批 |
| 客户开户 | 当前静态 API Key | V1 运营邀请制；自助开户后续单独设计 |

必须改善错误可观测性：保留安全的业务错误码和 request_id，区分真实容量不足、重复委托、快照过期、池版本冲突、网络未核验、签名不可用。客户看到简洁原因与支持编号，运营能定位具体拒绝条件，不只记录异常类名 Error。

客户端文案示例：QUOTE_EXPIRED →“报价已过期，请重新获取”；UNTRACKED_DELEGATION →“该地址的已有委托需要核验，请联系客服”；RATE_LIMIT_UNAVAILABLE →“服务暂时不可用，订单不会重复创建，请稍后重试”。禁止对未知结果直接提示“下单失败，请重新付款”。

## 12. 配置、日志与安全

新增配置建议使用 `TE_TG_` 前缀：BOT_TOKEN、WEBHOOK_SECRET、WEBHOOK_PUBLIC_URL、MODE（webhook/polling）、API_BASE_URL、CREDENTIALS_FILE、INVITE_TTL_SECONDS、SESSION_TTL_SECONDS、ORDER_POLL_SECONDS、SUPPORT_USERNAME。网络和产品目录以后端为准，不在 Bot 中复制一套可漂移定价规则。

BOT_TOKEN 从 BotFather 获取；Webhook secret 独立生成。客户凭据文件只挂载到 telegram-worker，Webhook 接收器不需要客户 API Key。Token、邀请链接、API Key 和数据库密码不写日志；Telegram 请求 URL 含 Bot token，HTTP 客户端日志必须脱敏。

INFO：更新受理、绑定结果、业务动作、状态变化、通知发送结果；DEBUG：处理耗时、重试、会话版本和后端错误码，不记录聊天全文。审计覆盖绑定/解绑、确认订单、取消订单、付款声明与凭据引用变更。关联字段包含 bot_id、update_id、operation_id、order_id、request_id；身份日志按访问权限和保留策略管理。

指标：Webhook 延迟、Inbox 积压、动作未知状态数、通知积压、绑定失败、API 错误码、订单交付延迟、Telegram 429/403。就绪检查区分数据库、Telegram 出口和后端 API；不将 /health/live 存活等同于可履约。

## 13. 部署与工程结构

```text
services/telegram/src/tronenergy_telegram/
  main.py          # Webhook 入口
  worker.py        # Inbox、通知和订单追踪
  handlers/        # start、rent、orders、resources、estimate
  api_client.py    # 租户凭据选择、后端调用、幂等重试
  sessions.py      # 显式状态转移
  repository.py    # PostgreSQL 读写与事务
  messages.py      # 中文文案和按钮构造
  settings.py      # Telegram 专用配置
tests/unit/telegram/
tests/integration/telegram/
```

继续采用小函数、显式状态和有界并发；高效 > 简洁 > 直观，必要时给领取任务、去重和恢复逻辑写清楚不变量。不要引入通用工作流引擎。

Compose 新增 telegram-service、telegram-worker 和迁移文件。CD 将它们纳入应用集合，先迁移再更新；不在每个实例启动时自动 setWebhook，注册 Webhook 由独立部署步骤完成。轮询模式每个 Bot 仅一个接收实例；Webhook 模式可多副本，但依赖持久 Inbox 去重与用户级并发控制。

Bot 故障不影响已批准订单的链上履约和到期回收。Redis 故障不能丢失会话或订单关联；依赖故障时暂停新动作而不是假装成功。新增 Bot 多副本不改变后端单 RPC、单密钥和写实例接管限制。

## 14. 验收与实施顺序

| 场景 | 验收标准 |
|---|---|
| 邀请绑定 | 过期/重复/其他用户消费被拒绝，账号名变化不影响身份 |
| 租户隔离 | 转发按钮、伪造回调、猜测订单 ID 均不能访问其他客户订单 |
| 重复确认 | 双击、重复 update、调用超时和 Worker 重启只产生一笔订单 |
| 报价/审批超时 | 明确重新确认或人工处理，不静默改价、不自动重复付款 |
| 两类资源 | 测试网分别完成下单、运营批准、ACTIVE、回收、COMPLETED |
| 已有委托 | 客户收到可理解的核验提示，运营获取明确错误码 |
| 估算 | TRX、TRC-20、不同 decimals、余额不足、RPC 失败均正确处理 |
| 取消竞争 | 审批和取消并发时只有合法状态转移成功 |
| 通知 | 重复状态不刷屏；Telegram 超时不重复下单；屏蔽 Bot 不影响回收 |
| 数据恢复 | Redis 清空/进程重启后会话、操作和通知能从 PostgreSQL 恢复 |
| 安全 | 日志和按钮无长期凭据，客户无法触发管理或签名接口 |

阶段一：邀请身份、/start、只读资源与订单查询、Webhook 持久接收。

阶段二：产品目录、租赁向导、幂等下单、取消、测试网全流程。

阶段三：订单审批窗口、人工结算说明及付款声明、状态通知、费用估算。

阶段四：重复消息与故障注入测试、小范围邀请试用，再评估是否开放真实收费。

实施前需确认的产品参数：Bot 名称、客服账号、开放网络、套餐档位、是否采用邀请制、付款方式、审批窗口与退款处理时限。本文默认邀请制、中文、测试网先行，未授权部署或创建真实 Bot。
