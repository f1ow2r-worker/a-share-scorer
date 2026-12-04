"""一枝花公司评分 —— FastAPI 后端（自建账号体系 + 评分引擎 + AI 解读）
本地：python -m uvicorn main:app --host 127.0.0.1 --port 8000
发布：python server.py（读 PORT 环境变量绑 0.0.0.0）
页面：/ 打开应用（/app 等价）；/health 健康检查；/docs 接口文档
"""
from fastapi import FastAPI, Header, HTTPException, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
import json
import os
import threading
import time
import urllib.parse
import urllib.request

import netutil
import source_pref
netutil.install()   # ★ 行情请求绕过被限流的系统代理（详见 netutil.py）

from pydantic import BaseModel, Field
from typing import Dict
from scorer import score_v42
from analyzer import analyze_v42, status as ollama_status
import analyzer
import autoscore
import research
import auth_local
import ratelimit
import quant
import news

app = FastAPI(title="一枝花公司评分 API", version="2.1")

# CORS 只允许「本机来源」+ 应用自己的发布域名：
#   - http://127.0.0.1:8000/app      同源，无需 CORS
#   - http://127.0.0.1:<其它端口>     内置预览页（如 60370），需要放行
#   - file://                        浏览器发 Origin: null
#   - https://oneflower-stock.app.workbuddy.host  发布域名（与本地后端联调用）
# 绝不能用 allow_origins=["*"]：那样用户访问的任意网站都能偷偷调 /api/get_config
# 读走已保存的 API token（localhost API 窃取）。
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^(https?://(127\.0\.0\.1|localhost)(:\d+)?|null$|https://oneflower-stock\.app\.workbuddy\.host$)",
    allow_credentials=False,
    allow_methods=["*"], allow_headers=["*"],
)


@app.middleware("http")
async def _data_source_middleware(request: Request, call_next):
    """数据源偏好按「请求」隔离：前端 X-Data-Source 头决定本次取数用哪个源。
    后台线程 / 启动钩子拿不到 contextvar 时，source_pref 会回退到全局默认值。"""
    tok = source_pref.set_pref(request.headers.get("x-data-source") or "auto")
    try:
        return await call_next(request)
    finally:
        source_pref.reset_pref(tok)


# ---------- IP 归属地（注册地锁定用）----------
_CITY_CACHE = {}          # ip -> (city, ts)
_CITY_TTL = 24 * 3600


def _client_ip(request: Request):
    """取真实客户端 IP（反向代理会在这些头里带上原始 IP）。"""
    xff = request.headers.get("x-forwarded-for") or ""
    if xff:
        return xff.split(",")[0].strip()
    for h in ("x-real-ip", "eo-connecting-ip", "x-client-ip"):
        v = request.headers.get(h)
        if v:
            return v.strip()
    return request.client.host if request.client else ""


def _ip_city(ip):
    """IP → 城市名（带缓存）。内网/本机、查询失败一律返回 ""（表示"不判定"，绝不误伤）。"""
    if not ip:
        return ""
    if ip in ("127.0.0.1", "::1") or ip.startswith(("192.168.", "10.",
                                                   "172.16.", "172.17.", "172.18.",
                                                   "172.19.", "172.2", "172.3")):
        return ""
    hit = _CITY_CACHE.get(ip)
    if hit and time.time() - hit[1] < _CITY_TTL:
        return hit[0]
    city = ""
    try:
        url = ("https://whois.pconline.com.cn/ipJson.jsp?json=true&ip="
               + urllib.parse.quote(ip))
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as r:
            txt = r.read().decode("gbk", "ignore")
        city = (json.loads(txt).get("city") or "").strip()
    except Exception:
        city = ""
    _CITY_CACHE[ip] = (city, time.time())
    return city


def _reg_city_ok(prof, request):
    """【已停用 2026-09-15】注册地校验：返回 (ok, msg)。管理员豁免；未记录城市或查不到归属地 → 放行。
    保留此实现仅为日后如需恢复城市限制时可直接复用（当前无任何调用点）。"""
    if not prof or prof.get("is_admin"):
        return True, ""
    reg = (prof.get("reg_city") or "").strip()
    if not reg:
        return True, ""
    city = _ip_city(_client_ip(request))
    if not city or city == reg:
        return True, ""
    return False, (f"该账号注册地绑定为「{reg}」，仅能在该城市使用；当前定位为「{city}」。"
                   "如需异地使用，请联系管理员。")


