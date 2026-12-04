"""调研素材抓取 —— 为 AI 解读提供"这只票到底怎么回事"的真实材料

AI 要能说出"它这一波在炒什么、基本面如何"，就必须有真实数据喂给它。
本模块负责抓三类素材，全部来自公开接口，不臆造：

  1. 个股新闻   —— 东财搜索（按股票名检索，按时间倒序）
  2. 公司公告   —— 东财公告（标题常直接点出异动原因，如"股票交易异常波动公告"）
  3. 财务数据   —— 东财业绩报表（多期，用来看增长趋势与拐点）

设计原则：
  - 每个函数失败只返回空，绝不抛异常影响主流程（解读缺素材可以少说，不能崩）
  - 返回结构统一、可直接拼进 prompt
"""
import json
import re
import time
import urllib.parse
import urllib.request

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"

# 各接口的 Referer 要求不同，统一在这里维护
_REF = {
    "em_search": "https://so.eastmoney.com/",
    "em_data": "https://data.eastmoney.com/",
    "em_quote": "https://quote.eastmoney.com/",
}


def _get(url, referer_key="em_data", timeout=12):
    """带 UA/Referer 的 GET，失败返回 None（不抛异常）。"""
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": _UA,
            "Referer": _REF.get(referer_key, _REF["em_data"]),
        })
        return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")
    except Exception:
        return None


def _clean(s):
    """去掉搜索结果里的 <em> 高亮标签和多余空白。"""
    if not s:
        return ""
    s = re.sub(r"</?em>", "", str(s))
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", s).strip()


# ---------- 1) 个股新闻 ----------
def fetch_news(name, limit=8):
    """按股票名检索新闻（按时间倒序）。返回 [{date,title,media,url}]。

    为什么用「名称」而不是代码检索：东财搜索按关键词匹配标题/正文，
    用名称能拿到行业与题材类报道（这类信息才解释得了"为什么涨"）；
    用代码检索则大量命中行情快讯，信息密度低。
    """
    if not name:
        return []
    param = {
        "uid": "", "keyword": name, "type": ["cmsArticleWebOld"],
        "client": "web", "clientVersion": "curr", "clientType": "web",
        "param": {"cmsArticleWebOld": {
            "searchScope": "default", "sort": "time",
            "pageIndex": 1, "pageSize": max(1, min(limit, 20)),
            "preTag": "", "postTag": "",
        }},
    }
    url = ("https://search-api-web.eastmoney.com/search/jsonp?cb=x&param="
           + urllib.parse.quote(json.dumps(param, ensure_ascii=False)))
    txt = _get(url, "em_search")
    if not txt:
        return []
    try:
        body = txt[txt.index("(") + 1: txt.rindex(")")]
        arts = ((json.loads(body).get("result") or {}).get("cmsArticleWebOld")) or []
    except Exception:
        return []
    out = []
    for a in arts[:limit]:
        t = _clean(a.get("title"))
        if not t:
            continue
        out.append({
            "date": str(a.get("date", ""))[:16],
            "title": t,
            "media": _clean(a.get("mediaName")),
            "url": a.get("url") or "",
        })
    return out


# ---------- 2) 公司公告 ----------
def fetch_announcements(code, limit=10):
    """个股公告（按时间倒序）。返回 [{date,title,type}]。

    公告标题往往直接给出异动原因（"股票交易异常波动"、"投资者关系活动记录"
    常伴随题材发酵），是判断炒作逻辑的一手线索。
    code: 6 位纯数字代码。
    """
    code = re.sub(r"\D", "", code or "")
    if len(code) != 6:
        return []
    url = ("https://np-anotice-stock.eastmoney.com/api/security/ann"
           f"?sr=-1&page_size={max(1, min(limit, 50))}&page_index=1"
           f"&ann_type=A&client_source=web&stock_list={code}")
    txt = _get(url, "em_data")
    if not txt:
        return []
    try:
        lst = ((json.loads(txt).get("data") or {}).get("list")) or []
    except Exception:
        return []
    out = []
    for x in lst[:limit]:
        t = _clean(x.get("title"))
        if not t:
            continue
        cols = [c.get("column_name") for c in (x.get("columns") or []) if c.get("column_name")]
        out.append({
            "date": str(x.get("notice_date", ""))[:10],
            "title": t,
            "type": "、".join(cols),
        })
    return out


