"""腾哥量化因子评分 —— 100 分制横截面多因子模型（研究原型工程化）

来源：用户提供的「合法多因子研究原型」(legal_factor_prototype.py)，
按其四因子结构等比例换算为 100 分制：

  维度        满分   构成（百分位排名法，横截面）
  ─────────┼─────┼──────────────────────────────────────
  价值       30     市盈率 PE 分位 15（越低越好） + 市净率 PB 分位 15（越低越好）
  质量       25     净资产收益率 ROE 分位 12.5 + 营业收入同比增速分位 12.5
  动量       25     60 日涨幅分位（原模型为 126 日，受快照字段限制以 60 日代理）
  低波动     20     当日振幅分位反向（原模型为 60 日波动率，受快照字段限制以振幅代理）
  ─────────┴─────┴──────────────────────────────────────
  合计      100

设计要点：
  ① 横截面百分位：所有分数都是「它在这一天全市场 5000+ 只里排第几」，
     亏损股（PE/PB 为负）价值维度直接给 0 分位，避免负数排名失真。
  ② 快照当日缓存：全市场 56 页并行拉取（约 2~3 秒），当日只拉一次。
  ③ 数据来源：东方财富公开行情接口（与 autoscore 同源），无第三方依赖。
"""
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(_HERE, "quant_cache.json")
_MIN_VALID_ROWS = 1000   # 少于这个数视为「数据源不通」，不得写成当日成功快照

_LOCK = threading.Lock()

# 全市场（沪深京 A 股）
_MARKETS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
_FIELDS = "f12,f14,f9,f23,f37,f41,f46,f24,f7,f8,f20,f21,f100"
_PAGE_URL = ("https://push2delay.eastmoney.com/api/qt/clist/get"
             "?pn={pn}&pz=100&po=1&np=1&fltt=2&invt=2&fid=f3&fs=" + _MARKETS +
             "&fields=" + _FIELDS)


def _http_json(url, timeout=12):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Referer": "https://quote.eastmoney.com/",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def _num(v):
    """东财缺省值为 '-'；转 float，异常返回 None。"""
    try:
        if v in (None, "-", "", "—"):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


# 数据源整体不通时立刻止损：连续失败 6 页后，剩余页不再发请求。
# 否则 56 页 × 3 次重试 × 2 轮补拉会把出口 IP 打进黑名单（2026-11-13 实测教训）。
_DEAD_UNTIL = 0.0
_DEAD_LOCK = threading.Lock()
_FAIL_PAGES = [0]


def _em_dead():
    with _DEAD_LOCK:
        return _DEAD_UNTIL > time.time()


def _mark_page_fail():
    global _DEAD_UNTIL
    with _DEAD_LOCK:
        _FAIL_PAGES[0] += 1
        if _FAIL_PAGES[0] >= 2 and _DEAD_UNTIL <= time.time():
            _DEAD_UNTIL = time.time() + 600


def _reset_page_fail():
    with _DEAD_LOCK:
        _FAIL_PAGES[0] = 0


def _fetch_page(pn, tries=1):
    """拉取第 pn 页。失败返回 None（区别于空页）。整体不通时快速止损。"""
    if _em_dead():
        return None
    for i in range(tries):
        try:
            d = _http_json(_PAGE_URL.format(pn=pn))
            diff = (d.get("data") or {}).get("diff")
            if diff is not None:
                _reset_page_fail()
                return diff
        except Exception:
            pass
        time.sleep(0.2 * (i + 1))
    _mark_page_fail()
    return None


def _sina_rows():
    """只走新浪备源，失败返回空 dict（不抛、不重试）。"""
    try:
        import market_alt
        return market_alt.snapshot_rows() or {}
    except Exception:
        return {}