# ---------- 自建账号体系：会话鉴权 ----------
def _extract_token(x_yzh_token: str = "", authorization: str = ""):
    """从请求头提取会话 token。
    优先用 X-Yzh-Token（自定义头，反向代理不会剥离）；
    兼容旧版 Authorization: Bearer xxx（本地/旧浏览器可能还在用）。
    """
    if x_yzh_token:
        return x_yzh_token.strip()
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


def require_user(request: Request, x_yzh_token: str = Header(default=""),
                 authorization: str = Header(default="")):
    """登录门槛：会话 token 有效 + 账号 active。返回 {account, is_admin}。"""
    token = _extract_token(x_yzh_token, authorization)
    sess = auth_local.verify_session(token)
    if not sess:
        raise HTTPException(status_code=401, detail="未登录或登录已过期，请先登录")
    # 注：IP 城市限制已于 2026-09-15 按腾哥要求取消（_reg_city_ok 保留但不再调用，
    #     如需恢复只需取消下面两行注释）
    # ok_city, city_msg = _reg_city_ok(auth_local.get_profile(sess["account"]), request)
    # if not ok_city:
    #     raise HTTPException(status_code=403, detail=city_msg)
    # 单点登录：刷新会话活跃时间（用于判断"账号是否正在别处使用"；内部节流写库）
    try:
        auth_local.touch_session(sess["account"], sess.get("sid"))
    except Exception:
        pass
    return sess


def require_admin(user=Depends(require_user)):
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="仅管理员可操作")
    return user


def _rate_key(request: Request, user):
    """限流键：已登录用账号，未登录场景用 IP。"""
    return (user or {}).get("account") or (request.client.host if request.client else "?")


def _rate_ok(request, user, name):
    """管理员完全不受限流约束；普通用户按配置限流。"""
    if user.get("is_admin"):
        return True, "ok"
    return ratelimit.check(_rate_key(request, user), name)


class ScoreInput(BaseModel):
    # V5.0 起：中长线只依赖 v50 参数；以下旧字段保留仅为兼容（全部可选）
    stock_type: str = Field("trend", description="trend=趋势股 / cycle=周期股")
    catalyst_level: str = Field("none", description="（V4.4 遗留，V5.0 已不使用）")
    ferment: str = Field("existing", description="（V4.4 遗留）")
    narrative: str = Field("segment", description="（V4.4 遗留）")
    recognition: str = Field("cold", description="（V4.4 遗留）")
    six: Dict[str, float] = Field(default_factory=dict, description="（V4.4 遗留）")
    float_cap: float = Field(0, description="流通市值(亿)")
    avg_turn: float = Field(0, description="日均成交额(亿)")
    sector: str = Field("non_main", description="（V4.4 遗留）")
    r_reduction: bool = False
    r_loss: bool = False
    r_policy: bool = False
    r_other: bool = False
    ind_clear: float = 0
    val_pct: float = 0
    price_rec: float = 0
    v50: Dict = Field(default_factory=dict, description="V5.0 中长线参数（产业/基本面/护城河/估值/治理）")
    drawdown: float = 0.0
    ind_loss: bool = False
    pb_pct: float = 1.0
    # ---- V4.4 新增维度：机构持仓 / 业绩（此前引擎支持但接口缺字段，永远走默认值）----
    inst_level: str = Field("mid", description="机构持仓程度：heavy/mid/light/none")
    inst_pct: float = Field(0.0, description="机构持股占比(%)，仅展示与微调")
    is_profit: bool = Field(True, description="是否盈利（业绩维度）")
    yoy_pct: float = Field(0.0, description="净利润同比增速(%)")
    reversal: bool = Field(False, description="是否困境反转（由亏转盈/降幅收窄）")
    annualized_yi: float = Field(0.0, description="年化预测净利润(亿)，仅展示")