# ---------- 3) 财务数据 ----------
def fetch_financials(code, periods=5):
    """最近若干期业绩（按报告期倒序）。返回 [{period, revenue_yi, profit_yi,
    rev_yoy, profit_yoy, eps, roe}]。

    多期数据是关键：单看一期只能知道"现在好不好"，
    看多期才能判断"在变好还是在变坏"——这才是困境反转的判断依据。
    """
    code = re.sub(r"\D", "", code or "")
    if len(code) != 6:
        return []
    flt = urllib.parse.quote(f'(SECURITY_CODE="{code}")')
    url = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
           "?reportName=RPT_LICO_FN_CPD&columns=ALL"
           f"&filter={flt}"
           f"&pageNumber=1&pageSize={max(1, min(periods, 60))}"
           "&sortTypes=-1&sortColumns=REPORTDATE&source=WEB&client=WEB")
    txt = _get(url, "em_data")
    if not txt:
        return []
    try:
        rows = ((json.loads(txt).get("result") or {}).get("data")) or []
    except Exception:
        return []

    def yi(v):
        try:
            return round(float(v) / 1e8, 3)
        except Exception:
            return None

    def num(v):
        try:
            return round(float(v), 2)
        except Exception:
            return None

    out = []
    for r in rows:
        out.append({
            "period": str(r.get("REPORTDATE", ""))[:10],
            "revenue_yi": yi(r.get("TOTAL_OPERATE_INCOME")),      # 营业总收入（亿元）
            "profit_yi": yi(r.get("PARENT_NETPROFIT")),           # 归母净利润（亿元）
            "rev_yoy": num(r.get("YSTZ")),                        # 营收同比 %
            "profit_yoy": num(r.get("SJLTZ")),                    # 净利同比 %
            "eps": num(r.get("BASIC_EPS")),
            "roe": num(r.get("WEIGHTAVG_ROE")),
            "bps": num(r.get("BPS")),
            "gross": num(r.get("XSMLL")),                    # 销售毛利率 %
            "deduct_eps": num(r.get("DEDUCT_BASIC_EPS")),    # 扣非每股收益
            "ocf_ps": num(r.get("MGJYXJJE")),                # 每股经营现金流
            "dividend": num(r.get("ZXGXL")),                 # 最新股息率 %
            "industry": r.get("BOARD_NAME"),                 # 所属行业
            "net_margin": (lambda p, rv: (round(p / rv * 100, 2) if (p is not None and rv) else None))(
                num(r.get("PARENT_NETPROFIT")), num(r.get("TOTAL_OPERATE_INCOME"))),
        })
    return out


