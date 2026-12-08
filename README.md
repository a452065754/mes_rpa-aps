# 自动排产独立服务

MRP + APS 自动排产，**完全独立于现有 MES / PlanWebSite**，不改旧代码、不写 MES 表。
取数用的「表 / 字段」全部参数化，页面上直接选，改字段不用改源码。

## 仓库说明（公开仓库）

本仓库为**公开**仓库，已刻意排除以下内容，**不要提交**：

| 排除项 | 原因 | 恢复方式 |
|---|---|---|
| `config/server.json` | 含 Oracle 主机 / 账号 / 明文口令 | 复制 `config/server.example.json` 为 `server.json`，按现场填写 |
| `config/admin.json` | 后台登录密码 salt/hash | **不要提交**，首次启动自动按默认密码 `admin123` 生成（登录后立即改） |
| `data/plan.db` 及所有运行数据 | 生产数据快照 / 日志 | 首次运行时自动创建空库 |
| `deploy/*.zip`、`deploy/升级包-v*/` | 部署与升级产物（体积大、可由源码重建） | 按 `docs/部署说明.md` / `docs/部署踩坑与防坑手册.md` 打包 |

## 文档导航

| 文档 | 用途 |
|---|---|
| `docs/项目状态.md` | **任何新会话第一站**：当前状态 / 下一步待办 / 红线 / 模块地图（单一真相源，勿依赖压缩的对话历史） |
| `docs/部署说明.md` | **部署/运维必读**：环境要求、安装、配置、启动与常驻、排障、升级迁移 |
| `docs/操作说明.md` | **业务用户必读**：提取订单 → MRP 分类结果 → APS 排程 → 甘特图/导出 全流程 |
| `docs/开发文档-正式版MRP对账.md` | MRP 算法权威口径（12 项对账 + 5 处修正） |
| `docs/开发文档-字段映射配置.md` | 换表/换字段怎么改（改配置不改源码） |
| `docs/开发进度.md` / `docs/交接清单.md` / `docs/功能蓝图.md` | 阶段记录 / 交接地图 / 能力蓝图 |
| `docs/开发文档-出勤日历.md` | 出勤日历模块权威口径（**出勤方案化 4 套 + 方案内日期段精确出勤日 + 总日历→车间→班组→工作中心特殊覆盖**，独立页面维护） |
| `docs/功能蓝图.md` | 能力蓝图（含「月度负荷平衡 → 定出勤配置」核心使用场景） |
| `docs/规划-自动派单.md` | 自动派单规划（接口预留，算法待实现；含数据模型/契约/分期计划） |

## 架构

```
config/mapping.json  (表/字段映射，可在页面直接改)
        │
        ▼
MES Oracle 11g (192.168.0.28:1521/ORCL)   ← 只读 SELECT
        │  tools/export_mes.py (JDK8 + ojdbc6)
        ▼
data/plan.db  (独立 SQLite，结果表独立)
        │  app/engine.py  (MRP 展开 + APS 工序级有限产能)
        ▼
app/api.py  (FastAPI REST + 可嵌入页面)  →  http://host:9100
```

