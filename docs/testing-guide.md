# TronEnergy 系统运行原理与全流程测试指南

本文对应当前仓库的 V1 实现。按顺序完成自动化测试、只读与业务接口测试、真实测试网委托回收、故障恢复测试，可以逐步确认系统是否正常，并理解订单、后台任务和链上交易之间的关系。

请求字段、响应结构和错误处理约定见 [主流程 API 接口文档](api-main-flow.md)。

系统当前是测试网后端：支持 ENERGY 和 BANDWIDTH 租赁，收款确认与退款由管理员在线下完成。没有自动支付到账监听，也没有通过退款接口转账的功能。主网签名和广播被配置校验禁止。

## 1 系统如何运转

### 1.1 一笔租赁实际做了什么

资源池地址先在测试网上完成 Stake 2.0 质押。系统根据客户申请的资源数量计算需要委托的质押份额，批准后把对应份额的资源使用权委托给接收地址。租期结束后，系统撤销这笔委托。

添加资源池只登记地址，不创建钱包、不激活账户、不替你质押。接收方必须是已激活的普通账户，不能是合约账户。资源池与接收方也不能是同一个地址。

几个容易混淆的字段：

| 字段 | 含义 |
| --- | --- |
| `target_units` | 客户需要的 ENERGY 或 BANDWIDTH 数量 |
| `stake_sun` | 为提供资源而委托的质押份额，以 SUN 表示；不是租金 |
| `price_sun` | 平台计算的租金，以 SUN 表示；接口不会自动扣款 |
| `duration_seconds` | 租赁时长，从链上确认的交付区块时间起算 |
| `settlement_reference` | 管理员填写的线下结算凭据编号 |
| `txid` | 某次委托或回收的链上交易标识 |

代码按网络资源总权重和总额度换算 `stake_sun`，向上取整且至少为 1,000,000 SUN。租金计算为：

```text
price_sun = 向上取整(
  target_units × duration_seconds × TE_PRICE_PER_MILLION_UNIT_HOUR_SUN
  ÷ (1,000,000 × 3600)
)
```

报价不预留资源。真正锁定库存发生在管理员批准时，因此“拿到报价”不代表“保证有库存”。

### 1.2 服务与数据流

```mermaid
flowchart TD
    C[客户与管理员] --> A[api-service 8000]
    A --> R[rental-service 8001]
    A --> REDIS[(Redis 限流)]
    R --> CH[chain-service 8002]
    W[rental-worker] --> CH
    W --> DB[(PostgreSQL)]
    R --> DB
    CH --> DB
    CH --> S[signer-service 8003]
    S --> KEY[测试网私钥文件]
    S --> DB
    S --> RPC[TRON RPC]
    CH --> RPC
    O[observer-worker] --> CH
    O --> R
```

| 组件 | 当前职责 | 停止后最直接的影响 |
| --- | --- | --- |
| `api-service` | API Key 鉴权、租户身份、管理员权限、公网限流、转发请求 | 外部客户无法访问业务接口 |
| `rental-service` | 报价、订单、批准、事务预占、状态更新、管理接口 | 不能正常创建或批准订单，observer 无法经结果接口更新订单 |
| `rental-worker` | 扫描到期订单、领取数据库任务、执行委托与回收、退避重试 | 新任务和到期回收不再主动执行 |
| `chain-service` | 查询资源、构造交易、调用签名、广播、查询固化结果和委托关系 | 链查询与执行受阻 |
| `signer-service` | 从数据库读取待签操作，核验真实序列化内容，使用池 owner 私钥签名 | 新的未签名操作无法继续；已有签名交易仍可能广播 |
| `observer-worker` | 轮询已存在的待观察链操作，触发查询结果和订单状态更新 | 延迟确认、任务阻塞后的恢复能力受影响 |
| PostgreSQL | 保存订单、预占、持久任务、交易、审计、幂等记录 | 核心流程无法推进 |
| Redis | 公网 API 限流 | `/v1/` 请求返回 503；后台任务不依赖 Redis |

两个 worker 默认每轮间隔 3 秒；一轮还有网络耗时，所以不是严格每 3 秒完成一次。

`observer-worker` 不创建委托任务，也不负责到期调度。它每轮取最多 100 个待观察操作，调用 rental 的结果接口，由 rental 再向 chain 查询真实结果。`rental-worker` 本身也会查询结果，因此停止 observer 不一定立刻使普通订单停住。

资源快照当前在批准订单时通过 chain 的容量接口刷新；不要把设计文档中的“周期资源快照、完整对账”理解为 observer 已实现全部功能。

### 1.3 正常订单生命周期

```mermaid
stateDiagram-v2
    [*] --> PENDING_APPROVAL: 创建订单
    PENDING_APPROVAL --> CANCELLED: 客户取消
    PENDING_APPROVAL --> RESERVED: 管理员批准并预占资源
    RESERVED --> ACTIVE: 委托固化成功且关系核验通过
    RESERVED --> FAILED: 委托链上失败
    RESERVED --> RECONCILING: 交易结果不确定
    ACTIVE --> RECLAIMING: 租期到期
    RECLAIMING --> COMPLETED: 回收固化成功且委托余额为零
    RECLAIMING --> RECONCILING: 回收异常
    RECONCILING --> ACTIVE: 延迟确认委托成功
    RECONCILING --> COMPLETED: 延迟确认回收成功
```

当前正常路径是 `PENDING_APPROVAL → RESERVED → ACTIVE → RECLAIMING → COMPLETED`。数据库虽然允许 `DELEGATING` 和 `EXPIRED`，当前没有正常业务代码主动把订单切换到这两个状态。报价过期会拒绝创建或批准，已有待批准订单不会自动变成 `EXPIRED`。

批准时在同一个数据库事务里完成资源预占、创建 `DELEGATE` 任务和更新订单，防止只写订单却丢失后台工作。worker 领取任务后会先观察已有交易；需要执行时才调用 chain。

chain 先保存交易原文与 txid，再请求 signer 签名，保存签名后才广播。RPC 返回“接受广播”仍不代表交付成功。系统查询 `walletsolidity` 的交易和回执，并检查固化委托余额，满足条件后才置为 `ACTIVE`。

租期结束由 rental-worker 创建 `RECLAIM` 任务。回收确认成功后，订单变为 `COMPLETED`，预占记录变为 `RELEASED`。

### 1.4 三种状态不要混用

| 层级 | 表与常见状态 | 应如何理解 |
| --- | --- | --- |
| 业务订单 | `orders`：`RESERVED`、`ACTIVE`、`COMPLETED` 等 | 客户目前收到什么服务 |
| 后台任务 | `outbox_tasks`：`PENDING`、`RUNNING`、`DONE`、`BLOCKED` | 后台工作是否需要执行或人工介入 |
| 链上操作 | `chain_operations`：`PREPARED`、`SIGNED`、`BROADCASTING`、`PENDING`、`CONFIRMED`、`FAILED`、`RECONCILING` | 已构造交易的执行结果 |

