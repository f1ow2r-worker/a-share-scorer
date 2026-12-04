"""腾哥短线评分 V1.4 —— 主动性/带动性驱动，三态 + 板块位置 + 动态窗口

演进：
  V1.1  只对「今天封住涨停」的票有效 → 非涨停票被误评成垃圾
  V1.2  引入三态（封住/炸板/未涨停），按状态切换测量口径
  V1.3  腾哥 2026-09-14 口径：把「板块位置」正式纳入，并给持续性加动态窗口

V1.3 权重（腾哥定案：A20/B20/C22/D10/E20/F8 = 100）
  维度                        满分  构成
  ─────────────────────────┼────┼──────────────────────────────────────
  A 主动性·今天先动+同向联动   20   A1 今天先动 14  +  A2 同向联动 6
  B 资金强度                  20   B1 封单/量比 10 +  B2 板块跟随 10
  C 持续性                    22   C1 涨停高度/次数/强势天数 10 + C2 本轮涨幅 10
  D 稳固度                    10   按状态（封板质量 / 承接 / 收盘位置）
  E 带动性·板块内排名          20   它在板块里是不是涨得最多
  F 量能·换手率                8   适中偏高最佳
  ─────────────────────────┴────┴──────────────────────────────────────

三个核心新增（都是腾哥本轮的要求）：
  ① 同向联动（A2）：长飞拉8%、永鼎拉6% → 两个都加分，说明资金在做这个板块而非孤票。
     用「同板块涨幅≥5%的家数」衡量。
  ② 板块跟随（B2）：「它涨，板块也跟着涨」才算资金真在做 → 用板块当日涨幅衡量。
  ③ 板块内排名（E）：带动性 = 它在板块里涨得最多。**按板制归一**后再排名——
     创业板 20% 制打 0.75 折、北交所 30% 制打 0.6 折，避免 20% 制天然占优
     （腾哥原话：「把这个 20 稍微的减一点…但也不能 double」）。
  ④ 动态窗口（C2）：板块刚启动看短线，已涨十几天就拉长看。
     窗口 = 距近20日低点的天数（5/10/20 自适应），涨幅按「从底部起来多少」算。

V1.4 变更（2026-09-15）：
  ① 炸板折扣参数化：zhaban_discount 可随输入传入（默认 0.7），
     且 20% 板制（创业板/科创板/北交所）炸板更凶，自动再加 0.85 折扣。
  ② 数据缺失不再当"弱"处理：无今日涨幅/无封单/无本轮涨幅等场景统一改判
     「中性偏低」（约满分 30%~40%），避免"数据没取到"把好票错杀成垃圾。
  ③ F 量能维度内部拆分：换手率 5 分 + 量比 3 分（总权重 8 分不变），
     放量但换手温和（健康的资金进场）也能拿到合理分。
"""


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


