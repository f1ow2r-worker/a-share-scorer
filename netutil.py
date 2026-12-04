"""行情请求网络层 —— 绕过被限流的系统代理 + 东财镜像自动切换。

背景（2026-11-13 实测）：
  运行环境中存在 HTTP(S)_PROXY=127.0.0.1:60683，urllib.request.urlopen 默认走该代理。
  该代理对财经域名会直接掐断（RemoteDisconnected / 501 拦截页），导致：
    · 单只票实时行情、K 线取不到（只能吃旧缓存）
    · 量化全市场快照 56 页全失败，total=0
  而**禁代理直连**同一批域名全部 200 且数据是当日最新的。

做法：在应用入口 install() 一次，全局替换 urllib.request.urlopen：
  · 仅对财经数据域名生效（云端 LLM / 内网 / 鉴权等保持原样，不受影响）
  · 直连优先，失败自动回退到原 urlopen（代理）；哪条路通用哪条，并记住偏好
  · push2delay.eastmoney.com 挂了自动换 push2 / push2his 镜像（同接口同数据）
  · 直连首次探测超时压到 6 秒，避免每次请求白等

所有业务模块（autoscore / quant / news / research / analyzer / chatai）都是
运行时调用 urllib.request.urlopen，因此无需逐个改动即可全部受益。
"""
import json
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request

# —— 需要直连的财经数据域名（后缀匹配）——
_DIRECT_SUFFIXES = (
    "eastmoney.com", "gtimg.cn", "sina.com.cn", "sina.com",
    "qq.com", "pconline.com.cn", "10jqka.com.cn", "hexun.com",
)

# —— 东财同接口镜像：主域名不通时依次替换 hostname ——
_MIRRORS = {
    "push2delay.eastmoney.com": ("push2.eastmoney.com", "push2his.eastmoney.com"),
    "push2.eastmoney.com": ("push2delay.eastmoney.com", "push2his.eastmoney.com"),
}

_ROUTE = {}            # host -> "direct" | "proxy"（记住成功的路线）
_ROUTE_LOCK = threading.Lock()

# —— 域名级熔断：连续失败后短暂冷却，避免高频重试把出口 IP 打进黑名单 ——
# 2026-11-13 教训：全市场 56 页 + 每页 3 次重试 + 2 轮补拉 ≈ 500 次请求，
# 在东财已经不通的情况下等于「自杀式撞墙」，几分钟内整个域名段被封死。
_HOST_FAIL = {}            # host -> 连续失败次数
_HOST_DOWN_UNTIL = {}      # host -> 解冻时间戳
# ★ 2026-11-13 腾哥要求：宁可早点报「这个源不通」，也不拿出口 IP 去赌。
#   连续 2 次失败立刻熔断 10 分钟；单次请求最多 2 次网络尝试（原来最多 6 次）；
#   60 秒窗口对请求总量和失败次数都设硬上限，任何代码路径都不能狂撞数据源。
_FAIL_LIMIT = 2
_DOWN_SEC = 600
_MAX_CALLS_PER_MIN = 180       # 60 秒内财经请求总上限（正常全市场快照约 60 次，够用）
_MAX_HOST_FAILS_PER_MIN = 3    # 单域名 60 秒内失败 3 次立刻熔断
_CALL_TS = []                 # 最近 60 秒财经请求时间戳
_HOST_FAIL_TS = {}            # host -> 最近 60 秒失败时间戳
_PROBE_CACHE = {}             # source_id -> (ts, result)，用户点「检测」才写
_PROBE_TTL = 300
_ORIG_URLOPEN = None
_DIRECT = None
_INSTALLED = False


def _ssl_ctx():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _direct_opener():
    global _DIRECT
    if _DIRECT is None:
        # ProxyHandler({}) 明确禁用一切代理；保留其它默认 handler（重定向、HTTP 等）
        _DIRECT = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=_ssl_ctx()),
        )
    return _DIRECT


def _host_of(url):
    try:
        u = url.full_url if isinstance(url, urllib.request.Request) else str(url)
        return (urllib.parse.urlsplit(u).hostname or "").lower()
    except Exception:
        return ""


def _needs_direct(host):
    return any(host == s or host.endswith("." + s) for s in _DIRECT_SUFFIXES)


def _remember(host, route):
    with _ROUTE_LOCK:
        _ROUTE[host] = route


def _preferred(host):
    with _ROUTE_LOCK:
        return _ROUTE.get(host)


def _host_down(host):
    with _ROUTE_LOCK:
        return _HOST_DOWN_UNTIL.get(host, 0.0) > time.time()


def _call_budget_ok():
    """60 秒窗口内财经请求总量硬上限 —— 防循环撞接口的最后一道闸。"""
    now = time.time()
    with _ROUTE_LOCK:
        q = _CALL_TS
        while q and q[0] < now - 60:
            q.pop(0)
        if len(q) >= _MAX_CALLS_PER_MIN:
            return False
        q.append(now)
        return True


