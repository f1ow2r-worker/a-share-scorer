"""云端登录鉴权（后端侧）—— 验证 WorkBuddy 云端 access token。

原理（与前端 SDK 完全同源，实测自 @tencent-ai/workbuddy-cloud-sdk 源码）：
  前端登录后用 cloud.auth.getAccessToken() 拿 token，
  调本后端时带 Authorization: Bearer <token>；
  本模块拿这个 token 去调 Auth 数据面 GET <endpoint>/.cloud/auth/v1/user/me
  （即前端 cloud.auth.getUser() 用的同一个端点），200 且能取到用户 id 即有效。
  请求头必须带 x-wb-webapp-access-key: <publishableKey>（SDK 对所有请求都加这个头）。

模式（cloud_config.json 的 auth_mode）：
  enforce —— 无有效 token 一律 401（正式控制）
  audit   —— 只记录不拦截（首次上线冒烟：万一 user/me 的调用方式与预期有出入，
             应用仍可用，日志里能看到验证结果，再切 enforce）
  off     —— 完全关闭（本地开发）
"""
import json
import os
import threading
import time
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
_CFG_PATH = os.path.join(_HERE, "cloud_config.json")
_CFG = None
_CFG_MTIME = 0.0
_CFG_CHECKED = 0.0
_CFG_LOCK = threading.Lock()

# token -> (ts, info)；验证结果缓存，避免每个请求都打一次数据面
_CACHE = {}
_CACHE_TTL = 300


def load_config(force=False):
    """读 cloud_config.json。按 mtime 热加载：改完配置即刻生效，不用重启服务
    （上线后 audit → enforce 的切换就是改这个文件）。"""
    global _CFG, _CFG_MTIME, _CFG_CHECKED
    with _CFG_LOCK:
        now = time.time()
        if not force and now - _CFG_CHECKED < 1.0 and _CFG is not None:
            return _CFG                      # 1 秒内重复请求不重复 stat
        _CFG_CHECKED = now
        try:
            mt = os.path.getmtime(_CFG_PATH)
        except Exception:
            return _CFG or {}
        if _CFG is None or force or mt != _CFG_MTIME:
            try:
                with open(_CFG_PATH, encoding="utf-8") as f:
                    _CFG = json.load(f)
                _CFG_MTIME = mt
            except Exception:
                _CFG = _CFG or {}
        return _CFG


def auth_mode():
    cfg = load_config()
    if not cfg.get("enabled"):
        return "off"
    return (cfg.get("auth_mode") or "off").lower()


def verify_access_token(token):
    """验证 token。返回 {ok, uid, email} 或 {ok: False, reason}。结果缓存 5 分钟。"""
    cfg = load_config()
    if not cfg.get("enabled"):
        return {"ok": True, "local": True, "uid": "local", "email": ""}
    if not token:
        return {"ok": False, "reason": "no token"}
    now = time.time()
    hit = _CACHE.get(token)
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1]

    endpoint = (cfg.get("endpoint") or "").rstrip("/")
    key = cfg.get("publishableKey") or ""
    if not endpoint or not key:
        return {"ok": False, "reason": "cloud not configured"}

    url = endpoint + "/.cloud/auth/v1/user/me"
    req = urllib.request.Request(url, headers={
        "x-wb-webapp-access-key": key,
        "Authorization": "Bearer " + token,
        # 网关对 publishableKey 做精确 Origin 匹配；后端属于应用自身的一部分，
        # 以应用自己的域名作为 Origin 调用（等价于前端同源请求）。
        "Origin": endpoint,
        "User-Agent": "yizhihua-scorer-backend/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as e:
        return {"ok": False, "reason": f"verify_failed:{type(e).__name__}"}

    # 用户字段名做兼容提取（sub / id / uid / user_id，或包一层 data/user）
    def _pick(d):
        if not isinstance(d, dict):
            return "", ""
        uid = d.get("sub") or d.get("id") or d.get("uid") or d.get("user_id") or ""
        return (str(uid) if uid else ""), (d.get("email") or "")

    uid, email = _pick(body)
    if not uid:
        for k in ("data", "user", "profile"):
            uid, email = _pick(body.get(k))
            if uid:
                break
    if not uid:
        return {"ok": False, "reason": "no_uid_in_response"}

    info = {"ok": True, "uid": uid, "email": email}
    _CACHE[token] = (now, info)
    if len(_CACHE) > 1000:
        _CACHE.clear()
    return info


def guard(authorization_header):
    """FastAPI 依赖用：给 Authorization 头，按模式裁决。
    返回 (allowed, info, mode)。"""
    mode = auth_mode()
    if mode == "off":
        return True, {"ok": True, "local": True, "uid": "local", "email": ""}, mode
    token = ""
    if authorization_header and authorization_header.lower().startswith("bearer "):
        token = authorization_header[7:].strip()
    info = verify_access_token(token)
    if info.get("ok"):
        return True, info, mode
    if mode == "enforce":
        return False, info, mode
    return True, info, mode   # audit：放行，把 info 交给调用方记日志
