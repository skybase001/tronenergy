# Linux 单钱包串行租赁测试（Nile）

在 tronenergy 仓库根目录运行，无需 k6。只使用专用 Nile 测试钱包，禁止复用主网私钥。每单实时询价、下单、按 expected_amount_sun 签名转账，等后台确认 PAID 或 FULFILLED 且 paid_txid 一致后才发下一单。租期可以重叠。全部付款后轮询到 COMPLETED，回收由服务端执行。400 单不保证同时 ACTIVE。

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
