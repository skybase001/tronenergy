# 多笔委托升级与运维

同一 pool_id、receiver、resource_type 允许多笔订单。每单独立交付计时，到期仅回收本单 stake_sun。

累计余额以 CONFIRMED 的 chain_operations 为账本：DELEGATE 加、RECLAIM 减；不以可能延迟更新的 ACTIVE 状态计算。创建交易前必须与链上固化余额一致，否则继续返回 UNTRACKED_DELEGATION。订单、操作历史不可删除，也不可手工修改已执行订单的金额或地址。

每次新操作保存 expected_delegated_sun。观察器核验交易回执及操作后的余额。同一地址组合的非终态操作，包括 RECONCILING，会阻止后续操作；正常等待返回 DELEGATION_BUSY，每 5 秒调度，不消耗错误重试额度。execute 和 observe 共用资源池会话锁；持久化操作状态负责跨请求等待。故障切换仍需隔离旧执行进程。

## 升级

1. 备份数据库，确认现有订单对应的交易记录完整，核验已有 RECONCILING 和手工处理记录。
2. 暂停订单写入，停止旧 api-service、rental-service、rental-worker、chain-service、observer-worker、payment-worker、telegram-worker，排空在途签名和广播。不可新旧版本混跑。
3. 使用新版执行 python -m tronenergy_storage.migrate，应用 005_multiple_delegations.sql。
4. 启动新版服务。旧操作 expected_delegated_sun 为 NULL，按已确认交易净额加本次变动核验；无需清空订单或付款记录。
5. 观察 UNTRACKED_DELEGATION、DELEGATION_BUSY 和 RECONCILING。历史 BLOCKED 不会自动重置，查明原因解除后再使用管理员 retry。

已有重叠订单后不可直接回滚旧版。须暂停新增并让重叠订单正常收尾，确认旧唯一约束可以恢复。

## 验证

PostgreSQL 集成测试配合模拟节点，覆盖容量预留、追加、独立租期、部分回收、最终归零、并发、未知余额、核验阻塞及恢复、失败交易、旧操作、广播响应丢失重试，以及排队不耗尽尝试次数。

上线前仍需真实测试网验证两笔不同租期订单的追加和分次回收。自动化测试不会广播真实交易，不能替代真实链验收。系统外操作资源池钱包或 RPC 状态不一致仍会触发核验。