class AnalyzeInput(ScoreInput):
    code: str = Field("", description="股票代码(如 sh601138)；留空则按 name 搜索识别")
    name: str = Field("", description="股票名称/简拼(如 工业富联 / GYGF)，留空则用 code")
    route_hint: str = Field("auto", description="tech=科技类 / sentiment=情绪类 / auto=自动推断")
    note: str = Field("", description="你的额外补充/上下文")
    model: str = Field("qwen2.5:7b", description="Ollama 模型名（未装时忽略，走规则降级）")
    # 云端 API（OpenAI 兼容）配置：填了 base_url + api_key 即启用云端后端
    llm_backend: str = Field("auto", description="auto / cloud / ollama / rule")
    llm_base_url: str = Field("", description="云端 API base_url，如 https://api.deepseek.com")
    llm_api_key: str = Field("", description="云端 API token（密钥，仅本次请求使用，不落库）")
    llm_model: str = Field("", description="云端模型名，如 deepseek-chat / qwen-plus")


class AutoScoreInput(BaseModel):
    """自动评分请求：只需股票(代码/名称) + AI 后端配置，评分字段由 AI 自动填。"""
    code: str = Field("", description="股票代码(如 sh601138)；留空则按 name 搜索识别")
    name: str = Field("", description="股票名称/简拼(如 工业富联 / GYGF)，留空则用 code")
    route_hint: str = Field("auto", description="tech=科技类 / sentiment=情绪类 / auto=自动推断")
    note: str = Field("", description="你的额外补充/上下文")
    llm_backend: str = Field("auto", description="auto / cloud / ollama / rule")
    llm_base_url: str = Field("", description="云端 API base_url，如 https://api.deepseek.com")
    llm_api_key: str = Field("", description="云端 API token（密钥，仅本次请求使用，不落库）")
    llm_model: str = Field("", description="云端模型名，如 deepseek-chat / qwen-plus")
    model: str = Field("qwen2.5:7b", description="Ollama 模型名（未装时忽略）")


@app.post("/api/v42/score")
def score(inp: ScoreInput, user: dict = Depends(require_user)):
    """手动表单评分：需登录；普通用户消耗 1 次评分额度（管理员不限）。"""
    ok, msg = auth_local.check_quota(user)
    if not ok:
        raise HTTPException(status_code=429, detail=msg)
    result = score_v42(inp.model_dump())
    auth_local.consume_quota(user["account"])
    result["quota"] = (auth_local.get_profile(user["account"]) or {}).get("quota")
    return result


@app.get("/api/status")
def status_route():
    return ollama_status()


@app.get("/api/auth/state")
def auth_state_route():
    """前端启动时问：是否需要引导创建管理员（库里还没有任何账号）。"""
    return {"ok": True, "needs_bootstrap": auth_local.count_accounts() == 0}


# ---------- 自建账号：注册 / 登录 / 会话 ----------
class AuthIn(BaseModel):
    account: str = Field("", description="纯数字账号 6~12 位")
    password: str = Field("", description="8~16 位，须同时含数字和字母")
    invite: str = Field("", description="8 位数字邀请码（2026-11-13 起注册不再需要，保留兼容）")
    note: str = Field("", description="辅助字段：set_status 传目标状态；gen_invite 传次数")


@app.post("/api/auth/register")
def auth_register(inp: AuthIn, request: Request):
    """注册。2026-11-13 起完全开放（无需邀请码）；不再记录/校验 IP 归属地。
    账号库结构、管理员账号与额度规则均未改动。"""
    ok, msg, prof = auth_local.register(inp.account.strip(), inp.password,
                                        inp.invite.strip())
    return {"ok": ok, "msg": msg, "profile": prof}


@app.post("/api/auth/login")
def auth_login(inp: AuthIn, request: Request):
    account = inp.account.strip()
    # 注：IP 城市限制已取消（2026-09-15），登录不再校验注册地
    ok, msg, data = auth_local.login(account, inp.password)
    return {"ok": ok, "msg": msg, **(data or {})}


@app.post("/api/auth/logout")
def auth_logout(x_yzh_token: str = Header(default=""), authorization: str = Header(default="")):
    token = _extract_token(x_yzh_token, authorization)
    auth_local.logout(token)
    return {"ok": True}


@app.get("/api/auth/me")
def auth_me(user=Depends(require_user)):
    prof = auth_local.get_profile(user["account"])
    return {"ok": True, "profile": prof}