`BLOCKED` 是任务状态，不是订单状态。任务阻塞时，observer 仍可发现晚到的确认并更新订单。observer 不会把阻塞任务改成 `DONE`，所以要同时检查订单和任务，不能只看任务表判断交付失败。

### 1.5 数据库中的每张表

当前应用 schema 包含 **10 张业务表和 1 张迁移管理表**。这些服务共享同一个 PostgreSQL 数据库，并不是每个服务各自维护一套订单数据。租户和管理员凭据来自配置，没有单独的用户表、钱包表或支付流水表。

| 表 | 作用与主要字段 | 谁在读写以及何时产生记录 |
| --- | --- | --- |
| `pools` | 资源池登记。`id` 标识池，`address` 是唯一链上地址，`paused` 控制是否允许新委托，`version` 用于识别容量查询期间池状态是否变化 | rental 登记、暂停、恢复和分配池；chain 查询池地址与状态；signer 校验 owner。添加池时创建 |
| `quotes` | 保存客户接受前的报价条件。包括 `tenant_id`、资源数量、`stake_sun`、租期、租金、价格版本和报价到期时间 | rental 创建报价，创建订单及批准时读取。报价不是库存预占，过期记录不会自动删除 |
| `orders` | 租赁业务的当前状态。关联报价与分配的池，保存接收地址、成交条件、交付时间、租期终点、线下结算参考与退款状态 | rental 创建、批准、取消；rental-worker 调度回收及应用链结果；observer 经 rental 接口推动更新；chain 和 signer 读取执行依据 |
| `reservations` | 平台资源预占账本。以 `order_id` 为主键，一笔订单最多一条，记录池、资源种类、质押份额及 `HELD/COMMITTED/RELEASED` | 批准时写入 `HELD`；委托确认后改为 `COMMITTED`；回收成功或委托明确失败时改为 `RELEASED` |
| `outbox_tasks` | 持久化后台待办。保存订单、动作、任务状态、下次执行时间、领取者、租约、领取版本、尝试次数和错误 | 批准时创建 DELEGATE；到期调度创建 RECLAIM；rental-worker 领取、重试或结束；管理员 retry 重排阻塞任务 |
| `chain_operations` | 保存一笔订单动作对应的实际交易及恢复数据。包括 `txid`、`raw_tx`、`signed_tx`、操作状态、区块信息与 `observed_at` | chain 构造时创建，signer 和 chain 保存签名，chain 更新广播和观察结果；observer 通过 chain 获取待观察项 |
| `resource_snapshots` | 每个池、每种资源的最近容量快照。保存 `max_delegatable_sun`、区块号与观察时间 | chain 的容量接口实时查询 RPC 后写入或更新，通常由批准触发；池列表读取展示。它保存最新值，不是历史采样序列 |
| `idempotency_keys` | 保存已经成功提交的业务请求及其响应。主键为 `(tenant_id, route, key)`，另存请求体哈希 `request_hash` 和响应 `response` | rental 的幂等包装逻辑读写；相同请求返回原响应，不同请求体复用同键会冲突。管理员调用时 tenant_id 字段保存管理员身份标识 |
| `order_events` | 订单状态变化历史。记录订单、递增 `version`、新状态 `type`、附加信息和发生时间 | rental 的 `transition()` 在更新订单时追加；用于重建状态经过的顺序。一笔订单的每个版本最多一条事件 |
| `audit_events` | 操作审计。记录谁 `actor`、做了什么 `action`、针对什么 `target`，以及详情、请求 ID 和时间 | rental、chain、signer 等追加；管理审计接口读取。覆盖报价、创建、批准、签名授权、广播、链观察、重试等，比订单状态事件更广 |
| `schema_migrations` | 数据库结构版本账本。`name` 是已执行 SQL 文件名，`checksum` 是文件内容哈希 | 迁移程序创建和维护。重复启动迁移时跳过已执行且未变更的文件；已执行文件被修改会报校验和不一致 |

`orders` 会复制报价中的成交条件，后续执行直接读取订单，而不是每次重新根据当前价格计算。报价到期和订单租期到期也不同：`quotes.expires_at` 限制创建与批准，`orders.expires_at` 则在交付确认后设置，用来调度回收。

### 1.6 表之间的关联

下面是数据库实际声明的外键关系。图中的“一个报价对应多个订单”表示当前结构没有对 `orders.quote_id` 加唯一约束；使用不同幂等键可以从同一份尚有效的报价创建多个订单，批准时仍分别受容量和活动委托约束。

```mermaid
erDiagram
    quotes ||--o{ orders : "quote_id"
    pools |o--o{ orders : "pool_id 批准前为空"
    orders ||--o| reservations : "order_id"
    pools ||--o{ reservations : "pool_id"
    orders ||--o{ outbox_tasks : "order_id"
    orders ||--o{ order_events : "order_id"
    pools ||--o{ resource_snapshots : "pool_id"
```

另外几张表通过业务约定协作，而不是由外键强制关联：

| 关系 | 当前实现 |
| --- | --- |
| `chain_operations` → `orders` | 通过 `order_id` 关联，但当前没有声明外键；操作 ID 按 `{order_id}:DELEGATE` 或 `{order_id}:RECLAIM` 生成 |
| `outbox_tasks` ↔ `chain_operations` | 通过相同的 `(order_id, action)` 配对，没有 task_id 外键。任务表示要完成的工作，链操作表示已准备的交易；任务可以先于交易存在 |
| `audit_events` → 各种业务对象 | `target` 是通用字符串，可以是 quote_id、pool_id、order_id 或链操作 ID；没有统一外键，查询时必须使用正确 target |
| `idempotency_keys` → 业务结果 | 路由与请求身份限定幂等范围，`response` 中保存返回的业务 ID；没有 order_id 外键，也不只服务于订单 |
| `schema_migrations` → 业务表 | 不关联某一笔业务，只描述整个 schema 已应用哪些结构变更 |

正常完成的一笔订单通常对应：1 份报价、1 条订单、1 条预占、2 条任务、2 条链操作、多条状态事件和审计。取消于待批准阶段的订单没有预占、任务和链操作。报价可能被多个订单引用，因此不能按报价数推算订单数。

当前每张任务表和链操作表都对 `(order_id, action)` 设置唯一约束。正常流程一笔订单分别只有一个 DELEGATE 和一个 RECLAIM，不会为每次重试插入新交易尝试记录。

### 1.7 一笔订单如何带动这些表协作

