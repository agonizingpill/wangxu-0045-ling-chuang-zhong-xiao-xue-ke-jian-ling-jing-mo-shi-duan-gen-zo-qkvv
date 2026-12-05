# 铃窗 · 中小学课间铃静默时段跟踪

青梧学校东校区的值班员分别维护标准日和短课日。没有听见响铃时，原流程易混淆考试静默、记录缺失和柜端时刻问题，历史记录也常跨日型比较。本服务将两个日型分开学习，综合最新听证、公告和柜端纸件签发校内修订请求。阈值与观测皆为合成演示。

| 角色 | 工作 |
|---|---|
| operator | 建听证日、登听证、提交时序复核与柜端修订 |
| admin | 管理静默、独立核准修订、归档历史 |
| viewer | 查看日表、公告、复核和批准记录 |

1. 08:00 东校启用 `QW-STD`，纸表 `PRINT-QW-STD`。
2. 08:05 值班记 08:00 第一铃已经响过。
3. 08:40 课间静默，记录听证。
4. 08:55 宣布考试静默至 09:05。
5. 09:10 跑 Markov 监查，发现 08:40 缺响，09:00 静默受保护。
6. 09:15 核实活动纸件号，提交修订请求。
7. 09:20 第二值班主管核准，交校内维修记录。

seed 提供两个日型各 14 日历史。完整并已处理请求的新增日期可执行归档，用作后续模型学习。

## 启动及接口

```sh
cp .env.example .env
docker compose config --quiet
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
```

用 `docker compose port gateway 80` 查网关，`GET /health` 检查服务，`GET /openapi.json` 为契约。通过 `POST /auth/login` 传 `username`、`password` 获取 Bearer Token。演示账号 `admin`、`operator`、`viewer` 的密码为 `admin-wangxu-demo`、`operator-wangxu-demo`、`viewer-wangxu-demo`。

查看 `GET /school-timetables`，`POST /bell-days` 开当天案卷。值班录 `/bell-days/{code}/observations`，管理员登记 `/silence`。通过 `/monitor-runs` 计算，`GET /jobs/{id}` 查分类，`/change-requests` 提交后由管理员使用 `/bell-change-requests/{code}/approval` 核准。 `/bell-days/{code}/archive` 可归档结果。

| 部件 | 用途 |
|---|---|
| Python 3.12 / FastAPI | 校内节点、权限及案卷 |
| Python Counter | 离散 Markov 条件概率 |
| PostgreSQL | 日型、听证、模型作业和修订单 |
| Redis | worker 心跳 |
| Nginx / Docker Compose | 网关和五服务管理 |

`.env.example` 含数据库、令牌、端口和种子控制。首次可覆写 `DEMO_ADMIN_PASSWORD`、`DEMO_OPERATOR_PASSWORD`、`DEMO_VIEWER_PASSWORD`，关闭 demo 用 `SEED_DEMO=false`。本机在 `backend/` 安装依赖后，设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET`、`PROJECT_ID`，运行 `uvicorn main:app` 和 `python -m core.queue_worker`。

## 模型

以当前计划用途与上一听证类别为条件，学习响铃、静默、晚响的转移概率。训练只纳入同校同日型的早期记录，受公告保护的静默从观测标签剔除。采用加一平滑及按用途回退，输出分段概率、训练摘要和保护告知。修订时复核新鲜现场签条、上一槽状态与实际纸件号。

`backend/domain/` 含日表、历史、监查、静默保护和修订。模式枚举 `Heard`、`SilenceReason` 在 `domain/contracts.py` 和迁移 020。MIT License，见 [LICENSE](LICENSE)。

## 离线听证单归铃

离线听证单同步回来时只有手表时间和铃况（`ring`/`late`/`quiet`，兼容「响/晚响/未响」等中文记法）。`domain/bell_reconcile.py` 是无外部依赖的归铃引擎，把两条线索融合为全局配对：

1. **钟差**：`δ = 表时 − 标准时`（表快为正），校正真时 `t = 表时 − δ`；校时记录带 `revision` 表示到件次序，晚到记录用更大修订号重算。
2. **同日型历史响铃次序**：按 `QW-STD`/`QW-SHORT` 的铃位先后为序，并用历史各铃位的铃况计数（加一平滑）与晚响中位延后（`bell_slots.late_delay_seconds`，种子中 BREAK 为 +420 秒）判断晚响归属。

硬约束：一条听证至多配一铃、一铃至多被一条听证占用、沿单内顺序铃位下标严格递增（不倒序）；已签认归属冻结为锚点，其铃位不再被未签配对占用；晚到校时只重算未签部分，已签铃位按原归属保留（漂移只告警不改签）；只有签认的归属会写入 `bell_observations` 进入当天监查。两条线索在相邻铃位打架时，晚响优先归有晚响史的前一铃（避免把晚响签给隔壁一铃）；证据仍僵持或铃位被锁死时输出 `pending` 待查并给出两个候选与理由，能被次序/锁位唯一确定时直接给建议。

接口（operator/admin 写、任意登录角色读）：

- `POST /bell-days/{code}/offline-sheets` 导入听证单与首批校时记录；
- `GET /bell-days/{code}/offline-sheets`、`GET /bell-days/{code}/offline-sheets/{sheet_id}` 查案卷与历次重算；
- `POST /bell-days/{code}/offline-sheets/{sheet_id}/reconcile` 按当前校时重算；
- `POST /bell-days/{code}/offline-sheets/{sheet_id}/corrections` 登记晚到校时并只重算未签部分（返回 diff）；
- `POST /bell-days/{code}/offline-attributions/{attribution_id}/sign` 签认（可带 `slot` 人工指定待查项），签认即写入监听登记。

表结构见迁移 `040_offline_bell_sheets.sql`（`offline_sheets`/`offline_hearings`/`watch_clock_corrections`/`offline_attributions`/`offline_attribution_runs`，并给 `bell_slots` 增 `late_delay_seconds`）。规则测试在 `backend/tests/test_bell_reconcile.py`（`pytest`，10 项）；可复算的当班样例在 `backend/domain/demo_offline_sheet.json`，运行：

```sh
cd backend
python scripts/reconcile_offline_demo.py
# 完整结果写入 ../artifacts/offline-attribution-result.json，Markdown 表打印到 stdout
```

样例结论（QW-STD-20261205 / 表 W-07，晚到校时 δ 由 +60s 更正为 +300s 后）：T01→FIRST、T04→RETURN 已签认锁定；T03（08:52:10 晚响，校正 08:47:10）按 BREAK 历史晚响中心 08:47 归 BREAK；T02（校正 08:42:35 仍记晚响）在不重占/不倒序下让位，留待查核对签条；T05→FINISH。重算 diff 为 `T02 BREAK→待查`、`T03 待查→BREAK`，已签的 FIRST/RETURN 不动。

