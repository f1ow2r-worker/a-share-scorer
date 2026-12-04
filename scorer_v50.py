# -*- coding: utf-8 -*-
"""中长线评分 V5.0 ——「产业 + 基本面 + 护城河 + 估值 + 风险」四维框架（满分 100）

设计原则（2026-09-15 腾哥确认的新体系）：
  1. 投资「赛道贝塔 + 公司阿尔法」，不再用短线情绪（催化剂/发酵）给中长线打分
  2. 消除重复计分：原六因子（龙头/涨价/趋势）拆解并入 竞争格局 / 定价权 / 产业趋势
  3. 补齐中长线核心维度：盈利能力、现金流质量、财务安全、护城河、估值
  4. 有真实财务数据就用真实数据；拿不到就按「中性」计并在判定依据里明确标注「数据缺失」
"""
from scorer import score_cycle_extra

V50_MAX = {
    "产业趋势与景气度": 12,
    "竞争格局与天花板": 8,
    "盈利能力": 12,
    "业绩成长": 10,
    "现金流质量": 8,
    "财务安全": 5,
    "护城河与定价权": 15,
    "机构认可度": 8,
    "估值水平": 7,
    "流动性": 5,
    "治理与风险排查": 10,
}

# V5.0 档位（≥85 卓越，解决"优质公司被压分"问题）
GRADE_BANDS_V50 = [
    (85, "S 卓越", "good", "产业好+基本面强+护城河深+估值合理，可长期跟踪持有"),
    (75, "A 优秀", "good", "核心维度扎实，仅个别项略有瑕疵"),
    (65, "B 良好", "ok", "有亮点但存在明显短板，需要交叉验证"),
    (55, "C 一般", "mid", "多维度平庸，缺乏中长期持有逻辑"),
    (0,  "D 较差", "bad", "基本面或治理有硬伤，回避"),
]


def _grade_v50(total):
    for lo, name, kind, desc in GRADE_BANDS_V50:
        if total >= lo:
            return name, kind, desc
    lo, name, kind, desc = GRADE_BANDS_V50[-1]
    return name, kind, desc


def _advise_v50(total):
    if total >= 85:
        return "长期持有", "可作为中长期核心标的跟踪，重点关注估值是否透支", "可分批建仓（≤30%）", "-15%"
    if total >= 75:
        return "逢调整配置", "核心逻辑成立，等待回调或催化落地再动手", "试探建仓（≤15%）", "-12%"
    if total >= 65:
        return "跟踪观察", "有亮点也有短板，先观察基本面能否补上短板", "暂不建仓，只跟踪", "-10%"
    if total >= 55:
        return "谨慎观望", "多维度平庸，缺乏中长期持有逻辑", "不参与", "-8%"
    return "回避", "基本面或治理存在硬伤", "不参与", "-"


def _p(inp):
    """参数读取：优先 v50 子字典，其次顶层同名键（兼容旧接口）。"""
    p = dict(inp.get("v50") or {})
    for k, v in inp.items():
        if k != "v50":
            p.setdefault(k, v)
    return p


def _band(v, table, default_idx=None):
    """按 (下限, 分数) 表打分，v >= 下限即命中（表须按分数从高到低、下限从高到低）。"""
    if v is None:
        return None
    for lo, sc, in table:
        if v >= lo:
            return sc
    return 0


def _enum(v, mapping, default=None):
    if v is None:
        return None
    return mapping.get(str(v), default)


