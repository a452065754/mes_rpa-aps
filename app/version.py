"""版本单一真相源（Single Source of Truth）。

改版本只改本文件，API / 页面页头 / health / 部署包都从这里读。
版本号规则（语义化）：
  主版本.次版本.修订号
    - 主版本：架构/数据格式不兼容升级
    - 次版本：新增能力或算法口径重大变更（如阶段94 MRP 逻辑重构）
    - 修订号：bug 修复、参数/文档微调

配套字段：
  STAGE      —— 开发阶段号，与 docs/开发进度.md 的阶段对应
  BUILD_DATE —— 发版日期 YYYY-MM-DD
  SUMMARY    —— 本版一句话摘要，便于现场识别
"""

VERSION = "0.3.8"
STAGE = 105
BUILD_DATE = "2026-12-08"
SUMMARY = (
    "【提取订单】时同步只读刷新库存快照：订单完工数量与库存取数时点对齐，"
    "避免完工/出库后 MRP 可用库存与台账对不上；库存结存刷新失败即中止提取，"
    "提取结果与快照弹层显示库存时点，MRP 计算口径不变"
)


def info():
    """完整版本信息（API 用）。"""
    return {
        "version": VERSION,
        "stage": STAGE,
        "build_date": BUILD_DATE,
        "summary": SUMMARY,
        "service": "aps-standalone",
    }


def display():
    """页面标签用的短文本。"""
    return "v%s · 阶段%d · %s" % (VERSION, STAGE, BUILD_DATE)


def banner():
    """启动日志打印用的一行文本。"""
    return "自动排产服务 %s（%s）" % (display(), SUMMARY)
