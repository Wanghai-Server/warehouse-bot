# Minecraft 仓库机器人（Java 1.21.1 / Fabric / 地毯假人）

一个跑在服务器本机的机器人程序：自动扫仓库、记库存、回答下单、召唤副账号假人送货、生成日报/月报 /年报。

- 核心用 **Python 3.11+ 标准库**（SQLite、asyncio），不装第三方包。
- 游戏内操作两条腿：
  - **RCON**（发聊天、`data get block` 读箱子、`/item replace block ... with air` 取货、`/item replace block ...` 放回、`give` 发货、召唤/传送/收回副账号假人）；
  - **Node Agent**：主账号（mineflayer）真的进游戏，负责自动找露在外面的箱子/潜影盒、查玩家位置、转发游戏聊天。

  > 取货和发货完全不依赖客户端开箱子界面（实测 mineflayer 4.39.1 在 1.21.11 上 `openContainer` 拿不到 `windowOpen`），
  > 直接由服务器指令改箱子 NBT + `give` 到玩家背包，更稳、更快、几乎不吃服务器性能。副账号假人只负责到场露个面（默认 5 秒后收回）。

---

## 一、目录

```
warehouse-bot/
├─ run.py                 启动入口
├─ config.example.toml    配置示例（复制成 config.toml）
├─ mcbot/
│  ├─ config.py           配置加载
│  ├─ store.py            SQLite 表结构
│  ├─ items.py            物品表 + 模糊匹配（“铁”会列序号）
│  ├─ nlu.py              中文数字/数量/口语解析
│  ├─ bridge.py           游戏桥接：sim（模拟）/ rcon / rcon+agent
│  ├─ warehouse.py        扫描、候选确认、库存、取货计划
│  ├─ orders.py           每个玩家独立会话 + 下单状态机
│  ├─ delivery.py         取货（指令）→ give 到玩家背包 → 假人露面 → 台账
│  ├─ reports.py          日报 / 月报 / 年报 / 归档清理
│  ├─ commands.py         后台指令 + 管理员聊天指令
│  └─ app.py              组装 + 定时扫描 + 控制端口
├─ agent/mc-agent.js      主账号登录、找箱子、开箱子（Node + mineflayer）
├─ tools/ctl.py           后台发指令的小工具
├─ data/items_zh.json     物品中文名表（可自己加 data/items_extra.json）
└─ tests/test_flow.py     离线全流程自测（不需要服务器）
```

---

## 二、先离线跑一遍（不需要服务器）

```bash
cd warehouse-bot
python3 tests/test_flow.py
```

会依次验证：扫描发现候选 → 边界标记 → 确认正式仓库 → 杂物不算库存 → 下单 → 询问数量 → 库存不足给选项 → 缺货提醒不重复 → 模糊名列序号 → 发货失败退回原箱 → 两个玩家同时下单不串货 → 日报 → 月报/年报归档 → 后台指令。

---

## 三、接真服务器

1. **服务器开 RCON**（`server.properties`）：
   ```
   enable-rcon=true
   rcon.password=你的密码
   rcon.port=25575
   ```
   重启服务器。

2. **望海服务器注意事项**：
   - 服务器系统时区是 UTC 也没关系，`[general] timezone = "Asia/Shanghai"` 会让 07:00/09:30/12:00 按北京时间触发、日报按北京日期切分。
   - 望海官网后端 ↔ mcdr2web 插件占用 `127.0.0.1:8765`，所以本程序后台控制口默认用 **8775**，别改回 8765。
   - 望海官网统计在线人数时会把 **`bot_` 前缀的账号当假人**（不算真人）。主账号/副账号名字建议都带 `bot_` 前缀，例如 `bot_warehouse`、`bot_w1`、`bot_w2`。
3. **权限**：后台/RCON 需要 OP 才能执行 `player ... spawn`、`item replace`、`give` 等指令（RCON 默认就是 OP 权限）。
   - 主账号 `WHBot`（`bot.main`）建议 `op` 一下（防刷怪保护区内无法交互、也方便排查）。

3. **配置**：
   ```bash
   cp config.example.toml config.toml
   ```
   改这几处：`server.rcon_password`、`server.log_path`（服务器 `logs/latest.log` 绝对路径，用来读游戏聊天）、`bot.name`（聊天里 @ 的名字）、`bot.main`、`bot.subs`、`[[region]]` 的坐标。
   
   `[[region]]` 只写**大概范围**，`pad_h` / `pad_v` 是自动外扩的格数，不用精确到每个箱子。

4. **启动**：
   ```bash
   python3 run.py --config config.toml
   ```
   首次启动没有最高管理员，会提示；在终端里敲：
   ```
   admin add 你的游戏名 super
   ```
   （也可以在 `config.toml` 的 `[bootstrap] super_admin` 里先填好。）

5. **Node Agent —— 主账号进游戏（找箱子 + 玩家位置 + 转发聊天）**
   ```bash
   cd agent
   npm i mineflayer            # 想让它自己走路再装 mineflayer-pathfinder
   node mc-agent.js --host 127.0.0.1 --port 25565 --user WHBot --version 1.21.1 --listen 8766
   ```
   然后 `config.toml`：
   ```toml
   [server]
   chat_source = "agent"
   [bridge]
   mode = "rcon"
   agent = true
   [agent]
   host = "127.0.0.1"
   port = 8766
   ```
   没装 Agent 时（纯 RCON）：聊天（走 `server.chat_source = "log"`）、读箱子、记库存、取货、发货、出报告都正常；只是**自动找箱子**不可用（需要逐箱确认坐标）。