- 旧版数据来源已逐项对齐，见 `docs/开发文档-旧版数据来源映射.md`
- **MRP 算法已按正式版对齐**，12 项对账 + 5 处异常修正见 `docs/开发文档-正式版MRP对账.md`（当前第一必读）
- **MRP 每次运行都从需求快照重新计算**（按 MID 批次隔离 → 低层码 BOM 展开 → 同物料全部需求按交期统一扣库 → 提前期倒排），生成新批次，不引用旧版结果表
- 需求批次：第 1 步选**日期口径（默认取货日期 `DGETDATE`，可切到货日期 `DARRIVEDATE`）+ 起止日期** → 点【提取订单】生成批次 → 在批次列表行内【查看明细 / 二维汇总 / 生成 MRP / 删除】；无需重新同步快照；01/04 外购件展开 BOM 开关默认开
- 需求明细与 MRP 明细都支持关键字查询和全量 CSV 导出（导出跟随搜索词）；需求批次 / MRP 结果 / APS 方案列表按生成时间倒序
- MRP 结果分类标签：采购 = 编码 01/04 开头，其余按工作中心所属区域分为冲压/焊装/涂装/委外/包装装配（包装区独立），或按工作中心名分为下料；非 01/04 且无工艺路线 = 异常零件。分类规则可在页面【后台配置 → MRP分类配置】增删改、保存立即生效（无需改源码/重启），查询时计算、历史批次即时生效
- **BOM 视图**：MRP 批次行点【BOM 视图】，按 BOM 层级树缩进展开，逐零件显示工作中心（物料工艺路线）、U8库存 / MES结存 / 视图库存(旧) / 可用库存(结存)（三套账并列对照，扣库按 MES 结存：扎帐期末+扎帐后出入库，负记 0）、订单合计差额（发行号非空）、预示合计差额（发行号为空）；订单差额按计划开工横向展开（超期单列）、预示差额按周汇总，支持折叠/搜索/CSV 导出；工作中心取自物料工艺路线（所有明细/汇总表均带通用【全屏显示 / 退出全屏】，Esc 可退；进入全屏时该表对应的筛选控件一并吸顶保留，可边全屏边筛选，无筛选项的表不出现空条）
- 页面顶部四个 Sheet 标签：① 需求选择 → ② MRP 结果 → ③ APS 方案 → ④ 自动派单（规划中，橙底靠右突出）；当前页签实心蓝底白字。9 站流程图随步骤变色，第 9 站为自动派单
- **出勤设置（独立页面 `/calendar`）**：**出勤方案化**（`schemes{方案1..4}` + `active_scheme`，默认方案1；方案2/3/4 初始复制方案1，之后各自独立维护）。同批订单可用不同方案各算一套负荷：主页 MRP 批次栏选「出勤方案」再生成 APS，批次记录所用方案。每个方案内维护顺序：总日历 → 班次维护（单班=白班 / 双班=白班+夜班，夜班跨日自动拆段、扣休息段）→ 车间维护（先绑工作中心，再挂班次）→ 班组/工作中心维护 → **日期段**（起止日期 + 单/双班 + 挂班次 + 精确指定出勤日「周几」，如本周单休下周双休，跨月只填一段）。**时段继承链：工作中心特殊 > 班组 > 车间（挂班次）> 总日历**，出勤日可由日期段精确覆盖。APS 按「方案 + 任务日期」取配置、按区域/工作中心匹配车间，工时只落在出勤时段内，不再排过午休。配置存 `config/calendar_plan.json`，保存即时生效。月度结构 `months` 已废弃（只读兼容），详见 `docs/开发文档-出勤日历.md`
- **字段怎么改**：见 `docs/开发文档-字段映射配置.md`
- APS 排程资源 = **工位**（`PMBF_WORK_CELL`，工序经 `MBF_OP_ERESOURCE` 关联），任务表按「区域 / 工作中心 / 工位」三级分类展示；不再用设备排程
- APS 负荷口径：产能 = 3600 ÷ 工序节拍 `CYCLE_TIME`（秒/件），负荷 = 数量 ÷ 产能；无节拍用兜底产能，工序未关联工位时回退路线所属工作中心。**委外例外（阶段 88）**：以区域判定（PMBF_LOCATION.GID = PMBF_WORK_CENTER.LOCATION_GID，区域名含委外/外委）；MRP 已算委外计划，APS 不再按兜底节拍算负荷、不占内部工位产能，只按 MRP 计划开工日 + 对应工作中心出勤日历落到首个有效时段（负荷 0、任务说明标注）
- 页面可直接 iframe 嵌入任何系统，接口可被任何系统对接

## 启动

```bash
cd F:/AI-Workbench/10-Projects/自动排产
python -m pip install -r requirements.txt
python tools/export_mes.py           # 同步 MES 快照（只读，按 mapping.json 取数）
python run.py                        # 启动服务（uvicorn，勿用 waitress）
```

浏览器打开 `http://localhost:9100/`（页面）、`/docs`（Swagger 接口文档）。
页面点【字段映射配置】即可改表名字段名，无需碰源码。

## 对接方式

