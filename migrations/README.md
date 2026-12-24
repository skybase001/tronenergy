# 数据库迁移

在仓库根目录执行 python -m tronenergy_storage.migrate。

迁移器按名称执行数字编号 SQL，在事务中持有迁移锁并记录 SHA-256 校验和。已执行的迁移不能原地修改；后续变更新增编号文件。

rental/versions 与 chain/versions 保留给后续按所有权拆分迁移。第一版使用统一 SQL 基线，不并行运行 Alembic。生产迁移账号与应用账号应分离。

## 006_capacity_version.sql — 并发预占

先执行迁移，再升级所有处理订单状态、资源池配置和支付的服务，最后升级 chain-service。旧版 chain-service 只返回 version 时，租赁服务仍使用原有严格校验。多实例部署须在所有写入端升级后再让新版 chain-service 提供容量版本，避免旧进程只更新业务版本。回滚时先切回旧版 chain-service 并排空在途请求，再回退写入端。保留新增列和迁移记录。

普通 HELD 预占只增加 pools.version。获取池行锁后按资源类型重新统计 HELD。进入 ACTIVE、COMPLETED、RECONCILING 及暂停或恢复池的事务同步递增 capacity_version。链上快照仍受有效期约束，外部钱包操作不在数据库版本覆盖范围内。

检查 rental-worker 的 pool_candidate_rejected 日志。CAPACITY_VERSION_CONFLICT 表示版本不匹配，CAPACITY_SNAPSHOT_EXPIRED 表示快照过期，INSUFFICIENT_CAPACITY 表示有效快照扣除 HELD 后不足。POOL_PAUSED、POOL_RECEIVER_CONFLICT 和 POOL_UNAVAILABLE 分别表示暂停、地址相同和无可用池。多个池都不满足条件时，以各池日志为准。未新增下单自动重试。