| 阶段 | 读取什么 | 写入什么 | 测试时应看到的结果 |
| --- | --- | --- | --- |
| 登记资源池 | 链上账户、已有 `pools` 地址 | `pools`、审计、幂等响应 | 重复登记相同地址返回已有池 ID |
| 获取报价 | 未暂停的池、RPC 资源总量参数、幂等记录 | `quotes`、审计、幂等响应 | 只产生报价，不占用池库存 |
| 创建订单 | 报价归属与有效期、接收账户、幂等记录 | `orders=PENDING_APPROVAL`、审计、幂等响应 | `pool_id` 和交付时间尚为空，无预占和任务 |
| 批准订单 | 实时容量、池版本与暂停状态、报价有效期、已有 HELD 预占及活动委托 | 容量接口更新快照；批准事务分配池、增加池版本、写 HELD 预占和 DELEGATE 任务、置 RESERVED、写事件/审计/幂等响应 | 库存预占与任务同时提交；批准失败不能残留半个分配结果 |
| worker 领取任务 | 到期可领取的 PENDING 任务或租约过期的 RUNNING 任务 | `outbox_tasks=RUNNING`，领取者、120 秒租约、领取版本及 attempts | 多 worker 通过行锁跳过别人已锁定的任务 |
| 构造并签名 | 订单、池、已有链操作、RPC 状态 | `chain_operations` 原文和 txid，随后写 signed_tx，追加链操作审计 | 签名落库后才允许广播，重试沿用同一笔交易 |
| 广播与等待固化 | 已保存的签名交易 | 链操作 BROADCASTING/PENDING、广播审计；任务根据结果重排或结束 | 广播被接受不等于订单已 ACTIVE |
| 委托确认 | 固化交易、回执、实际委托份额 | chain 更新 CONFIRMED；rental 将预占改为 COMMITTED、写交付及到期时间、置 ACTIVE、追加事件与审计 | 链操作确认与业务交付一致 |
| 到期调度 | `orders` 中到期的 ACTIVE 行 | 创建 RECLAIM 任务，置 RECLAIMING，追加事件和审计 | 到期任务不会重复创建 |
| 回收确认 | 回收交易固化结果、该资源剩余委托为零 | 链操作 CONFIRMED；预占 RELEASED；订单 COMPLETED；追加事件和审计 | 资源回到可再次分配的状态，记录保留以供追查 |
| 异常或晚到确认 | 原链操作、订单、任务、RPC 结果 | 可进入 RECONCILING/BLOCKED；observer 继续观察并经 rental 更新业务状态 | 不删除原 txid，也不以任务是否 DONE 代替链上最终结果 |

表中的“同一阶段”不意味着所有写入都在一个事务。容量快照在批准事务之前写入，因此批准失败仍可能留下新快照，这是正常的。链操作确认、订单状态应用、任务结束也分别提交：进程中断时可能短暂出现链操作已 `CONFIRMED`、订单仍 `RESERVED`，后续观察会补上业务更新。

### 1.8 数据库如何防止重复执行和超卖

**幂等解决重复请求。** `idempotency_keys` 的身份、路由和键构成请求范围，事务级 advisory lock 让同一个幂等请求串行处理；业务变更与幂等响应一起提交。事务失败时不会保留一条“成功响应”，重试可以继续执行。但换一个幂等键相当于新请求，不能指望它自动识别用户意图相同。

**预占解决链上尚未反映的库存占用。** 批准锁定候选 `pools` 行，检查容量查询返回的池版本是否仍匹配、快照是否足够新，再计算：

```text
本次可分配份额 = RPC 当前可委托份额 - 同池同资源所有 HELD 份额
```

已经 `COMMITTED` 的委托通常已反映在链上可用容量中，因此不重复扣除。已广播但尚未完成业务确认的 HELD 份额可能短暂被重复扣减，代码选择保守分配以降低超卖风险。`orders` 的部分唯一索引进一步限制同池、同接收方、同资源只能有一笔活动委托。

**任务租约解决 worker 中断和重复领取。** `FOR UPDATE SKIP LOCKED` 避免多个 worker 同时领取一条任务；`lease_until` 允许中断后的任务被重新接手。完成任务时还需匹配 `owner` 和 `claim_version`，防止旧 worker 覆盖新领取者的结果。租约保护的是任务记录，不能单独保证外部链上动作只发生一次；原交易持久化、池级执行锁与 txid 复用共同约束链执行。

**持久化交易解决响应丢失。** `chain_operations` 在广播前保存签名原文。RPC 超时后仍能按原 txid 查询或重播，不需要凭内存猜测是否已经发出。数据库与区块链不构成一个原子事务，结果最终一致依赖 worker 与 observer 的重复观察。

**事件和审计解决追溯。** `orders` 给出当前状态，`order_events` 记录状态变化，`audit_events` 记录更完整的操作过程。状态迁移、对应状态事件与审计在同一业务事务内提交。当前“只追加”是应用写入约定，不是数据库触发器提供的不可篡改保证；拥有数据库权限的操作者仍可修改记录。

### 1.9 测试时如何从表定位问题

按 `orders → outbox_tasks → chain_operations → reservations → order_events/audit_events` 的顺序检查，通常能快速定位流程停在哪一层：

- `PENDING_APPROVAL` 且没有任务：尚未批准，属于正常等待。
- `RESERVED`、有 PENDING 任务但无链操作：检查 worker 是否运行、广播开关、RPC 网络校验等构造交易前的条件。
- 有 `PREPARED` 但无签名：检查 signer 开关、读取权限、owner、交易内容和有效期。
- 有签名且状态 `BROADCASTING`：可能广播调用未返回，先查原 txid，不能直接认定没发出。
- 链操作 `CONFIRMED` 但订单仍 `RESERVED`：检查结果应用是否失败以及 observer/rental 是否可用。
- 订单 `COMPLETED` 但预占不是 `RELEASED`：不符合正常回收事务的预期，检查是否有手工改库或数据恢复不一致。
- 池列表快照旧：确认近期是否调用过容量接口；当前并没有单独的周期快照采集器。

第 7.2 节的只读 SQL 可以一次取出订单、预占、任务、链操作和状态事件。检查迁移情况可另执行 `SELECT name, checksum FROM schema_migrations ORDER BY name;`。不要通过手工改状态、删除预占或清空任务表来“修复”未知链交易，这会破坏上述协作关系。

## 2 测试路线与通过标准