### 1. 嵌入页面（iframe）
```html
<iframe src="http://排产服务地址:9100/" style="width:100%;height:800px;border:0"></iframe>
```

### 2. REST API
| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查 |
| GET | `/api/snapshot` | 快照状态 |
| POST | `/api/sync?start=2026-01-01&end=2026-03-01` | 重新同步 MES 快照（按当前映射） |
| POST | `/api/demand/extract` `{"date_from":"...","date_to":"...","date_field":"pickup","ccode":""}` | 从 MES 只读取数生成需求批次；date_field=pickup(默认)/arrival；ccode 填正式批次号则原样提取对账 |
| GET | `/api/demand/batches` | 需求批次列表（生成时间倒序） |
| GET | `/api/demand/batch/{mid}/lines?q=` | 需求批次明细（可搜物料/发行号/客户/导入人） |
| GET | `/api/demand/batch/{mid}/export?q=` | 导出需求明细 CSV（全量，跟随搜索词） |
| POST | `/api/mrp/run` `{"date_from":"2026-01-01","date_to":"2026-01-20","mid":null}` | 运行 MRP（全量；日期=取货日 DGETDATE，可选） |
| GET | `/api/demand/preview?mid=&date_from=&date_to=` | 预览选中范围的待算需求（不计算） |
| DELETE | `/api/mrp/{run_id}` | 删除 MRP 批次（级联明细/异常/基于它的 APS） |
| DELETE | `/api/aps/{run_id}` | 删除 APS 方案（级联任务/异常） |
| DELETE | `/api/calc/all` | 清空全部计算结果（保留 MES 快照与配置） |
| GET | `/api/mrp/runs` | MRP 批次列表 |
| GET | `/api/mrp/{run_id}/details?q=&plan=` | MRP 明细（可搜物料编码/名称、发行号、父件、导入人；`plan`=CG/WW/CY/HJ/TZ/PK/ERR/ALL 分类过滤，空=全部） |
| GET | `/api/mrp/{run_id}/plan_counts?q=` | 各分类条数（供前端标签页角标） |
| GET | `/api/mrp/{run_id}/bom?q=&date_field=&order_days=&forecast_weeks=` | BOM 视图：层级树 + 工作中心 + U8/MES结存/旧视图三库存 + 可用库存(结存) + 订单/预示差额（订单按计划开工横向、预示按 ISO 周汇总） |
| GET | `/api/mrp/{run_id}/pivot?date_field=due_date\|plan_start` | MRP 二维汇总：订单按日、预示按 ISO 周分轴；附车间 / 工作中心 / 当前可制件数 / 订单·预示合计差额 / 订单最近日期 / 缺件日期（最早计划开工）/ 分件状态；页面支持按车间、可生产·缺件·无BOM、物料编码·名称·工作中心筛选 + 导出 CSV |
| GET | `/api/mrp/{run_id}/details/export?q=&plan=` | 导出 MRP 明细 CSV（全量，跟随搜索词与分类） |
| POST | `/api/aps/run` `{"mrp_run_id":"...","limit":null}` | 运行 APS 排程 |
| GET | `/api/aps/{run_id}/tasks` | 工序任务明细 |
| GET | `/api/gantt/{run_id}` | 甘特图数据（按设备分组） |
| GET | `/api/issues/{run_id}` | 异常清单 |
| GET | `/api/mapping` | 读取当前字段映射 |
| POST | `/api/mapping` | 保存字段映射（自动备份 + 校验） |
| POST | `/api/mapping/reset` | 恢复出厂字段映射 |
| POST | `/api/mapping/preview` | 预览按映射生成的 SQL（不执行） |
| GET | `/api/plan-categories` | 读取当前 MRP 分类规则（需后台登录） |
| POST | `/api/plan-categories` | 保存分类规则（校验 + 立即生效） |
| POST | `/api/plan-categories/reset` | 恢复默认分类规则 |
| GET | `/calendar` | 出勤设置独立页面（4 方案 + 总日历 + 班次维护 + 主从车间 + 班组 + 工作中心特殊出勤 + 异常日历；默认免密，年度日历带 ISO 周数列） |
| GET | `/api/calendar/auth` | 公开探测出勤页是否免密（`no_auth`，由 `CALENDAR_NO_AUTH` 控制） |
| GET | `/api/calendar-plan?scheme=` | 读取出勤配置（方案版：返回指定方案单套配置；`?month=` 月度兼容；免密开关开启时无需 token） |
| POST | `/api/calendar-plan?scheme=` | 保存指定方案配置（body 为单套配置；整包 `schemes` 亦可；校验 + 立即生效） |
| GET | `/api/calendar-plan/schemes` | 出勤方案列表（方案1~4 + active + 自定义显示名 labels，公开） |
| POST | `/api/calendar-plan/schemes/labels` | 保存方案显示名（内部 key 不变，历史 APS 批次不受影响） |
| POST | `/api/calendar-plan/reset` | 恢复默认出勤日历（方案版重置为 4 方案默认） |
| GET | `/api/calendar-plan/options?scheme=` | 区域/工作中心/工位/班组/模具/当前方案班次清单 |
| GET | `/api/calendar-plan/preview?date=&shop=&scheme=` | 预览某日在某方案下的出勤时段/休息空档 |
| GET/POST | `/api/exception-calendar` | 异常日历读 / 整表保存（模具维修、工位异常） |
| POST | `/api/exception-calendar/reset` `/api/exception-calendar/import` | 恢复默认 / 外部幂等推送异常记录 |
| POST | `/api/aps/run` | 生成 APS（body `{mrp_run_id, limit, scheme}`；scheme 选出勤方案） |
| GET | `/api/admin/attendance-config` | 读取考勤数据库连接配置（后台配置页第5标签；需后台登录） |
| POST | `/api/admin/attendance-config` | 保存考勤数据库连接参数（只存本地 config/attendance.json） |
| POST | `/api/admin/attendance-config/test` | 测试考勤库连接（只读 SELECT 1，不写任何库） |
| POST | `/api/attendance/sync` | 重新同步考勤库只读快照到本地 plan.db |
| GET | `/api/process-types` | 读取工艺区分规则与限制参数（公开，供图例） |
| POST | `/api/process-types` | 保存工艺规则/颜色/params（需后台登录，立即生效） |
| POST | `/api/process-types/reset` | 恢复默认工艺规则（需后台登录） |
| GET | `/api/packaging/capacity` | 读取包装班出勤/班次/标准配员（公开，无需密码） |
| POST | `/api/packaging/capacity` | 保存包装班出勤/班次/标准配员（公开，无需密码） |
| POST | `/api/packaging/generate` | 第一步独立生成包装计划（body `{"mid": "..."}`） |
| GET | `/api/packaging/by-mid/{mid}` `/api/packaging/runs` | 查询包装计划方案 |
| GET | `/api/packaging/{run_id}/tasks` `/api/packaging/{run_id}/export` | 包装计划明细 / CSV（不进 MRP/APS） |
| GET | `/api/analysis/runs` | 负荷分析可选来源（最近 APS/MRP/包装批次） |
| GET | `/api/analysis/load?source=AUTO&granularity=day&group_by=` | 依据已算计划生成汇总负荷表（source=AUTO/APS/MRP/PACK，granularity=day/week/month） |
| GET | `/api/analysis/shortage?days=7` | 最近 7 天需生产零件的子件缺口（`include_forecast=1` 纳入预示）；每行带 `shop` 车间（按 L0 成品归属），顶层 `shops` 选项 |
| GET | `/api/analysis/shortage/export?days=7` | 缺件清单 CSV（含车间列；页面导出按当前车间筛选） |

