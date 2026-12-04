"""腾哥 A股评分算法 V4.4 —— 中长线「题材投资」评分引擎（零依赖纯函数）
依据：桌面/股票/腾哥A股评分算法V4.2_评分条件细化版.docx / v42_text.txt
      + 2026-09-13 腾哥权重重构口径（V4.2 → V4.3）

设计原则：程序只做确定性计算；主观维度由 AI 填字段，引擎算分+给建议。

V4.3 权重重构（腾哥 2026-09-13 口径，满分对齐 100）：
  维度                      V4.2    V4.3    说明
  ────────────────────────┼──────┼──────┼────────────────────────────
  题材持续性(催化剂×发酵)      25     25    不变（题材是第一权重）
  预期空间                    10     18    ↑ 腾哥：加到 20 分左右
  市场认可度                  10     18    ↑ 腾哥：加到 20 分左右
  六因子                      30     15    ↓ 去重，只留 龙头/涨价/趋势 各5分
  机构持仓（独立维度）         —      10    新增：从六因子拆出，单独列 + 说明占比
  业绩（独立维度·细化）        —      12    新增：从六因子放大，按季报/中报年化预测打分
  流动性                       8      6     ↓ 压一点，腾权重给独立维度
  板块结构                    10      8     ↓ 压一点，腾权重给独立维度
  潜在利空                    -5     -5    不变
  ────────────────────────┼──────┼──────┼────────────────────────────
  合计（不含周期附加）        88    100    对齐 100
  周期位置附加(周期股)      +10    +10    不变（额外加分，可破 100）

六因子去重逻辑（为什么只留 3 项）：
  f1 龙头地位  → 留（Serenity 核心：市场认谁为龙头）
  f2 涨价/需求 → 留（题材投资的根基：有没有真实涨价）
  f5 趋势强度  → 留（量价层面确认）
  f3 机构持仓  → 拆出成独立 10 分维度（腾哥要求单独列 + 说明占比）
  f4 业绩增速  → 拆出成独立 12 分维度（腾哥要求放大 + 细化困境反转）
  f6 板块领涨  → 删（已被短线体系 A封板早 + E带动性 覆盖，中长线留则重复）

V4.4 变更（2026-09-15）：
  ① 修复逻辑冗余：题材持续性下限由 8 放宽到 7，与 CATALYST 表最低档
     （none+old=7）对齐——原先 7 会被 clamp 抬到 8，"无催化+老饭"与
     "弱催化"同分，档位失去区分度。
  ② 机构持仓维度补 "none" 档（完全无机构关注 = 1 分），原先只能落到
     默认档 5 分，把"没有机构"和"数据没填"混为一谈。
  ③ 新维度字段正式接通（inst_level/inst_pct/is_profit/yoy_pct/reversal/
     annualized_yi）——V4.3 引入的机构/业绩两大维度此前在 API 层没有
     对应字段、永远走默认值，本次由 main.py 接口与前端表单补齐。
"""
import json


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


# ==================== 题材持续性（25分）====================
# = 催化剂强度（级别×发酵状态），上限25下限8
CATALYST = {
    ("national", "new"): 24, ("national", "existing"): 22, ("national", "old"): 19,
    ("industry", "new"): 21, ("industry", "existing"): 18, ("industry", "old"): 15,
    ("company", "new"): 17, ("company", "existing"): 14, ("company", "old"): 11,
    ("none", "new"): 13, ("none", "existing"): 10, ("none", "old"): 7,
}


def score_subject_persistence(level, ferment):
    # V4.4：下限 8→7，与表内最低档（none+old=7）对齐，消除 clamp 冗余
    return _clamp(CATALYST.get((level, ferment), 10), 7, 25)


# ==================== 预期空间（18分，V4.3 由10↑18）====================
def score_expected_space(n):
    """市场叙事能讲多大 —— 能让散户想象出「万亿市场」的，才有溢价空间。
    V4.3：满分 10→18（腾哥：预期空间是题材股溢价的核心来源之一）。"""
    return {"trillion": 17, "segment": 12, "cryptic": 6}.get(n, 6)


# ==================== 市场认可度（18分，V4.3 由10↑18）====================
def score_market_recognition(r):
    """市场用资金投票投出来的 —— 同题材里差距不在基本面，在辨识度。
    V4.3：满分 10→18（腾哥：这是「选谁」的问题，必须给足权重）。"""
    return {"clear": 17, "confirm": 12, "cold": 6}.get(r, 6)


# ==================== 六因子·精简版（15分，V4.3 由30↓15）====================
def score_six_factors(six):
    """六因子精简为 3 项，每项 0~5 分，合计 15。
    V4.3 去重：只留 f1龙头 / f2涨价 / f5趋势。
    （f3机构→独立10分维度；f4业绩→独立12分维度；f6领涨→删，短线体系已覆盖）"""
    keep = ("f1", "f2", "f5")
    return _clamp(sum(six.get(k, 0) for k in keep), 0, 15)