def _finish_snapshot(out, today, source, degraded, pref, note=""):
    """统一的收尾：样本不足绝不写盘、保留上一份可用快照并标 stale。"""
    meta = {"date": today, "total": len(out),
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": source, "degraded": degraded, "pref": pref}
    if note:
        meta["note"] = note
    if len(out) < _MIN_VALID_ROWS:
        meta.update({"ok": False, "stale": True,
                     "error": "行情仅取到 %d 只（数据源可能不通）。可在「行情数据源」里改选接口"
                              % len(out)})
        try:
            with open(CACHE_PATH, encoding="utf-8") as f:
                c = json.load(f)
            prev = c.get("rows") or {}
            if prev:
                pm = c.get("meta") or {}
                meta["date"] = pm.get("date") or c.get("date") or today
                meta["total"] = len(prev)
                meta["fetched_at"] = pm.get("fetched_at") or ""
                return prev, meta
        except Exception:
            pass
        return {}, meta
    meta["ok"] = True
    with _LOCK:
        try:
            with open(CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump({"date": today, "rows": out, "meta": meta}, f,
                          ensure_ascii=False)
        except Exception:
            pass
    return out, meta


def fetch_market_snapshot(force=False):
    """全市场因子快照（当日缓存）。

    ★ 2026-11-13 腾哥要求：数据源由用户选、失败绝不反复撞接口。
      · auto        → 东财；第一页就失败立刻止损，只切一次新浪
      · eastmoney   → 只走东财，不通直接提示改选，不跨源
      · sina        → 只走新浪，一次都不碰东财
      · tencent     → 腾讯无全市场榜单 → 走新浪并明确说明
      · 取消「补拉失败页」那一轮，每页只试 1 次
    """
    import source_pref
    pref = source_pref.get_pref()
    pk = source_pref.pick("market")
    today = datetime.now().strftime("%Y-%m-%d")

    if not force:
        with _LOCK:
            try:
                with open(CACHE_PATH, encoding="utf-8") as f:
                    c = json.load(f)
                # 缓存必须带同一 pref：否则用户切了源还在吃旧源的数据
                if (c.get("date") == today and c.get("rows")
                        and (c.get("meta") or {}).get("pref", "auto") == pref):
                    return c["rows"], c.get("meta", {})
            except Exception:
                pass

    # ① 手动指定新浪 / 腾讯 → 直接走新浪，完全不碰东财
    if pk["primary"] == "sina":
        return _finish_snapshot(_sina_rows(), today, "sina", True, pref, pk["note"])

    # ② 东财：第一页失败 = 整条链路不通，立刻止损，绝不拉剩余 56 页
    first = _fetch_page(1)
    if not first:
        _mark_page_fail(); _mark_page_fail()
        if pk["allow_fallback"]:
            return _finish_snapshot(
                _sina_rows(), today, "sina", True, pref,
                "东方财富第一页即取不到，已切新浪（仅尝试 1 次，未反复重试）")
        return _finish_snapshot(
            {}, today, "eastmoney", False, pref,
            "东方财富接口不通。请在「行情数据源」改选新浪，或切回自动模式；"
            "系统不会反复重试以免出口 IP 被封")

    try:
        d = _http_json(_PAGE_URL.format(pn=1))
        total = int((d.get("data") or {}).get("total") or 0)
    except Exception:
        total = len(first)
    pages = min(max(1, (total + 99) // 100), 60)
    rows = list(first)
    if pages > 1:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for part in ex.map(_fetch_page, range(2, pages + 1)):
                if part:
                    rows.extend(part)
    # 注意：这里**没有补拉失败页**（腾哥要求少尝试），缺页就由样本量校验兜底

    out = {}
    for r in rows:
        code = r.get("f12")
        if not code:
            continue
        out[code] = {
            "code": code, "name": r.get("f14") or "",
            "pe": _num(r.get("f9")), "pb": _num(r.get("f23")),
            "roe": _num(r.get("f37")),
            "rev_growth": _num(r.get("f41")),
            "profit_growth": _num(r.get("f46")),
            "mom60": _num(r.get("f24")),
            "amp": _num(r.get("f7")),
            "turn": _num(r.get("f8")),
            "cap": _num(r.get("f20")), "float_cap": _num(r.get("f21")),
            "industry": r.get("f100") or "",
        }
    if len(out) < _MIN_VALID_ROWS and pk["allow_fallback"]:
        return _finish_snapshot(_sina_rows(), today, "sina", True, pref,
                                "东财样本不足，已切新浪（ROE / 营收增速 / 60日动量按中性计）")
    return _finish_snapshot(out, today, "eastmoney", False, pref, pk["note"])


def _rank_pct(values, v, higher_is_better=True):
    """v 在 values 中的百分位（0~1）。None → 0.5（中性）。"""
    if v is None:
        return 0.5
    vals = [x for x in values if x is not None]
    if len(vals) < 20:
        return 0.5
    below = sum(1 for x in vals if x < v)
    equal = sum(1 for x in vals if x == v)
    p = (below + equal * 0.5) / len(vals)
    return p if higher_is_better else 1.0 - p


# 价值维度用的有效样本：PE/PB 必须为正（亏损/负资产不参与价值排名，直接 0 分位）
def _positive(vals):
    return [x for x in vals if x is not None and x > 0]


# ---------- 进程内快照缓存：按「数据源偏好」分桶，切换源互不污染 ----------
_MEM = {}             # pref -> {date, rows, meta}
_ORIG_FETCH = fetch_market_snapshot
_FAIL_UNTIL = {}      # pref -> 冷却截止时间戳


def fetch_market_snapshot(force=False):
    """当日缓存 + 失败冷却；不同数据源各自一份缓存。"""
    import source_pref
    pref = source_pref.get_pref()
    today = datetime.now().strftime("%Y-%m-%d")
    slot = _MEM.get(pref)
    if not force and slot and slot["date"] == today and slot["rows"]:
        return slot["rows"], slot["meta"]
    if not force and time.time() < _FAIL_UNTIL.get(pref, 0) and slot and slot["rows"]:
        return slot["rows"], slot["meta"]
    rows, meta = _ORIG_FETCH(force=force)
    meta["pref"] = pref
    if meta.get("ok") is False:
        _FAIL_UNTIL[pref] = time.time() + 60
        if rows:
            _MEM[pref] = {"date": meta.get("date"), "rows": rows, "meta": meta}
        return rows, meta
    if rows:
        _MEM[pref] = {"date": today, "rows": rows, "meta": meta}
    else:
        _MEM.pop(pref, None)
    return rows, meta


def invalidate():
    """用户切换源 / 点「重新取数」：清缓存与熔断，不主动发任何请求。"""
    global _MEM, _FAIL_UNTIL, _DEAD_UNTIL
    _MEM = {}
    _FAIL_UNTIL = {}
    with _DEAD_LOCK:
        _DEAD_UNTIL = 0.0
        _FAIL_PAGES[0] = 0
    try:
        os.remove(CACHE_PATH)
    except OSError:
        pass


def scores_for(codes):
    """批量取多只票的量化分（快照只读一次）。返回 {code6: {total, grade, pct}}。"""
    out = {}
    codes6 = []
    for c in (codes or []):
        c6 = str(c or "")[-6:]
        if len(c6) == 6 and c6.isdigit():
            codes6.append(c6)
    if not codes6:
        return out
    try:
        fetch_market_snapshot()          # 预热，避免多线程重复读盘
    except Exception:
        return out
    for c6 in codes6:
        try:
            r = quant_score(c6)
            if r.get("ok"):
                out[c6] = {"total": r.get("total"), "grade": r.get("grade"),
                           "pct": r.get("pct"), "industry": r.get("industry")}
        except Exception:
            pass
    return out


def quant_score(code, force_refresh=False):
    """对单只股票做 100 分制量化评分。code 为 6 位代码（可带 sh/sz 前缀）。"""
    c = (code or "").lower().replace("sh", "").replace("sz", "").replace("bj", "").strip()
    rows, meta = fetch_market_snapshot(force=force_refresh)
    me = rows.get(c)
    if not me:
        return {"ok": False, "msg": f"未在 A 股快照中找到代码 {code}（请用 6 位代码）"}

    all_pe = [x["pe"] for x in rows.values()]
    all_pb = [x["pb"] for x in rows.values()]
    all_roe = [x["roe"] for x in rows.values()]
    all_rev = [x["rev_growth"] for x in rows.values()]
    all_mom = [x["mom60"] for x in rows.values()]
    all_amp = [x["amp"] for x in rows.values()]

    pos_pe, pos_pb = _positive(all_pe), _positive(all_pb)

    # 价值（30）：PE 15 + PB 15，越低越好；亏损股该项 0 分位
    pe_p = _rank_pct(pos_pe, me["pe"] if (me["pe"] or 0) > 0 else None) if (me["pe"] or 0) > 0 else 0.0
    pb_p = _rank_pct(pos_pb, me["pb"] if (me["pb"] or 0) > 0 else None) if (me["pb"] or 0) > 0 else 0.0
    value = round((pe_p * 15 + pb_p * 15), 1)

    # 质量（25）：ROE 12.5 + 营收增速 12.5
    roe_p = _rank_pct(all_roe, me["roe"])
    rev_p = _rank_pct(all_rev, me["rev_growth"])
    quality = round(roe_p * 12.5 + rev_p * 12.5, 1)

    # 动量（25）：60 日涨幅
    mom_p = _rank_pct(all_mom, me["mom60"])
    momentum = round(mom_p * 25, 1)

    # 低波动（20）：当日振幅反向（越低越好）
    amp_p = _rank_pct(all_amp, me["amp"], higher_is_better=False)
    low_vol = round(amp_p * 20, 1)

    total = round(value + quality + momentum + low_vol, 1)
    if total >= 80:
        grade, att = "优秀", "多因子全面占优，可作为组合底仓候选"
    elif total >= 65:
        grade, att = "良好", "多数因子占优，可跟踪"
    elif total >= 50:
        grade, att = "一般", "因子表现中游，缺乏突出优势"
    else:
        grade, att = "较差", "多因子全面偏弱，暂不参与"

    return {
        "ok": True, "code": me["code"], "name": me["name"], "industry": me["industry"],
        "total": total, "grade": grade, "advice": att,
        "breakdown": {"价值": value, "质量": quality, "动量": momentum, "低波动": low_vol},
        "max": {"价值": 30, "质量": 25, "动量": 25, "低波动": 20},
        "pct": {  # 各因子原始百分位（0~100）
            "PE": round(pe_p * 100, 1), "PB": round(pb_p * 100, 1),
            "ROE": round(roe_p * 100, 1), "营收增速": round(rev_p * 100, 1),
            "60日动量": round(mom_p * 100, 1), "低波动": round(amp_p * 100, 1),
        },
        "raw": {"pe": me["pe"], "pb": me["pb"], "roe": me["roe"],
                "rev_growth": me["rev_growth"], "profit_growth": me["profit_growth"],
                "mom60": me["mom60"], "amp": me["amp"], "turn": me["turn"],
                "float_cap_yi": round((me["float_cap"] or 0) / 1e8, 1)},
        "market": {"n": meta.get("total"), "date": meta.get("date")},
        "version": "Q1.0",
    }


def snapshot_meta(force=False):
    _, meta = fetch_market_snapshot(force=force)
    return meta


if __name__ == "__main__":
    import sys
    t0 = time.time()
    r = quant_score(sys.argv[1] if len(sys.argv) > 1 else "600519")
    print(json.dumps(r, ensure_ascii=False, indent=2))
    print(f"耗时 {time.time() - t0:.1f}s")