> **出勤设置免密（阶段 85）**：`config/server.json` 的 `CALENDAR_NO_AUTH` 默认 `"1"`，`/calendar` 与出勤/异常日历接口无需密码；设为 `"0"` 后恢复原 token 校验。该开关**不影响** `/api/admin/*`、字段映射、MRP 分类、考勤库连接配置等后台接口。

> 包装口径：`HP_BZGS.SPH` = 单件耗用分钟数（分/件，阶段 45 最终确认），`PY` = 配员；节拍=SPH×60/PY 秒，产能=60×PY/SPH 件/时，工时合计=数量×SPH/PY/60 小时。三个公式均在 `config/process_types.json` 的 `PK.params.worktime` 中可改，单位变化不需要改源码。包装计划**默认不计算预示订单**（`PK.params.exclude_forecast=true`，前台参数卡片「不计算预示订单」可切换，阶段 46）；纳入预示时正式订单先排满人力池、预示后补剩余产能，不挤占订单开工时间（阶段 47）。
>
> 可视化：所有订单行中 `so_type=2`（预示）显示淡黄底；包装计划中包装班但未匹配工时的行显示红底红字，可用【只看缺工时】筛选。包装计划顶部按包装班包装 / 线边出货 / 未匹配货流分别统计。
>
> **内部物流转移时间（阶段 91，语义阶段 93 修正，`PK.params.pack_lead_days`，支持小数如 0.5）**：该参数 = 包装子件**完工→入库**的时间，包装须等子件入库后才能启动，故决定**包装子件的最迟完工**（旧表述"包装启动=前道完工+该提前期"已废弃）。MRP 中进入包装计划的顶层成品（BZFS 映射 PACK、正式订单），其**直接子件**交期在包装完工日基础上再提前该时间（0.5 天真实减 12 小时），多级 BOM 只扣一次、非包装件不变；包装计划页参数卡可改（step=0.5），改后需重新生成 MRP 生效。
>
> **交期小时精度（阶段 93）**：MRP 明细新增「交期时刻」列（`mrp_detail.due_ts`，精确到分钟，如 `2026-11-23 12:00`），CSV 同步；`due_date` 仍是纯日期、供二维汇总/APS/CSV 按天分组，两列并存。交期内部改 `datetime` 流转，避免 0.5 天被 `date` 计算吞掉小时。历史批次无 due_ts，需重新生成 MRP 才有小时精度。
>
> **包装生产天数（阶段 92，`PK.params.pack_workdays_max`，默认 30 天）**：~~修正「包装启动≈最迟完工、包装工时可忽略」假设——有些包装批量工时不短。`前道子件交期 = 包装最迟完工日 − 包装生产天数 − 内部物流转移时间`；包装生产天数按每单包装工时（数量×SPH÷配员÷60 小时，取 HP_BZGS + BZFS 兜底）与该方式班制日可用分钟自动折算、向上取整，未匹配工时不臆造、异常工时由上限截断。同样只在 L0→L1 扣一次、多级不叠加、非包装件不变；参数卡「包装生产天数上限」可改，改后重跑 MRP 生效。~~ **（阶段94 已撤销：包装工时与物流转移都不再进 MRP，此段与上面阶段91/93 的"包装进 MRP"部分均作废）**
>
> **MRP 计算口径（阶段 94，★以此为准）**：包装计划与 MRP 是两套独立逻辑，包装那套（优先排有库存的、导致需补库子件后移）不进 MRP。MRP：①顶层交期 = 订单日期 − 提前期（取货−2 天 / 到货−物流时间 TQQ_A+B）；②**顶层计划开工 = 交期 − 未发数量 × 单件工时**（单件工时取默认工艺路线各工序 CYCLE_TIME 秒/件之和，与 APS 同源；折算天 = 数量×秒÷3600÷每班小时，受上限截断，无节拍回退 UDA1）；③各层子件交期 = 父件交期 − 物料表参数(UDA3)，逐层倒推、不夹带包装量。新参数 `PK.params.mrp_top_worktime`（默认 true）/ `top_workday_hours`（默认 8）/ `top_worktime_max_days`（默认 365），包装计划页参数卡可改，改后需重新生成 MRP。明细【提前期(天)】列显示顶层实际折算天数。【交期时刻】`due_ts` 列保留（精确到分钟），本阶段全部为整点（阶段93 的 12:00 物流转移印记已消失）。历史批次仍按旧口径，需重新生成。

