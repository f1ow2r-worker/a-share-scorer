"""行情数据源偏好 —— 用户可手动选择，默认「自动」。

背景（2026-11-13 腾哥要求）：
  数据源能不能通，取决于「当前出口 IP 和该厂商风控」的关系，谁都没法预先保证。
  所以：把可用接口全部标出来让用户自己选；默认自动（主源不通只切一次备源）；
  自动不行就手动指定。**系统内部绝不反复重试，避免把出口 IP 打进黑名单。**

实现方式：
  · 前端把选择放在 localStorage，通过自定义头 X-Data-Source 随每个请求带上
  · 后端 middleware 用 contextvars 按「请求」隔离（不同用户互不干扰）
  · 后台线程 / 启动钩子拿不到 contextvar 时，回退到全局默认值
  · 所有取数模块只读 pick()，不自己决定用哪个源
"""
import contextvars
import threading

VALID = ("auto", "eastmoney", "sina", "tencent")

# 每个源「能提供什么」必须诚实标注 —— 腾讯没有全市场行情，新浪没有财报因子
SOURCES = [
    {
        "id": "auto", "name": "自动（推荐）", "short": "自动",
        "desc": "先试东方财富；不通只切换一次到新浪，不反复重试",
        "scope": "全市场 / 涨幅榜 / 量化因子 / K线 / 实时",
    },
    {
        "id": "eastmoney", "name": "东方财富", "short": "东财",
        "desc": "全市场行情、涨幅榜、量化因子最全（PE·PB·ROE·营收增速·60日动量）",
        "scope": "全市场 / 涨幅榜 / 量化因子",
    },
    {
        "id": "sina", "name": "新浪财经", "short": "新浪",
        "desc": "全市场行情、涨幅榜、K线备用；无 ROE / 营收增速 / 60日动量（按中性计）",
        "scope": "全市场 / 涨幅榜 / 量化(降级) / K线",
    },
    {
        "id": "tencent", "name": "腾讯财经", "short": "腾讯",
        "desc": "单只票实时行情、K线、代码搜索；不提供全市场榜单（榜单自动用新浪）",
        "scope": "实时 / K线 / 代码搜索",
    },
]

_PREF = contextvars.ContextVar("yzh_data_source", default=None)
_GLOBAL = "auto"
_LOCK = threading.Lock()


def _norm(v):
    v = (v or "").strip().lower()
    return v if v in VALID else "auto"


def set_pref(v):
    """middleware 每个请求调用一次；返回 token 供 finally reset。"""
    global _GLOBAL
    v = _norm(v)
    tok = _PREF.set(v)
    with _LOCK:
        _GLOBAL = v
    return tok


def reset_pref(tok):
    try:
        _PREF.reset(tok)
    except Exception:
        pass


def get_pref():
    v = _PREF.get()
    if v:
        return v
    with _LOCK:
        return _GLOBAL


def get_global():
    with _LOCK:
        return _GLOBAL


def pick(kind):
    """按当前偏好 + 数据种类，返回该用哪个源、是否允许降级、以及给用户的说明。

    kind: market（全市场快照 / 涨幅榜） | kline（K线） | quote（单只票实时）
    返回 {primary, fallback, allow_fallback, note}
    """
    p = get_pref()
    if kind == "quote":
        # 实时行情与代码搜索只有腾讯一家，固定走它，并在 UI 上说明
        return {"primary": "tencent", "fallback": None, "allow_fallback": False,
                "note": "单只票实时行情与代码搜索仅腾讯提供，不随此处选择变化"}

    if kind == "kline":
        if p == "sina":
            return {"primary": "sina", "fallback": "tencent", "allow_fallback": True,
                    "note": "已指定新浪 K 线（不复权，仅近期窗口）"}
        return {"primary": "tencent", "fallback": "sina", "allow_fallback": True,
                "note": ""}

    # market
    if p == "eastmoney":
        return {"primary": "eastmoney", "fallback": None, "allow_fallback": False,
                "note": "已指定东方财富；不通会直接提示，不会自动改源"}
    if p == "sina":
        return {"primary": "sina", "fallback": None, "allow_fallback": False,
                "note": "已指定新浪；ROE / 营收增速 / 60日动量按中性分计"}
    if p == "tencent":
        return {"primary": "sina", "fallback": None, "allow_fallback": False,
                "note": "腾讯不提供全市场榜单，榜单与量化快照已改用新浪；实时/K线仍走腾讯"}
    return {"primary": "eastmoney", "fallback": "sina", "allow_fallback": True,
            "note": ""}


def describe(pref=None):
    p = _norm(pref or get_pref())
    return {
        "current": p,
        "valid": list(VALID),
        "sources": [dict(x, selected=(x["id"] == p)) for x in SOURCES],
        "routes": {
            "market": pick("market"),
            "kline": pick("kline"),
            "quote": pick("quote"),
        },
        "note": ("系统严格限制重试：单次请求最多 2 次网络尝试，连续 2 次失败即熔断 10 分钟，"
                 "第一页取不到就立刻止损。自动模式取不到数时请手动指定接口。"),
    }
