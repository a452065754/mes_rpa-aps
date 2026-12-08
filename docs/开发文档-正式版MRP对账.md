# 正式版 MRP 对账（2026-11-24）

## 0. 红线与来源

- 正式服务器 `\\192.168.0.26\d$\MESTEST\PlanWebSite\PlanWebSite` **全程只读**，未修改任何文件。
- 对照对象：`webajax/mrp/GenerateMrp.ashx`（2020-06-16，41 KB）、`MRP/GenerateMrp.aspx`。
- 另参考 `.28\d$\bgserver\PlanWebSite\webajax\mrp\GenerateMrp.ashx`（2024-01-22，56 KB）。
  **两个版本算法不同**：`.26` 直接从 `SO_SODETAILS` 取数；`.28` 多了「提取订单 + 最新预示」中间批次步骤。
- 用户描述的 MRP 流程（选范围 → 提订单/最新预示日期 → BOM 展开 → 按发交日期扣库 → 算需求）对应 `.28` 版；
  本程序按 **`.28` 流程 + `.26` 的库存分类思路** 对齐，两版差异在下文标出。

---

## 1. 流程对账（最重要）

| 步骤 | .26 正式版（2020） | .28 版（2024，用户描述口径） | 我方改前 | 我方改后 |
|---|---|---|---|---|
| ① 订单范围 | 页面 `kssj/jssj` → `SO_SODETAILS.DARRIVEDATE` | 页面 `qhkssj/qhjssj` → `SO_MRP.DGETDATE`（物流取货时间） | 按 `S0_MRP_SODETAILS.DGETDATE` 范围导出，但**读全部历史批次** | 按 `DGETDATE` 范围导出，**按 `MID` 批次隔离，默认取最新批次** |
| ② 提订单 | 无 | `SO_MRP`（= `SO_SODETAILS` 的视图，`qty = IQUANTITY - COMPLETE_QTY`）写入 `S0_MRP_SODETAILS`，`SOTYPE=1` | 直接读 `S0_MRP_SODETAILS` | 复用 `.28` 已提取的 `S0_MRP_SODETAILS`，按 `MID` 取单一批次（不写 MES） |
| ③ 提最新预示 | 无 | `SO_PRESOMAIN` 按 `CMAKER` 取 `MAX(DDATE)`，明细 `SO_PRESODETAILS` 按同一取货日期范围写入 `S0_MRP_SODETAILS`，`SOTYPE=2`；**`CMEMO` 非空（备注填 1 = 不参与运算）不进需求池** | 无 | 同上，随 `MID` 批次一起进入需求；`sql_forecast` 加 `TRIM(D.CMEMO) IS NULL` |
| ④ 排程基准日 | `DARRIVEDATE` | **`DGETDATE as darrivedate`** | 用 `DARRIVEDATE` | **改用 `DGETDATE`** |
| ⑤ 数量 | `IQUANTITY` | `IQUANTITY - FHNUM` | `IQUANTITY - IFHQUANTITY` | **`IQUANTITY - FHNUM`**（此为阶段101前的历史口径；**阶段101 起我方改为 `IQUANTITY - COMPLETE_QTY`，FHNUM 不再扣减**，见下方处置清单） |
| ⑥ 提前期 | `ISENDDELDAY + IINDELDAY` + `MBB_BD_MRL.UDA3` | `ISENDDELDAY + IINDELDAY` + **`MBB_BD_MRL.UDA1`** | 仅 `UDA1`（map 到 `lead_days`） | **运输+入库提前期 + UDA1** |
| ⑦ BOM 展开 | `MBB_PRODU_BOM MITM/SITM/QANA`，逐层 0~9，父 **净需求** × 单位用量 | 同 | 同（按物料+交期合并毛需求） | 保留合并，但按 `MID` 批次隔离 |
| ⑧ 库存扣减 | 按 `DARRIVEDATE asc` 顺序；`HP_WLZY` 累计占用 `PREOCCUPY`；`NET = 需求 - (库存 - 累计占用)` | 同（改按 `DGETDATE` 排序） | 按物料累计 `allocated`，无序依赖日期 | **按交期升序处理，效果等同；补交期排序显式化** |
| ⑨ 库存口径 | 原材料 → U8 `CurrentStock`；其他 → `UWM_BD_STOCK_VIEW` | 同 | 统一 `UWM_BD_STOCK_VIEW` | 保持 MES 视图统一口径（用户指出正式版库存取值有问题），继续输出视图 / `UWM_STOCK` 差异清单 |
| ⑩ 左右件 | `BalanceZYJ`：模具 `HP_MJDZB.MJXS<1` 按日期合拢补件 | 同 | 无 | 列为 P1，未实现 |
| ⑪ 外购件 | 按物料分类名「原材料」→ 采购；`HP_OUT` → 委外；其余查工艺路线定工作中心 | 同 | 无分类，只看 `route_gid` | **01/04 编码前缀判外购，不展开 BOM、不进 APS** |
| ⑫ 结果 | 写 `HP_MRP_PPCDETAILS_DAY`，回写订单 `BMRP/ISTATUS` | 同 | 写自有 `mrp_detail`，不碰 MES | 不变 |

