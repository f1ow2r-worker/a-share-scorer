"""腾哥选股 APP —— 搜索 + 行情抓取 + AI 自动填参 + 评分闭环

数据流：
  用户输入股票名/代码/简拼
    → search_stock() 识别为代码(如 sh601138)
    → fetch_stock_data() 联网抓硬数据(行情/kline)
    → llm_fill_input_v50() 把 V5.0 该填的字段交给 LLM 自动填(含依据)，无 LLM 走规则降级
    → score_v42() 跑分
    → analyze_v42() AI 解读

设计原则：
  - 硬数字(流通市值/日均成交额/涨跌幅/近期涨幅)由接口真实抓取，不让 LLM 编；
  - 主观定性(催化剂级别/发酵/叙事/认可度/六因子/板块结构/利空)由 LLM 基于硬数据+公开信息判断。
"""
import json
import os
import re
import time
import urllib.request
import urllib.error
import urllib.parse
import socket

import analyzer        # 复用三后端 AI 解读 + 网络调用方式
import research        # 调研素材（新闻/公告/财务），供 AI 解读引用
from scorer import score_v42

# ---------- K 线缓存（内存 + 落盘，防止高频请求触发风控）----------
# 教训（2026-09-14）：反复扫描涨停池时每只票都抓一次 K 线，几百次请求后
# 腾讯(WAF 501)和新浪(456)同时开始拦截，双源容错同时失效。
# 对策：① 拉长 TTL ② 落盘缓存（重启不丢）③ 命中即不再发请求。
_KLINE_CACHE = {}          # (tcode, n) -> (ts, data)
_KLINE_TTL = 1800          # 盘后内存有效 30 分钟（日K收盘后不再变，可以宽松）
_KLINE_TTL_LIVE = 60       # 盘中内存有效 1 分钟 —— 短线看盘必须新鲜（腾哥 2026-09-14 指定）
_KLINE_DISK_TTL = 3600     # 盘后落盘缓存重启后仍可用 1 小时
_KLINE_DISK = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".kline_cache.json")
_KLINE_STAT = {"hit": 0, "miss": 0, "fail": 0, "disk": 0}


def _market_open(now=None):
    """是否处于 A 股交易时段（粗判：工作日 09:15-11:30 / 12:55-15:05，不含节假日）。

    用途：缓存的 TTL 必须跟着交易时段走 ——
      盘中数据每秒都在变，K 线缓存必须短（否则「近5日涨幅」「量比」会滞后）；
      盘后数据已冻结，缓存可以长（少请求 = 少被风控盯上）。
    参数 now 仅用于测试注入。
    """
    import datetime
    n = now or datetime.datetime.now()
    if n.weekday() >= 5:
        return False
    t = n.hour * 60 + n.minute
    return (9 * 60 + 15) <= t <= (11 * 60 + 30) or (12 * 60 + 55) <= t <= (15 * 60 + 5)


def _kline_ttl(disk=False):
    """K 线缓存有效期（秒）。盘中 1 分钟保证新鲜；盘后 30 分钟/1 小时省请求。"""
    if _market_open():
        return _KLINE_TTL_LIVE
    return _KLINE_DISK_TTL if disk else _KLINE_TTL

# ---------- 工具：带超时与 UTF-8 的 GET ----------
def _http_get(url, timeout=8, headers=None, retries=1):
    last_err = None
    for _ in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                return raw.decode("gbk", errors="ignore")
        except Exception as e:
            last_err = e
    return None


# ---------- 1) 搜索：支持简拼/名称/代码 ----------
def _unescape_name(s):
    """腾讯 smartbox 返回的 name 有时是 \\u5fb7\\u4e1a 这种「字面转义序列」（未解码），
    直接渲染会显示乱码。这里安全地把转义解掉；已是中文则原样返回。
    用 json.loads 而非 unicode_escape：后者会把已是中文的字符串二次破坏成拉丁乱码。"""
    if not s:
        return s
    if "\\u" in s or "\\x" in s:
        try:
            import json as _json
            return _json.loads('"' + s.replace('"', '\\"') + '"')
        except Exception:
            return s
    return s


# ---------- 搜索缓存 ----------
# 实测（2026-09-14）smartbox 搜索接口在 10 QPS 下仍全部 200，容忍度远高于 K 线。
# 但股票名是准静态数据，没必要重复请求 —— 同一关键词 10 分钟内直接走缓存。
# 好处：用户"删掉名字重打"的反复操作不再产生任何外部请求。
_SEARCH_CACHE = {}         # q(lower) -> (ts, results)
_SEARCH_TTL = 600          # 10 分钟


def search_stock(q, limit=12):
    """搜索股票（带 10 分钟缓存）。q 支持名称/代码/简拼，也容忍 sh600127 前缀。"""
    q = (q or "").strip()
    if not q:
        return []
    key = q.lower()
    hit = _SEARCH_CACHE.get(key)
    if hit and time.time() - hit[0] < _SEARCH_TTL:
        return hit[1][:limit]
    out = _search_stock_raw(q, limit=limit)
    if out:
        if len(_SEARCH_CACHE) > 500:       # 简单上限保护，避免长期运行内存无限增长
            _SEARCH_CACHE.clear()
        _SEARCH_CACHE[key] = (time.time(), out)
    return out[:limit]


def _search_stock_raw(q, limit=12):
    """腾讯 smartbox 接口，输入 GYGF / 工业富联 / 601138 都能识别。
    返回 [{code, name}]，code 形如 sh601138 / sz000725。
    接口两种返回：JSONP(smartbox_jsonp_xxx({...})) 或 v_hint="sh~600511~名称~py~type^..."，都处理。"""
    q = (q or "").strip()
    if not q:
        return []
    # 带市场前缀的代码（sh605117 / sz300563 / bj430047）腾讯搜索接口不认，
    # 剥掉前缀只用 6 位数字再查，否则用户粘贴代码会得到空结果。
    mpre = re.match(r"^(sh|sz|bj|SH|SZ|BJ)\s*(\d{6})$", q)
    if mpre:
        original = q
        q = mpre.group(2)
    else:
        original = None
    url = f"https://smartbox.gtimg.cn/s3/?v=2&q={urllib.parse.quote(q)}&t=gp"
    txt = _http_get(url, timeout=6)
    if not txt:
        return []
    out = []
    # 形态1: JSONP
    m = re.search(r"\(\s*(\{.*\})\s*\)\s*;?\s*$", txt, re.S)
    if m:
        try:
            d = json.loads(m.group(1))
            for it in (d.get("r") or []):
                c = it.get("code") or it.get("c") or ""
                n = it.get("name") or it.get("n") or ""
                if c and n:
                    out.append({"code": c, "name": _unescape_name(n)})
                if len(out) >= limit:
                    break
            if out:
                return out
        except Exception:
            pass
    # 形态2: v_hint="sh~600511~名称~py~type^sz~..."
    m2 = re.search(r'v_hint\s*=\s*"(.*)"\s*;?\s*$', txt, re.S)
    if m2:
        for item in m2.group(1).split("^"):
            parts = item.split("~")
            if len(parts) >= 3:
                market, code, name = parts[0], parts[1], parts[2]
                if code and name:
                    out.append({"code": market + code, "name": _unescape_name(name)})
            if len(out) >= limit:
                break
    return out


def _market_prefix(code):
    """sh601138 → 1.601138；sz000725 → 0.000725。北交所 4/8 开头按深处理。"""
    bare = re.sub(r"^[a-z]+", "", code, flags=re.I).strip()
    if bare.startswith(("6", "9")):
        return "1." + bare
    return "0." + bare


# ---------- 2) 行情抓取：硬数据 ----------
def _tcode(code):
    """sh601138 / sz000725 → 腾讯用的 sh601138 / sz000725（前缀保留）。"""
    bare = re.sub(r"^[a-z]+", "", code, flags=re.I)
    return ("sh" if bare.startswith(("6", "9", "5", "1")) else "sz") + bare


def _fetch_kline_sina(tcode, n=25):
    """新浪日线 —— 借鉴 mpquant/Ashare 的『双数据核心』设计，作为腾讯源的故障备用。
    URL 与 Ashare 的 get_price_sina 一致（scale=240 即日线）。
    注意：新浪返回【不复权】收盘价，仅作近期窗口(5~60交易日)备用——该区间通常无除权，
    长周期(>120日)或有分红送转时价格会与腾讯 qfq 分叉，故只做 fallback 不做主源。
    返回 (dates, closes, highs, lows, amounts) 或 None。"""
    u = ("http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
         f"CN_MarketData.getKLineData?symbol={tcode}&scale=240&ma=5&datalen={n}")
    txt = _http_get(u, timeout=8, headers={"User-Agent": "Mozilla/5.0",
                                          "Referer": "https://finance.sina.com.cn"})
    if not txt:
        return None
    try:
        rows = json.loads(txt)
        if not isinstance(rows, list) or len(rows) < 2:
            return None
        dates, closes, highs, lows, amounts = [], [], [], [], []
        for r in rows:
            try:
                d = str(r.get("day", ""))
                o = float(r["open"]); c = float(r["close"])
                h = float(r["high"]); lo = float(r["low"])
                vol = float(r.get("volume") or 0)      # 新浪单位是「股」
                dates.append(d); closes.append(c); highs.append(h); lows.append(lo)
                amounts.append(vol * c if vol else 0.0)  # 成交额≈量(股)×收
            except Exception:
                continue
        if len(closes) >= 2:
            return dates, closes, highs, lows, amounts
    except Exception:
        pass
    return None


def _fetch_kline(tcode, n=25):
    """抓近 n 日 K 线：按用户选的数据源决定顺序，缓存 key 带 pref 避免串源。"""
    import source_pref
    pref = source_pref.get_pref()
    kp = source_pref.pick("kline")
    key = (tcode, n, pref)
    now = time.time()
    hit = _KLINE_CACHE.get(key)
    if hit and now - hit[0] < _kline_ttl():
        _KLINE_STAT["hit"] += 1
        return hit[1]

    if kp["primary"] == "sina":
        data = _fetch_kline_sina(tcode, n)      # 指定新浪：一次都不碰腾讯网关
        if not data and kp["allow_fallback"]:
            data = _fetch_kline_tx(tcode, n)
    else:
        data = _fetch_kline_tx(tcode, n)
        if not data and kp["allow_fallback"]:
            data = _fetch_kline_sina(tcode, n)

    if data:
        _KLINE_CACHE[key] = (now, data)
        _KLINE_STAT["miss"] += 1
        _save_kline_disk()
    else:
        _KLINE_STAT["fail"] += 1
    return data