---

## 四、后台怎么用

终端直接敲，或另开一个窗口：

```bash
python3 tools/ctl.py status
python3 tools/ctl.py scan
python3 tools/ctl.py confirm all
python3 tools/ctl.py mark 12 lost_found
python3 tools/ctl.py add 100 64 120
python3 tools/ctl.py reconnect
```

常见指令：

| 指令 | 作用 |
| --- | --- |
| `status` | 容器数、库存、队列、上次扫描、桥接能力 |
| `scan [区域名]` | 立刻扫一次 |
| `confirm all` | 把主范围内的候选箱一次确认成正式仓库（边界候选要按编号确认） |
| `confirm 5 7` | 按编号确认 |
| `mark 5 lost_found` | 改状态：正式 `confirmed` / 待确认 `pending` / 失物招领 `lost_found` / 忽略 `ignored` |
| `add x y z` | 手动登记一个正式箱子 |
| `containers [状态]` | 看容器清单和内容摘要 |
| `stock [物品]` | 看库存 |
| `admin add 名字 [super\|chief\|admin]` / `admin del 名字` | 管理员 |
| `limit 玩家 物品 数量` | 每日限额（先把 `[limits] enabled = true`） |
| `report` / `rollup` | 重出今天的日报 / 归档 |
| `reconnect` / `stop` | 立刻重连 / 停程序 |

管理员也可以在游戏里 @机器人 说：`状态`、`扫描`、`确认 全部`、`标记 5 失物招领`、`时间 07:00 09:30 12:00`、`管理员 加 名字`、`名单`。

---

## 五、玩家怎么用

- 下单：`@仓库机器人 铁锭 32`
- 没写数量：机器人会问 `@你 要多少 铁锭？`，回 `32` 就行。
- 物品名说不清（比如只写“铁”）：机器人列 1~8 个带库存的选项，回序号。
- 库存不够：给两个选项 `1. 拿走现有库存` / `2. 取消订单`。
- 想查货：`@仓库机器人 查铁锭`。
- 想取消当前操作：`取消`。

所有玩家都能下单，默认不限数量；每个玩家一个独立会话 + 独立订单号，互不串单。

---

## 六、关键规则（都是按你之前定的来）

- **扫描时间**：每天 07:00 / 09:30 / 12:00（服务器本地时间），可改。
- **扫描范围**：只扫登记区域 + 外扩范围；只碰箱子、陷阱箱、潜影盒，范围外和未知容器不管。
- **候选机制**：自动发现的箱子先当“候选”，你确认后才算正式仓库；失物招领箱单独标记、只记录不动。
- **杂物**：`scan.stock_mode = "main"` 时，一个箱子只算数量最多的那种，其余记成杂物、不算库存、写进报告。
- **缺货提醒**：只发游戏聊天框（会同步到 QQ 群），格式 `铁锭：缺少 32 个，请玩家补货。`，同一种物品一天最多提醒一次。
- **不刷屏**：库存总量、每人取货记录都不发聊天，只落盘到 `reports/`。
- **报表**：
  - `reports/daily/warehouse-YYYY-MM-DD.csv`、`usage-YYYY-MM-DD.csv`
  - 日报保留 31 天，过期删掉前先生成 `reports/monthly/warehouse-YYYY-MM.csv`、`usage-YYYY-MM.csv`
  - 每年 1 月出 `reports/yearly/summary-YYYY.csv`、`usage-YYYY.csv`，并清掉上一年的月报
- **送货**：从箱子 `/item replace` 取货 → `give` 直接放进玩家背包 → 聊天提示“订单 #N：某某 的 xx ×N 已送达” → 召唤副账号假人（最多同时 2 个）到玩家身边露个面，`delivery.fake_seconds`（默认 5 秒）后收回 → 写取货台账 + 刷新日报。发货失败（玩家掉线等）会把货退回原箱并标记订单失败。
- **数据库**：所有坐标、库存、订单、权限、报表底数都在 `data/warehouse.db`（SQLite），删报表文件不会丢历史数据。

---

## 七、还要在真服务器上确认的几件事

1. `[commands]` 里的命令模板是不是你这套地毯/扩展的真实写法，尤其是：
   `player {name} spawn` 的召唤语法、`item replace entity` 给假人装货、`data get entity` 读假人背包。
   进服试一次，把不对的改到 `config.toml` 里即可（改配置，不用改代码）。
2. 主账号 `WHBot` 必须 OP；副账号是毯子假人，`bot.subs` 里的名字和假人名一致。
3. Node Agent 的 `locate` 只能看到**已加载区块**里的箱子；仓库很大时让它走到中间再找（脚本里已经在范围中心超过 24 格时先走过去）。
4. 潜影盒放在地上能读；**放在箱子里当物品**的潜影盒，内容目前读不到（会在报告里显示为潜影盒本身）。
5. 满箱判断是按“堆满的格子数 ≥ 27”估算的。

---

## 八、下一步可以加的

- QQ 群互通（复用同一个引擎，加一个 QQ 消息适配层即可）。
- `pending_items` 的自动回填（把机器人背包里的待处理物品塞回原箱）。
- 更多物品别名（往 `data/items_extra.json` 里加即可，格式 `[["iron_ingot","铁锭",64], ...]`）。
- 网页看板（现有 SQLite + CSV 直接读）。