# ==================== 机构持仓（10分，V4.3 新增独立维度）====================
def score_institution(inst_level, inst_pct=0.0):
    """机构持仓程度 —— 从六因子 f3 拆出，独立 10 分。
    inst_level: "heavy"(重仓) / "mid"(有但不多) / "light"(几乎无)
    inst_pct:   机构持股占总股本比例(%)，仅用于展示与微调（腾哥要求「说明占比」）
    V4.3 权重说明：机构是「加分项」而非「决定项」——
      短线看资金主动性，中长线看产业逻辑，机构持仓只是「有没有人在意」的旁证。"""
    # V4.4：补 none 档——"完全无机构关注"应与"未填数据"区分开
    base = {"heavy": 9, "mid": 6, "light": 3, "none": 1}.get(inst_level, 5)
    # 若给了具体占比，按占比微调（>30% 加满，<5% 略减）
    try:
        p = float(inst_pct or 0)
        if p >= 30:
            base = min(10, base + 1)
        elif p < 5 and p > 0:
            base = max(1, base - 1)
    except Exception:
        pass
    return _clamp(base, 0, 10)


# ==================== 业绩（12分，V4.3 新增独立维度·细化）====================
def annualize_profit(q_profit_yi, q_type):
    """把「一季报/中报/三季报」的累计净利润，按进度占比年化，得到全年预测值。
    q_type: "Q1"(1/4) / "H1"(1/2) / "Q3"(3/4) / "FY"(全年, 不年化)
    腾哥口径：季报是 1/4、中报是 1/2 → 反推全年，再用预测值做平稳估值。"""
    if q_profit_yi is None:
        return None
    frac = {"Q1": 0.25, "H1": 0.5, "Q3": 0.75, "FY": 1.0}.get(q_type, 0.25)
    if frac <= 0:
        return None
    return round(q_profit_yi / frac, 2)


def score_performance(is_profit, yoy_pct=None, reversal=False, annualized_yi=None):
    """业绩评分（12分）—— V4.3 细化为「一直赚钱 / 困境反转 / 高增速」三档晋升：
      基础分：一直赚钱（盈利且同比不下滑）       → 5 分
      晋升项（可叠加，封顶 12）：
        + 困境反转（由亏转盈 / 降幅大幅收窄）    → +5（腾哥：这是最有价值的信号）
        + 高增速（同比 >30%）                    → +4
        + 温和增速（同比 0~30%）                 → +2
      亏损且无改善 → 1 分
    annualized_yi: 年化预测净利润(亿)，仅作展示/参考。
    """
    if is_profit is None:
        return 5, "无业绩数据（默认中性 5 分）"
    if not is_profit:
        if reversal:
            return 12, "亏损但已现困境反转（由亏转盈/降幅收窄）→ 最高档"
        return 1, "亏损且无改善"

    s = 5                                   # 一直赚钱的底分
    tags = ["持续盈利"]
    if reversal:
        s += 5
        tags.append("困境反转")
    try:
        y = float(yoy_pct) if yoy_pct is not None else None
    except Exception:
        y = None
    if y is not None:
        if y > 30:
            s += 4
            tags.append(f"高增速{y:.0f}%")
        elif y > 0:
            s += 2
            tags.append(f"温和增长{y:.0f}%")
        elif y < 0:
            s -= 2
            tags.append(f"增速下滑{y:.0f}%")
    s = _clamp(s, 1, 12)
    extra = f"（年化预测净利 {annualized_yi}亿）" if annualized_yi is not None else ""
    return s, "、".join(tags) + extra


# ==================== 流动性（6分，V4.3 由8↓6）====================
def score_liquidity(float_cap_yi, avg_turn_yi):
    """流动性：按流通市值 + 日均成交额分档。V4.3：8→6（腾权重让给独立维度）。"""
    if avg_turn_yi < 0.1:          # < 1000万
        return 1.5
    if float_cap_yi < 30 and avg_turn_yi < 0.5:
        return 6
    if 30 <= float_cap_yi <= 100 and 0.5 <= avg_turn_yi <= 2:
        return 4.5
    if float_cap_yi > 100 and avg_turn_yi > 2:
        return 4
    return 4.5


# ==================== 板块结构（8分，V4.3 由10↓8）====================
def score_sector_structure(level):
    """板块结构：主线有承接 / 主线无承接 / 非主线。V4.3：10→8。"""
    return {"main_support": 7, "main_no_support": 5, "non_main": 3}.get(level, 3)


# ==================== 潜在利空（-5）====================
def score_risk(reduction, loss, policy, other):
    # 减持-3 / 业绩亏损-1 / 政策-1 / 其他-1，最多-5
    s = 0
    if reduction:
        s -= 3
    if loss:
        s -= 1
    if policy:
        s -= 1
    if other:
        s -= 1
    return _clamp(s, -5, 0)