---

## 2. 数据实证（192.168.0.28 测试库，只读）

| 检查项 | 结果 | 说明 |
|---|---|---|
| `S0_MRP_SODETAILS` | 58,761 行，`CCODE` 批次十几个（`MRP20260106~0116`） | **不按 MID 过滤会把同一订单重复算 10+ 次** —— 这是最严重的异常 |
| 最新批次 MID | `da809ad4-2a77-41b2-aef6-7187cc33d363`（`MRP2026011607243151`，2026-01-16） | 改后默认取它 |
| `IFHQUANTITY` | 58,635 行中 **0 行有值** | 我方 shipped 映射取错字段 |
| `FHNUM` | 58,635 行全有值（当前和为 0） | 正式版用这个 |
| `HP_DESTINATION` 关联命中 | 58,635 / 58,635 = **100%**；平均发货提前 3.64 天、入库 1.45 天 | 我方漏算 ≈ 5 天，倒排日期偏晚 |
| `MBB_BD_MRL.UDA3` | 多为中文备注文本（乱码显示），非数字 | `.26` 用 UDA3 做提前期实际多为 0；`.28` 改 UDA1 是对的 |
| 编码前缀分布 | 04: 20,310 个（BOM 父项 0 / 工艺路线 0）；01: 7,358 个（BOM 父项 470 / 工艺路线 450）；02: 5,454；03: 3,275 | **04 确认纯外购；01 有 450 条例外**，按用户规则一律当外购并列入异常清单待人工确认 |
| 工序→设备关联 | 1,639 / 13,064 = 12.5% | APS 工时缺口，沿用 CYCLE_TIME 折算 + 异常清单 |

---

## 3. 结论：正式版"还可以"的部分 vs 真正的问题

**可沿用**：订单按取货日期排序 → BOM 逐层展开 → 父净需求驱动子件 → 按日期累计占用扣库 → 左右件合拢（P1 再做）。

**正式版确实有问题的部分（用户判断得到验证）**：

1. **库存取值**：原材料走另一个库 `CurrentStock`（U8），其余走 MES 视图；两个口径混用，且 `Mrp_Details()` 在物料未找到主数据时直接 `throw "物料未查找到记录!"` —— 一个脏编码会中断整批计算。我方统一 MES 视图 + 差异清单更稳。
2. **速度**：每条需求多次单条 SQL（`Get_TQQ` / `GetTYPE` / `GetNET` / `ExecuteCommand` 插 `HP_WLZY`），1 万行订单就是几十万次往返；我方一次性载入内存 + 批量写库，实测 300 行约 0.5~1 秒。
3. **批次隔离**：`.28` 靠用户先点「提取」再选 MID，两步操作；我方默认自动取最新 MID，避免误用旧批次。
4. **异常恢复**：正式版失败时 `DELETE HP_MRP_PPCDETAILS_DAY WHERE ISTATUS=0`，会动正式结果表；我方完全不写 MES。

---

## 4. 我方的处置清单

- [x] 按 `MID` 批次隔离需求，默认取批次号最新批次（`MRP2026011607243151`），API 可指定 `mid`
- [x] 排程基准日 `DGETDATE`；**阶段101 起不再扣减 FHNUM**：净需求 = 订单未完数量 = `IQUANTITY − COMPLETE_QTY`（FHNUM 仅为物流出库记录，重复扣减会产生负数）
- [x] 提前期 = `ISENDDELDAY + IINDELDAY + UDA1`（只读 UDA1，不回退路线 LEAD_TIME 脏值）
- [x] 01/04 前缀判外购：不展开 BOM、不进 APS，01 有路线的 450 条写异常
- [x] 交期升序显式排序后再扣库；**页面【运行 MRP】区可选取货日期范围（DGETDATE），运行时按范围过滤需求，无需重新同步**
- [x] 快照 demand limit 10000→60000，覆盖全部 11 个批次 58635 行
- [x] 端到端验证：MRP 300 需求→233 明细（50 外购件）/ APS 51 任务 / 耗时 0.67s / 页面与文档 200
- [ ] 左右件 `BalanceZYJ`（P1，需确认 `HP_MJDZB` 模具配置是否仍有维护）
- [ ] U8 `CurrentStock` 对照（需提供 U8 库连接；当前不可达）