def _load_kline_disk():
    """启动时载入落盘缓存 —— 服务重启后已抓过的 K 线不用再请求。"""
    try:
        with open(_KLINE_DISK, encoding="utf-8") as f:
            d = json.load(f)
        now = time.time()
        for k, v in (d or {}).items():
            try:
                parts = k.split("|")
                tc, nn = parts[0], parts[1]
                pf = parts[2] if len(parts) > 2 else "auto"   # 兼容旧格式
                if now - float(v[0]) < _kline_ttl(disk=True):
                    _KLINE_CACHE[(tc, int(nn), pf)] = (float(v[0]), tuple(v[1]))
            except Exception:
                continue
        _KLINE_STAT["disk"] = len(_KLINE_CACHE)
    except Exception:
        pass


def _save_kline_disk():
    try:
        d = {f"{k[0]}|{k[1]}|{k[2] if len(k) > 2 else 'auto'}": [v[0], list(v[1])]
             for k, v in _KLINE_CACHE.items()}
        with open(_KLINE_DISK, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
    except Exception:
        pass


# K 线数据源（按顺序尝试）。三个腾讯域名走不同网关 ——
# 2026-09-14 实测：web.ifzq / ifzq 被 WAF 拦到 501 时，proxy.finance.qq.com 仍返回 200，
# 且数据格式完全一致（路径仅多 /ifzqgtimg 前缀）。新浪是不同厂商的最后一层。
_TX_KLINE_SOURCES = (
    ("web.ifzq.gtimg.cn", ""),
    ("ifzq.gtimg.cn", ""),
    ("proxy.finance.qq.com", "/ifzqgtimg"),
)

# —— 熔断：被风控拦过的域名冷却一段时间，避免反复撞击加深封禁 ——
_COOLDOWN = {}                 # host -> 解冻时间戳
_COOLDOWN_SEC = 900            # 冷却 15 分钟
_WAF_MARKS = ("501page.html", "waf.tencent.com", "403page.html", "captcha")

# 三个腾讯网关全挂时（如发布沙箱对 fqkline 路径统一返回 501），
# 短时间内直接走新浪 K 线备源，避免每次评分都白试 3 个网关。
_TX_ALL_DOWN_UNTIL = 0.0
_TX_ALL_DOWN_SEC = 600


def _tx_all_down():
    return _TX_ALL_DOWN_UNTIL > time.time()


def _mark_tx_all_down():
    global _TX_ALL_DOWN_UNTIL
    _TX_ALL_DOWN_UNTIL = time.time() + _TX_ALL_DOWN_SEC


def _reset_tx_all_down():
    global _TX_ALL_DOWN_UNTIL
    _TX_ALL_DOWN_UNTIL = 0.0


def _host_cooling(host):
    return _COOLDOWN.get(host, 0.0) > time.time()


def _mark_cooling(host):
    _COOLDOWN[host] = time.time() + _COOLDOWN_SEC


def _looks_blocked(txt):
    """内容是否为风控/拦截页（而非真实数据）。空响应不算拦截——那是超时。"""
    if not txt:
        return False
    low = txt[:600].lower()
    return any(m in low for m in _WAF_MARKS)


def _fetch_kline_tx(tcode, n=25):
    """腾讯日线。依次尝试多个源（含 CDN 代理域名），哪个通用哪个；被拦则熔断该源。
    字段：[日期, 开, 收, 高, 低, 成交量(手), 成交额(元)]"""
    if _tx_all_down():
        return None
    for host, prefix in _TX_KLINE_SOURCES:
        if _host_cooling(host):
            continue
        u = (f"https://{host}{prefix}/appstock/app/fqkline/get"
             f"?param={tcode},day,,,{n},qfq")
        try:
            t = _http_get(u, timeout=8)
            if _looks_blocked(t):
                _mark_cooling(host)
                continue
            if not t:
                continue
            d = json.loads(t)
            blk = (d.get("data") or {}).get(tcode) or {}
            kl = blk.get("qfqday") or blk.get("day") or []
            dates, closes, highs, lows, amounts = [], [], [], [], []
            for row in kl:
                if len(row) < 6:
                    continue
                try:
                    dates.append(str(row[0]))
                    closes.append(float(row[2]))
                    highs.append(float(row[3]))
                    lows.append(float(row[4]))
                    # 成交额：部分返回带第7列(元)，否则用 量(手)*100*收盘 估算
                    amt = float(row[6]) if len(row) > 6 and row[6] else float(row[5]) * 100 * float(row[2])
                    amounts.append(amt)
                except Exception:
                    continue
            if len(closes) >= 2:
                _reset_tx_all_down()
                return dates, closes, highs, lows, amounts
        except Exception:
            continue
    _mark_tx_all_down()
    return None


def _pct_change(closes, window):
    """近 window 日涨幅%。"""
    if not closes or len(closes) < 2:
        return None
    w = min(window, len(closes) - 1)
    if w < 1:
        return None
    past = closes[-(w + 1)]
    return round((closes[-1] - past) / past * 100, 2) if past else None


def fetch_minute_shape(tcode, prev_close=None, open_price=None):
    """分时形态分析：判断「领涨性」——是它先拉、还是跟风。
    参数 prev_close/open_price 优先由行情接口传入（准确）；缺省时用分时首点兜底。
    返回 dict：first_push(首次放量上攻时点)、open_gap_pct(开盘缺口)、
    early30_gain_pct(早盘30分钟涨幅)、close_vs_high_pct、day_gain_pct。全失败返回 None。
    与日线同理：该接口在腾讯有多个域名，逐个尝试（限流按域名独立计算）。"""
    for host, prefix in _TX_KLINE_SOURCES:
        if _host_cooling(host):
            continue
        u = f"https://{host}{prefix}/appstock/app/minute/query?code={tcode}"
        txt = _http_get(u, timeout=8)
        if _looks_blocked(txt):
            _mark_cooling(host)
            continue
        r = _parse_minute_shape(txt, tcode, prev_close, open_price)
        if r:
            return r
    return None


def _parse_minute_shape(txt, tcode, prev_close=None, open_price=None):
    """解析分时响应 → 形态指标。txt 为空/结构不符返回 None。"""
    if not txt:
        return None
    try:
        d = json.loads(txt)
        rows = (((d.get("data") or {}).get(tcode) or {}).get("data") or {}).get("data") or []
        if len(rows) < 10:
            return None
        pts = []
        for r in rows:
            sp = r.split()
            if len(sp) < 3:
                continue
            try:
                hhmm = sp[0]
                px = float(sp[1])
                cum_amt = float(sp[3]) if len(sp) > 3 else None
                pts.append((hhmm, px, cum_amt))
            except Exception:
                continue
        if len(pts) < 10:
            return None

        base_close = prev_close or pts[0][1]     # 昨收（外部传入更准）
        op = open_price or pts[0][1]             # 今开
        # 1) 开盘缺口
        open_gap = round((op / base_close - 1) * 100, 2) if base_close else 0.0
        # 2) 早盘30分钟涨幅（9:30 → 10:00）
        p1000 = next((px for h, px, _ in pts if h >= "1000"), pts[min(30, len(pts) - 1)][1])
        early = round((p1000 / base_close - 1) * 100, 2) if base_close else None
        # 3) 首次「放量上攻」时点：量能显著放大 且 该分钟价格上行（跳过 9:30 集合竞价分钟做基线）
        first_push, first_push_gain = None, None
        if all(p[2] is not None for p in pts):
            cum = [p[2] for p in pts]
            inc = [cum[0]] + [cum[i] - cum[i - 1] for i in range(1, len(cum))]
            intraday = inc[1:]
            pos_inc = sorted(x for x in intraday if x > 0)
            base = pos_inc[len(pos_inc) // 2] if pos_inc else 1.0
            for i in range(2, len(pts)):            # 从 09:32 起，跳过前两分钟噪声
                h = pts[i][0]
                if h > "1500":
                    break
                if inc[i] > base * 3 and pts[i][1] > pts[i - 1][1]:
                    first_push = f"{h[:2]}:{h[2:]}"
                    first_push_gain = round((pts[i][1] / base_close - 1) * 100, 2) if base_close else None
                    break
        # 4) 低位承接度：从当日最低点回升的幅度（主力低位吸筹后拉起的力度）
        lo = min(px for _, px, _ in pts)
        last = pts[-1][1]
        hi = max(px for _, px, _ in pts)
        rebound_from_low = round((last / lo - 1) * 100, 2) if lo else 0.0
        close_vs_high = round((last / hi - 1) * 100, 2) if hi else 0.0
        day_gain = round((last / base_close - 1) * 100, 2) if base_close else None
        return {
            "first_push": first_push,
            "first_push_gain_pct": first_push_gain,
            "open_gap_pct": open_gap,
            "early30_gain_pct": early,
            "rebound_from_low_pct": rebound_from_low,   # 距当日最低回升%（吸筹力度）
            "close_vs_high_pct": close_vs_high,          # 收盘距最高%（强弱，越接近0越强）
            "day_gain_pct": day_gain,
        }
    except Exception:
        return None


def fetch_stock_data(code):
    """调腾讯 qt.gtimg.cn 行情接口抓硬数据（沙箱/本地均稳定）。
    返回含硬数据的 dict；失败带 error。"""
    tcode = _tcode(code)
    url = f"https://qt.gtimg.cn/q={tcode}"
    txt = _http_get(url, timeout=8)
    res = {"code": code, "tcode": tcode}
    if not txt:
        res["error"] = "行情接口不可达(可能无外网)"
        return res
    m = re.search(r'v_%s="(.*)"' % tcode, txt)
    if not m:
        res["error"] = "行情解析失败"
        return res
    raw = m.group(1)
    # 腾讯返回 GBK 编码，先用 latin1 取回字节再按 GBK 解码（规避 utf-8 误读乱码）
    try:
        parts = raw.encode("latin1").decode("gbk").split("~")
    except Exception:
        parts = raw.split("~")

    def num(i, scale=1.0):
        try:
            return float(parts[i]) * scale
        except Exception:
            return None

    res.update({
        "name": parts[1] if len(parts) > 1 else "",
        "latest_price": num(3),
        "prev_close": num(4),
        "open_price": num(5),
        "day_high": num(33),          # 当日最高（不依赖 K 线，K 线被限流时的兜底）
        "day_low": num(34),           # 当日最低
        "change_pct": num(32),
        "turnover_rate": num(38),
        "float_cap_yi": num(44),
        "total_cap_yi": num(45),
        "pe_ttm": num(39),
    })
    # 日均成交额(亿)：优先用 K 线均值；拿不到则用当日成交额(万元→亿) 作代理
    avg_turn = None
    kl = _fetch_kline(tcode, n=65)
    if kl:
        dates, closes, highs, lows, amounts = kl
        n = min(len(amounts), 20)
        if n:
            avg_turn = round(sum(amounts[-n:]) / n * 1e-8, 2)
        res["chg_5d"] = _pct_change(closes, 5)
        res["chg_20d"] = _pct_change(closes, 20)
        res["chg_60d"] = _pct_change(closes, 60)
        # 近20日最高/最低价，供 AI 判断是否处在高位
        if highs:
            res["recent_high_20d"] = max(highs[-20:])
            res["recent_low_20d"] = min(lows[-20:])
        # 最大回撤（近20日：最高收→最低收）
        c20 = closes[-20:]
        if len(c20) >= 3:
            peak = c20[0]; mdd = 0.0
            for c in c20:
                peak = max(peak, c)
                if peak:
                    mdd = min(mdd, c / peak - 1)
            res["drawdown_20d"] = round(abs(mdd), 4)
    if avg_turn is None:
        avg_turn = round((num(37) or 0) / 1e4, 2)   # 当日成交额(万元)→亿
    res["avg_turn_yi"] = avg_turn
    # 分时形态（领涨性判断依据）：首次放量上攻时点 / 早盘强度 / 距高点
    ms = fetch_minute_shape(tcode, prev_close=res.get("prev_close"), open_price=res.get("open_price"))
    if ms:
        res["minute_shape"] = ms
    return res


# ---------- 3) AI 自动填参 ----------
SYSTEM_FILL = (
    "你是腾哥的 A股选股助理「小腾」，专注 A股题材炒作与短线资金博弈。\n"
    "【最重要的原则】不要介绍这家公司「是干什么的」（静态业务标签），"
    "而要判断它「这一波到底在炒什么」（动态炒作逻辑）。\n"
    "例：杭电股份业务写着特高压/海缆/电缆，但这一波炒的是【光纤/光通信】。"
    "业务标签三年不变，炒作逻辑两周一变——你必须抓后者。\n"
    "判断炒作主线时，结合：近期涨幅节奏、所属板块近期异动、市场当下最热的题材、"
    "公司公告/互动易里近期被反复问到的方向。若无法确定就用最可能的那个，并在 reason 里写明你的推断依据与不确定度。\n"
    "只输出 JSON，不要任何额外文本。字段取值必须严格落在给定枚举内。"
)


DIMENSION_SPEC = """V4.3 评分维度（字段→取值/口径）：

【基础定性】
- stock_type: "trend"(趋势股) 或 "cycle"(周期股, 如涨价周期品)
- catalyst_level: "national"(国家级政策/事件) / "industry"(行业级) / "company"(公司级) / "none"(无明确)
- ferment: "new"(新发酵) / "existing"(既有逻辑) / "old"(老饭新炒)
- narrative: "trillion"(万亿故事) / "segment"(细分突破) / "cryptic"(逻辑绕/难讲)
- recognition: "clear"(明确龙头) / "confirm"(需确认) / "cold"(冷门)
- sector: "main_support"(主线有承接) / "main_no_support"(主线无承接) / "non_main"(非主线)

【核心输出：题材识别】必须额外输出这两个字段：
- theme_now: 这只票「这一波」在炒的题材名（如 "光纤/光通信"、"MLCC涨价"、"固态电池"）。不要填静态主营业务。
- theme_reason: 你判断它在炒这个题材的依据（引用涨幅/板块/催化/公告等），并标注不确定度(高/中/低)。

【六因子·精简版 f1/f2/f5 各 0~5 整数——V4.3 只保留这三项，其余已在别处覆盖】
- f1 龙头地位：**同题材内近5日涨幅排名**。用硬数据里本票 chg_5d，结合你对同题材其他标的的了解：
  同题材涨幅第一 → 5；前三 → 4；中游 → 3；靠后/跟风 → 2；明显掉队 → 1。
  若硬数据给了 theme_peers（同题材参照票的涨幅），以其中位数为基准比较，明显强于中位给高分。
- f2 涨价/需求爆发：**必须联网检索「国内现货/行业报价数据」**（如百川盈孚、上海有色网、卓创资讯的品种报价，覆铜板/MLCC/光纤/磷化工等原厂涨价函）。
  有明确、可查的现货提价/报价上行 → 5；有涨价预期但未落地 → 3~4；无涨价、纯情绪/概念 → 1~2；行业在降价 → 0~1。
  禁止用「公司说会涨价」这类蹭概念公告当依据，必须是第三方报价数据。
- f5 趋势强度：近20日涨幅(硬数据 chg_20d)。>15% → 4~5；5~15% → 3；0~5% → 2；下跌 → 0~1。结合 recent_high_20d 判断是否处在高位。

【机构持仓·独立维度】
- inst_level: "heavy"(机构/北向/基金重仓) / "mid"(有机构但不多) / "light"(几乎无机构)
- inst_pct: 机构持股占总股本比例(%)，填你能查到的最新数字（如 12.5）。查不到填 0。

【业绩·独立维度（V4.3 重点细化）】
- is_profit: 最新一期是否盈利（true/false）
- yoy_pct: 最新一期净利润同比增速(%)（正数=增长，负数=下滑）。查不到填 null。
- reversal: 是否处于「困境反转」（由亏转盈 / 降幅大幅收窄 / 增速由负转正）→ true/false。这是最高价值信号。
- annualized_yi: 年化预测全年净利润(亿)。**算法**：季报净利润 ÷ 0.25、中报净利润 ÷ 0.5、三季报 ÷ 0.75。
  例：中报净利 3 亿 → 年化 6 亿。查不到填 null。
- perf_reason: 业绩判断依据（引用具体期数与数字，如「2026中报净利3.0亿，同比+45%，年化6亿」）

【潜在利空】r_reduction/r_loss/r_policy/r_other: 布尔(是否有大股东减持/业绩亏损/政策利空/其他利空)
【周期股附加】若 stock_type=="cycle": ind_clear(行业出清 0~4), val_pct(估值分位 0~3), price_rec(价格修复 0~3), drawdown(最大跌幅 0~1), ind_loss(行业普遍亏损?), pb_pct(PB历史分位 0~1)

每个字段除值外，附一句 reason(填参依据)。reasons 里务必包含 theme_now / theme_reason / f1 / f2 / f5 / inst / perf 的依据。"""


def _call_cloud_json(messages, cfg):
    base_url = cfg["base_url"].strip().rstrip("/")
    api_key = cfg["api_key"].strip()
    model = (cfg.get("model") or "deepseek-chat").strip()
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    req = urllib.request.Request(
        base_url + "/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as r:
        resp = json.loads(r.read().decode("utf-8"))
    return resp["choices"][0]["message"]["content"].strip()


def _call_ollama_json(messages, model):
    system = messages[0]["content"]
    user = messages[-1]["content"]
    prompt = system + "\n\n" + user + "\n\n只输出JSON。"
    payload = {"model": model, "prompt": prompt, "stream": False, "format": "json"}
    req = urllib.request.Request(
        analyzer.OLLAMA_GEN,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        resp = json.loads(r.read().decode("utf-8"))
    return resp.get("response", "").strip()


def _parse_filled(text):
    """从 LLM 文本里解析出 filled + reasons。容错：剥离 ```json 包裹。"""
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\n?", "", t)
        t = re.sub(r"\n?```$", "", t)
    try:
        d = json.loads(t)
    except Exception:
        m = re.search(r"\{.*\}", t, re.S)
        if not m:
            return None
        try:
            d = json.loads(m.group(0))
        except Exception:
            return None
    return d


# ==================== V5.0（2026-09-15 新中长线体系）====================
# 设计：真实财务数据 → 直接算硬指标；AI 只负责补"接口拿不到的定性字段"；
#       两者都拿不到 → 中性值 + 在 missing 里标注（不编数字）。

_V50_ENUMS = {
    "ind_life": "growth成长期/mature成熟期/early初创期/decline衰退期",
    "policy": "support国家重点扶持/neutral中性/restrict强监管限制",
    "market_size": "trillion万亿级且扩容/hundred_b千亿级扩容/ten_b百亿级稳定/shrinking存量萎缩",
    "comp_pattern": "monopoly寡头垄断/duopoly双寡头/competitive_leader充分竞争但公司是龙头/competitive_none充分竞争无龙头",
    "growth_consistency": "accel连续3年正增长且加速/steady连续正增长平稳/volatile_up波动大但整体向上/alternating频繁正负交替",
    "fcf_trend": "pos_growth连续3年为正且增长/pos_flat连续为正但平稳/mixed_pos有正有负整体为正/negative持续为负",
    "margin_stability": "stable_up波动<3pct且稳中有升/slight波动3-5pct/mid波动5-8pct/volatile_down波动>8pct或持续下滑",
    "moat_type": "brand_license品牌或行政牌照/tech技术专利/network网络效应/cost成本优势/channel渠道壁垒/none无明显壁垒",
    "pricing_power": "raise能主动提价且不影响销量/pass_through能传导成本压力/squeezed两头受挤压/none完全无定价权",
    "vs_industry": "below_div2低于行业均值且股息率>2%/below低于行业均值/inline与行业持平/above高于行业均值",
    "hold_reduce": "none近6月无减持/small小额减持/large大额或清仓式减持",
    "audit": "standard标准无保留/emphasis带强调事项段/other其他",
    "reg_penalty": "none无/warning有警示函/investigation有立案或行政处罚",
    "stock_type": "trend趋势股/cycle周期股",
}
# AI 需要填的定性字段（接口拿不到）
_V50_AI_FIELDS = [
    "ind_life", "ind_growth", "policy", "market_size", "comp_pattern", "share_rank",
    "moat_type", "pricing_power", "fcf_trend", "inst_hold", "broker_cov", "research_cnt",
    "pe_pct", "peg", "vs_industry", "debt_ratio", "int_debt_ratio", "cash_cover",
    "goodwill_ratio", "pledge_ratio", "hold_reduce", "audit", "reg_penalty", "stock_type",
]


# ---------- 真实财务缓存（排行/评分共用，避免重复请求）----------
_FUND_CACHE = {}


def _annual_cached(code):
    c6 = str(code or "")[-6:]
    if c6 in _FUND_CACHE:
        return _FUND_CACHE[c6]
    try:
        import research
        v = research.fetch_annual_metrics(c6)
    except Exception:
        v = {}
    _FUND_CACHE[c6] = v or {}
    return _FUND_CACHE[c6]


def _v50_real(hard):
    """真实财务数据 → V5.0 硬指标（会覆盖 AI 的猜测值）。"""
    f = dict(hard.get("fund") or {})
    out = {}
    for k in ("roe5", "gross3", "net3", "ocf_ratio", "rev_cagr3", "profit_cagr3",
              "growth_consistency", "margin_stability", "dividend_yield", "industry"):
        if f.get(k) is not None:
            out[k] = f[k]
    if hard.get("float_cap_yi") is not None:
        out["float_cap"] = hard.get("float_cap_yi")
    if hard.get("avg_turn_yi") is not None:
        out["avg_amt"] = hard.get("avg_turn_yi")
    # 估值分位：用当日 PE 与行业做粗略分位（真实可得的部分）
    if hard.get("pe") is not None:
        out["pe_ttm"] = hard.get("pe")
    return out


def _build_fill_messages_v50(hard, user_note=""):
    """V5.0 填参提示词：把已核实的真实数据全摆给模型，只让它补定性判断。"""
    fund = hard.get("fund") or {}
    lines = []
    lines.append(f"公司：{hard.get('name') or ''} {hard.get('code') or ''}"
                 + (f"｜行业：{fund.get('industry') or hard.get('industry') or '未知'}"))
    if hard.get("price") is not None:
        lines.append(f"行情：现价{hard.get('price')} 今日{hard.get('chg_pct')}% "
                     f"5日{hard.get('chg_5d')}% 20日{hard.get('chg_20d')}% "
                     f"换手{hard.get('turnover_rate')}% 流通市值{hard.get('float_cap_yi')}亿 "
                     f"日均成交{hard.get('avg_turn_yi')}亿")
    if fund:
        lines.append("已核实财务（不得改动，不得编造）："
                     f"近5年ROE均值{fund.get('roe5')}%｜近3年毛利率均值{fund.get('gross3')}%｜"
                     f"近3年净利率均值{fund.get('net3')}%｜营收3年CAGR{fund.get('rev_cagr3')}%｜"
                     f"净利3年CAGR{fund.get('profit_cagr3')}%｜经营现金流/净利{fund.get('ocf_ratio')}｜"
                     f"股息率{fund.get('dividend_yield')}%")
    mate = ""
    try:
        import research
        m = research.fetch_material(code=hard.get("code"), name=hard.get("name"), news_limit=6, ann_limit=4)
        titles = [n.get("title") for n in (m.get("news") or [])[:5] if n.get("title")]
        if titles:
            mate = "近期公开消息：" + "｜".join(t[:36] for t in titles)
    except Exception:
        pass
    if mate:
        lines.append(mate)
    if user_note:
        lines.append(f"用户备注：{user_note}")

    sys = ("你是A股中长线基本面分析师。你的任务：基于给定的公司信息，判断它的产业与经营质地，"
           "输出 V5.0 评分体系所需的参数。**严禁编造财务数字**（财务数据已由接口核实并给出）。"
           "拿不准的字段可以省略，不要瞎填。只输出 JSON，不要解释。")
    usr = ("请输出如下 JSON（filled 里只需要你判断得到的字段，枚举值必须用给定英文代号）：\n"
           '{"filled": {...}, "reasons": {"字段名": "一句话依据"}}\n\n'
           "可填字段与允许值：\n"
           + "\n".join(f"  {k}: {v}" for k, v in _V50_ENUMS.items())
           + "\n  数值字段（用数字）：ind_growth=行业近3年复合增速%、"
             "share_rank=first_over20行业第一且>20%/top3前三/top10前十/other其他、"
             "inst_hold=机构持仓占比%、broker_cov=券商覆盖家数、research_cnt=近3月机构调研次数、"
             "pe_pct=PE历史分位%、peg=PEG、debt_ratio=资产负债率%、int_debt_ratio=有息负债率%、"
             "cash_cover=货币资金/短期有息负债、goodwill_ratio=商誉/净资产%、pledge_ratio=质押率%\n\n"
           "已知信息：\n" + "\n".join(lines))
    return [{"role": "system", "content": sys}, {"role": "user", "content": usr}]


def _v50_rule_fallback(hard):
    """零 AI 模式：只用真实数据 + 行业常识给可推的字段，其余留空（走中性）。"""
    f = _v50_real(hard)
    filled = {k: v for k, v in f.items() if k in _V50_AI_FIELDS or k in
              ("roe5", "gross3", "net3", "ocf_ratio", "rev_cagr3", "profit_cagr3",
               "growth_consistency", "margin_stability", "dividend_yield")}
    ind = (hard.get("fund") or {}).get("industry") or hard.get("industry") or ""
    # 行业生命周期/格局：规则层只能给粗判，明确标注为"规则推断"
    if any(k in ind for k in ("白酒", "食品", "饮料", "家电", "银行", "保险", "煤炭", "钢铁", "石化")):
        filled.setdefault("ind_life", "mature")
    elif any(k in ind for k in ("半导体", "电池", "光伏", "储能", "软件", "医疗", "机器人", "军工")):
        filled.setdefault("ind_life", "growth")
    if hard.get("pe") is not None:
        try:
            pe = float(hard["pe"])
            filled.setdefault("pe_pct", 70 if pe > 60 else (50 if pe > 35 else 30))
        except Exception:
            pass
    return {"filled": filled, "reasons": {"说明": "零AI模式：仅使用接口真实财务数据推导，"
                                        "定性字段（产业格局/护城河/治理等）未填，按中性计分"},
            "source": "rule_fallback"}


def llm_fill_input_v50(hard, user_note="", llm=None):
    """V5.0 填参：云端 → 本地 Ollama → 规则降级。"""
    llm = llm or {}
    backend, cu, ck, cm = analyzer.resolve_llm(llm)
    model = llm.get("ollama_model") or analyzer.DEFAULT_MODEL
    real = _v50_real(hard)                       # 真实值（最后会覆盖 AI 的任何猜测）
    messages = _build_fill_messages_v50(hard, user_note)
    cloud_cfg = {"base_url": cu, "api_key": ck, "model": cm} if (backend in ("auto", "cloud") and cu and ck) else None

    def _merge(d):
        filled = dict((d or {}).get("filled") or {})
        filled.update(real)                      # 真实数据优先级最高
        return {"filled": filled,
                "reasons": dict((d or {}).get("reasons") or {}),
                "source": "cloud"}

    if cloud_cfg:
        try:
            d = _parse_filled(_call_cloud_json(messages, cloud_cfg))
            if d and d.get("filled"):
                r = _merge(d); r["source"] = "cloud"; return r
        except Exception:
            pass
    if backend in ("auto", "ollama") and not cloud_cfg:
        try:
            online, _, _ = analyzer.detect_ollama(model)
            if online:
                d = _parse_filled(_call_ollama_json(messages, model))
                if d and d.get("filled"):
                    r = _merge(d); r["source"] = "ollama"; return r
        except Exception:
            pass
    return _v50_rule_fallback(hard)


def peers_chg5(peer_names, exclude_code=None, limit=8):
    """给定同题材候选票名列表，抓各自近5日涨幅，返回 [{name, code, chg_5d}]。
    供 AI 判断 f1 龙头地位（同题材内涨幅排名）时参照。失败返回 []。"""
    out = []
    for nm in (peer_names or [])[:limit]:
        try:
            hits = search_stock(nm, limit=1)
            if not hits:
                continue
            c = hits[0]["code"]
            if exclude_code and c == exclude_code:
                continue
            kl = _fetch_kline(_tcode(c), n=10)
            c5 = _pct_change(kl[1], 5) if kl else None
            if c5 is not None:
                out.append({"name": hits[0]["name"], "code": c, "chg_5d": c5})
        except Exception:
            continue
    return out


# ---------- 涨停池（短线模式数据源）----------
def fetch_limitup_pool(date=None, pagesize=100):
    """东财涨停池：含 首封时间/封单额/封单量/流通市值/连板数/炸板数/板块。
    返回 {date, count, stocks:[{code,name,fbt,fund,p,ltsz,lbc,zbc,hybk,hs,zdp}], sector_count:{板块:家数}}
    失败返回 None。date=None 取最近交易日。"""
    if not date:
        date = _recent_trade_date()
    u = ("https://push2ex.eastmoney.com/getTopicZTPool"
         "?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt"
         f"&Pageindex=0&pagesize={pagesize}&sort=fbt%3Aasc&date={date}")
    raw = _http_get(u, timeout=12, headers={"User-Agent": "Mozilla/5.0",
                                           "Referer": "https://quote.eastmoney.com/"})
    if not raw:
        return None
    try:
        d = json.loads(raw)
        pool = (d.get("data") or {}).get("pool") or []
        if not pool:
            return None
        from collections import Counter
        sect = Counter(x.get("hybk", "") for x in pool)
        stocks = []
        for x in pool:
            code = str(x.get("c", ""))
            if not code:
                continue
            tcode = ("sh" if code.startswith(("6", "9", "5")) else "sz") + code
            zttj = x.get("zttj") or {}
            stocks.append({
                "code": tcode, "name": x.get("n", ""),
                "fbt": x.get("fbt"), "fund": x.get("fund"), "p": x.get("p"),
                "ltsz": x.get("ltsz"), "lbc": x.get("lbc"), "zbc": x.get("zbc"),
                "hybk": x.get("hybk", ""), "hs": x.get("hs"),
                "zdp": x.get("zdp"), "amount": x.get("amount"),
                "ct": zttj.get("ct") if isinstance(zttj, dict) else None,   # 近N日涨停次数
            })
        return {"date": d.get("data", {}).get("qdate", date),
                "count": len(stocks), "stocks": stocks,
                "sector_count": dict(sect)}
    except Exception:
        return None


def fetch_zhaban_pool(date=None, pagesize=100):
    """东财炸板池（今天摸过涨停但被砸开）。数据源参数与涨停池同：dpt=wz.ztzt。
    返回 {date, count, stocks:[{code,name,fbt,zbc,zdp,hs,hybk,ltsz,amount,ct}], sector_count}
    注意：炸板池没有封单额(fund=None)。失败返回 None。"""
    if not date:
        date = _recent_trade_date()
    u = ("https://push2ex.eastmoney.com/getTopicZBPool"
         "?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt"
         f"&Pageindex=0&pagesize={pagesize}&sort=fbt%3Aasc&date={date}")
    raw = _http_get(u, timeout=12, headers={"User-Agent": "Mozilla/5.0",
                                           "Referer": "https://quote.eastmoney.com/"})
    if not raw:
        return None
    try:
        d = json.loads(raw)
        pool = (d.get("data") or {}).get("pool") or []
        if not pool:
            return None
        from collections import Counter
        sect = Counter(x.get("hybk", "") for x in pool)
        stocks = []
        for x in pool:
            code = str(x.get("c", ""))
            if not code:
                continue
            tcode = ("sh" if code.startswith(("6", "9", "5")) else "sz") + code
            zttj = x.get("zttj") or {}
            stocks.append({
                "code": tcode, "name": x.get("n", ""),
                "fbt": x.get("fbt"), "zbc": x.get("zbc"),
                "zdp": x.get("zdp"), "hs": x.get("hs"),
                "hybk": x.get("hybk", ""), "ltsz": x.get("ltsz"),
                "amount": x.get("amount"),
                "ct": zttj.get("ct") if isinstance(zttj, dict) else None,
            })
        return {"date": d.get("data", {}).get("qdate", date),
                "count": len(stocks), "stocks": stocks,
                "sector_count": dict(sect)}
    except Exception:
        return None


# ---------- 短线评分的辅助计算 ----------
def _limit_pct(code, name=""):
    """该股涨停幅度(%)：主板10 / 创业板·科创板20 / 北交所30 / ST 5。"""
    if "ST" in (name or "").upper():
        return 5.0
    bare = re.sub(r"^[a-z]+", "", code, flags=re.I)
    if bare.startswith(("300", "301", "688", "689")):
        return 20.0
    if bare.startswith(("4", "8")):          # 北交所 43xxxx/83xxxx/87xxxx/88xxxx
        return 30.0
    return 10.0


def _norm_sector(s):
    """板块名归一：去空白、去末尾罗马数字（东财 f127 常带 'Ⅱ'，而池子里 hybk 有时被截断）。"""
    s = (s or "").strip()
    s = re.sub(r"[ⅠⅡⅢⅣⅣIVX]+$", "", s)
    return s.strip()


def _sector_count_for(name, sector_count):
    """把个股行业名匹配到涨停池的板块家数上。
    池子的 hybk 可能被截断（'计算机设' vs '计算机设备'），故用前缀双向匹配。"""
    if not name or not sector_count:
        return 1
    n = _norm_sector(name)
    for k, v in sector_count.items():
        kn = _norm_sector(k)
        if not kn:
            continue
        if kn == n or (len(kn) >= 2 and n.startswith(kn)) or (len(n) >= 2 and kn.startswith(n)):
            return v
    return 1


def fetch_stock_sector(code):
    """取个股所属行业（东财 f127）。失败返回空串。"""
    bare = re.sub(r"^[a-z]+", "", code, flags=re.I)
    secid = ("1." if bare.startswith(("6", "9", "5")) else "0.") + bare
    u = (f"https://push2delay.eastmoney.com/api/qt/stock/get"
         f"?secid={secid}&fields=f127")
    raw = _http_get(u, timeout=8, headers={"User-Agent": "Mozilla/5.0",
                                          "Referer": "https://quote.eastmoney.com/"})
    if not raw:
        return ""
    try:
        d = (json.loads(raw).get("data") or {})
        return d.get("f127") or ""
    except Exception:
        return ""


def _short_context(tcode, code, name="", n=8, hard=None, kl=None):
    """从 K 线推导短线评分所需的量价上下文：
      limit_pct     该板涨停幅度(%)
      lu_days       近5个交易日涨停次数（非涨停票也能评「持续性」）
      vol_ratio     量比 = 今日成交额 ÷ 前5日均额
      close_vs_high 收盘距当日最高(%)
      chg5          近5日涨幅(%)
      kline_ok      K 线是否取到（False 时上述几项不可用，必须告知用户）
    kl: 可选，调用方已抓好的 K 线（避免重复请求）。
    K 线取不到时，用行情接口的当日最高/最低兜底算出 close_vs_high。"""
    hard = hard or {}
    lp = _limit_pct(code, name)
    ctx = {"limit_pct": lp, "kline_ok": False}
    if kl is None:
        kl = _fetch_kline(tcode, n=n)
    if kl:
        ctx["kline_ok"] = True
        dates, closes, highs, lows, amounts = kl
        # 近5日涨停次数（用日涨幅判定，容忍 0.6 个点误差）
        lu, m = 0, min(5, len(closes) - 1)
        for i in range(len(closes) - m, len(closes)):
            if i >= 1 and closes[i - 1]:
                p = (closes[i] / closes[i - 1] - 1) * 100
                if p >= lp - 0.6:
                    lu += 1
        ctx["lu_days"] = lu
        ctx["chg5"] = _pct_change(closes, 5)
        # 量比：今日额 ÷ 前5日均额
        if len(amounts) >= 6:
            prev = [a for a in amounts[-6:-1] if a]
            if prev:
                avg = sum(prev) / len(prev)
                if avg > 0 and amounts[-1]:
                    ctx["vol_ratio"] = round(amounts[-1] / avg, 2)
        if highs and highs[-1]:
            ctx["close_vs_high"] = round((closes[-1] / highs[-1] - 1) * 100, 2)
    # 兜底：K 线不可用时，用行情快照的当日最高算「收盘距最高」
    if "close_vs_high" not in ctx:
        hi, px = hard.get("day_high"), hard.get("latest_price")
        if hi and px:
            ctx["close_vs_high"] = round((px / hi - 1) * 100, 2)
            ctx["close_vs_high_src"] = "quote"
    return ctx



def _recent_trade_date():
    """粗略取最近交易日（跳过周末；节假日不精确，但接口容错）。"""
    import datetime
    dt = datetime.date.today()
    # 若今天是周末，回退到上周五
    while dt.weekday() >= 5:
        dt -= datetime.timedelta(days=1)
    return dt.strftime("%Y%m%d")


# ---------- 市场热度排行（涨幅榜前60 → 逐只评分）----------
def _top_gainers_sina(limit=60):
    """东财 push2 系列不可用时，切换新浪全市场实时行情（按涨幅降序）。"""
    try:
        import market_alt
        return market_alt.top_gainers(limit)
    except Exception:
        return None


def _fallback_top(limit, pk):
    """自动模式才允许切一次备源；手动指定源不通就返回空榜，不跨源狂试。"""
    if not pk["allow_fallback"]:
        return []
    return _top_gainers_sina(limit) or []


def fetch_top_gainers(limit=60):
    """东财延迟行情源（push2delay，反而不限流）取当日涨幅榜前 limit 只。
    返回 [{code, name, price, chg_pct, amount_yi, turnover, float_cap_yi, pe}]。
    过滤：剔除 ST / 新股(N) / 退市。"""
    import source_pref
    pk = source_pref.pick("market")
    if pk["primary"] == "sina":
        # 用户指定新浪 / 腾讯（腾讯无全市场）→ 直接走新浪，一次都不碰东财
        return _top_gainers_sina(limit) or []
    u = ("https://push2delay.eastmoney.com/api/qt/clist/get"
         "?pn=1&pz=100&po=1&np=1&fltt=2&invt=2&fid=f3"
         "&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"
         "&fields=f2,f3,f5,f6,f8,f12,f14,f18,f20,f21")
    raw = _http_get(u, timeout=12, headers={"User-Agent": "Mozilla/5.0",
                                            "Referer": "https://quote.eastmoney.com/"})
    if not raw:
        return _fallback_top(limit, pk)
    try:
        d = json.loads(raw)
        diff = (d.get("data") or {}).get("diff") or []
        out = []
        for x in diff:
            nm = x.get("f14", "")
            code = str(x.get("f12", ""))
            if not code or not nm:
                continue
            if "ST" in nm.upper() or nm.startswith("N") or "退" in nm:
                continue
            out.append({
                "code": ("sh" if code.startswith(("6", "9", "5")) else "sz") + code,
                "name": nm,
                "price": x.get("f2"),
                "chg_pct": x.get("f3"),
                "turnover": x.get("f8"),
                "amount_yi": round((x.get("f6") or 0) / 1e8, 2),
                "float_cap_yi": round((x.get("f21") or 0) / 1e8, 1),
                "pe": x.get("f18"),
            })
            if len(out) >= limit:
                break
        # 东财返回空榜单（data=null 等）也要换源，不能把空排行交给用户
        return out if len(out) >= 5 else _fallback_top(limit, pk)
    except Exception:
        return _fallback_top(limit, pk)



# ---------- 量化分取用（2026-09-15：排行新增量化列）----------
_QUANT_CACHE = {}


def _quant_of(code):
    """取单票量化分（Q1.0）。快照已在 quant 内部做进程内缓存，这里再包一层字典缓存。"""
    c6 = str(code or "")[-6:]
    if not c6:
        return None
    if c6 in _QUANT_CACHE:
        return _QUANT_CACHE[c6]
    try:
        import quant
        r = quant.quant_score(c6)
        val = {"total": r.get("total"), "grade": r.get("grade"),
               "pct": r.get("pct"), "industry": r.get("industry")} if r.get("ok") else None
    except Exception:
        val = None
    _QUANT_CACHE[c6] = val
    return val


def _facts_md(hard, short):
    """个股客观数据速览（放在解读最前面，避免 AI 讲空话）。"""
    h = hard or {}
    sh = short or {}
    L = ["## 个股速览（客观数据）"]
    bits = []
    if h.get("name"):
        bits.append(f"**{h.get('name')} {h.get('code') or ''}**")
    if h.get("industry"):
        bits.append(f"行业：{h.get('industry')}")
    if h.get("price") is not None:
        bits.append(f"现价：{h.get('price')}")
    if h.get("chg_pct") is not None:
        bits.append(f"今日：{h.get('chg_pct')}%")
    if h.get("chg_5d") is not None:
        bits.append(f"5日：{h.get('chg_5d')}%")
    if h.get("chg_20d") is not None:
        bits.append(f"20日：{h.get('chg_20d')}%")
    if h.get("turnover_rate") is not None:
        bits.append(f"换手：{h.get('turnover_rate')}%")
    if h.get("float_cap_yi") is not None:
        bits.append(f"流通市值：{h.get('float_cap_yi')}亿")
    if sh.get("total") is not None:
        bits.append(f"短线分：{sh.get('total')}（{sh.get('state_label') or ''}）")
    bo = sh.get("board") or {}
    if bo.get("board_name"):
        bits.append(f"板块：{bo.get('board_name')}"
                    + (f" 板块内排名 {bo.get('rank')}/{bo.get('board_total')}" if bo.get("rank") else ""))
    tr = sh.get("trend") or {}
    if tr.get("days") is not None:
        bits.append(f"本轮已走 {tr.get('days')} 日 / 累计 {tr.get('gain')}%")
    L.append("- " + " ｜ ".join(bits) if bits else "- （未取到数据）")
    return "\n".join(L)



def _turnover_factor(v):
    """换手活跃度系数（沿用短线 V1.4 F 量能口径）：8~20% 最健康，缩量/过热打折。
    ⚠️ 该系数作用于**热度总分**而非只乘换手分项——否则缩量票的换手分位本来就是 0，
    打折等于没打，一字板仍会靠涨幅稳居榜首（失去「热度≠涨幅榜」的意义）。
    返回 (系数, 标签)。数据缺失按中性 0.80 计，不重罚。"""
    if v is None:
        return 0.80, "缺失"
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0.80, "缺失"
    if v < 3:
        return 0.55, "缩量"
    if v < 8:
        return 0.85, "温和"
    if v <= 20:
        return 1.00, "活跃"
    if v <= 35:
        return 0.92, "偏高"
    return 0.72, "过热"


def _hot_scores(tops):
    """市场热度分（0~100）= (涨幅分位 x 60 + 换手分位 x 40) x 换手活跃度系数。

    分位在「本次候选池」内做横截面排名（纯计算，零网络请求）：
    值最大者 100 分位、最小者 0 分位；缺失值用该列中位数填补 → 约 50 分位（中性）。
    活跃度系数作用于总分：一字板/缩量（无换手承接）会被明显压分，
    换手活跃且持续放量的票能上位 —— 热度排行不再等于涨幅榜。
    """
    n = len(tops) or 1

    def pcts(vals):
        good = sorted(v for v in vals if isinstance(v, (int, float)))
        med = good[len(good) // 2] if good else 0.0
        arr = [v if isinstance(v, (int, float)) else med for v in vals]
        order = sorted(range(n), key=lambda i: arr[i])
        out = [50.0] * n
        if n > 1:
            for rank, i in enumerate(order):
                out[i] = rank / (n - 1) * 100.0
        return out

    chg = pcts([x.get("chg_pct") for x in tops])
    trn = pcts([x.get("turnover") for x in tops])
    for i, x in enumerate(tops):
        f, label = _turnover_factor(x.get("turnover"))
        x["hot_score"] = round((0.60 * chg[i] + 0.40 * trn[i]) * f, 1)
        x["turn_label"] = label
    return tops


def scan_market_top(limit=60, score_limit=60, workers=8):
    """市场热度排行：涨幅榜候选池(最多 100 只) → 算热度分(涨幅+换手) →
    取热度前 score_limit 只 → 逐只跑中长线规则层评分 → 按热度分排名。
    注意：规则层无法判题材/现货/财报，这里给的是「量价+流动性」的客观初值，
    真实题材分需要点进「搜索」用 AI 填参。返回 {ok, count, ranked:[...]}。
    性能 & 限流：候选池由同一次 clist 请求取满 pz=100（新浪备源同样 num=100 一次），
    **接口次数与原来完全相同**；逐只深度评分仍只跑 60 只（8 线程）。"""
    tops = fetch_top_gainers(limit=max(limit, 100))
    if not tops:
        return {"ok": False, "error": "行情榜获取失败（接口限流或非交易日）"}
    _hot_scores(tops)
    tops.sort(key=lambda x: -x.get("hot_score", 0))
    tops = tops[:max(score_limit, 1)]
    pool = fetch_limitup_pool()          # 只拉一次，给 short_for 复用
    zpool = fetch_zhaban_pool()          # 炸板池也只拉一次
    from concurrent.futures import ThreadPoolExecutor

    def _one(t):
        try:
            hard = fetch_stock_data(t["code"])
            hard["fund"] = _annual_cached(t["code"])
            si = {"v50": _v50_rule_fallback(hard)["filled"]}
            sc = score_v42(si)
            return {
                "code": t["code"], "name": t["name"],
                "chg_pct": t["chg_pct"], "amount_yi": t["amount_yi"],
                "turnover": hard.get("turnover_rate") or t["turnover"],
                "hot_score": t.get("hot_score"), "turn_label": t.get("turn_label", "缺失"),
                "float_cap_yi": hard.get("float_cap_yi") or t["float_cap_yi"],
                "chg_5d": hard.get("chg_5d"), "chg_20d": hard.get("chg_20d"),
                "total": sc["total"], "grade": sc["grade"], "grade_kind": sc["grade_kind"],
                "breakdown": sc["breakdown"],
                "short": short_for(t["code"], hard, pool, zpool),   # 短线分并行展示
                "quant": _quant_of(t["code"]),                      # 量化模型分（Q1.0）
            }
        except Exception:
            return None

    out = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for r in ex.map(_one, tops[:score_limit]):
            if r:
                out.append(r)
    out.sort(key=lambda x: -(x.get("hot_score") or 0))
    return {"ok": True, "count": len(out), "ranked": out,
            "version": "V4.3", "hot_model": "V1.0",
            "hot_formula": "热度分 = (涨幅分位x60 + 换手分位x40) x 换手活跃度系数"}


# ---------- 板块数据（短线 V1.3：板块内排名 + 板块跟随度 + 动态窗口）----------
_BOARD_CACHE = {}          # cache_key -> (ts, data)
_BOARD_TTL = 300


def _board_cached(key, fn):
    now = time.time()
    hit = _BOARD_CACHE.get(key)
    if hit and now - hit[0] < _BOARD_TTL:
        return hit[1]
    val = fn()
    if val is not None:
        _BOARD_CACHE[key] = (now, val)
    return val


def _to_secid(code):
    bare = re.sub(r"^[a-z]+", "", code, flags=re.I)
    return ("1." if bare.startswith(("6", "9", "5")) else "0.") + bare


def fetch_stock_boards(code):
    """个股所属的全部板块（东财 slist 接口，spt=3）。
    返回 [{code,name,chg,up,down}]，chg=板块当日涨幅%，up=板块内上涨家数。
    ⚠️ 首条不一定是行业板块（如瑞尔特首条是「卫浴制品」而非「家居用品」），
    必须用 f127 行业名去匹配，见 _pick_industry_board()。"""
    secid = _to_secid(code)

    def _do():
        u = ("https://push2delay.eastmoney.com/api/qt/slist/get"
             f"?spt=3&fltt=2&invt=2&fields=f12,f13,f14,f3,f104,f105&secid={secid}&pn=1&pz=20")
        raw = _http_get(u, timeout=10, headers={"User-Agent": "Mozilla/5.0",
                                               "Referer": "https://quote.eastmoney.com/"})
        if not raw:
            return None
        try:
            diff = (json.loads(raw).get("data") or {}).get("diff") or {}
            items = list(diff.values()) if isinstance(diff, dict) else diff
            out = []
            for x in items:
                bc = str(x.get("f12") or "")
                if not bc.startswith("BK"):
                    continue
                out.append({"code": bc, "name": x.get("f14") or "",
                            "chg": x.get("f3"), "up": x.get("f104"), "down": x.get("f105")})
            return out or None
        except Exception:
            return None
    return _board_cached("slist:" + secid, _do)


def fetch_board_list():
    """东财行业板块全量列表（分页拉取，每页 100）。返回 [{code,name,chg,up,down}]。
    用于按行业名兜底匹配板块（slist 拿不到时）。失败返回 None。"""
    def _do():
        out, seen = [], set()
        for pn in range(1, 7):
            u = ("https://push2delay.eastmoney.com/api/qt/clist/get"
                 f"?pn={pn}&pz=100&po=1&np=1&fltt=2&invt=2&fid=f3&fs=m:90+t:2"
                 "&fields=f12,f14,f3,f104,f105")
            raw = _http_get(u, timeout=12, headers={"User-Agent": "Mozilla/5.0",
                                                   "Referer": "https://quote.eastmoney.com/"})
            if not raw:
                break
            try:
                diff = (json.loads(raw).get("data") or {}).get("diff") or []
            except Exception:
                break
            if not diff:
                break
            for x in diff:
                bc = str(x.get("f12") or "")
                if not bc or bc in seen:
                    continue
                seen.add(bc)
                out.append({"code": bc, "name": x.get("f14") or "",
                            "chg": x.get("f3"), "up": x.get("f104"), "down": x.get("f105")})
            if len(diff) < 100:
                break
        return out or None
    return _board_cached("list", _do)


def fetch_board_members(bk_code, limit=400):
    """某板块全部成分股 + 当日涨幅（按涨幅降序）。返回 [{code,name,chg}] 或 None。"""
    def _do():
        u = ("https://push2delay.eastmoney.com/api/qt/clist/get"
             f"?pn=1&pz={limit}&po=1&np=1&fltt=2&invt=2&fid=f3&fs=b:{bk_code}"
             "&fields=f12,f14,f3")
        raw = _http_get(u, timeout=12, headers={"User-Agent": "Mozilla/5.0",
                                               "Referer": "https://quote.eastmoney.com/"})
        if not raw:
            return None
        try:
            diff = (json.loads(raw).get("data") or {}).get("diff") or []
            out = []
            for x in diff:
                bc = str(x.get("f12") or "")
                if not bc:
                    continue
                out.append({"code": ("sh" if bc.startswith(("6", "9", "5")) else "sz") + bc,
                            "name": x.get("f14") or "", "chg": x.get("f3")})
            return out or None
        except Exception:
            return None
    return _board_cached("mem:" + bk_code, _do)


def _norm_board_name(s):
    """板块名归一：去罗马数字后缀与空白（东财行业名与板块名有 Ⅰ/Ⅱ/Ⅲ 差异）。"""
    s = (s or "").strip()
    return re.sub(r"[ⅠⅡⅢⅣⅤIVX]+$", "", s).strip()


def _pick_industry_board(boards, industry):
    """在个股所属板块里挑出「行业板块」。优先 f127 行业名精确匹配 → 前缀匹配 → 退化取首条。"""
    if not boards:
        return None
    n = _norm_board_name(industry)
    if n:
        for b in boards:
            if _norm_board_name(b["name"]) == n:
                return b
        for b in boards:
            bn = _norm_board_name(b["name"])
            if bn and (bn.startswith(n) or n.startswith(bn)):
                return b
    return boards[0]


def _board_norm_factor(code):
    """按板制给涨幅打折，避免 20% 制天然占优（腾哥：『20 稍微减一点』）。
    主板 10% 制 ×1.0 / 创业板·科创板 20% 制 ×0.75 / 北交所 30% 制 ×0.6。"""
    bare = re.sub(r"^[a-z]+", "", code, flags=re.I)
    if bare.startswith(("300", "301", "688", "689")):
        return 0.75
    if bare.startswith(("4", "8")):
        return 0.6
    return 1.0


def board_context(code, industry=""):
    """个股在其【行业板块】内的位置 —— 短线 V1.3 的 E（带动性）与 B（板块跟随）都靠它。
    返回 {} 或：
      board_name/board_code/board_chg  板块名、代码、当日涨幅%
      board_total/board_up             成分股数、上涨家数
      rank/pct_rank                    按「板制归一涨幅」排名（1=板块第一）
      norm_chg                         本股归一后涨幅
      linkage                          同向联动家数（板块内涨幅≥5%的家数）
      peer_chg                         板块内涨幅中位数（判断是不是「板块整体在动」）
    """
    boards = fetch_stock_boards(code)
    if not boards:
        boards = fetch_board_list()
    b = _pick_industry_board(boards, industry)
    if not b:
        return {}
    members = fetch_board_members(b["code"])
    if not members:
        return {}
    ranked = []
    for m in members:
        ch = m.get("chg")
        if ch is None:
            continue
        ranked.append((m["code"], float(ch), float(ch) * _board_norm_factor(m["code"])))
    if not ranked:
        return {}
    ranked.sort(key=lambda x: -x[2])
    total = len(ranked)
    rank, norm_chg = None, None
    for i, (c, _raw, nv) in enumerate(ranked, 1):
        if c == code:
            rank, norm_chg = i, round(nv, 2)
            break
    chgs = sorted(r[1] for r in ranked)
    mid = chgs[len(chgs) // 2] if chgs else None
    linkage = sum(1 for _c, raw, _nv in ranked if raw >= 5.0)
    return {
        "board_name": b["name"], "board_code": b["code"], "board_chg": b.get("chg"),
        "board_total": total, "board_up": b.get("up"),
        "rank": rank, "pct_rank": (round(rank / total, 3) if rank and total else None),
        "norm_chg": norm_chg, "linkage": linkage, "peer_chg": mid,
    }


def _trend_info(closes, max_days=20):
    """本轮行情信息 —— 「持续性」用它，实现窗口自适应。
    返回 (持续天数, 本轮涨幅%, 窗口天数, 强势天数, 强于涨停一半的天数)。
    定义：以近 max_days 日的最低收盘为本轮起点。
      持续天数 = 距该低点的交易日数
      本轮涨幅 = 现价÷该低点 - 1
      强势天数 = 本轮内单日涨幅 ≥5% 的天数（含涨停日）
    为什么用「距底涨幅」而不是「近N日涨幅」：若用近N日涨幅，当低点出现在 N 天前附近时，
    会出现「距底13日却取20日窗口、结果算出 -3.2%」的矛盾（工业富联实测）。
    以低点为基准则永远衡量「这波从底部起来了多少」，语义自洽。
    为什么还要算「强势天数」：有些强票（如长飞光纤）连日大涨但从不封板，
    只用「涨停次数」衡量会把它错杀成 1 分（腾哥：它已经算板块小龙头了）。
    ⚠️ 东财板块指数K线(90.BKxxxx)实测返回空 klines，故用个股自身趋势作窗口代理。"""
    if not closes or len(closes) < 3:
        return 5, None, 5, 0, 0
    seg = closes[-max_days:] if len(closes) > max_days else list(closes)
    lo_i = min(range(len(seg)), key=lambda i: seg[i])
    lo = seg[lo_i]
    days = len(seg) - 1 - lo_i
    days = max(5, min(max_days, days))
    gain = round((seg[-1] / lo - 1) * 100, 2) if lo else None
    # 强势天数：本轮内单日涨幅 ≥5% 的次数（从低点之后开始算）
    strong = 0
    for i in range(lo_i + 1, len(seg)):
        if seg[i - 1] and (seg[i] / seg[i - 1] - 1) * 100 >= 5.0:
            strong += 1
    win = 5 if days <= 5 else (10 if days <= 10 else 20)
    return days, gain, win, strong, days


def _uptrend_days(closes, max_days=20):
    """兼容旧调用：只返回本轮行情持续天数。"""
    return _trend_info(closes, max_days)[0]


def _window_chg(closes, up_days=None):
    """兼容旧调用：按窗口返回 (本轮涨幅%, 窗口天数)。"""
    _d, gain, win, _s, _sd = _trend_info(closes, 20)
    return gain, win


# ---------- 4) 串联：auto_score ----------
def auto_score(code=None, name=None, route_hint="auto", note="", llm=None, peers=None):
    """完整闭环：识别代码 → 抓数据 → AI 填参 → 跑分 → 解读。
    peers: 可选，同题材候选票名列表，用于给 AI 提供 f1 龙头的同题材涨幅参照。"""
    llm = llm or {}
    # 1) 识别代码
    if not code:
        if name:
            hits = search_stock(name, limit=1)
            if hits:
                code = hits[0]["code"]
                name = hits[0]["name"]
    if not code:
        return {"ok": False, "error": "无法识别股票，请检查名称/代码/简拼"}

    # 2) 抓硬数据
    hard = fetch_stock_data(code)
    if name and not hard.get("name"):
        hard["name"] = name

    # 2.5) 同题材参照票涨幅（供 AI 判 f1 龙头）
    if peers:
        pl = peers_chg5(peers, exclude_code=code)
        if pl:
            hard["theme_peers"] = pl      # [{name, code, chg_5d}]，AI 据此比同题材排名

    # 2.7) 真实财务指标（V5.0 优先用真数据；接口拿不到的才交给 AI）
    if not hard.get("fund"):
        hard["fund"] = _annual_cached(code)

    # 3) AI 填参（V5.0 字段：产业/格局/护城河/估值/治理）
    fill = llm_fill_input_v50(hard, note, llm)
    filled = fill.get("filled", {})
    reasons = fill.get("reasons", {})
    fill_source = fill.get("source", "rule_fallback")

    # 4) 组装 ScoreInput（硬数字用接口真实值，覆盖 LLM 可能编的数字）
    si = dict(filled)
    si["v50"] = dict(filled)                      # V5.0 全量参数（真实值已在填参内合并）
    si["float_cap"] = hard.get("float_cap_yi") or 0
    si["avg_turn"] = hard.get("avg_turn_yi") or 0
    # V5.0：不再有催化剂级别/发酵/叙事/认可度/六因子等旧字段
    # V4.3 新增维度的兜底（AI 漏填时给中性值，避免 KeyError）
    si.setdefault("inst_level", "mid")
    si.setdefault("inst_pct", 0.0)
    si.setdefault("is_profit", None)
    si.setdefault("yoy_pct", None)
    si.setdefault("reversal", False)
    si.setdefault("annualized_yi", None)

    # 5) 跑分
    score_result = score_v42(si)

    # 5.5) 短线评分 —— 提前算，让 AI 解读能引用它的结构特征
    #      （此前它在 return 里才算，导致解读看不到短线信息）
    short_result = short_for(code, hard)

    # 5.6) 调研素材：新闻 / 公告 / 多期财务 —— AI 解读的原料
    #      解读要能说出"这一波在炒什么、基本面撑不撑得住"，就必须有真实材料，
    #      否则模型只能凭训练记忆编，那还不如不给。
    material = research.fetch_material(code=code, name=hard.get("name") or name)

    # 6) AI 解读
    analysis = analyzer.analyze_v42(
        si, score_result, route_hint=route_hint, note=note,
        model=llm.get("ollama_model") or analyzer.DEFAULT_MODEL,
        llm={"backend": llm.get("backend", "auto"),
             "base_url": llm.get("base_url", ""),
             "api_key": llm.get("api_key", ""),
             "model": llm.get("model", "")},
        hard=hard, short=short_result, material=material,
    )

    # 7) 个股速览 + 短线总结（均基于真实数据，规则层不花 AI 额度）
    try:
        facts_md = _facts_md(hard, short_result)
    except Exception:
        facts_md = ""
    try:
        short_review = analyzer.build_short_review(hard, short_result, material, note)
    except Exception as _e:
        short_review = {"text": "", "source": "rule", "error": str(_e)[:120]}
    # AI 解读前置「个股速览」，逼着它基于真实数字讲，而不是讲行业套话
    try:
        if facts_md and isinstance(analysis, dict) and analysis.get("text"):
            analysis = dict(analysis)
            analysis["text"] = facts_md + "\n\n" + analysis["text"]
    except Exception:
        pass

    return {
        "ok": True,
        "code": code,
        "name": hard.get("name") or name,
        "hard_data": hard,
        "facts_md": facts_md,
        "short_review": short_review,
        "fill_source": fill_source,
        "filled": filled,
        "reasons": reasons,
        "score": score_result,
        "analysis": analysis,
        "short": short_result,                      # 短线模式评分（并行输出）
        "material": material,                       # 调研素材（前端可展开查看）
    }


# ---------- 5) 短线模式 ----------
def short_for(code, hard=None, pool=None, zpool=None):
    """给单只票算短线评分（V1.3）。
    状态：sealed 涨停封住 / zhaban 涨停炸板 / normal 未涨停。
    V1.3 新增三项数据：板块内排名、同向联动、动态窗口趋势。
    pool/zpool 可由调用方预算并复用，避免批量时重复请求。"""
    import scorer_short
    hard = hard or fetch_stock_data(code)
    name = hard.get("name") or ""
    if pool is None:
        pool = fetch_limitup_pool()
    if zpool is None:
        zpool = fetch_zhaban_pool()

    # K 线只抓一次（n=25，既够算量价上下文，也够算 20 日趋势窗口）
    kl = _fetch_kline(_tcode(code), 25)
    ctx = _short_context(_tcode(code), code, name, hard=hard, kl=kl)
    trend_days, trend_gain, win, strong_days, _sj = (5, None, 5, 0, 0)
    if kl:
        trend_days, trend_gain, win, strong_days, _sj = _trend_info(kl[1], 20)

    # 板块位置（带动性 E + 板块跟随 B2 + 同向联动 A2 都靠它）
    bctx = {}
    try:
        industry = fetch_stock_sector(code)
        bctx = board_context(code, industry) or {}
    except Exception:
        bctx = {}

    inp = {
        "chg5": ctx.get("chg5"),
        "hs": hard.get("turnover_rate"),
        "zdp": hard.get("change_pct"),
        "limit_pct": ctx.get("limit_pct", 10.0),
        "vol_ratio": ctx.get("vol_ratio"),
        "close_vs_high": ctx.get("close_vs_high"),
        "linkage": bctx.get("linkage"),
        "board_chg": bctx.get("board_chg"),
        "board_rank": bctx.get("rank"),
        "board_total": bctx.get("board_total"),
        "board_name": bctx.get("board_name"),
        "trend_days": trend_days, "trend_gain": trend_gain,
        "trend_window": win, "strong_days": strong_days,
        "norm_factor": _board_norm_factor(code),
    }
    # 板块家数：涨停池 + 炸板池合并（仅用于展示）
    all_sect = {}
    for src in (pool, zpool):
        if src:
            for k, v in (src.get("sector_count") or {}).items():
                all_sect[k] = all_sect.get(k, 0) + v

    state, info, rec = "normal", None, None
    if pool:
        rec = next((s for s in pool["stocks"] if s["code"] == code), None)
        if rec:
            state = "sealed"
    if rec is None and zpool:
        rec = next((s for s in zpool["stocks"] if s["code"] == code), None)
        if rec:
            state = "zhaban"

    if rec:
        inp["fbt"] = rec.get("fbt")
        inp["zbc"] = rec.get("zbc")
        inp["ct"] = rec.get("ct")
        if state == "sealed":
            inp["fund"] = rec.get("fund")
            inp["ltsz"] = rec.get("ltsz")
            inp["lbc"] = rec.get("lbc")
        sector_zt = all_sect.get(rec.get("hybk", ""), 1)
        info = {
            "state": state,
            "fbt": rec.get("fbt"), "lbc": rec.get("lbc"), "zbc": rec.get("zbc"),
            "ct": rec.get("ct"),
            "fund_yi": round((rec.get("fund") or 0) / 1e8, 2) if rec.get("fund") else None,
            "ltsz_yi": round((rec.get("ltsz") or 0) / 1e8, 1) if rec.get("ltsz") else None,
            "seal_ratio": (round((rec.get("fund") or 0) / (rec.get("ltsz") or 1) * 100, 2)
                           if rec.get("fund") and rec.get("ltsz") else None),
            "sector": rec.get("hybk", ""), "sector_zt": sector_zt,
        }
    else:
        info = {"state": "normal", "sector": bctx.get("board_name", ""),
                "sector_zt": 0, "lu_days": ctx.get("lu_days")}

    inp["state"] = state
    if state != "sealed" and not inp.get("ct"):
        inp["ct"] = ctx.get("lu_days")

    res = scorer_short.score_short(inp)
    res["in_pool"] = (state != "normal")
    res["limit_info"] = info
    res["ctx"] = ctx
    # 统一口径：硬数据卡与评分卡都展示「收盘距当日最高」，必须同源同值。
    # 以 ctx 为准（K 线用精确收盘价；K 线缺失时用行情最新价兜底），
    # 分时数据的最后一点未必是精确收盘价 —— 曾出现 -5.9%(分时) vs -6.03%(K线) 的不一致。
    ms_box = hard.get("minute_shape")
    if ms_box and ctx.get("close_vs_high") is not None:
        ms_box["close_vs_high_pct"] = ctx["close_vs_high"]
        ms_box["close_vs_high_src"] = ctx.get("close_vs_high_src", "kline")
    res["board"] = bctx
    res["trend"] = {"days": trend_days, "gain": trend_gain, "window": win,
                    "strong": strong_days}
    res["data_ok"] = bool(ctx.get("kline_ok"))
    if not res["data_ok"]:
        res["data_warning"] = ("K 线数据当前不可用（数据源限流），"
                              "本次评分的「持续性与本轮涨幅」维度无法计算，"
                              "分数偏低不代表票本身弱。请稍后重试。")
    return res


def scan_short_pool(date=None, limit=50, workers=8):
    """扫描当日【涨停池 + 炸板池】，对每只按状态跑短线评分并排名。
    返回 {date, count, ranked:[...], sector_count}。
    性能：K 线用线程池并发抓取。"""
    import scorer_short
    pool = fetch_limitup_pool(date=date)
    if not pool:
        return {"ok": False, "error": "涨停池数据获取失败（可能非交易日或接口限流）"}
    zpool = fetch_zhaban_pool(date=date)
    # 合并板块统计（用于「带动性」统一口径）
    all_sect = {}
    for src in (pool, zpool):
        if src:
            for k, v in (src.get("sector_count") or {}).items():
                all_sect[k] = all_sect.get(k, 0) + v
    from concurrent.futures import ThreadPoolExecutor

    tasks = [("sealed", s) for s in pool["stocks"]]
    if zpool:
        seen = {s["code"] for s in pool["stocks"]}
        tasks += [("zhaban", s) for s in zpool["stocks"] if s["code"] not in seen]

    def _one(task):
        state, s = task
        try:
            code = s["code"]
            kl = _fetch_kline(_tcode(code), 25)
            ctx = _short_context(_tcode(code), code, s.get("name", ""), hard={
                "change_pct": s.get("zdp"), "turnover_rate": s.get("hs"),
            }, kl=kl)
            tdays, tgain, twin, tstrong, _sj = (5, None, 5, 0, 0)
            if kl:
                tdays, tgain, twin, tstrong, _sj = _trend_info(kl[1], 20)
            bctx = {}
            try:
                bctx = board_context(code, fetch_stock_sector(code)) or {}
            except Exception:
                bctx = {}
            inp = {
                "state": state, "fbt": s.get("fbt"), "zbc": s.get("zbc"),
                "ct": s.get("ct") if s.get("ct") else ctx.get("lu_days"),
                "ltsz": s.get("ltsz"), "zdp": s.get("zdp"), "hs": s.get("hs"),
                "chg5": ctx.get("chg5"),
                "limit_pct": ctx.get("limit_pct", 10.0),
                "vol_ratio": ctx.get("vol_ratio"),
                "close_vs_high": ctx.get("close_vs_high"),
                "linkage": bctx.get("linkage"), "board_chg": bctx.get("board_chg"),
                "board_rank": bctx.get("rank"), "board_total": bctx.get("board_total"),
                "board_name": bctx.get("board_name"),
                "trend_days": tdays, "trend_gain": tgain, "strong_days": tstrong,
                "norm_factor": _board_norm_factor(code),
            }
            if state == "sealed":
                inp["fund"] = s.get("fund")
                inp["lbc"] = s.get("lbc")
            sc = scorer_short.score_short(inp)
            fund, ltsz = s.get("fund"), s.get("ltsz")
            return {
                "code": code, "name": s["name"], "sector": s.get("hybk", ""),
                "state": state, "state_label": sc.get("state_label"),
                "total": sc["total"], "attitude": sc["attitude"],
                "breakdown": sc["breakdown"], "reasons": sc["reasons"],
                "fbt": s.get("fbt"), "lbc": s.get("lbc"), "zbc": s.get("zbc"),
                "ct": inp.get("ct"),
                "seal_ratio": (round(fund / ltsz * 100, 2) if fund and ltsz else None),
                "fund_yi": (round(fund / 1e8, 2) if fund else None),
                "ltsz_yi": (round(ltsz / 1e8, 1) if ltsz else None),
                "vol_ratio": ctx.get("vol_ratio"),
                "close_vs_high": ctx.get("close_vs_high"),
                "hs": s.get("hs"), "chg5": inp.get("chg5"),
                "zdp": s.get("zdp"),
                "board_name": bctx.get("board_name"), "board_chg": bctx.get("board_chg"),
                "board_rank": bctx.get("rank"), "board_total": bctx.get("board_total"),
                "linkage": bctx.get("linkage"),
                "trend_gain": tgain, "trend_days": tdays, "strong_days": tstrong,
                "sector_zt": all_sect.get(s.get("hybk", ""), 1),
                "kline_ok": bool(ctx.get("kline_ok")),
            }
        except Exception:
            return None

    out = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for r in ex.map(_one, tasks):
            if r:
                out.append(r)
    out.sort(key=lambda x: -x["total"])
    no_kline = sum(1 for x in out if not x.get("kline_ok"))
    return {"ok": True, "date": pool["date"], "count": len(out),
            "ranked": out[:limit], "sector_count": pool["sector_count"],
            "zhaban_count": (zpool or {}).get("count", 0),
            "no_kline": no_kline}


# 模块加载时恢复落盘 K 线缓存：服务重启后已抓过的 K 线不再重新请求，
# 避免刚重启就再次触发风控（这是 2026-09-14 那次全源被拦的直接教训）。
_load_kline_disk()