| 阶段 | 验证内容 | 是否真实广播 | 通过标准 |
| --- | --- | --- | --- |
| A 单元测试 | 计算、配置、鉴权、签名交易校验、费用估算 | 否 | 单元测试全部通过 |
| B 数据库集成测试 | 真实 PostgreSQL 事务、并发、幂等、任务、模拟链异常 | 否 | 配置测试库后集成测试全部通过，不能把 skipped 算通过 |
| C 接口与只读冒烟 | 容器启动、鉴权、资源读取、报价、下单、取消 | 否 | 响应与数据库记录符合预期 |
| D 测试网闭环 | 真实签名、广播、固化、交付、到期回收 | 是 | ENERGY、BANDWIDTH 各完成一笔订单，链上关系与数据库一致 |
| E 异常与恢复 | 服务重启、Redis 中断、暂停池、幂等和权限、未知交易处理 | 视场景 | 不重复交付、不误报成功，恢复后状态有解释 |

没有启用签名和广播时，只能完成 A、B、C。当前没有一个 Compose 模拟链开关可以直接让订单自动变为 `ACTIVE`；测试里的链替身只存在于 pytest 进程。

## 3 准备独立测试环境

以下命令在仓库根目录执行，适用于 Bash。需要 Python 3.12+、Docker Compose、curl 和 jq。请使用独立测试部署；故障演练会主动中断服务。

### 3.1 安装与配置

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.lock
python -m pip install --no-deps -e .

# 已有 .env 时不覆盖
[ -f .env ] || cp .env.example .env
mkdir -p config/local
# 不截断已有私钥文件；禁用签名时空文件足够启动
[ -f config/local/signer.key ] || touch config/local/signer.key
```

手动编辑 `.env`，替换示例凭据。不要把 `.env` 当作 shell 脚本直接 `source`：其中的 JSON 配置由应用和 Compose 读取。

| 配置 | 测试时的设置或意义 |
| --- | --- |
| `POSTGRES_PASSWORD` | 开发数据库密码；已有数据库卷不会因修改此变量自动改密码 |
| `TE_API_KEYS` | 例如 `{"customer-test-key":"tenant-a","other-test-key":"tenant-b"}`，替换为自己的测试凭据 |
| `TE_ADMIN_KEYS` | 单独的管理员 Key JSON 数组 |
| `TE_INTERNAL_TOKEN`、`TE_SIGNER_TOKEN` | 分别设置独立的随机服务凭据 |
| `TE_NETWORK`、`TE_RPC_URL` | 同一测试网的网络名与 RPC 地址 |
| `TE_RPC_API_KEY` | 使用自己的 RPC 凭据，不依赖示例值 |
| `TE_SIGNING_ENABLED`、`TE_BROADCASTING_ENABLED` | 阶段 C 保持 `false` |
| `TE_DURATION_OPTIONS` | 建议独立验收环境设为 `[120,3600,86400]`，用 120 秒验证回收 |
| `TE_QUOTE_TTL_SECONDS` | 手工测试建议 `600`；默认 30 秒很容易来不及批准 |
| `TE_POLL_SECONDS` | 默认 3 秒，一般不需修改 |
| `TE_GENESIS_BLOCK_ID` | 阶段 D 必须填写独立核对过的目标网络创世区块 ID |

120 秒和 600 秒是本指南的测试配置，不是仓库默认值。真实确认可能超过租期，届时订单会较快进入回收流程；检查状态历史和链上记录，不要求肉眼一定捕捉到 `ACTIVE`。

### 3.2 启动与基础检查

定义后续使用的 Compose 函数：

```bash
dc() { docker compose --env-file .env -f deploy/compose/compose.yaml "$@"; }
dc up --build -d
dc ps -a
dc logs --tail=100 migrate
curl --fail-with-body -sS http://127.0.0.1:8000/health/live | jq .
curl --fail-with-body -sS http://127.0.0.1:8000/health/ready | jq .
```

预期 migrate 正常退出且退出码为 0，其他服务持续运行；健康接口分别返回 `alive`、`ready`。`ready` 只检查数据库，不验证 Redis、RPC、签名文件或链写入能力。

Compose 只发布 `127.0.0.1:8000`，PostgreSQL、Redis、8001～8003 都没有发布到宿主机。不要用宿主机的 `localhost:5432` 误连另一个数据库。远程部署时可通过已有 SSH 通道转发 API，例如：

```bash
ssh -N -L 18000:127.0.0.1:8000 user@test-server
# 随后的 BASE 改为 http://127.0.0.1:18000
```

需要堡垒机时使用你的 SSH 配置或 `-J`。部署操作本身见 [部署说明](cd.md)，本指南从服务已启动开始验收。

## 4 运行自动化测试

### 4.1 单元测试

```bash
python -m pytest -q tests/unit
```

它不需要真实链广播，覆盖整数换算、输入校验、主网写入限制、访问权限、估算，以及交易 JSON 与实际序列化字节不一致时的拒绝逻辑。

### 4.2 数据库集成测试

测试夹具从 `TE_TEST_DATABASE_URL` 读取连接，为每个测试创建随机 schema，结束时删除该 schema。测试账号需要创建 schema 权限。使用专门的测试库，避免连到业务库。

如果已有独立测试 PostgreSQL：

```bash
read -rsp '独立测试数据库 URL: ' TE_TEST_DATABASE_URL; echo
export TE_TEST_DATABASE_URL
python -m pytest -q tests/integration
python -m pytest -q
```

若使用本指南 Compose，可创建专门的 `tronenergy_test` 数据库，再在容器网络内运行测试；这样不需发布数据库端口。下面 `createdb` 只在第一次执行，已有同名测试库时跳过：

```bash
dc exec -T postgres createdb -U tronenergy tronenergy_test

dc run --rm --no-deps -v "$PWD/tests:/app/tests:ro" api-service \
  python -c 'import os, subprocess; from psycopg.conninfo import conninfo_to_dict, make_conninfo; p=conninfo_to_dict(os.environ["TE_DATABASE_URL"]); p["dbname"]="tronenergy_test"; os.environ["TE_TEST_DATABASE_URL"]=make_conninfo(**p); raise SystemExit(subprocess.call(["python","-m","pytest","-q","tests"]))'
```

测试目录需显式挂载，因为当前镜像不复制 `tests/`。命令使用镜像内已安装的 pytest；如果使用的是不含开发依赖的自定义镜像，请改用本地虚拟环境和独立测试库。

| 测试文件 | 已有自动化覆盖 |
| --- | --- |
| `tests/integration/test_api_flow.py` | HTTP 报价、创建、批准、重复请求、租户隔离 |
| `tests/integration/test_orders.py` | 幂等冲突与事务回滚、最后一份库存并发竞争、生命周期、过期任务租约 |
| `tests/integration/test_execution.py` | 广播响应丢失后复用原签名、交易过期不自动重建 |
| `tests/integration/test_signer.py` | 只对持久化且获得授权的操作签名 |

这些测试使用真实 PostgreSQL，但链 RPC 使用替身；HTTP 测试也替换了 Redis 和服务转发。它们不能替代容器网络、实际 Redis 和测试网的验收。

## 5 只读与业务接口测试

### 5.1 准备请求变量

在同一个 Bash 终端中执行。下面地址必须换成你控制的测试网已激活账户：

```bash
BASE=http://127.0.0.1:8000
read -rsp '客户 API Key: ' CUSTOMER_KEY; echo
read -rsp '管理员 API Key: ' ADMIN_KEY; echo
read -rp '资源池地址: ' POOL_ADDRESS
read -rp '接收地址: ' RECEIVER_ADDRESS
RUN_ID=$(python -c 'from uuid import uuid4; print(uuid4())')
RESOURCE=ENERGY
UNITS=1000
DURATION=120