# ==================== 周期位置附加（0~10）====================
def score_cycle_extra(ind_clear, val_pct, price_rec):
    # 出清(0~4)+估值分位(0~3)+价格修复(0~3)
    return _clamp(ind_clear + val_pct + price_rec, 0, 10)


def bottom_reversal(raw, drawdown, ind_loss, pb_pct):
    # 底部反转修正：跌幅>70% & 行业普遍亏损 & PB<10%分位 → min(raw+12, 70)
    if drawdown > 0.70 and ind_loss and pb_pct < 0.10:
        return min(raw + 12, 70)
    return raw


# ==================== 档位判定（V4.3 新增·给前端画档位条）====================
GRADE_BANDS = [
    # (下限, 档位名, 颜色语义, 一句话)
    (80, "优秀", "good", "产业逻辑+叙事+资金共振，重点标的"),
    (65, "良好", "ok", "逻辑成立，可跟踪等催化"),
    (50, "一般", "mid", "有亮点但不够硬，观察为主"),
    (0,  "较差", "bad", "逻辑薄弱或已走弱，暂不参与"),
]


def grade_of(total):
    """返回 (档位名, 语义, 说明)。供前端在分数旁画小条。"""
    for lo, name, kind, desc in GRADE_BANDS:
        if total >= lo:
            return name, kind, desc
    return "较差", "bad", "逻辑薄弱或已走弱，暂不参与"


def advise(total):
    """V4.3 档位线：与 grade_of 对齐（优秀≥80 / 良好65 / 一般50 / 较差<50）。"""
    if total >= 80:
        return ("极度看好", "重仓介入，回踩5日线加仓", "7~10成", "跌破10日线减半")
    if total >= 65:
        return ("看好", "积极参与，等回踩5/20日线介入", "5~7成", "跌破5日线减仓")
    if total >= 50:
        return ("谨慎看好", "轻仓观察，等催化确认", "2~4成", "跌破20日线清仓")
    return ("回避", "不介入(底部反转除外)", "0", "—")


def score_v43(inp):
    """V4.3 评分（满分100）：输入结构化字段（AI/人工填），输出总分+各维度分+建议。"""
    sp = score_subject_persistence(inp["catalyst_level"], inp["ferment"])
    es = score_expected_space(inp["narrative"])
    mr = score_market_recognition(inp["recognition"])
    sf = score_six_factors(inp["six"])
    inst = score_institution(inp.get("inst_level", "mid"), inp.get("inst_pct", 0.0))
    perf, perf_note = score_performance(
        inp.get("is_profit"), inp.get("yoy_pct"),
        inp.get("reversal", False), inp.get("annualized_yi"),
    )
    liq = score_liquidity(inp["float_cap"], inp["avg_turn"])
    sec = score_sector_structure(inp["sector"])
    risk = score_risk(inp.get("r_reduction"), inp.get("r_loss"),
                      inp.get("r_policy"), inp.get("r_other"))
    raw = sp + es + mr + sf + inst + perf + liq + sec + risk
    if inp.get("stock_type") == "cycle":
        raw += score_cycle_extra(inp.get("ind_clear", 0),
                                 inp.get("val_pct", 0),
                                 inp.get("price_rec", 0))
    raw = bottom_reversal(raw, inp.get("drawdown", 0.0),
                          inp.get("ind_loss", False), inp.get("pb_pct", 1.0))
    total = _clamp(raw, 0, 100)
    att, action, pos, stop = advise(total)
    grade, gkind, gdesc = grade_of(total)
    return {
        "total": round(total, 1),
        "grade": grade,
        "grade_kind": gkind,
        "grade_desc": gdesc,
        "bands": [{"lo": lo, "name": n, "kind": k} for lo, n, k, _d in GRADE_BANDS],
        "breakdown": {
            "题材持续性": round(sp, 1), "预期空间": round(es, 1),
            "市场认可度": round(mr, 1), "六因子": round(sf, 1),
            "机构持仓": round(inst, 1), "业绩": round(perf, 1),
            "流动性": round(liq, 1), "板块结构": round(sec, 1),
            "潜在利空": round(risk, 1),
        },
        "max": {
            "题材持续性": 25, "预期空间": 18, "市场认可度": 18, "六因子": 15,
            "机构持仓": 10, "业绩": 12, "流动性": 6, "板块结构": 8, "潜在利空": 0,
        },
        "perf_note": perf_note,
        "inst_pct": inp.get("inst_pct", 0.0),
        "attitude": att, "action": action, "position": pos, "stop": stop,
        "version": "V4.4",
    }


# 兼容旧调用名（main.py / autoscore.py 引用 score_v42）
def score_v42(inp):
    """默认走 V5.0 中长线新体系（惰性导入避免循环依赖）。"""
    from scorer_v50 import score_v50
    return score_v50(inp)


def score_v44_legacy(inp):
    """旧 V4.4 体系（保留备查，不再默认使用）。"""
    return score_v43(inp)