def _bump_fail(host, force=False):
    with _ROUTE_LOCK:
        n = _HOST_FAIL.get(host, 0) + 1
        _HOST_FAIL[host] = n
        if force or n >= _FAIL_LIMIT:
            _HOST_DOWN_UNTIL[host] = time.time() + _DOWN_SEC
            _HOST_FAIL[host] = 0
            _ROUTE.pop(host, None)


def _bump_host_fail_window(host):
    """窗口内失败次数超线也立刻熔断（不等「连续」计数）。"""
    now = time.time()
    with _ROUTE_LOCK:
        q = _HOST_FAIL_TS.setdefault(host, [])
        while q and q[0] < now - 60:
            q.pop(0)
        q.append(now)
        over = len(q) >= _MAX_HOST_FAILS_PER_MIN
    if over:
        _bump_fail(host, force=True)


def _reset_fail(host):
    with _ROUTE_LOCK:
        _HOST_FAIL.pop(host, None)
        _HOST_DOWN_UNTIL.pop(host, None)
        _HOST_FAIL_TS.pop(host, None)


def _swap_host(url, new_host):
    """把 URL / Request 的 hostname 换成镜像，保留路径、参数、请求头。"""
    try:
        if isinstance(url, urllib.request.Request):
            p = urllib.parse.urlsplit(url.full_url)
            netloc = new_host + (":" + str(p.port) if p.port else "")
            new_url = urllib.parse.urlunsplit((p.scheme, netloc, p.path, p.query, p.fragment))
            return urllib.request.Request(
                new_url,
                data=url.data,
                headers=dict(url.headers),
                method=url.get_method(),
            )
        p = urllib.parse.urlsplit(str(url))
        netloc = new_host + (":" + str(p.port) if p.port else "")
        return urllib.parse.urlunsplit((p.scheme, netloc, p.path, p.query, p.fragment))
    except Exception:
        return None


def _short_timeout(args, kwargs, cap=6):
    """直连首次探测用较短超时；原参数保留给代理回退。"""
    k = dict(kwargs)
    t = k.get("timeout")
    if t is None or t is socket._GLOBAL_DEFAULT_TIMEOUT:
        k["timeout"] = cap
    elif isinstance(t, (int, float)):
        k["timeout"] = min(t, cap)
    return k


def _try(args, kwargs, use_direct):
    """按指定路线发起请求；返回 response 或抛异常。"""
    if use_direct:
        return _direct_opener().open(*args, **kwargs)
    return _ORIG_URLOPEN(*args, **kwargs)