post() {
  local api_key="$1" idem_key="$2" route="$3" body="$4"
  curl --fail-with-body -sS "$BASE$route" \
    -H "X-API-Key: $api_key" -H "Idempotency-Key: $idem_key" \
    -H 'Content-Type: application/json' --data "$body"
}
get() {
  curl --fail-with-body -sS "$BASE$2" -H "X-API-Key: $1"
}
```

`DURATION=120` 要求前面已经配置 `TE_DURATION_OPTIONS` 并重建服务容器。否则用默认支持的 `3600`，但完整回收测试至少需要等待一小时。`UNITS=1000` 是小额起点，仍应检查返回的 `stake_sun` 是否在池容量内。

### 5.2 登记池与查询账户

```bash
POOL_BODY=$(jq -nc --arg address "$POOL_ADDRESS" '{address:$address}')
POOL_RESULT=$(post "$ADMIN_KEY" "$RUN_ID-pool" /v1/admin/pools "$POOL_BODY")
printf '%s\n' "$POOL_RESULT" | jq .
POOL_ID=$(printf '%s' "$POOL_RESULT" | jq -er '.pool_id')

get "$ADMIN_KEY" /v1/admin/pools | jq .
get "$CUSTOMER_KEY" "/v1/accounts/$POOL_ADDRESS/resources" | jq .
get "$CUSTOMER_KEY" "/v1/accounts/$RECEIVER_ADDRESS/resources" | jq .
```

预期返回 `pool_id`，账户查询包含 `account`、`resources`、`observed_at`。池列表的容量快照首次可能为空；它通常在批准时刷新。登记成功只说明地址有效且已激活，不代表容量充足或私钥匹配。

### 5.3 报价和创建待批准订单

```bash
QUOTE_BODY=$(jq -nc --arg resource "$RESOURCE" --argjson units "$UNITS" \
  --argjson duration "$DURATION" \
  '{resource_type:$resource,target_units:$units,duration_seconds:$duration}')
QUOTE_RESULT=$(post "$CUSTOMER_KEY" "$RUN_ID-quote" /v1/quotes "$QUOTE_BODY")
printf '%s\n' "$QUOTE_RESULT" | jq .
QUOTE_ID=$(printf '%s' "$QUOTE_RESULT" | jq -er '.quote_id')

ORDER_BODY=$(jq -nc --arg quote "$QUOTE_ID" --arg receiver "$RECEIVER_ADDRESS" \
  '{quote_id:$quote,receiver_address:$receiver}')
ORDER_RESULT=$(post "$CUSTOMER_KEY" "$RUN_ID-order" /v1/orders "$ORDER_BODY")
printf '%s\n' "$ORDER_RESULT" | jq .
ORDER_ID=$(printf '%s' "$ORDER_RESULT" | jq -er '.order_id')
get "$CUSTOMER_KEY" "/v1/orders/$ORDER_ID" | jq .
```

报价响应包含 `quote_id`、`price_sun`、`stake_sun`、`expires_at`。创建订单 HTTP 状态为 202，业务状态为 `PENDING_APPROVAL`，此时不应有委托交易，也没有资源预占。

每一步出现错误就停在该步检查，不要用空的 ID 继续执行。可以用 `curl -i` 查看状态码；上面的辅助函数默认只输出 JSON。

### 5.4 验证幂等与取消

```bash
# 使用原键、原请求体，应返回同一个 order_id
post "$CUSTOMER_KEY" "$RUN_ID-order" /v1/orders "$ORDER_BODY" | jq .

# 只取消这笔未批准的冒烟订单
post "$CUSTOMER_KEY" "$RUN_ID-cancel" "/v1/orders/$ORDER_ID/cancel" \
  '{"reason":"smoke test completed"}' | jq .
get "$CUSTOMER_KEY" "/v1/orders/$ORDER_ID" | jq .
```

预期取消后为 `CANCELLED`，没有产生链上委托。同一业务重试必须复用原键和原请求体；新实验使用新的 `RUN_ID`。相同键配不同请求体会返回 `IDEMPOTENCY_CONFLICT`。

默认关闭广播时，也能批准订单并看到 `RESERVED`，但 worker 将持续遇到 `EXECUTION_DISABLED`。这不是完整交付成功，而且已批准订单不能再取消。只读冒烟建议到取消为止；关闭广播的批准实验放在独立故障场景中。

## 6 真实测试网完整闭环

### 6.1 启用前准备

准备同一测试网的以下条件：

1. 池账户已激活，已完成对应资源的 Stake 2.0 质押，并有足够的可委托份额及交易所需测试余额。
2. 接收账户已激活，与池不同；该池到该接收方的同类资源没有平台外遗留委托，也没有未结束的平台订单。
3. `config/local/signer.key` 保存池 owner 的十六进制私钥文本，只有 signer 容器挂载。当前只支持一个 owner 密钥，`TE_PERMISSION_ID` 保持 0；多池地址不会自动路由到不同私钥。
4. signer 容器的用户 UID 为 10001，必须能读取挂载文件。不要只在宿主机检查“文件存在”；要验证容器用户确实可读。
5. RPC 网络与 `TE_NETWORK` 一致，创世区块 ID 已通过独立可信来源核对并写入 `TE_GENESIS_BLOCK_ID`。不能把待验证 RPC 返回的值直接当作独立证明。

检查私钥可读性而不输出内容：

```bash
dc exec -T signer-service python -c 'import os; p="/run/secrets/tron_testnet_key"; print({"readable": os.access(p, os.R_OK), "nonempty": os.path.getsize(p)>0})'
```

编辑 `.env` 设置：

```dotenv
TE_SIGNING_ENABLED=true
TE_BROADCASTING_ENABLED=true
```

然后使环境变量生效：

```bash
dc up -d --force-recreate api-service rental-service rental-worker chain-service signer-service observer-worker
dc logs --tail=100 chain-service signer-service rental-worker observer-worker
```

修改 `.env` 后仅执行 `docker compose restart` 不会重新加载容器环境，必须重建相应容器。更换私钥挂载文件后也要确认 signer 使用的是新文件。

### 6.2 创建新订单并批准

重新生成 `RUN_ID`，按第 5.3 节获取新报价并创建新订单；不要批准第 5.4 节已经取消的订单。确保报价尚未过期，然后执行：

```bash
APPROVE_BODY=$(jq -nc --arg reference "test-settlement-$RUN_ID" \
  '{reason:"testnet acceptance",settlement_reference:$reference}')
