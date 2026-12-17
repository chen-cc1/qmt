# QMT HTTP / WebSocket 服务

## 目的
- 在 Windows 上运行本机 HTTP / WebSocket 服务，通过共享内存连接 QMT 内置模型。
- 对外暴露持仓、账户、委托、成交、行情、K 线、信号点和下单能力。
- 让外部程序通过 `127.0.0.1:18080` 与 QMT 交互，而不必直接运行在 QMT 的 Python 解释器里。

## 项目边界
- `qmt/` 目录内的 Python 代码只依赖标准库和同目录模块。
- 运行时依赖 QMT 提供的 `ContextInfo`、`run_time(...)`、`get_trade_detail_data(...)`、行情订阅等接口。
- `docs/` 下是 QMT 官方文档的提取与导航，供查 API 使用，不是本项目自己的部署文档。

## 目录说明
- `order_ledger.py`、`order_protocol.py`：外部 SQLite 订单账本、公共校验与柜台对账
- `loader.py`：复制到 QMT 策略脚本目录，由 QMT 调用；负责热加载 `server.py`
- `server.py` 在 QMT 内维护账户、行情、风控和请求分发
- `order_execution.py` 在 QMT 内核对委托，调用模型提供的下单与撤单函数
- `external_server.py` 在独立进程中处理 HTTP 和 WebSocket 请求
- `server_http_utils.py`：HTTP / WebSocket 握手与帧工具
- `server_market_utils.py`：行情、K 线、龙虎榜、信号点整理
- `server_fundamental_utils.py`：复权因子、批量标的、换手率、股本、交易日历、板块成分
- `server_socket_utils.py`：非阻塞 socket 轮询
- `server_runtime_utils.py`：运行时状态与序列化工具
- `server_config.json.example`：示例配置
- `server_config.json`：本地真实配置，不应提交到仓库
- `docs/`：QMT 文档索引与提取内容

## 运行前提
- Windows 环境
- QMT 策略脚本模式
- QMT 内加载的模块需兼容 Python 3.6.8
- QMT 已能正常调用 `init / after_init / handlebar / run_time / 回调函数`

## 依赖
- 本项目自身不依赖额外 pip 包。
- 运行依赖来自 QMT 内置环境，因此 `requirements.txt` 仅作为说明文件保留。

## 部署方式

1. QMT GUI新建策略，然后将 `loader.py` 的内容复制到策略中，保存。
2. 将 `server.py`、`server_*_utils.py`、`shared_memory_protocol.py`、`order_*.py`、`external_server.py` 和本地 `server_config.json` 放到 `C:\server\`。
3. 启动 QMT 策略（可以设置为随GUI启动）。

`loader.py` 会按以下顺序寻找 `server.py`：
- 环境变量 `QMT_WATCH_DIR`
- `C:\server`
- `loader.py` 所在目录

### 自定义路径
- 可通过环境变量 `QMT_WATCH_DIR` 指向 `server.py` 所在目录。
- 目录中至少需要包含：
  - `server.py`
  - `shared_memory_protocol.py`、`order_protocol.py`、`order_execution.py`
  - `server_http_utils.py`
  - `server_market_utils.py`
  - `server_fundamental_utils.py`
  - `server_runtime_utils.py`
  - `server_socket_utils.py`

## 配置
1. 复制 `server_config.json.example` 为 `server_config.json`
2. 按本机账户与订阅需求填写

示例字段：
- `account_id`：账户号；如果 `ContextInfo` 能自动识别，可留空
- `account_type`：默认 `STOCK`
- `auth_token`：访问令牌，**必填**。为空时服务器拒绝所有请求（fail-closed），不要留空来“关闭鉴权”
- `quote_symbols`：启动时自动订阅的行情代码
- `quote_period`：默认 `tick`
- `quote_dividend_type`：默认 `none`

注意：
- `server_config.json` 是本地环境文件，不应提交到仓库。
- 当前代码会热加载 `server_config.json`，修改后无需重启 Python 进程即可生效。

## 鉴权
本服务能提交真实委托，因此鉴权是 **fail-closed** 的：

- `auth_token` 为空（或配置文件读取失败）：**拒绝所有请求**，返回 `401 {"error":"unauthorized"}`
- `auth_token` 非空，以下任一方式通过即可：
  - HTTP `Authorization: Bearer <token>`
  - HTTP `X-QMT-Token: <token>`
  - WebSocket 握手支持上述 Header
  - WebSocket 也支持 `Sec-WebSocket-Protocol: qmt-token.<token>`

令牌比较使用 `hmac.compare_digest`，避免时序侧信道。

调用方（algo_monitor 的 Django 后端）从 `config.yaml` 的 `qmt_auth_token` 或环境变量
`QMT_AUTH_TOKEN` 读取同一个令牌，两边必须一致。

### 其他访问控制
- **Host 白名单**：只接受 `127.0.0.1[:18080]` / `localhost[:18080]`，其他 Host 返回
  `403 {"error":"host_not_allowed"}`，用于阻断 DNS rebinding
- **不返回任何 CORS 头**（`CORS_ALLOW_ORIGIN = ''`）：唯一调用方是同机的 Django 后端，
  不需要浏览器跨域；一旦返回 `Access-Control-Allow-Origin: *`，本机浏览器打开的任意
  网页都能读账户并调用 `/order`

### 下单限额
`server.py` 顶部的常量对每一笔委托做硬性约束，超限直接拒绝并记入 `/health`：

- `MAX_ORDER_NOTIONAL`（单笔金额上限，默认 200000）
- `MAX_ORDER_VOLUME`（单笔数量上限，默认 100000）
- `MAX_ORDERS_PER_MINUTE`（每分钟报单数上限，默认 30）

建议：
- 令牌用 `python -c "import secrets;print(secrets.token_urlsafe(40))"` 生成
- 不要把真实 `server_config.json` 或令牌提交到仓库
- NAS 日更 **不直连** 本服务，只打 Django `/api/ingest/qmt/...`（Bearer `ALGO_MONITOR_API_TOKEN`）；Django 再用本段 `QMT_AUTH_TOKEN` 调 `127.0.0.1:18080`
- 在 benben 上探测本服务时用 `curl.exe`（PowerShell 的 `curl` 是 `Invoke-WebRequest` 别名，会挂死无输出）：

```powershell
curl.exe -s --max-time 10 -H "Authorization: Bearer <auth_token>" http://127.0.0.1:18080/health
```

公网 `https://benben.cafe/qmt/` 是 Django staff 代理，未登录 401，不是本端口。