# ---------- 评分历史（每人自己的，走后端入库）----------
class HistoryIn(BaseModel):
    records: list = Field(..., description="[{code,name,mode,total,payload}]")


@app.get("/api/history")
def history_route(code: str, mode: str, days: int = 15, user=Depends(require_user)):
    if not user.get("is_admin"):
        ok, msg = ratelimit.check(user["account"], "history")
        if not ok:
            raise HTTPException(status_code=429, detail=msg)
    return {"ok": True, "points": auth_local.get_history(user["account"], code, mode, days)}


@app.post("/api/history")
def history_add(inp: HistoryIn, user=Depends(require_user)):
    if not user.get("is_admin"):
        ok, msg = ratelimit.check(user["account"], "history")
        if not ok:
            raise HTTPException(status_code=429, detail=msg)
    auth_local.add_history(user["account"], inp.records[:20])
    return {"ok": True}


# ---------- 量化因子评分（100 分制·横截面多因子）----------
@app.get("/api/quant_score")
def quant_score_route(request: Request, code: str = "", user: dict = Depends(require_user)):
    """量化多因子评分：价值30 / 质量25 / 动量25 / 低波动20（全市场横截面百分位）。"""
    ok, msg = _rate_ok(request, user, "quant_score")
    if not ok:
        raise HTTPException(status_code=429, detail=msg)
    return quant.quant_score(code)


@app.get("/api/quant_meta")
def quant_meta_route(request: Request, force: int = 0, user: dict = Depends(require_user)):
    """量化快照元信息（样本数 / 数据日期）；force=1 时用户主动重新取数。"""
    return {"ok": True, "meta": quant.snapshot_meta(force=bool(force))}


@app.get("/api/data_health")
def data_health_route(user: dict = Depends(require_user)):
    """数据源体检：各行情源可达性 / 耗时 / 行情时间戳 + 量化快照新鲜度。
    排查「数据不及时」时先调这个接口。"""
    import netutil
    h = netutil.health()
    try:
        h["quant_meta"] = quant.snapshot_meta()
    except Exception as e:
        h["quant_meta"] = {"error": str(e)[:120]}
    # 单只票全链路：K 线（三网关 + 新浪备源）与实时硬数据是否真的兜住
    try:
        kl = autoscore._fetch_kline("sh600519", 10)
        h["kline"] = {"ok": bool(kl), "bars": len(kl[0]) if kl else 0,
                      "last_date": kl[0][-1] if kl else None}
    except Exception as e:
        h["kline"] = {"ok": False, "error": type(e).__name__ + ": " + str(e)[:100]}
    try:
        hd = autoscore.fetch_stock_data("600519")
        h["realtime"] = {
            "ok": not hd.get("error"), "name": hd.get("name"),
            "price": hd.get("latest_price"), "chg_pct": hd.get("change_pct"),
            "chg_5d": hd.get("chg_5d"), "has_kline": hd.get("chg_5d") is not None,
            "error": hd.get("error"),
        }
    except Exception as e:
        h["realtime"] = {"ok": False, "error": type(e).__name__ + ": " + str(e)[:100]}
    h["source"] = source_pref.describe()
    h["limits"] = netutil.limits()
    return {"ok": True, "health": h}



# ---------- 行情数据源选择（2026-11-13 腾哥：让用户自己选，别撞到 IP 被封）----------
_DS_HOST = {
    "eastmoney": "push2delay.eastmoney.com",
    "sina": "vip.stock.finance.sina.com.cn",
    "tencent": "qt.gtimg.cn",
}


def _source_state():
    """状态灯：读缓存的探测结果与熔断状态，**不主动发任何请求**。"""
    st = netutil.host_status()
    probe = {p["id"]: p for p in netutil.probe_cached().values()}
    out = {}
    for sid, host in _DS_HOST.items():
        cool = next((sec for h, sec in st["down"].items()
                     if h == host or h.endswith("." + host)), 0)
        p = probe.get(sid)
        if cool:
            status, detail = "cooling", "熔断冷却中，还剩 %d 秒（点「重置并重试」可清）" % cool
        elif p:
            status = "ok" if p.get("ok") else "down"
            detail = p.get("detail", "")
        else:
            status, detail = "unknown", "尚未检测（点「检测各接口」）"
        out[sid] = {"status": status, "detail": detail, "cooling_sec": cool}
    out["auto"] = {"status": "ok", "detail": "自动：东财不通时只切一次新浪", "cooling_sec": 0}
    return out