post "$ADMIN_KEY" "$RUN_ID-approve" "/v1/admin/orders/$ORDER_ID/approve" \
  "$APPROVE_BODY" | jq .
```

预期返回 `RESERVED`。这是接受任务，不是交易已上链。批准过程中会重新获取可用容量，锁定池记录，扣除已有 `HELD` 预占，并阻止同池、同接收方、同资源的活动订单重叠。

### 6.3 跟踪交付和回收

```bash
# 有限轮询，最多约 10 分钟；不足以覆盖所有网络异常
for i in {1..120}; do
  CURRENT=$(get "$CUSTOMER_KEY" "/v1/orders/$ORDER_ID") || break
  printf '%s\n' "$CURRENT" | jq '{id,status,delivered_at,expires_at,transactions,refund_status}'
  STATE=$(printf '%s' "$CURRENT" | jq -r '.status')
  case "$STATE" in
    COMPLETED|FAILED|RECONCILING) break ;;
  esac
  sleep 5
done
```

正常情况下应看到：

| 时点 | API 或数据库预期 | 链上预期 |
| --- | --- | --- |
| 批准完成 | `RESERVED`；预占 `HELD`；有 `DELEGATE` 任务 | 不要求已经广播 |
| 交付完成 | `ACTIVE`；DELEGATE 为 `CONFIRMED`；预占 `COMMITTED` | 固化委托余额等于订单 `stake_sun` |
| 租期到期 | `RECLAIMING`；有 `RECLAIM` 任务 | 开始撤销委托 |
| 回收完成 | `COMPLETED`；RECLAIM 为 `CONFIRMED`；预占 `RELEASED` | 同池到接收方的该类固化委托余额为 0 |

`expires_at - delivered_at` 应等于 `duration_seconds`。`delivered_at` 使用确认交易的区块时间；不是批准时间，也不是 observer 查询到它的时间。API 时间带时区，SQL 与日志也应保留时区；不要直接把 UTC 时间当作北京时间。

如果短租期使状态变化很快，通过 `order_events` 和审计核验经过的阶段。十分钟未完成只是需要排查，不能据此认定交易失败并重新下同一笔订单。

### 6.4 独立核对链上结果

从订单的 `transactions` 取出 DELEGATE 和 RECLAIM 的 txid，在对应测试网浏览器或 RPC 中核对。下面使用你配置的 RPC，而不是固定写死某个网络：

```bash
read -rp '目标测试网 RPC URL: ' RPC_URL
read -rsp 'RPC API Key，无则留空: ' RPC_KEY; echo
read -rp '要核对的 txid: ' TXID
TX_BODY=$(jq -nc --arg id "$TXID" '{value:$id}')
curl --fail-with-body -sS "${RPC_URL%/}/walletsolidity/gettransactioninfobyid" \
  -H "TRON-PRO-API-KEY: $RPC_KEY" -H 'Content-Type: application/json' \
  --data "$TX_BODY" | jq .
curl --fail-with-body -sS "${RPC_URL%/}/walletsolidity/gettransactionbyid" \
  -H "TRON-PRO-API-KEY: $RPC_KEY" -H 'Content-Type: application/json' \
  --data "$TX_BODY" | jq .

RELATION_BODY=$(jq -nc --arg owner "$POOL_ADDRESS" --arg receiver "$RECEIVER_ADDRESS" \
  '{fromAddress:$owner,toAddress:$receiver,visible:true}')
curl --fail-with-body -sS "${RPC_URL%/}/walletsolidity/getdelegatedresourcev2" \
  -H "TRON-PRO-API-KEY: $RPC_KEY" -H 'Content-Type: application/json' \
  --data "$RELATION_BODY" | jq .