# ---------- 内部：首封时间分档（0~14，V1.3 因 A2 分走 6 分而下调满分）----------
def _seal_time_score14(fbt):
    if fbt is None:
        return 0, "无封板时间"
    hh = fbt // 10000
    mm = (fbt // 100) % 100
    t = hh * 60 + mm
    if t <= 9 * 60 + 30:
        return 14, f"{hh:02d}:{mm:02d} 一字/开盘板（最强）"
    if t <= 9 * 60 + 45:
        return 12, f"{hh:02d}:{mm:02d} 早盘快速封板"
    if t <= 10 * 60 + 30:
        return 10, f"{hh:02d}:{mm:02d} 上午封板"
    if t <= 11 * 60 + 30:
        return 7, f"{hh:02d}:{mm:02d} 午前封板"
    if t <= 14 * 60:
        return 4, f"{hh:02d}:{mm:02d} 午后封板"
    return 2, f"{hh:02d}:{mm:02d} 尾盘偷袭板（弱）"


# ---------- 内部：炸板票承接系数 ----------
# 待回测校准（腾哥要求用历史数据量化）。当前 0.7 为经验值。
# V1.4：可配置——评分入参 zhaban_discount 可覆盖；20% 板制自动再打折。
ZHABAN_DISCOUNT = 0.7
WIDE_BOARD_EXTRA = 0.85     # 20% 板制（创业板/科创/北交所）炸板追加折扣


def _hold_factor(zdp):
    """炸板票摸了板之后守住了多少 —— 用最终涨幅衡量。
    教训：南宁百货首封09:30一字板、量比巨大，但收盘 -1.90%。不看收盘会误评「合格」。
    放量下跌是出货，不是资金强度。"""
    if zdp is None:
        return 0.6
    if zdp >= 5:
        return 1.0
    if zdp >= 2:
        return 0.9
    if zdp >= 0:
        return 0.75
    if zdp >= -3:
        return 0.5
    return 0.3


# ---------- A1 主动性·今天先动（14 分）----------
def score_initiative_today(state, fbt=None, zdp=None, limit_pct=10.0, discount=None):
    """封住：首封时间。炸板：首封时间×折扣×承接。未涨停：今日涨幅÷涨停幅度。"""
    if state == "sealed":
        return _seal_time_score14(fbt)
    if state == "zhaban":
        s, r = _seal_time_score14(fbt)
        k = _hold_factor(zdp)
        d = ZHABAN_DISCOUNT if discount is None else discount
        v = round(s * d * k, 1)
        return v, f"{r} → 摸过板已炸开，收盘 {zdp:+.2f}%（×{d:.2f} × 承接 {k}）"
    if zdp is None:
        return 3, "无今日涨幅数据（按中性偏低，不判死刑）"
    ratio = (zdp / limit_pct) if limit_pct else 0
    if ratio >= 0.9:
        return 13, f"今日+{zdp:.2f}%（{limit_pct:.0f}% 制下已近涨停）"
    if ratio >= 0.7:
        return 11, f"今日+{zdp:.2f}%（强势但未封板）"
    if ratio >= 0.5:
        return 8.5, f"今日+{zdp:.2f}%（中等强度）"
    if ratio >= 0.3:
        return 5.5, f"今日+{zdp:.2f}%（偏弱）"
    if ratio >= 0.1:
        return 2.5, f"今日+{zdp:.2f}%（无明显主动性）"
    return 0.5, f"今日{zdp:.2f}%（走弱，无主动性）"


# ---------- A2 同向联动（6 分）----------
def score_linkage(linkage):
    """同板块涨幅≥5%的家数 —— 板块里不止它一个在动，说明资金在做这个方向。
    腾哥原话：长飞拉8%、永鼎拉6%，两个都要加分（不是孤票异动）。"""
    n = linkage or 0
    if n >= 6:
        return 6, f"同板块 {n} 家涨超5%（资金成建制在做这个方向）"
    if n >= 4:
        return 5, f"同板块 {n} 家涨超5%（明显联动）"
    if n >= 2:
        return 3.5, f"同板块 {n} 家涨超5%（有联动）"
    if n >= 1:
        return 2, f"同板块 {n} 家涨超5%（弱联动）"
    return 0.5, "板块内无其他大涨票（孤票异动）"


# ---------- B1 资金强度（10 分）----------
def score_capital_intensity(state, fund=None, ltsz=None, vol_ratio=None, zdp=None):
    """封住：封单额÷流通市值（相对锁仓强度）。炸板/未涨停：量比（放量程度）。
    炸板票再乘承接系数。V1.3：满分由 25 降到 10（腾哥认为该维度过重）。"""
    if state == "sealed":
        if not fund or not ltsz:
            return 2.5, "无封单/流通数据（按中性偏低）"
        ratio = fund / ltsz * 100
        for thr, v in ((30, 10), (25, 9.6), (20, 9.2), (15, 8.4), (12, 7.6),
                       (10, 7.2), (7, 6), (5, 4.8), (3, 3.6), (1.5, 2.4), (0.8, 1.2)):
            if ratio >= thr:
                return v, f"封单额÷流通市值 {ratio:.1f}%（锁仓强度）"
        return 0.4, f"封单额÷流通市值 {ratio:.1f}%（极弱，随时炸板）"
    if vol_ratio is None:
        return 2, "无量比数据（按中性偏低）"
    for thr, v in ((3.0, 10), (2.5, 8.8), (2.0, 7.2), (1.5, 5.6), (1.2, 4), (0.8, 2.4)):
        if vol_ratio >= thr:
            base, desc = v, f"量比 {vol_ratio:.2f}（放量程度）"
            break
    else:
        base, desc = 1.2, f"量比 {vol_ratio:.2f}（缩量，资金不活跃）"
    if state == "zhaban":
        k = _hold_factor(zdp)
        return round(base * k, 1), f"{desc} → 炸板当天收盘 {zdp:+.2f}%（×承接 {k}）"
    return base, desc


# ---------- B2 板块跟随（10 分）----------
def score_board_follow(board_chg):
    """「它涨，板块也跟着涨」才算资金真在做 —— 用板块当日涨幅衡量。
    如果板块没跟，说明是它自己的事（或板块整体在退潮）。"""
    if board_chg is None:
        return 3, "无板块涨幅数据（按中性）"
    for thr, v in ((5, 10), (3, 9), (2, 7.5), (1, 6), (0.5, 4.5), (0, 3), (-1, 2)):
        if board_chg >= thr:
            return v, f"所属板块当日 {board_chg:+.2f}%（板块同步走强）"
    return 1, f"所属板块当日 {board_chg:+.2f}%（板块在退潮，它独木难支）"


# ---------- C1 强度：涨停高度 / 次数 / 强势天数（10 分）----------
def score_limit_strength(lbc=None, ct=None, strong_days=0):
    """有连板 → 看高度；否则看近几日涨停次数；**从未涨停但持续强势的也要给分**。
    腾哥口径：像长飞光纤这种连日大涨却从不封板的票，已经算板块小龙头，
    只用「涨停次数」衡量会把它错杀成 1 分 → 增加「强势天数（单日≥5%）」通道。"""
    if lbc and lbc >= 2:
        for thr, v in ((6, 10), (5, 9), (4, 8), (3, 7)):
            if lbc >= thr:
                return v, f"{lbc} 连板（高度）"
        return 5.5, f"{lbc} 连板"
    c = ct or 0
    if lbc == 1 and c < 1:
        c = 1                      # 首板数据缺失也要保底，否则会被错杀成 1 分
    if c >= 5:
        return 9, f"近几日 {c} 次涨停（高频）"
    if c >= 4:
        return 8, f"近几日 {c} 次涨停（持续性强）"
    if c >= 3:
        return 7, f"近几日 {c} 次涨停"
    if c >= 2:
        return 5.5, f"近几日 {c} 次涨停"
    if c >= 1:
        return 3.5, "近期仅 1 次涨停（首板）"
    sd = strong_days or 0
    if sd >= 4:
        return 7, f"无涨停但本轮 {sd} 天涨超5%（持续强势，非封板型）"
    if sd >= 3:
        return 6, f"无涨停但本轮 {sd} 天涨超5%（持续走强）"
    if sd >= 2:
        return 4.5, f"无涨停但本轮 {sd} 天涨超5%"
    if sd >= 1:
        return 3, f"无涨停，本轮 {sd} 天涨超5%"
    return 1, "无涨停也无强势日（无持续性证据）"


# ---------- C2 本轮涨幅（12 分，动态窗口）----------
def score_trend_gain(trend_gain, trend_days=5, norm_factor=1.0):
    """本轮行情从底部起来的涨幅 —— 窗口自适应（5/10/20 日），涨得多分越高。
    腾哥口径：5日涨40%这种票分数不该低，它已经是板块小龙头 → 档位整体调慷慨。
    norm_factor：板制归一（创业板20%制 ×0.75、北交所 ×0.6），避免 20% 制天然占优。"""
    if trend_gain is None:
        return 4, "无本轮涨幅数据（按中性偏低）"
    g = trend_gain * (norm_factor or 1.0)
    for thr, v in ((100, 12), (60, 11), (40, 10), (25, 8.5), (15, 6.5), (5, 4), (0, 2)):
        if g >= thr:
            return v, f"本轮（{trend_days}日）涨 {trend_gain:.1f}%" + (
                f"，板制归一后 {g:.1f}%" if abs(g - trend_gain) > 0.01 else "")
    return 0.5, f"本轮（{trend_days}日）涨 {trend_gain:.1f}%（未走出趋势）"


# ---------- D 稳固度（10 分）----------
def score_solidity(state, zbc=None, close_vs_high=None, zdp=None):
    if state == "sealed":
        if zbc is None:
            return 5, "无炸板数据（默认中性）"
        for thr, v in ((0, 10), (1, 7), (2, 4)):
            if zbc == thr:
                return v, ("全天 0 次炸板（封板极稳）" if thr == 0 else f"炸板 {zbc} 次")
        return 2, f"炸板 {zbc} 次（封板很弱）"
    if state == "zhaban":
        n = zbc if zbc is not None else 1
        v, d = (4, "炸板 1 次（曾封住，承接尚可）") if n <= 1 else (
            (2, f"炸板 {n} 次（反复开板，承接差）") if n <= 3 else (1, f"炸板 {n} 次（彻底失败）"))
        if zdp is not None and zdp < 0:
            v = max(0.5, round(v * 0.5, 1))
            d += f"；收盘{zdp:.2f}% 收绿"
        return v, d
    if close_vs_high is None:
        return 3, "无收盘位置数据"
    for thr, v in ((-0.5, 10), (-1.5, 8), (-3, 5), (-5, 3)):
        if close_vs_high >= thr:
            return v, f"收盘距当日最高 {close_vs_high:.2f}%"
    return 1, f"收盘距当日最高 {close_vs_high:.2f}%（冲高大幅回落）"


# ---------- E 带动性·板块内排名（20 分）----------
def score_board_rank(rank, total, board_name=""):
    """带动性 = 它在板块里是不是涨得最多的（按板制归一后排名）。"""
    if not rank or not total:
        return 6, "无板块排名数据（按中性偏低）"
    p = rank / total
    if rank == 1:
        return 20, f"板块内涨幅第 1（{board_name} {total} 只中的龙头）"
    for thr, v in ((0.02, 18), (0.05, 16), (0.10, 13), (0.20, 10), (0.35, 7), (0.50, 4)):
        if p <= thr:
            return v, f"板块内涨幅第 {rank}/{total}（前 {p*100:.0f}%）"
    return 2, f"板块内涨幅第 {rank}/{total}（中下游，无带动性）"


# ---------- F 量能：换手率(5) + 量比(3) = 8 分 ----------
def _turnover_part(hs):
    """换手率 0~5 分（V1.4：由原 0~8 折算，把 3 分让给量比）。"""
    if hs is None:
        return 1.5, "无换手数据"
    if hs < 3:
        return 1.5, f"换手 {hs:.2f}%（缩量，参与度低）"
    if hs < 8:
        return 3.0, f"换手 {hs:.2f}%（温和）"
    if hs <= 20:
        return 5.0, f"换手 {hs:.2f}%（活跃，最佳区间）"
    if hs <= 35:
        return 3.5, f"换手 {hs:.2f}%（偏高，分歧加大）"
    return 2.0, f"换手 {hs:.2f}%（过度换手，接盘压力大）"


def _volratio_part(vr):
    """量比 0~3 分（V1.4 新增）——放量但换手温和＝健康资金进场。"""
    if vr is None:
        return 1.5, "无量比数据"
    if vr >= 2.5:
        return 3.0, f"量比 {vr:.2f}（显著放量）"
    if vr >= 1.5:
        return 2.5, f"量比 {vr:.2f}（温和放量）"
    if vr >= 1.0:
        return 2.0, f"量比 {vr:.2f}（量能正常）"
    if vr >= 0.7:
        return 1.2, f"量比 {vr:.2f}（缩量）"
    return 0.6, f"量比 {vr:.2f}（明显缩量，资金不活跃）"


def score_turnover(hs, vol_ratio=None):
    a, da = _turnover_part(hs)
    b, db = _volratio_part(vol_ratio)
    return round(a + b, 1), f"{da}；{db}"


def advise_short(total):
    if total >= 80:
        return ("短线顶级", "主动性+带动性+资金三强共振，市场核心票", "可重点跟踪")
    if total >= 70:
        return ("短线优质", "主动性强，等分歧转一致或回踩确认", "重点观察")
    if total >= 58:
        return ("短线合格", "有主动性和资金，但强度一般，需板块配合", "轻仓试错")
    if total >= 45:
        return ("短线偏弱", "跟随为主，主动性不足，谨慎", "观望为主")
    return ("短线回避", "无主动性/带动性，纯跟风或已走弱", "不参与")


STATE_LABEL = {"sealed": "涨停封住", "zhaban": "涨停炸板", "normal": "未涨停"}


def score_short(inp):
    """输入（V1.3）：
      state          sealed / zhaban / normal
      fbt            首次封板时间 HHMMSS      —— sealed/zhaban
      fund, ltsz     封单额(元)、流通市值(元)   —— sealed
      lbc            连板数                   —— sealed
      zbc            炸板次数                 —— sealed/zhaban
      ct             近几日涨停次数             —— sealed/zhaban
      zdp            今日涨跌幅(%)
      hs             换手率(%)
      limit_pct      该板涨停幅度(%)
      vol_ratio      量比
      close_vs_high  收盘距当日最高(%)
      linkage        同板块涨幅≥5%的家数
      board_chg      所属板块当日涨幅(%)
      board_rank     板块内涨幅排名（1=第一，按板制归一后）
      board_total    板块成分股数
      board_name     板块名
      trend_days     本轮行情持续天数
      trend_gain     本轮从底部涨幅(%)
      norm_factor    板制归一系数
    输出：总分 + 明细 + 建议，满分 100。
    """
    state = inp.get("state") or "normal"
    if state not in STATE_LABEL:
        state = "normal"
    nf = inp.get("norm_factor") or 1.0
    # V1.4：炸板折扣参数化；20% 板制炸板更凶 → 自动追加折扣
    disc = inp.get("zhaban_discount")
    if disc is None:
        disc = ZHABAN_DISCOUNT * (WIDE_BOARD_EXTRA if (inp.get("limit_pct") or 10.0) > 10 else 1.0)

    segs = []
    a1, r1 = score_initiative_today(state, inp.get("fbt"), inp.get("zdp"),
                                    inp.get("limit_pct") or 10.0, disc)
    a2, r2 = score_linkage(inp.get("linkage"))
    segs.append(("A 主动性·今天先动", round(a1 + a2, 1), 20, f"{r1}；{r2}"))

    b1, rb1 = score_capital_intensity(state, inp.get("fund"), inp.get("ltsz"),
                                      inp.get("vol_ratio"), inp.get("zdp"))
    b2, rb2 = score_board_follow(inp.get("board_chg"))
    segs.append(("B 资金强度", round(b1 + b2, 1), 20, f"{rb1}；{rb2}"))

    c1, rc1 = score_limit_strength(inp.get("lbc"), inp.get("ct"), inp.get("strong_days"))
    c2, rc2 = score_trend_gain(inp.get("trend_gain"), inp.get("trend_days") or 5, nf)
    segs.append(("C 持续性", round(c1 + c2, 1), 22, f"{rc1}；{rc2}"))

    d, rd = score_solidity(state, inp.get("zbc"), inp.get("close_vs_high"), inp.get("zdp"))
    segs.append(("D 稳固度", d, 10, rd))

    e, re_ = score_board_rank(inp.get("board_rank"), inp.get("board_total"),
                              inp.get("board_name") or "")
    segs.append(("E 带动性·板块内排名", e, 20, re_))

    f, rf = score_turnover(inp.get("hs"), inp.get("vol_ratio"))
    segs.append(("F 量能·换手率+量比", f, 8, rf))

    raw = sum(s[1] for s in segs)
    total = _clamp(raw, 0, 100)
    att, action, pos = advise_short(total)
    return {
        "total": round(total, 1),
        "state": state, "state_label": STATE_LABEL[state],
        "breakdown": {n: v for n, v, _m, _r in segs},
        "max": {n: m for n, _v, m, _r in segs},
        "reasons": {n: r for n, _v, _m, r in segs},
        "attitude": att, "action": action, "position": pos,
        "mode": "short", "version": "V1.4",
    }
