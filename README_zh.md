# BSC IDO Telegram 监控机器人（Railway / GitHub 版）

这是一个适用于 **BSC 链** 的 Telegram 中文机器人，专门监控多个工厂/部署器合约地址发出的：

```solidity
event NewIDOContract(address indexed idoAddress);
```

一旦发现新 IDO 合约，就会把：
- 工厂地址
- 新 IDO 合约地址
- 交易哈希
- 区块号
- 同交易里的 `OwnershipTransferred`

一起推送到 Telegram。

---

## 功能

- 中文命令
- 支持导入多个地址监控
- 支持备注
- 支持暂停 / 恢复
- 使用 SQLite 保存监控列表
- 适合部署到 Railway
- RPC 免 Key 即可用（默认免费的 `https://bsc-rpc.publicnode.com`），可配多个，出错自动切换（见下方「RPC 设置」）

---

## 目录结构

```text
.
├── bsc_ido_tg_bot.py
├── requirements.txt
├── railway.json
├── .env.example
├── .gitignore
└── README_zh.md
```

---

## Railway 部署步骤

### 1）上传到 GitHub
新建一个 GitHub 仓库，把这些文件全部推上去。

### 2）在 Railway 创建项目
- 进入 Railway
- New Project
- Deploy from GitHub repo
- 选择你的仓库

### 3）添加环境变量
在 Railway 的 Variables 里添加：

```env
BOT_TOKEN=你的TG机器人Token
DB_PATH=/data/watchers.db
SCAN_INTERVAL=5
CONFIRMATIONS=2
BLOCK_CHUNK=200
DEFAULT_LOOKBACK=0
LOG_LEVEL=INFO
```

以下几个可以不填，不填就用默认值：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `BSC_RPC_URL` | `https://bsc-rpc.publicnode.com` | BSC RPC，可逗号分隔多个、按顺序用，末尾总会自动加 publicnode 兜底，出错自动切换（见「RPC 设置」） |
| `RPC_TIMEOUT` | `15` | 单个 RPC 请求的超时（秒）。扫描时超时 / 出错不重试，直接算这一轮失败，好尽快切换；推送详情和命令会再试 2 次 |
| `RESCAN_BLOCKS` | `20` | 每轮往回多扫的区块数，补上公共 RPC 偶尔漏掉的日志（已推送过的不会重复推送）。`0` = 不回扫 |
| `MAX_CATCHUP_BLOCKS` | `192000` | 落后太多时最多补扫多少块（约 1 天）。更早的积压跳过，免得一次推出一大堆过期 IDO。`0` = 全部补扫 |

### 4）挂载 Volume
强烈建议给这个服务挂一个 Volume，并把挂载路径设为：

```text
/data
```

这样 SQLite 数据库会持久化保存，不会因为重新部署丢失监控列表。

### 5）部署
Railway 会自动构建并启动，启动命令已经写在 `railway.json`：

```bash
python bsc_ido_tg_bot.py
```

---

## 本地运行

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python bsc_ido_tg_bot.py
```

---

## 机器人命令

- `/start`
- `/help`
- `/chatid`
- `/add 0x地址 备注`
- `/import`
- `/list`
- `/del 0x地址`
- `/pause 0x地址`
- `/resume 0x地址`
- `/status`

---

## 批量导入示例

### 方式 1：多行

```text
/import
0x1111111111111111111111111111111111111111|项目A
0x2222222222222222222222222222222222222222|项目B
0x3333333333333333333333333333333333333333|项目C
```

### 方式 2：单行逗号分隔

```text
/import 0x1111111111111111111111111111111111111111,0x2222222222222222222222222222222222222222
```

---

## 适用前提

这个脚本默认你监控的是：

- 工厂合约
- 管理合约
- 部署器合约

并且这些地址会触发：

```solidity
event NewIDOContract(address indexed idoAddress);
```

如果你想监控的是 **EOA 钱包直接部署合约**，那就不是这套逻辑了，要改成监控合约创建交易或 trace。

---

## RPC 设置

机器人靠 `eth_getLogs` 扫事件，所以 RPC 必须支持 `eth_getLogs`（用的是 HTTP(S) RPC，不是 WebSocket）。

- **不填 `BSC_RPC_URL` 也能用**：默认走免费的 `https://bsc-rpc.publicnode.com`，不需要 Key，也没有会被用完的月度额度。
- **可以填多个**，逗号分隔、按顺序用，末尾总会自动加 publicnode 兜底，例如：

  ```env
  BSC_RPC_URL=https://rpc.ankr.com/bsc/你的KEY,https://bsc-rpc.publicnode.com
  ```

- **自动切换**：当前 RPC 连续 3 轮出错（Key 被停用，比如 Ankr 报 `API key disabled`；额度用完；不支持 `eth_getLogs`；宕机）就自动换到后面第一个能用的，出错期间扫描进度不前进，换好后从原位置接着扫，不会漏推。启动时也会按顺序挑第一个能用的，不会因为一个 RPC 坏了就退出。
- **只用对的链**：启动和切换前都会检查 RPC 的 chainId 是 56（BSC 主网）、支持 `eth_getLogs`，填错链的 RPC 不会拿来扫描，也不会用它的区块号定起扫位置。
- **自动切回**：用的是备用 RPC 时，每 10 分钟检查一次排在前面的 RPC（比如付费的那个），恢复了（区块跟得上、支持 `eth_getLogs`）就自动切回去。
- **偶发错误重试**：推送详情（代币名、开始 / 结束时间）和命令遇到偶发的 429 / 5xx / 超时会自动重试；扫描主循环不重试，出错就算一轮失败，好尽快切换。
- **`/status`** 会显示当前用的 RPC、切换了几次和原因、最近一次错误，以及 chainId（56 = BSC 主网）。
- **Key 不会泄露**：日志、`/status` 和报错里的 RPC 地址都会自动打码（`https://rpc.ankr.com/bsc/***`），日志里的 Bot Token 也会打码。

免费 RPC 实测（2026-11）：

| RPC | 免 Key | `eth_getLogs` | 结论 |
| --- | --- | --- | --- |
| `https://bsc-rpc.publicnode.com` | ✅ | ✅ 几万块的范围也正常 | **推荐**，也是默认兜底 |
| `https://bsc-dataseed.binance.org` | ✅ | ❌ 一律 `limit exceeded` | 扫不了事件，别填 |
| `rpc.ankr.com/bsc` / BlockPI | 需要注册（免费）Key | — | 有 Key 后可写在前面，publicnode 兜底 |

补扫相关：

- 每轮会往回多扫 `RESCAN_BLOCKS`（默认 20）块：负载均衡的公共 RPC 偶尔把请求打到还没同步到最新块的节点，那几块的日志会被静默漏掉，下一轮回扫就能补上。已推送过的事件按记录去重，不会重复推送。
- 新加的地址只从添加时的区块开始扫，回扫不会扫到添加之前；删了再加也不会把之前推过的再推一遍。
- 机器人停了很久或 RPC 长时间不可用后恢复，最多补扫最近 `MAX_CATCHUP_BLOCKS`（默认约 1 天）的区块，更早的跳过（日志里会有一条 WARNING）。想全部补扫就设 `0`；积压很多时可以把 `BLOCK_CHUNK` 调大（如 `2000`），publicnode 一次查几千块没问题，补扫会快很多。
- 落后很多的地址（比如暂停很久后 `/resume`）不耽误其他地址：每轮先把接近链头的地址扫完，再限时补积压，剩下的下一轮接着补。