```

核对 txid、一致的交易成功结果、区块号和时间。ENERGY 看 `frozen_balance_for_energy`，BANDWIDTH 看 `frozen_balance_for_bandwidth`。交付阶段应与 `stake_sun` 相符；回收后应为 0 或不再有对应资源记录。账户剩余资源会受使用量及网络参数影响，不能只凭账户总额度变化判定某笔委托成功。

先在接收方不消耗资源的条件下跑通交付与回收，再单独测试接收方使用资源后的行为，并记录真实 RPC 结果。费用估算接口不会帮接收方发送交易。

### 6.5 再测试 BANDWIDTH

等待 ENERGY 订单完成后，设置 `RESOURCE=BANDWIDTH`，换一个新 `RUN_ID`，重做报价、创建、批准、固化、回收。池必须为 BANDWIDTH 准备相应可委托资源。不能用 ENERGY 一笔成功代替两种资源都验收成功。

## 7 观察数据库与日志

### 7.1 管理接口

```bash
get "$ADMIN_KEY" "/v1/admin/orders/$ORDER_ID" | jq .
get "$ADMIN_KEY" "/v1/admin/audit?target=$ORDER_ID&limit=100" | jq .
get "$ADMIN_KEY" "/v1/admin/audit?target=$ORDER_ID:DELEGATE&limit=100" | jq .
get "$ADMIN_KEY" "/v1/admin/audit?target=$ORDER_ID:RECLAIM&limit=100" | jq .
get "$ADMIN_KEY" /v1/admin/metrics | jq .
dc logs --since=15m rental-worker observer-worker chain-service signer-service
```

客户订单详情附带交易摘要；管理员订单详情当前只返回订单字段。审计按 target 区分订单与链操作，检查链执行时需要查询带 `:DELEGATE`、`:RECLAIM` 的 target。

常见审计包括 `CREATE_ORDER`、`RESERVED`、`TRANSACTION_PREPARED`、`SIGN_AUTHORIZED`、`SIGNED_TRANSACTION_STORED`、`BROADCAST_INTENT`、`BROADCAST_RESULT`、`CHAIN_OBSERVED` 以及业务状态迁移。

日志中的 `order_transition`、`broadcast_attempted`、`task_retry`、`operation_observation_failed`、`observation_retry` 可帮助定位。worker 日志常只记录异常类型，具体问题还需结合接口错误、任务 `last_error` 和审计。保留 API 响应中的 `request_id` 便于关联请求。

### 7.2 只读 SQL

```bash
dc exec -T postgres psql -U tronenergy -d tronenergy -v oid="$ORDER_ID" <<'SQL'
SELECT id,status,resource_type,stake_sun,duration_seconds,delivered_at,expires_at,refund_status
FROM orders WHERE id=:'oid';
SELECT order_id,resource_type,stake_sun,status
FROM reservations WHERE order_id=:'oid';
SELECT action,status,attempts,last_error,available_at,lease_until,claim_version
FROM outbox_tasks WHERE order_id=:'oid';
SELECT action,status,txid,block_number,block_timestamp,last_error,observed_at
FROM chain_operations WHERE order_id=:'oid';
SELECT version,type,occurred_at,payload
FROM order_events WHERE order_id=:'oid' ORDER BY version;
SQL
```

不要为了排查而输出 `raw_tx`、`signed_tx` 全字段；签名交易属于恢复执行数据。正常闭环应留下一个 DELEGATE 操作和一个 RECLAIM 操作。订单创建本身记录在审计中，`order_events` 从后续状态迁移开始，不要求存在 `PENDING_APPROVAL` 事件。

## 8 异常与恢复测试

每个场景使用新订单和新的幂等键，保存预期结果、实际结果和恢复情况。会中断服务的场景只在独立测试环境执行。

### 8.1 权限 输入和幂等

| 操作 | 预期 |
| --- | --- |
| 缺少或错误的 `X-API-Key` 请求 `/v1/orders` | 401 `UNAUTHORIZED` |
| 客户 Key 请求 `/v1/admin/pools` | 403 `FORBIDDEN` |
| tenant-b 的 Key 查询 tenant-a 的订单 | 404 `NOT_FOUND` |
| 需要幂等键的业务写接口不带键 | 422 `INVALID_IDEMPOTENCY_KEY`，前置链查询需可用 |
| 同路由、同租户、同键、同 body 重发创建订单 | 返回原 order_id，不新增订单 |
| 同键改 body 后重发 | 409 `IDEMPOTENCY_CONFLICT`，请求需先通过输入与前置校验 |
| 资源数量传浮点、地址格式错误或额外未知字段 | 422 输入错误 |
| duration 不在配置列表 | 422 `INVALID_DURATION` |
| 已批准订单执行 cancel | 409 `INVALID_STATE` |

幂等校验不是所有接口的第一个动作，例如创建订单会先查接收账户，批准会先查容量。因此依赖服务故障时，即使重复请求也可能先失败于链查询。

### 8.2 报价过期与库存不足

报价过期：新建报价和待批准订单，等待到报价的 `expires_at` 之后再批准，预期 `QUOTE_EXPIRED`，没有资源预占和委托任务。取消旧订单，使用新幂等键获取新报价、新订单；沿用旧报价请求的幂等键会拿到旧响应，不会刷新有效期。

库存不足：用一个有账户但可委托资源不足的测试池，或选择报价允许但超过池容量的资源数量。批准时预期 `INSUFFICIENT_CAPACITY`，事务不得留下半条预占或任务。若报价本身超过 `TE_MAX_STAKE_SUN`，会先收到 `ORDER_LIMIT`，属于另一个测试。

同池、同接收方、同资源已有活动订单时再次批准也可能得到 `INSUFFICIENT_CAPACITY`；这不一定是余额真的不足，需要检查是否已有订单占用委托关系。

### 8.3 暂停池后仍完成回收

对一笔已经 `ACTIVE` 的订单执行：

```bash
post "$ADMIN_KEY" "$RUN_ID-pause" "/v1/admin/pools/$POOL_ID/pause" \
  '{"reason":"pause acceptance test"}' | jq .
```

预期该池不能用于新批准和新委托，但现有订单到期仍可回收。唯一池被暂停时，新报价会得到 `NO_POOLS`，而不是等待到批准阶段才失败。

完成后恢复：

```bash
post "$ADMIN_KEY" "$RUN_ID-resume" "/v1/admin/pools/$POOL_ID/resume" \
  '{"reason":"resume after test"}' | jq .
```

暂停池不是全局停止开关；已经广播的交易不会因此撤销。

### 8.4 Redis 中断不阻止后台回收

先让短租订单到达 `ACTIVE`，然后执行：

```bash
dc stop redis
curl -sS -i "$BASE/v1/orders/$ORDER_ID" -H "X-API-Key: $CUSTOMER_KEY"
# 用第 7.2 节 SQL 和 worker 日志观察到期回收
# 观察完恢复 Redis
dc start redis
get "$CUSTOMER_KEY" "/v1/orders/$ORDER_ID" | jq .
```

预期外部 `/v1/` 返回 503 `RATE_LIMIT_UNAVAILABLE`，后台仍可推进回收；恢复后能够查询最终状态。此时健康 ready 仍可能成功，因为它不检查 Redis。

### 8.5 停止与重启 rental-worker

先停止 worker，再创建并批准一个新订单：

```bash
dc stop rental-worker
# 执行新订单的报价、创建、批准
# 应停在 RESERVED，任务 PENDING；observer 不会创建交易
dc start rental-worker
```

恢复后订单应继续执行，不能生成重复的 DELEGATE 记录。若是在已有 `RUNNING` 任务中途停止，重新领取可能要等待最长约 120 秒的原租约过期；这与轮询间隔不是同一个时间。

到期回收调度也在 rental-worker 中。要验证这一点，可在订单 `ACTIVE` 时停止它并跨过 `expires_at`，预期订单暂时仍为 `ACTIVE`；恢复后进入 `RECLAIMING`。此实验会延迟回收，完成后必须确认订单最终结束。

### 8.6 observer 的独立作用

普通情况下停止 observer 后，rental-worker 仍会查询结果，订单可能照常完成。若要在测试网单独观察 observer：使用一个足够长租期的新订单，确认已有委托交易广播后暂停 rental-worker，保留 observer、rental-service、chain-service。若链上随后固化，observer 应将订单推进到 `ACTIVE`。如果停止前已经 `ACTIVE`，本次没有覆盖到目标时序，需要重新设计场景。

观察完成立刻恢复 rental-worker，否则没有到期调度。对于“任务已 BLOCKED，但交易稍后确认”的精确时序，使用受控 RPC 替身做专项测试更容易复现；当前仓库没有单独覆盖 observer 的自动化测试。

### 8.7 广播关闭和阻塞任务恢复

在专用环境关闭广播、重建容器后批准订单，worker 会记录 `EXECUTION_DISABLED` 并退避重试，连续异常达到 10 次后任务变为 `BLOCKED`。重试延迟随次数增长，不能按 `10 × 3 秒` 估计阻塞时间。

恢复广播和签名配置、重建相关容器后，仅对确实存在 `BLOCKED` 任务的订单执行：

```bash
post "$ADMIN_KEY" "$RUN_ID-retry" "/v1/admin/orders/$ORDER_ID/retry" \
  '{"reason":"dependency restored"}' | jq .
