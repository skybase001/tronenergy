# Linux 单钱包串行租赁测试（Nile）

在 tronenergy 仓库根目录运行，无需 k6。只使用专用 Nile 测试钱包，禁止复用主网私钥。每单实时询价、下单、按 expected_amount_sun 签名转账，等后台确认 PAID 或 FULFILLED 且 paid_txid 一致后才发下一单。租期可以重叠。全部付款后轮询到 COMPLETED，回收由服务端执行。400 单不保证同时 ACTIVE。

## 推荐模式：随机模拟 Telegram 用户

先按下方第 1 节安装依赖并准备 PAYER_KEY_FILE，跳过 TENANT_KEYS 和 tenant-keys.json。无需真实 Telegram 账号、Bot Token 或手动生成客户 API Key。此模式调用现有 register() 注册并通过网关下单，不会向 Telegram 发送消息，也不测试聊天交互。

必须在运行脚本的进程中设置 TE_DATABASE_URL，连接到与测试网关相同的**专用 Nile 测试库**。核实连接目标，脚本不会自动判断数据库是否属于生产环境。需要读写注册相关表 telegram_customers、telegram_bindings、telegram_audit，并能读取对账业务表。确认已应用 003_telegram.sql、004_telegram_registration.sql 和支付、多笔委托相关迁移。数据库不对外开放时在有内网访问权限的机器上执行或使用 SSH 隧道。不要把连接密码写入批次配置。

在 secrets/auto.json 中填入以下配置，地址和预算按实际测试替换。receiver 是接收能量的地址，collector 是平台收取 TRX 的地址。不要再填 targets 或 orders。

```json
{
  "base_url": "http://127.0.0.1:8000",
  "genesis": "替换为已核实的Nile创世区块ID",
  "payer": "付款钱包地址",
  "collector": "平台收款地址",
  "receiver": "已激活的能量接收地址",
  "quote": {"resource_type":"ENERGY","target_units":65000,"duration_seconds":3600},
  "max_order_sun": 30000000,
  "max_total_sun": 120000000
}
```

先试 2 人各 2 单。预检不注册、不写库、不付款，也不验证数据库连接。第二条命令会写入用户并实际支付 Nile TRX。

```bash
python scripts/serial_rental.py secrets/auto.json runs/tg01 --auto-register --users 2 --orders-per-user 2
python -u scripts/serial_rental.py secrets/auto.json runs/tg01 --auto-register --users 2 --orders-per-user 2 --send-nile-trx
```

扩大到 200 人时，另存 secrets/auto400.json 并重新核定整批预算。上例总额仅 120 TRX，超预算会停止。每轮依次为每人下一单，两轮共 400 单。

```bash
python -u scripts/serial_rental.py secrets/auto400.json runs/tg400 --auto-register --users 200 --orders-per-user 2 --send-nile-trx
```

中断后在原执行命令末尾追加 `--resume`，保留原目录、同一数据库和人数参数。每个新批次使用独立模拟 Bot ID 和随机用户 ID。state.json 记录绑定关系，API Key 由服务端注册逻辑写入测试库，脚本只在内存中使用。绑定被撤销时停止。测试结束后保留测试库记录供对账，不自动清理。结果与异常处理见第 4 节。

## 手动租户模式与通用环境准备

## 1. 检查环境