## 运行机制
- 默认监听 `127.0.0.1:18080`
- 不启动阻塞线程，而是通过 `ContextInfo.run_time("server_tick", "10nMilliSecond", ...)` 驱动非阻塞 socket 轮询
- `handlebar` 保留为策略语义入口
- `server_tick` 专门处理 HTTP / WebSocket 轮询
- 持仓、委托、成交、行情快照都会缓存在运行时状态中

## HTTP / WebSocket 接口

### 状态与基础信息
- `GET /`：服务名、模式、公开端点列表
- `GET /health`：运行状态、配置状态、最近错误、订阅状态
- `GET /accounts`：账户信息
- `GET /positions`：持仓信息

### 行情与订阅
- `GET /quotes`：当前缓存的全部行情
- `GET /quote?symbol=000300.SH`：单个标的行情
- `GET /subscribe?symbol=000300.SH`：手动加入订阅列表
- `GET /unsubscribe?symbol=000300.SH`：手动移除订阅列表
- `GET /ws`：WebSocket 行情推送，推送类型为 `quote_snapshot`

### 交易与成交
- `GET /orders`：委托列表；支持 `symbol`、`strategy_name`、`remark`、`limit`
- `GET /deals`：成交列表；支持 `symbol`、`strategy_name`、`remark`、`limit`
- `GET /signals?symbol=000300.SH`：从成交记录推导买卖点、最低买入价、最高买入价

#### 写入与恢复

默认只读。旧的 `GET /order` 返回 405。仅当外部配置明确允许交易、内置模型绑定了同一股票账户且本机请求通过认证时，才接受写操作。`GET /health` 的 `read_only` 反映模型侧开关。仅在券商允许的环境中使用。不要提交真实账号、令牌、模型绑定或账本。

| 请求 | 参数与语义 |
| --- | --- |
| `POST /order` | JSON 必填 `account_id`、`client_order_id`、`trade_date`、`symbol`、`side`、`price`、`volume`。仅股票账户限价单，方向 BUY 或 SELL，证券代码含交易所后缀，价格最多三位小数，数量为正整数。 |
| `POST /cancel` | JSON 只接受 `account_id` 与 `client_order_id`。仅撤本账本已关联的当日委托，不接受任意柜台委托号。 |
| `GET /order-book` | 查询当前配置账户的账本，每条记录包含 `intent` 和最近一次 `report`。提交订单可附带 `reference` 保存策略归属，格式与客户端订单 ID 一致。重启时另查未终结委托的最新状态，勿据缓存补单。 |
| `GET /order-status?client_order_id=...` | 读取本账户账本并核对未终结订单。返回 `remark`、`system_id`、`state`、`filled`、`cancel_state`。 |

客户端为每个交易意图生成唯一 ID（1 至 64 位英文字母、数字、下划线、点或短横线），同一账户跨日也不要复用。首次提交的 `trade_date` 必须为北京时间当天的 YYYYMMDD 字符串。未处理夜市委托和跨日撤单。重复相同订单只读账本，参数冲突返回 409。修改订单前先确认原单状态。