# ---------- 4) 整合：一次取齐 ----------
def fetch_material(code, name, news_limit=8, ann_limit=10, fin_periods=5):
    """抓齐一只票的调研素材。返回 {news, announcements, financials, summary}。

    summary 是给人/给模型看的一句话速览，避免每次都要遍历结构。
    """
    tcode = code or ""
    news = fetch_news(name or tcode, limit=news_limit)
    anns = fetch_announcements(tcode, limit=ann_limit)
    fins = fetch_financials(tcode, periods=fin_periods)

    parts = []
    if fins:
        f = fins[0]
        parts.append(f'最新报告期 {f["period"]}')
        if f["revenue_yi"] is not None:
            parts.append(f'营收 {f["revenue_yi"]}亿')
        if f["rev_yoy"] is not None:
            parts.append(f'营收同比 {f["rev_yoy"]:+.1f}%')
        if f["profit_yi"] is not None:
            parts.append(f'净利 {f["profit_yi"]}亿')
        if f["profit_yoy"] is not None:
            parts.append(f'净利同比 {f["profit_yoy"]:+.1f}%')
    if anns:
        parts.append(f'近期公告 {len(anns)} 条（最新：{anns[0]["date"]} {anns[0]["title"][:24]}）')
    if news:
        parts.append(f'近期新闻 {len(news)} 条')

    return {
        "ok": bool(news or anns or fins),
        "code": tcode,
        "name": name,
        "news": news,
        "announcements": anns,
        "financials": fins,
        "summary": "；".join(parts) if parts else "未取到素材",
        "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def fetch_annual_metrics(code, years=5):
    """近 N 年年报关键指标 → 推导 V5.0 硬指标（真实数据，非 AI 猜测）。

    数据源：东财 RPT_LICO_FN_CPD（columns=ALL）已含 XSMLL(毛利率)/WEIGHTAVG_ROE(加权ROE)/
    MGJYXJJE(每股经营现金流)/DEDUCT_BASIC_EPS(扣非EPS)/ZXGXL(股息率)/BOARD_NAME(行业)。
    拿不到的字段（资产负债率/商誉/质押等）不在这里编，交由 AI 填参或标"数据缺失"。
    """
    rows = fetch_financials(code, periods=max(40, years * 8))
    if not rows:
        return {}
    # 只保留年报（12-31），按报告期倒序
    annual = [r for r in rows if str(r.get("period") or "").endswith("12-31")]
    annual.sort(key=lambda x: x["period"], reverse=True)
    if not annual:
        return {}

    def g(r, k):
        v = r.get(k)
        try:
            return None if v is None else float(v)
        except (TypeError, ValueError):
            return None

    def mean(vals):
        xs = [x for x in vals if x is not None]
        return round(sum(xs) / len(xs), 2) if xs else None

    def cagr(series):
        """series 为按年份倒序的数值列表 → 3 年复合增速 %。"""
        xs = [(v) for v in series if v is not None]
        if len(xs) < 4:
            return None
        now, old = xs[0], xs[3]
        if old is None or old <= 0 or now is None:
            return None
        try:
            return round(((now / old) ** (1 / 3.0) - 1) * 100, 2)
        except Exception:
            return None

    out = {}
    out["industry"] = next((r.get("industry") for r in annual if r.get("industry")), None) \
        or next((r.get("BOARD_NAME") for r in annual if r.get("BOARD_NAME")), None)
    roes = [g(r, "roe") for r in annual[:5]]
    out["roe5"] = mean(roes)
    gross = [g(r, "gross") for r in annual[:3]]
    out["gross3"] = mean(gross)
    nets = [g(r, "net_margin") for r in annual[:3]]
    out["net3"] = mean(nets)
    out["rev_cagr3"] = cagr([g(r, "revenue_yi") for r in annual[:4]])
    out["profit_cagr3"] = cagr([g(r, "profit_yi") for r in annual[:4]])
    # 经营现金流 / 净利润（用每股口径：每股经营现金流 ÷ EPS）
    ratios = []
    for r in annual[:3]:
        ocf, eps = g(r, "ocf_ps"), g(r, "eps")
        if ocf is not None and eps:
            try:
                ratios.append(round(ocf / eps, 3))
            except Exception:
                pass
    out["ocf_ratio"] = mean(ratios)
    # 毛利率稳定性 → 枚举
    gs = [x for x in gross if x is not None]
    if len(gs) >= 3:
        vals = list(reversed(gs))          # 时间正序
        rng = max(vals) - min(vals)
        trend_up = vals[-1] >= vals[0]
        if rng < 3 and trend_up:
            out["margin_stability"] = "stable_up"
        elif rng < 5:
            out["margin_stability"] = "slight"
        elif rng <= 8:
            out["margin_stability"] = "mid"
        else:
            out["margin_stability"] = "volatile_down"
    # 增速一致性 → 枚举（按净利同比序列）
    yo = [g(r, "profit_yoy") for r in annual[:4]]
    ys = [x for x in yo if x is not None]
    if len(ys) >= 3:
        if all(y > 0 for y in ys) and ys[0] > ys[1] > ys[2]:
            out["growth_consistency"] = "accel"
        elif all(y > 0 for y in ys):
            out["growth_consistency"] = "steady"
        elif sum(1 for y in ys if y > 0) >= 2:
            out["growth_consistency"] = "volatile_up"
        else:
            out["growth_consistency"] = "alternating"
    out["dividend_yield"] = next((g(r, "dividend") for r in annual if g(r, "dividend") is not None), None)
    # 财务安全/商誉/质押：本接口无 → 明确置空（由 AI 填参或标缺失）
    out["_source"] = "eastmoney:RPT_LICO_FN_CPD(年报)"
    out["_years_used"] = len(annual[:5])
    return out