@app.get("/api/data_sources")
def data_sources_route(user: dict = Depends(require_user)):
    """可用行情接口清单 + 当前选择 + 各源状态 + 限流参数（零网络请求）。"""
    return {"ok": True, **source_pref.describe(),
            "state": _source_state(), "limits": netutil.limits()}


@app.post("/api/data_sources/probe")
def data_sources_probe(force: int = 0, user: dict = Depends(require_user)):
    """用户主动点「检测」才跑：每个源最多 2 次轻量请求，结果缓存 5 分钟。"""
    return {"ok": True, "probes": netutil.probe_sources(force=bool(force)),
            "state": _source_state(), "limits": netutil.limits()}


@app.post("/api/data_sources/reload")
def data_sources_reload(user: dict = Depends(require_user)):
    """用户点「重置并重试」：清熔断与当日缓存，不主动发请求（下次取数才拉）。"""
    netutil.reset_circuit()
    quant.invalidate()
    return {"ok": True, "msg": "已重置熔断与当日缓存，请用当前数据源重新取数"}


# ---------- 全球市场消息（每小时自动采集，按类别分类）----------
@app.get("/api/global_news")
def global_news_route(request: Request, category: str = "", limit: int = 120,
                      user: dict = Depends(require_user)):
    ok, msg = _rate_ok(request, user, "global_news")
    if not ok:
        raise HTTPException(status_code=429, detail=msg)
    return {"ok": True, **news.list_news(category=category, limit=limit)}


# ---------- 启动任务：全球消息定时采集 + 量化快照预热 ----------
@app.on_event("startup")
def _on_startup():
    try:
        news.start_scheduler()          # 启动即采一次，之后每小时一次
    except Exception:
        pass

    def _warm():
        try:
            time.sleep(5)
            quant.fetch_market_snapshot()   # 预热全市场因子快照（当日缓存）
        except Exception:
            pass

    threading.Thread(target=_warm, name="quant-warm", daemon=True).start()


# ---------- 管理员 ----------
@app.get("/api/admin/users")
def admin_users(user=Depends(require_admin)):
    return {"ok": True, "users": auth_local.list_users()}


@app.post("/api/admin/set_status")
def admin_set_status(inp: AuthIn, user=Depends(require_admin)):
    ok, msg = auth_local.set_status(inp.account.strip(), (inp.note or "active").strip())
    return {"ok": ok, "msg": msg}


class ResetPwd(BaseModel):
    account: str
    new_password: str


@app.post("/api/admin/reset_password")
def admin_reset_password(inp: ResetPwd, user=Depends(require_admin)):
    ok, msg = auth_local.reset_password(inp.account.strip(), inp.new_password)
    # 重置的是管理员自己：epoch 已 bump，旧令牌全部作废——续签新令牌，避免把自己踢下线
    if ok and inp.account.strip() == user["account"]:
        new_token = auth_local.issue_token_for(inp.account.strip())
        return {"ok": ok, "msg": msg, "new_token": new_token}
    return {"ok": ok, "msg": msg}


class CreateAccount(BaseModel):
    account: str
    password: str
    note: str = ""


@app.post("/api/admin/create_account")
def admin_create_account(inp: CreateAccount, user=Depends(require_admin)):
    ok, msg, prof = auth_local.create_account(inp.account.strip(), inp.password,
                                              note=inp.note, status="active")
    return {"ok": ok, "msg": msg, "profile": prof}


@app.post("/api/admin/gen_invite")
def admin_gen_invite(inp: AuthIn, user=Depends(require_admin)):
    """note 字段传次数（默认 1）。"""
    try:
        max_uses = max(1, int(inp.note or "1"))
    except ValueError:
        max_uses = 1
    code = auth_local.gen_invite(max_uses, created_by=user["account"])
    return {"ok": bool(code), "code": code}


@app.get("/api/admin/invites")
def admin_invites(user=Depends(require_admin)):
    return {"ok": True, "invites": auth_local.list_invites()}