```

预期返回 `RETRY_QUEUED`。如果任务还在 `PENDING`，它会自行重试，接口返回 `NOT_RETRYABLE` 是正常的。

`retry` 只把阻塞任务重新排队，不删除原交易、不刷新交易过期时间。已经进入 `RECONCILING` 的过期交易不一定能靠 retry 恢复。

### 8.8 广播超时 交易过期与人工退款

广播请求超时可能代表“节点接受了交易，但响应丢失”。正确行为是保留原 txid 和签名，先观察，再在允许时重播同一笔交易。已有自动化测试验证这一路径以及“过期交易不重建”。不要手动删除 `chain_operations` 或换新 txid 来绕过不确定状态。

出现 `RECONCILING` 时，保存原 txid，核对固化交易和委托关系；observer 可继续发现晚到确认，但系统尚未实现完整扫描后证明交易不存在并自动重建的流程。没有确认成功证据时，不要手工把订单改为 `ACTIVE` 或 `COMPLETED`。

确认委托在链上失败时，订单应为 `FAILED`，预占释放，`refund_status=PENDING_MANUAL`。只有实际在线下完成退款后，才登记：

```bash
post "$ADMIN_KEY" "$RUN_ID-refund" "/v1/admin/orders/$ORDER_ID/refund" \
  '{"reason":"manual refund completed","settlement_reference":"replace-with-refund-reference"}' | jq .
```

预期 `MANUALLY_REFUNDED`，接口不发送资金。回收失败会进入对账流程，并不自动释放资源或标记订单完成。真实链上失败与签名服务不可用不同：后者通常导致任务重试或阻塞，不自动进入退款状态。

## 9 转账费用估算测试

费用估算是独立只读功能，不触发租赁，也不替客户转账。TRX 示例：

```bash
ESTIMATE_BODY=$(jq -nc --arg sender "$POOL_ADDRESS" --arg receiver "$RECEIVER_ADDRESS" \
  '{kind:"TRX",sender:$sender,receiver:$receiver,amount:1000000,signatures:1}')
post "$CUSTOMER_KEY" "$RUN_ID-estimate" /v1/estimates/transfers "$ESTIMATE_BODY" | jq .
```

TRC20 需要设置 `TE_TOKEN_CONTRACTS` 白名单并重建读取配置的容器，请求增加 `contract_address`，`amount` 使用代币最小单位。分别检查已激活与未激活接收方、资源足够与不足、合约模拟成功与降级估算。具体响应和计算逻辑见 [estimate.py](../services/chain/src/tronenergy_chain/estimate.py)，自动化用例见 [test_estimate.py](../tests/unit/chain/test_estimate.py)。

## 10 常见卡点

| 现象 | 优先检查 |
| --- | --- |
| 容器起来但 API 不通 | migrate 是否成功、api 日志、127.0.0.1 绑定与 SSH 转发 |
| ready 成功但业务 503 | Redis、RPC、内部服务连接和凭据；ready 不覆盖这些依赖 |
| 报价 `NO_POOLS` | 尚未登记池或所有池被暂停 |
| `QUOTE_EXPIRED` | 报价 TTL 是否覆盖创建和批准过程，是否复用了旧幂等键 |
| 订单长期 `RESERVED` | rental-worker 是否运行、任务错误、广播开关、池是否暂停 |
| `SIGNER_UNAVAILABLE` | signer 日志、签名开关、文件读取权限、owner 匹配、网络校验 |
| `NETWORK_NOT_VERIFIED` 或 `NETWORK_MISMATCH` | 创世块 ID 是否配置，RPC 与目标网络是否一致 |
| `UNTRACKED_DELEGATION` | 池到接收方已有同类链上委托，不能直接合并为新订单 |
| `RECONCILING` 且 `last_error=expired` | 原交易已过期，retry 不会创建替代交易 |
| 订单到期仍 `ACTIVE` | rental-worker 的到期调度、数据库与进程时间；等待下一轮并查看日志 |
| 订单已完成但任务 `BLOCKED` | 可能由 observer 完成状态更新，检查任务与链操作后再判断是否需要 retry |
| 修改 `.env` 没效果 | 是否只 restart 而没有 recreate；配置在进程内还有缓存 |

## 11 验收记录与结束测试

每次测试记录以下信息，后续回归时可直接比较：

| 记录项 | 填写内容 |
| --- | --- |
| 版本 | Git commit、镜像 tag 或 digest |
| 环境 | 网络、RPC 提供方、租期、报价 TTL、轮询间隔，不记录密钥 |
| 自动化 | 命令、passed/failed/skipped 数量，是否配置独立测试库 |
| 正常订单 | ENERGY 与 BANDWIDTH 的 order_id、stake_sun、两个 txid |
| 时间 | 批准时间、交付区块时间、expires_at、回收确认时间 |
| 数据一致性 | 订单完成、预占释放、链上委托为零、任务状态说明 |
| 异常演练 | 场景、预期、实测、恢复动作、剩余未决交易 |

结束前先确认所有已交付订单完成回收，再停止 worker 或关闭广播。若仍有未决交易，保留数据库、原 txid 和恢复所需签名数据，继续观察和对账。不要用 `docker compose down -v` 清理仍有未结束链上操作的环境。

测试网两个资源闭环成功，证明当前部署在该环境下的交付与回收路径可用；生产能力仍受单 RPC、单 owner 密钥、人工结算、未知交易恢复不完整等 V1 边界约束，详见 [实现与运行说明](implementation-v1.md)。

## 12 对照代码理解系统

| 想理解的问题 | 入口 |
| --- | --- |
| API 鉴权与限流如何工作 | [api/main.py](../services/api/src/tronenergy_api/main.py) |
| 报价、批准等 HTTP 接口 | [rental/main.py](../services/rental/src/tronenergy_rental/main.py) |
| 如何防止超卖、何时更新订单 | [rental/service.py](../services/rental/src/tronenergy_rental/service.py) |
| 到期任务、领取租约和重试 | [rental/worker.py](../services/rental/src/tronenergy_rental/worker.py) |
| 交易如何持久化、广播与确认 | [chain/execution.py](../services/chain/src/tronenergy_chain/execution.py) |
| RPC 查询与网络校验 | [chain/rpc.py](../services/chain/src/tronenergy_chain/rpc.py) |
| 签名服务如何限制操作 | [signer/main.py](../services/signer/src/tronenergy_signer/main.py) |
| observer 实际轮询什么 | [observer/worker.py](../services/observer/src/tronenergy_observer/worker.py) |
| 全部默认配置 | [domain/config.py](../packages/domain/src/tronenergy_domain/config.py) |
| 表结构与约束 | [初始迁移](../migrations/001_initial.sql)、[观察索引迁移](../migrations/002_observation_indexes.sql) |