def _dual_urlopen(url, *args, **kwargs):
    """财经请求：最多 2 次网络尝试，失败立刻止损并计入熔断。

    旧版会试「直连/代理 × 主域名/2 个镜像」最多 6 次，东财已经不通时
    等于自杀式撞墙，几分钟内把整个出口 IP 打进黑名单。现在：
      · 记住成功路线时：只试该路线 1 次 + 同路线镜像 1 次
      · 未记住路线时：直连 1 次 + 代理 1 次
    绝不再做笛卡尔积式重试。
    """
    host = _host_of(url)
    if not _needs_direct(host):
        return _ORIG_URLOPEN(url, *args, **kwargs)
    if _host_down(host):
        raise OSError("行情域名 %s 处于熔断冷却中（%d 分钟内不再尝试，保护出口 IP）"
                      % (host, _DOWN_SEC // 60))
    if not _call_budget_ok():
        raise OSError("财经请求已达 60 秒窗口上限，本轮跳过（防止出口 IP 被封）")

    pref = _preferred(host)
    mirrors = _MIRRORS.get(host)
    if pref:
        route = (pref == "direct")
        plans = [(url, route)]
        if mirrors:
            plans.append((_swap_host(url, mirrors[0]), route))
    else:
        plans = [(url, True), (url, False)]

    last = None
    for target, use_direct in plans:
        if target is None:
            continue
        k = _short_timeout(args, kwargs) if use_direct else kwargs
        try:
            resp = _try((target,) + args, k, use_direct)
            _remember(host, "direct" if use_direct else "proxy")
            _reset_fail(host)
            return resp
        except Exception as e:
            last = e

    if pref:
        with _ROUTE_LOCK:
            _ROUTE.pop(host, None)
    _bump_fail(host)
    _bump_host_fail_window(host)
    raise last if last else OSError("行情请求失败")


def install():
    """全局安装双路 urlopen。可重复调用（幂等）。"""
    global _ORIG_URLOPEN, _INSTALLED
    if _INSTALLED:
        return
    _ORIG_URLOPEN = urllib.request.urlopen
    urllib.request.urlopen = _dual_urlopen
    _INSTALLED = True


def health():
    """数据源体检：返回各源可用性、耗时与数据时间戳，便于排查「不及时」。"""
    probes = [
        ("腾讯实时", "https://qt.gtimg.cn/q=sh600519"),
        ("腾讯K线", "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?param=sh600519,day,,,5,qfq"),
        ("东财涨幅榜", "https://push2delay.eastmoney.com/api/qt/clist/get?pn=1&pz=3&po=1&np=1&fltt=2&invt=2&fid=f3&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23&fields=f2,f3,f12,f14"),
        ("腾讯搜索", "https://smartbox.gtimg.cn/s3/?v=2&q=600519&t=gp"),
        ("新浪全市场(备源)", "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page=1&num=3&sort=changepercent&asc=0&node=hs_a"),
    ]
    out = []
    for name, u in probes:
        t0 = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(
                    u, headers={"User-Agent": "Mozilla/5.0",
                                "Referer": "https://quote.eastmoney.com/"}), timeout=8) as r:
                raw = r.read()
            el = round(time.time() - t0, 2)
            detail = ""
            if "qt.gtimg.cn" in u:
                try:
                    import re
                    p = raw.decode("gbk", "replace").split("~")
                    detail = "行情时间 " + (p[30] if len(p) > 30 else "?")
                except Exception:
                    pass
            elif "clist" in u:
                try:
                    detail = "全市场 %s 只" % ((json.loads(raw).get("data") or {}).get("total"))
                except Exception:
                    pass
            elif "Market_Center" in u:
                try:
                    detail = "备源可用，样本 %d 只" % len(json.loads(raw))
                except Exception:
                    pass
            out.append({"name": name, "ok": True, "ms": el, "detail": detail})
        except Exception as e:
            out.append({"name": name, "ok": False, "ms": round(time.time() - t0, 2),
                        "detail": type(e).__name__ + ": " + str(e)[:80]})
    with _ROUTE_LOCK:
        routes = dict(_ROUTE)
    return {"probes": out, "routes": routes,
            "proxy_env": bool(urllib.request.getproxies()),
            "installed": _INSTALLED}


# ================= 数据源状态 / 主动探测（用户点「检测」才发请求）=================
PROBE_URLS = {
    "eastmoney": ("https://push2delay.eastmoney.com/api/qt/clist/get"
                  "?pn=1&pz=3&po=1&np=1&fltt=2&invt=2&fid=f3"
                  "&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23&fields=f2,f3,f12,f14"),
    "sina": ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
             "Market_Center.getHQNodeData?page=1&num=3&sort=changepercent&asc=0&node=hs_a"),
    "tencent": "https://qt.gtimg.cn/q=sh600519",
}
_PROBE_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}


def limits():
    return {
        "fail_limit": _FAIL_LIMIT,
        "cooldown_sec": _DOWN_SEC,
        "max_attempts_per_request": 2,
        "max_calls_per_min": _MAX_CALLS_PER_MIN,
        "max_host_fails_per_min": _MAX_HOST_FAILS_PER_MIN,
        "page_tries": 1,
        "note": "连续 2 次失败熔断 10 分钟；第一页取不到立刻止损；不补拉失败页",
    }


def host_status():
    now = time.time()
    with _ROUTE_LOCK:
        down = {h: int(u - now) for h, u in _HOST_DOWN_UNTIL.items() if u > now}
        return {"down": down, "routes": dict(_ROUTE),
                "fails": dict(_HOST_FAIL), "calls_60s": len(_CALL_TS)}


def probe_cached():
    return {k: dict(v[1]) for k, v in _PROBE_CACHE.items()}


def probe_sources(force=False):
    """用户主动点击才跑：每个源最多 2 次轻量请求（直连 1 + 代理 1）。
    探测本身**不计入失败熔断**，避免一次检测把正常链路锁住；结果缓存 5 分钟。"""
    now = time.time()
    out = []
    for sid, u in PROBE_URLS.items():
        c = _PROBE_CACHE.get(sid)
        if not force and c and now - c[0] < _PROBE_TTL:
            out.append(dict(c[1]))
            continue
        t0 = time.time()
        ok, detail, raw = False, "", b""
        for fn in (_direct_opener().open, _ORIG_URLOPEN):
            try:
                req = urllib.request.Request(u, headers=_PROBE_HEADERS)
                with fn(req, timeout=5) as r:
                    raw = r.read(4096)
                if len(raw) > 20:
                    ok, detail = True, "接口返回 %d 字节" % len(raw)
                    break
            except Exception as e:
                detail = type(e).__name__ + ": " + str(e)[:60]
        item = {"id": sid, "ok": ok, "ms": round(time.time() - t0, 2), "detail": detail}
        _PROBE_CACHE[sid] = (now, item)
        out.append(dict(item))
    return out


def reset_circuit():
    """用户点「重置并重试」：清熔断与失败计数，不清已记住的成功路线。"""
    with _ROUTE_LOCK:
        _HOST_FAIL.clear()
        _HOST_DOWN_UNTIL.clear()
        _HOST_FAIL_TS.clear()
        _CALL_TS.clear()
    _PROBE_CACHE.clear()