@app.get("/api/admin/user_searches")
def admin_user_searches(account: str, user=Depends(require_admin)):
    """某用户搜过什么票、各搜了多少次（明细，按次数降序）。"""
    return {"ok": True, **auth_local.search_stats(account.strip())}


@app.post("/api/admin/delete_account")
def admin_delete_account(inp: AuthIn, user=Depends(require_admin)):
    """删除用户及其全部数据（管理员账号不可删）。"""
    ok, msg = auth_local.delete_account(inp.account.strip())
    return {"ok": ok, "msg": msg}


@app.get("/api/admin/user_history")
def admin_user_history(account: str, user=Depends(require_admin)):
    return {"ok": True, "records": auth_local.user_history(account.strip())}


class AddQuota(BaseModel):
    account: str
    add: int = Field(10, description="增加的评分次数")


@app.post("/api/admin/add_quota")
def admin_add_quota(inp: AddQuota, user=Depends(require_admin)):
    """给普通用户增加评分次数（管理员自己不限次，无需加）。"""
    ok, msg = auth_local.add_quota(inp.account.strip(), inp.add)
    return {"ok": ok, "msg": msg}


@app.get("/api/admin/export_data")
def admin_export_data(user=Depends(require_admin)):
    """导出全部账号数据（JSON），管理员自行留存备份。"""
    return {"ok": True, "data": auth_local.export_all()}


class ImportData(BaseModel):
    data: dict = Field(..., description="export_data 导出的备份内容")


@app.post("/api/admin/import_data")
def admin_import_data(inp: ImportData, user=Depends(require_admin)):
    """整库恢复：用备份覆盖当前全部账号/邀请码/记录数据。"""
    ok, msg = auth_local.import_all(inp.data)
    return {"ok": ok, "msg": msg}


# ---------- LLM 配置持久化（用户填一次，以后每次自动带上）----------
class LLMConfig(BaseModel):
    backend: str = Field("auto", description="auto / cloud / ollama / rule")
    base_url: str = Field("", description="云端 API base_url，如 https://api.deepseek.com")
    api_key: str = Field("", description="云端 API token")
    model: str = Field("", description="模型名，如 deepseek-chat")


@app.get("/api/get_config")
def get_config_route():
    """返回本机保存的配置（**不含原始 token**，只给是否已保存 + 尾号），供前端回填。
    前端无需拿到 token——后端 resolve_llm() 会自行读取使用。"""
    c = analyzer.safe_config_for_client()
    return {"ok": True, "saved": bool(c.get("has_key")), "config": c,
            "path": analyzer.CONFIG_PATH}


@app.post("/api/save_config")
def save_config_route(inp: LLMConfig):
    """把配置落盘（明文，仅本机）。api_key 留空 = 不修改已保存的 token。"""
    saved = analyzer.save_config(inp.model_dump())
    if isinstance(saved, dict) and "error" in saved:
        return {"ok": False, "error": saved["error"]}
    return {"ok": True, "saved": True, "config": analyzer.safe_config_for_client()}


@app.post("/api/clear_config")
def clear_config_route():
    return {"ok": True, "cleared": analyzer.clear_config()}


@app.get("/api/search_stock")
def search_stock_route(request: Request, q: str = "", limit: int = 12,
                       user: dict = Depends(require_user)):
    ok, msg = _rate_ok(request, user, "search_stock")
    if not ok:
        raise HTTPException(status_code=429, detail=msg)
    if q.strip():                      # 记录搜索行为（管理员可查：谁搜了什么、搜了多少次）
        try:
            auth_local.record_search(user["account"], q.strip())
        except Exception:
            pass
    return {"q": q, "results": autoscore.search_stock(q, limit)}


@app.get("/api/limitup_pool")
def limitup_pool_route(request: Request, date: str = "", limit: int = 60,
                       user: dict = Depends(require_user)):
    ok, msg = _rate_ok(request, user, "limitup_pool")
    if not ok:
        raise HTTPException(status_code=429, detail=msg)
    return autoscore.scan_short_pool(date=(date or None), limit=limit)