网关在配置文件旁存储 `<配置文件名>.orders.sqlite3`。每次发送前先提交账本。一个账户只使用一个网关和一份持久账本，重启时保持路径不变。外部查询使用令牌，模型通过本地策略文件中的 `TRADING_ACCOUNT` 独立核对账户，外部开关为 `trading_enabled`。使用前核对本机目录及共享内存权限。

- `submitted` 仅表示下单函数已返回。`requested` 仅表示发出了撤单信号。以查询到的柜台状态为准。
- 当网关重启或模型重新连接时，未终结的订单会重新查询。查询结果不确定时，不自动补发。委托状态为 `unknown` 会阻止该账户的新单。查不到订单或回报冲突时，保留账本，核对券商记录，避免更换 ID 重发。
- 每个订单只发起一次已登记的撤单尝试。撤单超时请查询原单。成交先到时按成交号去重，必须找到唯一匹配的委托且柜台允许撤单才会调用撤单接口。
- 共享内存请求的有效期为 5 秒。交易函数抛错时保留不确定状态，不尝试其他参数签名。

执行 `python -m unittest test_orders test_shared_memory_bridge test_order_gateway` 验证。Windows 进程测试只使用临时配置和模拟柜台，在模拟下单后强制结束测试网关并核对重启恢复。

### K 线、标的信息与期权
- `GET /candles?symbol=000300.SH&period=1d&count=240`：K 线
- `GET /candles-bulk?symbols=600000.SH,000001.SZ&period=1d&start=&end=`：批量日 K（NAS ingest 经 Django 转发）
- `GET /instrument?symbol=000300.SH`：标的基本信息
- `GET /instrument-bulk?symbols=600000.SH,000001.SZ`：批量标的信息
- `GET /divid-factors?symbols=...&start=&end=`：复权因子
- `GET /turnover-rate?symbols=...&start=&end=`：换手率
- `GET /total-share?symbols=...`：总股本
- `GET /trading-dates?symbol=000001.SZ&start=&end=`：交易日历
- `GET /sector?name=沪深300`：板块 / 指数成分
- `GET /options?...`：期权列表与可选附加信息
- `GET /option-trade-options`：期权交易相关选项

### 其他数据
- `GET /longhubang?symbol=000300.SH&start=YYYYMMDD&end=YYYYMMDD`：龙虎榜数据
- `GET /debug/trade`：聚合调试视图，返回 health / accounts / positions / orders / deals / quotes / signals

## 常见问题

### 找不到 `server.py`
- 优先检查 `QMT_WATCH_DIR`
- 如果未设置，检查 `C:\server\server.py` 是否存在
- 再检查 `loader.py` 同目录是否有 `server.py`

### 修改配置后不生效
- `server_config.json` 依赖文件修改时间触发热加载
- 先确认写入的确是 `loader.py` 当前监听目录中的配置文件

### 外部程序连不上
- 检查 QMT 策略是否已启动
- 检查本机 `127.0.0.1:18080` 是否被监听
- 远程请用 `curl.exe`，不要用 `curl`
- 401：缺 Bearer / `X-QMT-Token`，或 `auth_token` 为空（fail-closed）
- 查看 `/health` 输出中的 `last_error`、`listener_ready`、`account_source`

### 订阅没有推送
- 先调用 `/subscribe`
- 检查 `/quotes` 是否已有缓存
- 检查账户持仓和 `quote_symbols` 是否为空

## 审核上游更新

每天北京时间 06:17，`chen-cc1/qmt` 的“同步 QMT 上游”工作流检查 `Xorcerer/qmt:main`。也可以在 Actions 中选 `main` 手动运行。每个上游提交最多创建一个草稿 PR。关闭后如需继续，请重新打开原 PR。

1. 在同步任务里检查 Windows 回归结果。测试使用模拟柜台。冲突会使同步任务报错，此时在 PR 分支合入 `main`，解决冲突后重新检查 PR 的测试结果。
2. 核对账户绑定、只读开关、幂等与撤单逻辑。审核通过后用 **Create a merge commit** 保留上游历史，避免下次重复同步。
3. 在使用方的隔离工作区验证通过后，再提交 `qmt` 子模块指针。工作流不会更新使用方仓库或部署到交易机。

## 发布卫生
- 不提交真实 `server_config.json`
- 不提交日志、缓存和 `__pycache__/`
- 对外发布时至少包含：
  - `loader.py`
  - `server.py`
  - `shared_memory_protocol.py`、`order_protocol.py`、`order_execution.py`
  - `server_*_utils.py`
  - `external_server.py`、`order_ledger.py`
  - `server_config.json.example`
  - `README.md`
  - `docs/`（可选，作为 QMT API 参考）