> 包装班产能约束：`GET/POST /api/packaging/capacity` 公开读写参数（无需后台密码），保存后重新生成包装计划即按人力池正排，输出占用人数、计划开工/完工、超期与超配员。**阶段 49 起按包装方式拆成国内包装 / 海外包装 / 涂装包装三条独立产线**：`capacity.by_mode` 各组可分别设出勤小时、班次、配员、上班时间，三组互不挤占、可同一时刻并行；BZFS 0/1/3 对应三组，2=线边出货不占池。当前三组各继承 49 人（独立上限，非分摊）。**阶段 53 起支持出勤日历，阶段 54 起分两层**：`capacity.calendar` 是**总日历**（默认 `WEEKLY` 每周 6 天=单休休周日，可改每周天数或 `MONTHLY` 每月日期，并可设 `holidays`/`makeups` 全厂节假日与补班日）；`capacity.by_mode[方式].calendar` 默认 `follow_global=true` 跟随总日历，可改成单独按周/按月，并追加本组 `holidays`/`makeups`。日期支持跨月跨年区间 `2026-12-28~2027-01-03`；优先级为**班组补班 > 班组放假 > 总日历补班 > 总日历放假 > 周/月规则**。休息日不排产，负荷率分母按该组实际出勤日数计算。口径实现见 `app/workcal.py`。

