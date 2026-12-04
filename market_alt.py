"""备用全市场行情源（新浪）—— 东财 push2 系列整体不可用时自动接管。

背景（2026-11-13）：发布沙箱里 eastmoney 的 push2 / push2delay / push2his
全系列被拒（RemoteDisconnected），而新浪 Market_Center 接口 HTTPS/HTTP 均可用，
且按涨幅排序的结果与东财完全一致（同为 2026-11-12 收盘数据）。

用途：
  · top_gainers()    → autoscore 的「当日涨幅榜 / 市场热度排行」
  · snapshot_rows()  → quant 的全市场因子快照

字段差异（相对东财 clist）：
  新浪有：PE(per)、PB(pb)、涨跌幅、最高/最低/昨收(可算振幅)、换手率、市值、成交额
  新浪无：ROE、营收增速、60 日涨幅 → 填 None
  quant._rank_pct 对 None 返回 0.5（中性分位），符合「数据缺失按中性计」既定规则，
  因此降级快照仍可算分与横向排序，只是这三个因子不参与区分，meta 会标记 degraded。
"""
import json
import urllib.request
from concurrent.futures import ThreadPoolExecutor

_BASE = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
         "Market_Center.getHQNodeData")
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Referer": "https://finance.sina.com.cn/",
}
_MAX_PAGE = 60          # 实测 page 1~59 有数据（100 只/页），page 60 起为空


def _num(x, key):
    try:
        v = x.get(key)
        if v in (None, "", "-", "—"):
            return None
        return float(v)
    except Exception:
        return None


def _page(page, num=100, sort="symbol", asc=1, node="hs_a", timeout=10):
    """取一页；返回 list（空页/失败均返回 []）。走 netutil 已安装的双路 urlopen。"""
    q = f"page={page}&num={num}&sort={sort}&asc={asc}&node={node}"
    req = urllib.request.Request(_BASE + "?" + q, headers=_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    if not raw or raw.strip() in (b"null", b"[]", b""):
        return []
    d = json.loads(raw.decode("utf-8", "ignore"))
    return d if isinstance(d, list) else []


def probe():
    """体检用：单页探测备源是否可用。"""
    try:
        a = _page(1, num=3, sort="changepercent", asc=0)
        return {"ok": bool(a), "count": len(a),
                "first": (a[0].get("code") + " " + a[0].get("name", "")) if a else ""}
    except Exception as e:
        return {"ok": False, "error": type(e).__name__ + ": " + str(e)[:80]}


def _prefix(code):
    return ("sh" if code.startswith(("6", "9", "5")) else "sz") + code


def top_gainers(limit=60):
    """当日涨幅榜（与 autoscore.fetch_top_gainers 返回结构一致）。"""
    arr = _page(1, num=100, sort="changepercent", asc=0)
    out = []
    for x in arr:
        nm = x.get("name") or ""
        code = str(x.get("code") or "")
        if not code or not nm:
            continue
        if "ST" in nm.upper() or nm.startswith("N") or "退" in nm:
            continue
        out.append({
            "code": _prefix(code),
            "name": nm,
            "price": _num(x, "trade"),
            "chg_pct": _num(x, "changepercent"),
            "turnover": _num(x, "turnoverratio"),
            "amount_yi": round((_num(x, "amount") or 0) / 1e8, 2),
            "float_cap_yi": round((_num(x, "nmc") or 0) / 1e4, 1),
            "pe": _num(x, "per"),
        })
        if len(out) >= limit:
            break
    return out or None


def snapshot_rows(workers=4):
    """全市场因子快照（约 5900 只）。返回 {code6: {...}}，字段对齐 quant 期望。"""
    # 先探第一页：备源也不通就直接放弃，不做 60 页空转
    try:
        first = _page(1, num=100, sort="symbol", asc=1)
    except Exception:
        return {}
    if not first:
        return {}

    rows = {}

    def ingest(arr):
        for x in arr or []:
            code = str(x.get("code") or "")
            if len(code) != 6 or not code.isdigit():
                continue
            high, low, settle = _num(x, "high"), _num(x, "low"), _num(x, "settlement")
            amp = None
            if high is not None and low is not None and settle:
                amp = round((high - low) / settle * 100, 2)
            rows[code] = {
                "code": code,
                "name": x.get("name") or "",
                "pe": _num(x, "per"),
                "pb": _num(x, "pb"),
                # 新浪无财报/历史字段 → None，quant._rank_pct 自动按 0.5 中性计
                "roe": None,
                "rev_growth": None,
                "profit_growth": None,
                "mom60": None,
                "amp": amp,
                "turn": _num(x, "turnoverratio"),
                "cap": (_num(x, "mktcap") or 0) * 1e4,       # 万元 → 元
                "float_cap": (_num(x, "nmc") or 0) * 1e4,
                "industry": "",
            }

    ingest(first)

    def one(p):
        try:
            return _page(p, num=100, sort="symbol", asc=1)
        except Exception:
            return []

    ex = ThreadPoolExecutor(max_workers=workers)
    try:
        empty = 0
        for arr in ex.map(one, range(2, _MAX_PAGE + 1)):
            if arr:
                ingest(arr)
                empty = 0
            else:
                empty += 1
                if empty >= 3:      # 连续 3 页空 = 到底了，或备源挂了
                    break
    finally:
        try:
            ex.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            ex.shutdown(wait=False)
    return rows
