"""限流与 AI token 保护 —— 防爬虫 / 防恶意攻击 / 防额度被打爆

三层防线：
  1. 登录防爆破：auth_local 里实现（5 次失败锁 15 分钟）
  2. 接口限流：按「账号（未登录按 IP）」滑动窗口限每分钟次数 + 每天次数
  3. AI 预算：auto_score 走真 AI 时计入全局/单用户日预算，超了就 429，
     保护 DeepSeek token 不被恶意刷掉（评分走 rule 后端不耗 token，不受此限）

限流状态在内存里（重启清零即可，不做持久化——防的是突发滥用，不是记账）。
阈值在 cloud_config.json 的 limits 字段可调，热加载。
"""
import threading
import time

import cloudauth

_LOCK = threading.Lock()
_MIN = {}       # (key, endpoint) -> [window_start, count]   每分钟滑动窗口
_DAY = {}       # (key, endpoint) -> [date, count]            每日计数
_AI_GLOBAL = [None, 0]   # [date, count]                      AI 全局日预算

DEFAULTS = {
    "auto_score":   (8, 80),     # 每分钟 / 每天
    "research":     (12, 120),
    "market_top":   (3, 30),
    "limitup_pool": (3, 30),
    "search_stock": (40, None),
    "history":      (60, None),
    "quant_score":  (6, 60),      # 量化评分（首次触发生成全市场快照，略重）
    "global_news":  (20, None),   # 全球消息读取
}
AI_LIMITS_DEFAULT = {"ai_per_user_day": 10, "ai_global_day": 250}


def _limits():
    cfg = cloudauth.load_config() or {}
    L = cfg.get("limits") or {}
    out = {}
    for k, (pm, pd) in DEFAULTS.items():
        out[k] = (L.get(f"{k}_per_min", pm), L.get(f"{k}_per_day", pd))
    out["ai_per_user_day"] = L.get("ai_per_user_day", AI_LIMITS_DEFAULT["ai_per_user_day"])
    out["ai_global_day"] = L.get("ai_global_day", AI_LIMITS_DEFAULT["ai_global_day"])
    return out


def check(key, endpoint):
    """检查某账号/IP 对某接口是否放行。返回 (ok, msg)。"""
    lim = _limits()
    per_min, per_day = lim.get(endpoint, (30, None))
    today = time.strftime("%Y-%m-%d")
    now = time.time()
    with _LOCK:
        # 每分钟窗口（固定 60s 窗口，足够简单可靠）
        if per_min:
            bk = _MIN.get((key, endpoint))
            if not bk or now - bk[0] >= 60:
                _MIN[(key, endpoint)] = [now, 1]
            else:
                bk[1] += 1
                if bk[1] > per_min:
                    return False, f"操作太频繁（每分钟最多 {per_min} 次），请稍后再试"
        # 每日计数
        if per_day:
            dk = _DAY.get((key, endpoint))
            if not dk or dk[0] != today:
                _DAY[(key, endpoint)] = [today, 1]
            else:
                dk[1] += 1
                if dk[1] > per_day:
                    return False, f"今日次数已达上限（每天 {per_day} 次），明天再来"
    return True, "ok"


def check_ai_budget(user_key):
    """auto_score 使用真 AI（非 rule）时的全局/单用户日预算。返回 (ok, msg)。"""
    lim = _limits()
    today = time.strftime("%Y-%m-%d")
    with _LOCK:
        if _AI_GLOBAL[0] != today:
            _AI_GLOBAL[0], _AI_GLOBAL[1] = today, 0
        _AI_GLOBAL[1] += 1
        if _AI_GLOBAL[1] > lim["ai_global_day"]:
            return False, "今日 AI 解读总额度已用完，明天再来（评分本身不受影响，选「规则模式」即可）"
        uk = ("ai", user_key)
        dk = _DAY.get(uk)
        if not dk or dk[0] != today:
            _DAY[uk] = [today, 1]
        else:
            dk[1] += 1
            if dk[1] > lim["ai_per_user_day"]:
                return False, f"你今天的 AI 解读次数已达上限（{lim['ai_per_user_day']} 次），明天再来"
    return True, "ok"