def score_v50(inp):
    """V5.0 中长线评分。输入：真实财务/AI 填参/人工填写的 V5.0 字段字典。"""
    p = _p(inp)
    missing = []

    def num(key):
        v = p.get(key)
        try:
            return None if v is None or v == "" else float(v)
        except (TypeError, ValueError):
            return None

    def track(key):
        if p.get(key) in (None, "", []):
            missing.append(key)

    # ---------- 一、产业赛道（20）----------
    life = _enum(p.get("ind_life"), {"growth": 5, "mature": 3, "early": 2, "decline": 0})
    grow = _band(num("ind_growth"), [(20, 4), (10, 3), (5, 2), (0, 1), (-1e9, 0)])
    pol = _enum(p.get("policy"), {"support": 3, "neutral": 1, "restrict": 0})
    track("ind_life"); track("ind_growth"); track("policy")
    d1 = (life if life is not None else 3) + (grow if grow is not None else 2) + (pol if pol is not None else 1.5)

    # ---------- 二、竞争格局与天花板（8）----------
    mkt = _enum(p.get("market_size"), {"trillion": 3, "hundred_b": 2, "ten_b": 1, "shrinking": 0})
    comp = _enum(p.get("comp_pattern"), {"monopoly": 3, "duopoly": 2.5,
                                        "competitive_leader": 2, "competitive_none": 1})
    share = _enum(p.get("share_rank"), {"first_over20": 2, "top3": 1.5, "top10": 1, "other": 0.5})
    track("market_size"); track("comp_pattern"); track("share_rank")
    d2 = (mkt if mkt is not None else 2) + (comp if comp is not None else 1.5) + (share if share is not None else 1)

    # ---------- 三、盈利能力（12）----------
    roe5 = _band(num("roe5"), [(20, 5), (15, 4), (10, 3), (5, 1.5), (-1e9, 0)])
    gross3 = _band(num("gross3"), [(50, 4), (30, 3), (20, 2), (10, 1), (-1e9, 0)])
    net3 = _band(num("net3"), [(20, 3), (10, 2), (5, 1), (-1e9, 0)])
    track("roe5"); track("gross3"); track("net3")
    d3 = (roe5 if roe5 is not None else 2.5) + (gross3 if gross3 is not None else 2.5) + (net3 if net3 is not None else 1.5)

    # ---------- 四、业绩成长（10）----------
    pcagr = _band(num("profit_cagr3"), [(30, 4), (20, 3.5), (10, 3), (0, 1.5), (-1e9, 0)])
    rcagr = _band(num("rev_cagr3"), [(25, 3), (15, 2.5), (5, 2), (0, 1), (-1e9, 0)])
    cons = _enum(p.get("growth_consistency"), {"accel": 3, "steady": 2, "volatile_up": 1, "alternating": 0})
    track("profit_cagr3"); track("rev_cagr3"); track("growth_consistency")
    d4 = (pcagr if pcagr is not None else 2) + (rcagr if rcagr is not None else 2) + (cons if cons is not None else 1.5)

    # ---------- 五、现金流质量（8）----------
    ocf = _band(num("ocf_ratio"), [(1.0, 5), (0.8, 4), (0.5, 2), (0.3, 1), (-1e9, 0)])
    fcf = _enum(p.get("fcf_trend"), {"pos_growth": 3, "pos_flat": 2, "mixed_pos": 1, "negative": 0})
    track("ocf_ratio"); track("fcf_trend")
    d5 = (ocf if ocf is not None else 2.5) + (fcf if fcf is not None else 2)

    # ---------- 六、财务安全（5）----------
    debt = _band(num("debt_ratio"), [(70, 0), (60, 0.5), (40, 1.5), (-1e9, 2)])
    idebt = _band(num("int_debt_ratio"), [(40, 0), (20, 1), (-1e9, 2)])
    cover = _band(num("cash_cover"), [(2, 1), (1, 0.5), (-1e9, 0)])
    track("debt_ratio"); track("int_debt_ratio"); track("cash_cover")
    d6 = (debt if debt is not None else 1.5) + (idebt if idebt is not None else 1) + (cover if cover is not None else 0.5)

    # ---------- 七、护城河与定价权（15）----------
    stab = _enum(p.get("margin_stability"), {"stable_up": 5, "slight": 4, "mid": 2.5, "volatile_down": 1})
    moat = _enum(p.get("moat_type"), {"brand_license": 6, "tech": 5, "network": 5,
                                      "cost": 4, "channel": 3, "none": 1})
    price = _enum(p.get("pricing_power"), {"raise": 4, "pass_through": 3, "squeezed": 1, "none": 0})
    track("margin_stability"); track("moat_type"); track("pricing_power")
    d7 = (stab if stab is not None else 3) + (moat if moat is not None else 3) + (price if price is not None else 2)

    # ---------- 八、机构认可度（8）----------
    inst = _band(num("inst_hold"), [(15, 4), (10, 3), (5, 2), (1, 1), (-1e9, 0.5)])
    brok = _band(num("broker_cov"), [(20, 2), (10, 1.5), (5, 1), (-1e9, 0.5)])
    res = _band(num("research_cnt"), [(10, 2), (5, 1.5), (1, 1), (-1e9, 0)])
    track("inst_hold"); track("broker_cov"); track("research_cnt")
    d8 = (inst if inst is not None else 2) + (brok if brok is not None else 1.5) + (res if res is not None else 1)

    # ---------- 九、估值水平（7）----------
    pe = _band(num("pe_pct"), [(70, 0), (50, 1), (30, 2), (-1e9, 3)])
    peg = _band(num("peg"), [(1.5, 0), (1.2, 1), (0.8, 1.5), (-1e9, 2)])
    vsi = _enum(p.get("vs_industry"), {"below_div2": 2, "below": 1.5, "inline": 1, "above": 0})
    track("pe_pct"); track("peg"); track("vs_industry")
    d9 = (pe if pe is not None else 2) + (peg if peg is not None else 1.5) + (vsi if vsi is not None else 1)

    # ---------- 十、流动性（5）----------
    amt = num("avg_amt") or (float(p.get("avg_turn") or 0) or None)
    cap = num("float_cap")
    amt_s = _band(amt, [(10, 3), (5, 2.5), (1, 2), (0.5, 1), (-1e9, 0)])
    cap_s = _band(cap, [(500, 2), (100, 1.5), (50, 1), (-1e9, 0.5)])
    if amt_s is None:
        missing.append("avg_amt")
    if cap_s is None:
        missing.append("float_cap")
    d10 = (amt_s if amt_s is not None else 1.5) + (cap_s if cap_s is not None else 1)

    # ---------- 十一、治理与风险排查（10，满分10 扣完为止）----------
    def risk_item(key, table, default):
        v = _band(num(key), table)
        if v is None:
            missing.append(key)
            return default, True
        return v, False

    gw, gw_m = risk_item("goodwill_ratio", [(30, 0), (10, 1), (-1e9, 2)], 1.2)
    pl, pl_m = risk_item("pledge_ratio", [(60, 0), (30, 1), (-1e9, 2)], 1.2)
    hr = _enum(p.get("hold_reduce"), {"none": 2, "small": 1, "large": 0})
    au = _enum(p.get("audit"), {"standard": 2, "emphasis": 1, "other": 0})
    rg = _enum(p.get("reg_penalty"), {"none": 2, "warning": 1, "investigation": 0})
    for k in ("hold_reduce", "audit", "reg_penalty"):
        track(k)
    d11 = ((hr if hr is not None else 1.5) + (au if au is not None else 1.5) + (rg if rg is not None else 1.5)
           + gw + pl)

    raw = d1 + d2 + d3 + d4 + d5 + d6 + d7 + d8 + d9 + d10 + d11

    # ---------- 周期股位置附加（+10，可破 100）----------
    cycle_bonus = 0
    if p.get("stock_type") == "cycle":
        try:
            cycle_bonus = score_cycle_extra(p.get("ind_clear", 0), p.get("val_pct", 0), p.get("price_rec", 0))
        except Exception:
            cycle_bonus = 0
    total = max(0.0, min(100.0, raw + cycle_bonus))
    grade, gkind, gdesc = _grade_v50(total)
    att, action, pos, stop = _advise_v50(total)

    bd = {"产业趋势与景气度": d1, "竞争格局与天花板": d2, "盈利能力": d3, "业绩成长": d4,
          "现金流质量": d5, "财务安全": d6, "护城河与定价权": d7, "机构认可度": d8,
          "估值水平": d9, "流动性": d10, "治理与风险排查": d11}
    if cycle_bonus:
        bd["周期位置附加"] = cycle_bonus

    # ---------- 判定依据（人话解释每一维为什么得这个分）----------
    def r2(x):
        return round(x, 1)

    reasons = {
        "产业趋势与景气度":
            f"行业处于{ {'growth':'成长期','mature':'成熟期','early':'初创期','decline':'衰退期'}.get(p.get('ind_life'), '未判定') }"
            f"，近3年复合增速{'—' if num('ind_growth') is None else str(num('ind_growth')) + '%'}"
            f"，政策{'顺风/中性/收紧' if pol is None else {'support':'顺风','neutral':'中性','restrict':'收紧'}.get(p.get('policy'),'中性')}"
            f" → {r2(d1)}/12",
        "竞争格局与天花板":
            f"市场空间 {'—' if mkt is None else {'trillion':'万亿级','hundred_b':'千亿级','ten_b':'百亿级','shrinking':'存量萎缩'}.get(p.get('market_size'),'—')}"
            f"，格局 {'—' if comp is None else {'monopoly':'寡头垄断','duopoly':'双寡头','competitive_leader':'竞争激烈但公司为龙头','competitive_none':'充分竞争无龙头'}.get(p.get('comp_pattern'),'—')}"
            f"，市占率 {'—' if share is None else {'first_over20':'行业第一且>20%','top3':'行业前三','top10':'行业前十','other':'其他'}.get(p.get('share_rank'),'—')}"
            f" → {r2(d2)}/8",
        "盈利能力":
            f"近5年ROE均值 {'—' if num('roe5') is None else str(num('roe5')) + '%'}"
            f"，近3年毛利率均值 {'—' if num('gross3') is None else str(num('gross3')) + '%'}"
            f"，净利率均值 {'—' if num('net3') is None else str(num('net3')) + '%'}"
            f" → {r2(d3)}/12",
        "业绩成长":
            f"扣非净利3年CAGR {'—' if num('profit_cagr3') is None else str(num('profit_cagr3')) + '%'}"
            f"，营收3年CAGR {'—' if num('rev_cagr3') is None else str(num('rev_cagr3')) + '%'}"
            f"，趋势 {'—' if cons is None else {'accel':'连续加速','steady':'平稳增长','volatile_up':'波动向上','alternating':'正负交替'}.get(p.get('growth_consistency'),'—')}"
            f" → {r2(d4)}/10",
        "现金流质量":
            f"经营现金流/净利润 {'—' if num('ocf_ratio') is None else str(num('ocf_ratio'))}"
            f"，自由现金流 {'—' if fcf is None else {'pos_growth':'连续为正且增长','pos_flat':'连续为正但平稳','mixed_pos':'有正有负整体为正','negative':'持续为负'}.get(p.get('fcf_trend'),'—')}"
            f" → {r2(d5)}/8",
        "财务安全":
            f"资产负债率 {'—' if num('debt_ratio') is None else str(num('debt_ratio')) + '%'}"
            f"，有息负债率 {'—' if num('int_debt_ratio') is None else str(num('int_debt_ratio')) + '%'}"
            f"，货币资金/短期有息负债 {'—' if num('cash_cover') is None else str(num('cash_cover'))}"
            f" → {r2(d6)}/5",
        "护城河与定价权":
            f"毛利率{'稳定' if num('margin_stability') is None else {'stable_up':'稳定且稳中有升','slight':'小幅波动','mid':'中等波动','volatile_down':'波动大或持续下滑'}.get(p.get('margin_stability'),'—')}"
            f"，壁垒 {'—' if moat is None else {'brand_license':'品牌/行政牌照','tech':'技术专利','network':'网络效应','cost':'成本优势','channel':'渠道壁垒','none':'无明显壁垒'}.get(p.get('moat_type'),'—')}"
            f"，提价能力 {'—' if price is None else {'raise':'能主动提价','pass_through':'能传导成本','squeezed':'两头受挤','none':'无定价权'}.get(p.get('pricing_power'),'—')}"
            f" → {r2(d7)}/15",
        "机构认可度":
            f"机构持仓占比 {'—' if num('inst_hold') is None else str(num('inst_hold')) + '%'}"
            f"，券商覆盖 {'—' if num('broker_cov') is None else str(int(num('broker_cov'))) + '家'}"
            f"，近3月调研 {'—' if num('research_cnt') is None else str(int(num('research_cnt'))) + '次'}"
            f" → {r2(d8)}/8",
        "估值水平":
            f"PE历史分位 {'—' if num('pe_pct') is None else str(num('pe_pct')) + '%'}"
            f"，PEG {'—' if num('peg') is None else str(num('peg'))}"
            f"，相对行业估值 {'—' if vsi is None else {'below_div2':'低于行业且股息率>2%','below':'低于行业','inline':'与行业持平','above':'高于行业'}.get(p.get('vs_industry'),'—')}"
            f" → {r2(d9)}/7",
        "流动性":
            f"日均成交额 {'—' if amt is None else str(amt) + '亿'}，流通市值 {'—' if cap is None else str(cap) + '亿'}"
            f" → {r2(d10)}/5",
        "治理与风险排查":
            f"商誉/净资产 {'—' if num('goodwill_ratio') is None else str(num('goodwill_ratio')) + '%'}"
            f"，质押率 {'—' if num('pledge_ratio') is None else str(num('pledge_ratio')) + '%'}"
            f"，减持 {'—' if hr is None else {'none':'无减持','small':'小额减持','large':'大额减持'}.get(p.get('hold_reduce'),'—')}"
            f"，审计 {'—' if au is None else {'standard':'标准无保留','emphasis':'带强调事项','other':'其他'}.get(p.get('audit'),'—')}"
            f"，监管 {'—' if rg is None else {'none':'无','warning':'警示函','investigation':'立案/处罚'}.get(p.get('reg_penalty'),'—')}"
            f" → {r2(d11)}/10",
    }

    return {
        "total": round(total, 1),
        "grade": grade,
        "grade_kind": gkind,
        "grade_desc": gdesc,
        "breakdown": {k: round(v, 1) for k, v in bd.items()},
        "max": dict(V50_MAX),
        "reasons": reasons,
        "missing": sorted(set(missing)),
        "cycle_bonus": round(cycle_bonus, 1),
        "attitude": att, "action": action, "position": pos, "stop": stop,
        "version": "V5.0",
    }