@app.get("/api/market_top")
def market_top_route(request: Request, limit: int = 60, user: dict = Depends(require_user)):
    """市场热度排行 + 当日快照自动入库（全局共享，幂等）。"""
    ok, msg = _rate_ok(request, user, "market_top")
    if not ok:
        raise HTTPException(status_code=429, detail=msg)
    result = autoscore.scan_market_top(limit=limit, score_limit=limit)
    if result.get("ok"):
        try:
            auth_local.record_market_snapshot(result.get("ranked"))
        except Exception:
            pass
    return result


class ChatIn(BaseModel):
    question: str = Field("", description="用户问题（仅限股票/财经话题）")
    llm_backend: str = Field("auto", description="auto=用已配置后端 / rule=只用本地数据回答")


@app.get("/api/chat/capabilities")
def chat_capabilities(user: dict = Depends(require_user)):
    """问财能力清单：告诉用户这个助手能查什么。"""
    import chatai
    return chatai.capabilities()


@app.post("/api/chat")
def chat_route(inp: ChatIn, request: Request, user: dict = Depends(require_user)):
    """AI 问财：只回答股票/财经问题；每成功问答一次消耗 1 次评分额度。"""
    ok, msg = _rate_ok(request, user, "chat")
    if not ok:
        raise HTTPException(status_code=429, detail=msg)
    q = (inp.question or "").strip()[:300]
    if not q:
        return {"ok": False, "msg": "请输入问题"}
    import chatai
    # 额度：任何提问（含非财经）都计 1 次
    ok, msg = auth_local.check_quota(user)
    if not ok:
        raise HTTPException(status_code=429, detail=msg)
    backend = inp.llm_backend or "auto"
    # AI 日预算已满 → 降级为本地数据回答（不花 token，照样给答案）
    if backend not in ("rule",):
        _ok2, _ = ratelimit.check_ai_budget(user["account"])
        if not _ok2:
            backend = "rule"
    # 空 base_url/api_key → resolve_llm 会取服务端已保存的配置（DeepSeek），
    # 普通用户无需自己配 AI 也能用（腾哥要求：问财统一接 DeepSeek）
    res = chatai.answer(q, {"backend": backend, "base_url": "", "api_key": "", "model": ""})
    auth_local.consume_quota(user["account"])
    prof = auth_local.get_profile(user["account"]) or {}
    res["quota"] = prof.get("quota")
    # 记录用户问了什么（管理员可在「用户管理 → 搜了啥」里看到）
    try:
        auth_local.record_chat(user["account"], q, res.get("kind"), (res.get("answer") or ""))
    except Exception:
        pass
    return res


@app.get("/api/research")
def research_route(request: Request, code: str = "", name: str = "", news: int = 8, ann: int = 10,
                   fin: int = 5, user: dict = Depends(require_user)):
    """调研素材：个股新闻 + 公告 + 多期财务数据。"""
    ok, msg = _rate_ok(request, user, "research")
    if not ok:
        raise HTTPException(status_code=429, detail=msg)
    return research.fetch_material(code=code, name=name, news_limit=news,
                                   ann_limit=ann, fin_periods=fin)


@app.post("/api/auto_score")
def auto_score_route(inp: AutoScoreInput, request: Request, user: dict = Depends(require_user)):
    # 管理员完全不受限：跳过限流与 AI 日预算；评分额度本就对管理员豁免
    ok, msg = _rate_ok(request, user, "auto_score")
    if not ok:
        raise HTTPException(status_code=429, detail=msg)
    # 评分额度：普通用户 10 次（用完联系管理员加），管理员不限
    ok, msg = auth_local.check_quota(user)
    if not ok:
        raise HTTPException(status_code=429, detail=msg)
    # 走真 AI（非 rule）才计入 token 预算——评分本身用 rule 不花钱；管理员不受预算约束
    if (inp.llm_backend or "auto") not in ("rule",) and not user.get("is_admin"):
        ok, msg = ratelimit.check_ai_budget(user["account"])
        if not ok:
            raise HTTPException(status_code=429, detail=msg)
    data = inp.model_dump()
    llm = {
        "backend": data.get("llm_backend", "auto"),
        "base_url": data.get("llm_base_url", ""),
        "api_key": data.get("llm_api_key", ""),
        "model": data.get("llm_model", ""),
        "ollama_model": data.get("model", "qwen2.5:7b"),
    }
    result = autoscore.auto_score(
        code=data.get("code"),
        name=data.get("name"),
        route_hint=data.get("route_hint", "auto"),
        note=data.get("note", ""),
        llm=llm,
    )
    auth_local.consume_quota(user["account"])
    result["quota"] = (auth_local.get_profile(user["account"]) or {}).get("quota")
    return result