- 按[自动收款配置](payments/README.md)启用 Nile 支付、签名与广播。确认扫描已追平，payment-worker、rental-worker、observer、chain、signer 正常，资源池容量足够。重复向同一地址交付需已应用 005_multiple_delegations.sql。
- 准备已激活的能量接收地址、独立付款钱包和平台收款地址。付款钱包应有足够测试 TRX 和带宽。检查服务器与压测机时钟。不要同时启动多个批次共用钱包。
- 使用 Linux Python 3.12+。以下命令在仓库根目录执行，已安装依赖可跳过安装。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
umask 077
mkdir -p secrets runs
export TENANT_KEYS="$PWD/secrets/tenant-keys.json"
export PAYER_KEY_FILE="$PWD/secrets/nile.key"
```

在本机用编辑器创建上述文件。nile.key 只放一行 64 位十六进制付款私钥，无 0x 前缀。不要把私钥粘到命令行或聊天。tenant-keys.json 按租户 ID 映射到客户 API Key，方向与服务端 TE_API_KEYS 相反。

```json
{"tenant-001":"替换为客户测试Key"}
```

```bash
chmod 600 "$PAYER_KEY_FILE" "$TENANT_KEYS"
```

## 2. 创建 secrets/serial.json

```json
{
  "base_url": "http://127.0.0.1:8000",
  "genesis": "替换为独立核实的Nile创世区块ID",
  "payer": "替换为付款私钥对应地址",
  "collector": "替换为平台TE_PAYMENT_RECEIVER_ADDRESS",
  "targets": [["tenant-001", "替换为能量接收地址"]],
  "orders": 3,
  "quote": {"resource_type":"ENERGY","target_units":65000,"duration_seconds":3600},
  "max_order_sun": 30000000,
  "max_total_sun": 90000000
}
```

base_url 不带 /v1。远程服务使用 HTTPS 或本地 SSH 隧道。脚本固定访问 https://nile.trongrid.io，可设置 TE_RPC_API_KEY。genesis 与服务端已核实的 TE_GENESIS_BLOCK_ID 一致。示例预算每笔 30 TRX、整批 90 TRX，包含识别尾差，不含链上手续费。按实际报价和可接受支出调整。租期须在服务端允许范围内。

200 租户各两单时，将 200 个 [租户ID, 能量接收地址] 放进 targets，补全对应 Key，orders 设为 400，重新核定总预算。脚本按列表循环两轮，付款地址始终固定。先用三单验证。

## 3. 预检和执行

```bash
python scripts/serial_rental.py secrets/serial.json runs/test01
```

默认只检查本地配置、钱包地址和 Nile 创世区块，不验证 API 权限、余额、库存或数据库。需要自动对账时，运行前通过受保护的环境配置设置 TE_DATABASE_URL，指向本批业务库的只读连接。Compose 默认未向宿主机开放数据库。

确认地址、金额上限和订单数后执行。以下命令会实际转出 Nile TRX，目录必须尚不存在。

```bash
python -u scripts/serial_rental.py secrets/serial.json runs/test01 --send-nile-trx
```

建议在 tmux 会话中执行。每次看到 Matched 表示付款已匹配。全部付款后显示订单状态变化，每轮查询后等待 30 秒。最后一笔付款后最多等待一个租期加一小时。程序退出不会停止后台回收。保持服务及签名广播运行至全部回收确认。

## 4. 恢复、核账与故障

保留 runs/test01/state.json，内含每单幂等键、报价、订单、交易 ID 和金额。不要编辑、删除或用旧备份覆盖。重新登录后恢复环境变量，用相同配置和目录续跑。

```bash
python -u scripts/serial_rental.py secrets/serial.json runs/test01 --send-nile-trx --resume
```

- API 超时或限流会有限重试。广播前先落盘 txid，恢复时已有 txid 的订单只查状态，不重新签名。若广播异常或等待付款超过 15 分钟，按 txid 查 Nile 和后台扫描记录。若在落盘后广播前中断，交易可能从未发出。核实交易和付款单最终状态后再决定是否另开批次，切勿直接重付。
- 超预算、剩余付款时间不足 90 秒、订单过期或进入复核会停止。检查待付订单并等待过期或按业务流程处理。续跑不能更换配置，也不会替换失效订单。部分批次仍需跟踪已付订单回收。
- 全部付款后生成 batch.csv。全部 COMPLETED 且配置数据库时自动运行 reconcile_batch.py，输出 report.json，检查 failed_rows 为 0。未配置数据库时只验证 API 状态，可在可访问数据库的主机单独执行下方命令。报告包含地址和交易标识，请限制访问。
- 退出码 0 表示所选流程通过，未设置 TE_DATABASE_URL 时不代表数据库对账通过。非零请检查最后错误和批次状态。

```bash
python scripts/reconcile_batch.py runs/test01/batch.csv > runs/test01/report.json
```

## 5. 查看性能报告

新版脚本在批次结束或 Python 异常退出时生成报告，包含注册、报价、下单、查单、广播和业务阶段耗时。保留同目录的 rental_metrics.py。无需安装监控服务。运行中或旧批次可单独生成快照，例如在仓库根目录执行：

```bash
python scripts/serial_rental.py --report-only runs/tg01
```

此命令只读取批次及可选的数据库并更新性能报告，不注册、不下单、不付款，不需要钱包及客户密钥。数据库连接使用 TE_DATABASE_URL，查询 orders 和 audit_events 需要 SELECT 权限。旧版批次缺少客户端采样，只能补算已有事件的业务时间。快照不代表对账通过。

| 文件 | 内容 |
|---|---|
| performance.html | 浏览器离线打开，查看样本数、失败数、重试、成功率、均值、最小值、P50/P90/P95/P99 和最大值 |
| performance.json | 同一组统计、失败原因计数、各订单的业务耗时和缺失数据提示 |
| latency.csv | 每次调用的 Unix 开始时间、操作、耗时（毫秒）、HTTP 状态或异常类型、尝试序号、可用的订单 ID |

- 延迟分位数按成功样本排序后在 (n−1)×p 处线性插值。4 单的 P99 接近最大值，不能代表稳定的尾延迟。失败尝试纳入成功率分母，退避等待不计入单次请求耗时。重试单独计数。
- HTTP RPS 为报价、下单和查询的总尝试数除以首次请求开始至末次请求结束的秒数，包含等待租期、轮询间隔和中断时间。串行批次不反映并发吞吐上限。
- 广播到客户端发现付款包含轮询等待。后台付款耗时从 orders.created_at 到 PAYMENT_CONFIRMED，交付耗时从 PAYMENT_CONFIRMED 到 ACTIVE，完整交付从建单到 ACTIVE，回收延迟从 expires_at 到 COMPLETED。使用数据库记录的事件时间，缺失阶段不填零。
- 续跑追加客户端样本，业务阶段按订单重新计算。强制终止可能缺失最后一条采样，可用 --report-only 重建报告。对账结果仍以 report.json 为准。