> 负荷分析 / 缺件提醒（阶段 48 建，阶段 50 增加负荷率，阶段 51 修正人数口径并分段显示，阶段 52 增加实际需求配员并自动刷新，阶段 53 出勤日历参数化，阶段 54 总日历+班组调整）：三个 Sheet 均有【负荷分析】【缺件提醒】页签。结果区右键可「依据已算的计划生成汇总负荷表」（自动选 APS→MRP→PACK，或指定来源）；包装可按**包装方式**及日/周/月统计工时负荷，表格与 CSV 按方式分段显示，人数取**同时在岗峰值**，并按各组出勤/班次/配员显示**负荷率**（实际占用人·时 ÷ 可用人·时，>100% 标红；线边出货不计算）与**实际需求配员**（负荷率 × 标准配员，向上取整），APS 按工艺/工作中心/设备统计工时，MRP 按计划分类统计净需求，均只读已算结果、不重算。包装 / MRP / APS 重算后负荷分析缓存自动失效，再次进入即取最新批次。缺件提醒默认取最近 MRP 批次中未来 7 天需生产成品，沿 BOM 下探统计库存不足的子件，红底展示并导出 CSV。详见 `docs/开发文档-负荷分析与缺件提醒.md`。

| GET | `/api/meta/tables` `/api/meta/fields?table=` `/api/meta/all-fields` | MES 表/字段元数据 |

### 3. 配置

**取数字段（常用）**：打开页面【字段映射配置】，或直接改 `config/mapping.json`，改完要重新同步。
出厂模板在 `config/mapping.default.json`，随时可恢复。

**工艺排产参数**：打开页面【后台配置】→【工艺排产参数】，或直接改 `config/process_types.json`；冲压/焊接/涂装/外委/包装的归属规则、颜色与限制参数 `params` 都在这里，保存即生效（展示类改动无需重跑 APS）。出厂模板 `config/process_types.default.json`。其中 PK.params 还包含第一步包装计划的分类/数量/工时公式参数；改完点包装计划页的【按当前参数重新生成】即可，不影响 MRP/APS。

**运行参数（环境变量）**：
`MES_ORACLE_HOST/PORT/SERVICE/USER/PASS`、`MES_JDK`、`MES_OJDBC`、`APS_MAPPING_FILE`、
`APS_SHIFT_HOURS`、`APS_SHIFTS_PER_DAY`、`APS_EFFICIENCY`、`APS_MAX_BOM_LEVEL`、
`APS_DEFAULT_SPH`、`APS_CT_UNIT`、`APS_FREEZE_DAYS`、`APS_DUE_WEIGHT`、`APS_TYPE_WEIGHT`、
`APS_API_HOST/PORT`。

## 红线

- MES 只读；所有写操作仅在 `data/plan.db`
- 不修改 `PlanWebSite` 与 `Mestar_Home` 任何文件
- 旧表 `HP_MRP_PPCDETAILS_DAY`、`HP_DISPATCHJOB` 仅作参照，不写不清空