@app.post("/api/analyze")
def analyze(inp: AnalyzeInput, user: dict = Depends(require_user)):
    """评分 + AI 解读：需登录；普通用户消耗 1 次评分额度（管理员不限）。"""
    ok, msg = auth_local.check_quota(user)
    if not ok:
        raise HTTPException(status_code=429, detail=msg)
    data = inp.model_dump()
    score_result = score_v42(data)
    llm = {
        "backend": inp.llm_backend,
        "base_url": inp.llm_base_url,
        "api_key": inp.llm_api_key,
        "model": inp.llm_model,
    }
    analysis = analyze_v42(
        data, score_result,
        route_hint=inp.route_hint, note=inp.note, model=inp.model, llm=llm,
    )
    auth_local.consume_quota(user["account"])
    return {"score": score_result, "analysis": analysis,
            "quota": (auth_local.get_profile(user["account"]) or {}).get("quota")}


HERE = os.path.dirname(os.path.abspath(__file__))


@app.get("/cloud-config.js")
def cloud_config_js():
    """前端云服务公开配置（endpoint + publishableKey，均来自 publicConfig，可放前端源码）。"""
    path = os.path.join(HERE, "cloud-config.js")
    with open(path, encoding="utf-8") as f:
        return HTMLResponse(f.read(), media_type="application/javascript")


@app.get("/wb-cloud-sdk.js")
def wb_cloud_sdk_js():
    """WorkBuddy 云 SDK 的本地副本（与 CDN 同一份官方 bundle）。
    作用：CDN（jsdelivr）在部分网络下不稳定，同源兜底保证登录组件永远加载得到。"""
    path = os.path.join(HERE, "wb-cloud-sdk.js")
    if not os.path.exists(path):
        return HTMLResponse("// SDK 本地副本缺失", status_code=404, media_type="application/javascript")
    with open(path, encoding="utf-8") as f:
        return HTMLResponse(f.read(), media_type="application/javascript")


def _serve_index():
    with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
        html = f.read()
    # 禁用缓存：否则改完前端你刷新到的还是旧页面（已踩过坑：
    # 明明删掉的按钮/改好的搜索栏，用户看到的仍是旧版，误判为没改）
    return HTMLResponse(html, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
    })


@app.get("/", include_in_schema=False)
def root_page():
    """分享链接打开的根地址直接进应用。原来 / 是健康检查 JSON，
    用户点开链接看到一堆 JSON 以为软件坏了——已踩过坑。健康检查挪到 /health。"""
    return _serve_index()


@app.get("/app", response_class=HTMLResponse)
def app_page():
    return _serve_index()


@app.get("/api/debug/headers", include_in_schema=False)
def debug_headers(request: Request, x_yzh_token: str = Header(default=""), authorization: str = Header(default="")):
    """调试接口：打印后端实际收到的请求头，用于排查反向代理是否剥离了头。
    不需要鉴权，谁都能调（只返回头名，不返回敏感值）。"""
    token = _extract_token(x_yzh_token, authorization)
    return {
        "ok": True,
        "has_x_yzh_token": bool(x_yzh_token),
        "has_authorization": bool(authorization),
        "token_extracted": bool(token),
        "token_prefix": (token[:12] + "...") if token else "",
        "all_header_names": sorted([k for k in request.headers.keys()]),
        "diagnosis": auth_local.diagnose_token(token),
    }


@app.get("/health", include_in_schema=False)
def health():
    return {
        "status": "ok",
        "service": "一枝花公司评分",
        "usage": "/ 打开应用；/api/status 看AI后端；/docs 看接口文档",
    }


if __name__ == "__main__":
    # 允许 `python main.py` 直接起服务（发布沙箱的自动探测可能用这个命令拉起；
    # 原先 main.py 作为脚本会立即退出，被平台判为「uvicorn 启动失败」——已踩过坑）
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0",
                port=int(os.environ.get("PORT", "8000")), log_level="info")
