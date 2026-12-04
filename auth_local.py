"""一枝花智能鉴股 —— 自建账号体系（SQLite）

为什么自建：平台的邮箱登录体系只支持邮箱+验证码，无法实现
「纯数字账号 + 自定密码规则 + 管理员发账号」，也无法查看用户列表数据。
本模块用应用自带 SQLite 实现全部账号能力，发布沙箱内可直接运行。

安全设计：
  密码存 PBKDF2-SHA256加盐哈希（不可逆）——管理员可「重置」密码，
  但任何人都看不到原文（包括管理员）。这样即使库文件泄露，用户密码也不泄露。
  登录失败 5 次锁 15 分钟（防爆破）。
  会话为无状态签名令牌（HMAC-SHA256）：服务端不存会话记录，沙箱实例
  重启/回收不影响登录态；token 内含签发时的 token_epoch，改密码/停用
  会使 epoch+1，旧 token 立即失效（保留踢下线能力）。
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(_HERE, "auth.db")
_LOCK = threading.Lock()

# 会话签名密钥：固定在代码里（随部署包走），跨重启/实例稳定。
# 泄露影响：可伪造 token——但该密钥只在服务端代码中，不进前端、不进日志。
SESSION_SECRET = b"yzh-scorer-v2-4f1c9a7e5b3d2f8a6c4e0b9d7f3a5c1e"

ACCOUNT_RE = re.compile(r"^\d{6,12}$")                      # 账号：6~12 位纯数字
PASSWORD_RE = re.compile(r"^[A-Za-z\d]{8,16}$")             # 密码：8~16 位字母+数字
INVITE_RE = re.compile(r"^\d{8}$")                          # 邀请码：8 位纯数字
SESSION_DAYS = 30
LOCKOUT_SECONDS = 15 * 60
# 单点登录：会话"活跃窗口"——仅当账号的现有会话在最近 N 秒内仍在活动，
# 才把"另一处登录"判定为异地登录并锁定（避免用户自己换设备/忘登出被误锁）
# 取 2 分钟：语义是"账号正在被别人使用中"（有活动才算），
# 用户关掉浏览器/换设备后再登录（通常已超过 2 分钟）不会被误锁
ACTIVE_WINDOW = 2 * 60
MAX_LOGIN_FAILS = 5


def _conn():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _init():
    with _LOCK, _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS accounts (
          account     TEXT PRIMARY KEY,          -- 纯数字账号
          pwd_hash    TEXT NOT NULL,
          salt        TEXT NOT NULL,
          status      TEXT NOT NULL DEFAULT 'pending',   -- pending/active/banned
          is_admin    INTEGER NOT NULL DEFAULT 0,
          note        TEXT,
          created_at  TEXT NOT NULL,
          last_login  TEXT
        );
        CREATE TABLE IF NOT EXISTS sessions (
          token       TEXT PRIMARY KEY,
          account     TEXT NOT NULL,
          expires_at  REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS invites (
          code        TEXT PRIMARY KEY,          -- 8 位数字
          max_uses    INTEGER NOT NULL DEFAULT 1,
          used_count  INTEGER NOT NULL DEFAULT 0,
          created_by  TEXT,
          created_at  TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS search_history (
          id          INTEGER PRIMARY KEY AUTOINCREMENT,
          account     TEXT NOT NULL,
          code        TEXT NOT NULL,
          name        TEXT,
          mode        TEXT NOT NULL,             -- long / short
          total       REAL,
          payload     TEXT,
          created_at  TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sh ON search_history (account, code, mode, created_at);
        CREATE TABLE IF NOT EXISTS market_history (
          trade_date  TEXT NOT NULL,
          code        TEXT NOT NULL,
          name        TEXT,
          mode        TEXT NOT NULL,
          total       REAL,
          PRIMARY KEY (trade_date, code, mode)
        );
        CREATE TABLE IF NOT EXISTS search_logs (
          account   TEXT NOT NULL,          -- 谁搜的
          keyword   TEXT NOT NULL,          -- 搜了什么（关键词）
          cnt       INTEGER NOT NULL DEFAULT 0,
          last_ts   TEXT,
          PRIMARY KEY (account, keyword)
        );
        
        CREATE TABLE IF NOT EXISTS chat_logs (
          id          INTEGER PRIMARY KEY AUTOINCREMENT,
          account     TEXT NOT NULL,
          question    TEXT,
          kind        TEXT,
          answer_head TEXT,
          created_at  TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_cl ON chat_logs (account, created_at);
        """)
        # 旧库迁移：评分额度列（每个普通用户默认 10 次，管理员不限）
        for _col in ("ALTER TABLE accounts ADD COLUMN quota_total INTEGER NOT NULL DEFAULT 10",
                     "ALTER TABLE accounts ADD COLUMN quota_used INTEGER NOT NULL DEFAULT 0",
                     "ALTER TABLE accounts ADD COLUMN token_epoch INTEGER NOT NULL DEFAULT 1",
                     "ALTER TABLE accounts ADD COLUMN session_id TEXT",
                     "ALTER TABLE invites ADD COLUMN used_by TEXT",
                     "ALTER TABLE accounts ADD COLUMN last_seen REAL DEFAULT 0",
                     "ALTER TABLE accounts ADD COLUMN reg_city TEXT"):
            try:
                c.execute(_col)
            except sqlite3.OperationalError:
                pass  # 列已存在


_init()


# ---------- 密码哈希 ----------
def _hash_pwd(pwd, salt):
    return hashlib.pbkdf2_hmac("sha256", pwd.encode(), bytes.fromhex(salt), 100_000).hex()


# ---------- 校验器 ----------
def validate_account(a):
    if not a or not ACCOUNT_RE.match(a):
        return "账号必须是 6~12 位纯数字"
    return None


def validate_password(p):
    if not p or not PASSWORD_RE.match(p):
        return "密码须 8~16 位，且同时包含数字和字母"
    if not re.search(r"\d", p) or not re.search(r"[A-Za-z]", p):
        return "密码须同时包含数字和字母"
    return None


def validate_invite(c):
    if not c or not INVITE_RE.match(c):
        return "邀请码必须是 8 位数字"
    return None


# ---------- 账号 ----------
def count_accounts():
    with _LOCK, _conn() as c:
        return c.execute("SELECT COUNT(*) n FROM accounts").fetchone()["n"]


def create_account(account, password, note="", is_admin=0, status=None, created_by="", reg_city=""):
    """创建账号。首个账号自动成为管理员并直接激活。返回 (ok, msg, profile)。"""
    err = validate_account(account) or validate_password(password)
    if err:
        return False, err, None
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    salt = secrets.token_hex(16)
    with _LOCK, _conn() as c:
        if c.execute("SELECT 1 FROM accounts WHERE account=?", (account,)).fetchone():
            return False, "该账号已存在", None
        first = c.execute("SELECT COUNT(*) n FROM accounts").fetchone()["n"] == 0
        if first:
            is_admin, status = 1, "active"           # 首个 = 管理员，直接生效
        elif status is None:
            is_admin, status = is_admin, "pending"   # 之后创建的默认待审批
        c.execute(
            "INSERT INTO accounts (account,pwd_hash,salt,status,is_admin,note,created_at,reg_city) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (account, _hash_pwd(password, salt), salt, status, is_admin, note, now, reg_city or ""))
    return True, ("管理员账号创建成功" if first else "账号创建成功"), get_profile(account)


def get_profile(account):
    with _LOCK, _conn() as c:
        row = c.execute("SELECT account,status,is_admin,note,created_at,last_login,"
                        "quota_total,quota_used,session_id,reg_city "
                        "FROM accounts WHERE account=?",
                        (account,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["online"] = bool(d.pop("session_id", None))
        d["quota"] = {"total": d.pop("quota_total", 10),
                      "used": d.pop("quota_used", 0)}
        d["quota"]["left"] = max(0, d["quota"]["total"] - d["quota"]["used"])
        return d


# ---------- 登录 / 会话 ----------
_login_fails = {}       # account -> [fail_count, locked_until]


def _locked(account):
    st = _login_fails.get(account)
    return bool(st and st[1] > time.time())


def _record_fail(account):
    st = _login_fails.get(account, [0, 0])
    st[0] += 1
    st[1] = time.time() + LOCKOUT_SECONDS if st[0] >= MAX_LOGIN_FAILS else 0
    _login_fails[account] = st
    left = MAX_LOGIN_FAILS - st[0]
    if st[1]:
        return f"失败次数过多，账号锁定 15 分钟"
    return f"账号或密码不对（再错 {left} 次将锁定 15 分钟）"


def login(account, password):
    """返回 (ok, msg, {token, profile})。token 为无状态签名令牌。"""
    if _locked(account):
        return False, "失败次数过多，账号已锁定，请 15 分钟后再试", None
    with _LOCK, _conn() as c:
        row = c.execute("SELECT * FROM accounts WHERE account=?", (account,)).fetchone()
    if not row or _hash_pwd(password, row["salt"]) != row["pwd_hash"]:
        return False, _record_fail(account), None
    _login_fails.pop(account, None)
    if row["status"] == "banned":
        return False, "账号已停用，请联系管理员", None
    if row["status"] == "locked":
        # 管理员自救通道：唯一的管理员账号若被单点保护锁死，将无人能解锁
        # → 管理员永不被锁死，登录即自动恢复
        if not row["is_admin"]:
            return False, "账号因异地登录保护被临时锁定，请联系管理员解锁", None
        with _LOCK, _conn() as c:
            c.execute("UPDATE accounts SET status='active' WHERE account=?", (account,))
        _login_fails.pop(account, None)
    if row["status"] == "pending":
        return False, "账号待管理员批准，批准后即可登录", None

    # 单点登录：已有"活跃会话"时，本次登录视为异地登录 → 锁定账号（两处都用不了）
    # 例外：管理员不参与单点限制（全网只有他一个管理员，锁住将无人可解；
    #       管理员换设备时旧会话会被后续 token 顶掉，属正常体验）
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sid_old = row["session_id"] if "session_id" in row.keys() else None
    seen_old = float(row["last_seen"] or 0) if "last_seen" in row.keys() else 0.0
    if sid_old and (time.time() - seen_old) < ACTIVE_WINDOW and not row["is_admin"]:
        with _LOCK, _conn() as c:
            c.execute("UPDATE accounts SET status='locked', session_id=NULL, last_seen=0 "
                      "WHERE account=?", (account,))
        return False, ("检测到该账号正在另一处使用，为保护账号安全已临时锁定，"
                       "请联系管理员解锁（解锁后可重新登录）"), None

    sid = secrets.token_hex(8)
    with _LOCK, _conn() as c:
        c.execute("UPDATE accounts SET last_login=?, session_id=?, last_seen=? WHERE account=?",
                  (now, sid, time.time(), account))
    token = _issue_token(account, int(row["token_epoch"]), sid)
    return True, "ok", {"token": token, "profile": get_profile(account)}


# ---------- 无状态签名令牌（HMAC-SHA256）----------
def _issue_token(account, epoch, sid=""):
    payload = json.dumps({"a": account, "e": int(epoch), "s": sid,
                          "x": time.time() + SESSION_DAYS * 86400},
                         separators=(",", ":"))
    sig = hmac.new(SESSION_SECRET, payload.encode(), hashlib.sha256).hexdigest()
    import base64
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=") + "." + sig


def _parse_token(token):
    """验签+验过期。返回 payload dict 或 None。"""
    if not token or "." not in token:
        return None
    import base64
    try:
        b64, sig = token.rsplit(".", 1)
        payload = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)).decode()
        expect = hmac.new(SESSION_SECRET, payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expect):
            return None
        d = json.loads(payload)
        if d.get("x", 0) < time.time():
            return None
        return d
    except Exception:
        return None


def verify_session(token):
    """由 token 取会话用户。验签 → 验过期 → 查账号 active 且 epoch 匹配。"""
    d = _parse_token(token)
    if not d:
        return None
    with _LOCK, _conn() as c:
        row = c.execute("SELECT account, status, is_admin, token_epoch, session_id "
                        "FROM accounts WHERE account=?", (d["a"],)).fetchone()
    if not row or row["status"] != "active" or int(row["token_epoch"]) != int(d["e"]):
        return None
    # 单点登录：令牌绑定的会话标识必须与当前会话一致（别处登录/登出后旧令牌立即失效）
    if (row["session_id"] or "") != (d.get("s") or ""):
        return None
    return {"account": row["account"], "status": row["status"],
            "is_admin": bool(row["is_admin"]), "sid": row["session_id"]}


def logout(token):
    """登出：清除该账号的会话标识（使已签发令牌全部失效），前端同时清本地 token。"""
    d = _parse_token(token)
    if d and d.get("a"):
        with _LOCK, _conn() as c:
            c.execute("UPDATE accounts SET session_id=NULL, last_seen=0 "
                      "WHERE account=? AND session_id=?", (d["a"], d.get("s") or ""))
    return True


_touch_cache = {}          # account -> 上次写 last_seen 的时间（节流：60 秒写一次）


def touch_session(account, sid):
    """请求通过鉴权后刷新会话活跃时间（节流写库）。供 main.require_user 调用。"""
    now = time.time()
    if now - _touch_cache.get(account, 0) < 60:
        return
    _touch_cache[account] = now
    try:
        with _LOCK, _conn() as c:
            c.execute("UPDATE accounts SET last_seen=? WHERE account=? AND session_id=?",
                      (now, account, sid or ""))
    except Exception:
        pass


def kick(account):
    """停用/改密码时使该账号所有已签发令牌立即失效（epoch+1）。"""
    with _LOCK, _conn() as c:
        c.execute("UPDATE accounts SET token_epoch = token_epoch + 1, "
                  "session_id=NULL, last_seen=0 WHERE account=?", (account,))


def issue_token_for(account):
    """为账号按当前 epoch 签发新令牌（用于管理员重置自己的密码后续登）。"""
    with _LOCK, _conn() as c:
        row = c.execute("SELECT token_epoch, session_id FROM accounts WHERE account=?",
                        (account,)).fetchone()
    if not row:
        return None
    return _issue_token(account, int(row["token_epoch"]), row["session_id"] or "")


def diagnose_token(token):
    """令牌诊断仪：逐步校验，返回死在哪一步。供 /api/debug/headers 使用。"""
    if not token:
        return {"valid": False, "stage": "empty", "detail": "服务端未收到任何令牌（前端没发/代理剥离）"}
    if "." not in token:
        return {"valid": False, "stage": "format",
                "detail": "令牌格式不对（可能是旧版随机令牌——请退出后重新登录拿新令牌）"}
    d = _parse_token(token)
    if not d:
        return {"valid": False, "stage": "sig_or_expired",
                "detail": "验签失败或已过期（密钥不一致 / 令牌被改动 / 超30天）"}
    with _LOCK, _conn() as c:
        row = c.execute("SELECT status, token_epoch FROM accounts WHERE account=?",
                        (d["a"],)).fetchone()
    if not row:
        return {"valid": False, "stage": "no_account",
                "detail": f"令牌中的账号 {d['a']} 不在数据库（账号库可能被重置过）"}
    if row["status"] != "active":
        return {"valid": False, "stage": "status",
                "detail": f"账号状态为 {row['status']}（非 active）"}
    if int(row["token_epoch"]) != int(d["e"]):
        return {"valid": False, "stage": "epoch",
                "detail": (f"epoch 不匹配：令牌签发于 e={d['e']}，当前账号 e={row['token_epoch']}"
                           "（期间发生过密码重置/停用）→ 退出重新登录即可")}
    return {"valid": True, "stage": "ok", "account": d["a"],
            "expires_in_days": round((d["x"] - time.time()) / 86400, 1),
            "detail": "令牌完全有效——若前端仍报 401，问题在请求头传输环节"}


# ---------- 管理员操作 ----------
def list_users():
    with _LOCK, _conn() as c:
        rows = c.execute("""SELECT a.account, a.status, a.is_admin, a.note, a.created_at, a.last_login,
                            a.quota_total, a.quota_used, a.reg_city,
                            (SELECT COUNT(*) FROM search_history h WHERE h.account=a.account) n_hist,
                            (SELECT COALESCE(SUM(s.cnt),0) FROM search_logs s WHERE s.account=a.account) n_search,
                            (SELECT COUNT(*) FROM chat_logs g WHERE g.account=a.account) n_chat
                            FROM accounts a ORDER BY a.created_at DESC""").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["quota"] = {"total": d.pop("quota_total", 10), "used": d.pop("quota_used", 0)}
            out.append(d)
        return out


def set_status(account, status):
    """管理员改状态。active=批准/解锁（清会话，用户需重新登录）；locked=异地登录锁。"""
    if status not in ("pending", "active", "banned", "locked"):
        return False, "非法状态"
    with _LOCK, _conn() as c:
        if not c.execute("SELECT 1 FROM accounts WHERE account=?", (account,)).fetchone():
            return False, "用户不存在"
        c.execute("UPDATE accounts SET status=?, session_id=NULL, last_seen=0 WHERE account=?",
                  (status, account))
    if status != "active":
        kick(account)
    return True, "ok"


def reset_password(account, new_password):
    err = validate_password(new_password)
    if err:
        return False, err
    salt = secrets.token_hex(16)
    with _LOCK, _conn() as c:
        if not c.execute("SELECT 1 FROM accounts WHERE account=?", (account,)).fetchone():
            return False, "用户不存在"
        c.execute("UPDATE accounts SET pwd_hash=?, salt=? WHERE account=?",
                  (_hash_pwd(new_password, salt), salt, account))
    kick(account)
    return True, "密码已重置并踢下线"


# ---------- 邀请码 ----------
def gen_invite(max_uses=1, created_by=""):
    with _LOCK, _conn() as c:
        for _ in range(20):
            code = str(secrets.randbelow(90000000) + 10000000)   # 8 位数字
            if not c.execute("SELECT 1 FROM invites WHERE code=?", (code,)).fetchone():
                c.execute("INSERT INTO invites (code,max_uses,used_count,created_by,created_at) "
                          "VALUES (?,?,?,?,?)",
                          (code, max(1, int(max_uses)), 0, created_by,
                           datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
                return code
    return None


def delete_account(account):
    """删除账号及其全部数据（评分历史、搜索记录、AI 提问记录、会话）。管理员账号不可删。
    返回 (ok, msg)。"""
    with _LOCK, _conn() as c:
        row = c.execute("SELECT is_admin FROM accounts WHERE account=?", (account,)).fetchone()
        if not row:
            return False, "账号不存在"
        if row["is_admin"]:
            return False, "管理员账号不能删除"
        for t in ("search_history", "search_logs", "chat_logs", "sessions"):
            try:
                c.execute("DELETE FROM %s WHERE account=?" % t, (account,))
            except sqlite3.OperationalError:
                pass
        c.execute("DELETE FROM accounts WHERE account=?", (account,))
    return True, "已删除账号 %s 及其全部数据" % account


def list_invites():
    with _LOCK, _conn() as c:
        rows = c.execute("SELECT code,max_uses,used_count,created_by,created_at,used_by "
                         "FROM invites ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]


def check_invite(code):
    err = validate_invite(code)
    if err:
        return False, err
    with _LOCK, _conn() as c:
        row = c.execute("SELECT used_count,max_uses FROM invites WHERE code=?",
                        (code,)).fetchone()
    if not row:
        return False, "邀请码不存在"
    if row["used_count"] >= row["max_uses"]:
        return False, "邀请码已被用完"
    return True, "ok"


def consume_invite(code, account):
    """标记邀请码被使用，并记录使用者（管理员可看到哪个码给了谁）。"""
    with _LOCK, _conn() as c:
        cur = c.execute("UPDATE invites SET used_count = used_count + 1, "
                        "used_by = CASE WHEN used_by IS NULL OR used_by = '' THEN ? "
                        "ELSE used_by || ',' || ? END "
                        "WHERE code=? AND used_count < max_uses", (account, account, code))
        return cur.rowcount > 0


# ---------- 注册（凭邀请码）----------
# 2026-11-13 腾哥要求：注册完全开放，不再需要邀请码。
# 改成 False 即恢复「必须凭邀请码注册」；邀请码相关代码全部保留，一行可切回。
# 注意：账号表结构、管理员账号、额度规则、单点登录等一律未改动。
REGISTER_OPEN = True


def register(account, password, invite, reg_city=""):
    if count_accounts() == 0:
        # 首个账号 = 管理员（仅数据库为空时；线上已有账号不会走到这里）
        ok, msg, prof = create_account(account, password, note="bootstrap管理员",
                                       reg_city=reg_city)
        return ok, msg, prof
    if not REGISTER_OPEN:
        ok, msg = check_invite(invite)
        if not ok:
            return False, msg, None
    # is_admin=0 恒定：自行注册的永远是普通用户，没有任何途径成为管理员
    # status="active"：注册即生效，不需要管理员批准（问题账号由管理员「停用」处理）
    ok, msg, prof = create_account(account, password,
                                   note=("开放注册" if REGISTER_OPEN else f"邀请码{invite}"),
                                   is_admin=0, status="active", reg_city=reg_city)
    if ok and not REGISTER_OPEN:
        consume_invite(invite, account)
    return ok, msg, prof


# ---------- 搜索行为记录（管理员可查看每个用户搜了什么、搜了多少次）----------
def record_search(account, keyword, cap=200):
    """记录一次搜索（按关键词聚合累加）。cap：单账号最多保留的关键词数。"""
    kw = (keyword or "").strip()[:30]
    if not kw:
        return
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _LOCK, _conn() as c:
        c.execute("INSERT INTO search_logs (account, keyword, cnt, last_ts) VALUES (?,?,1,?) "
                  "ON CONFLICT(account, keyword) DO UPDATE SET cnt = cnt + 1, "
                  "last_ts = excluded.last_ts", (account, kw, now))
        c.execute("DELETE FROM search_logs WHERE account=? AND keyword NOT IN "
                  "(SELECT keyword FROM search_logs WHERE account=? "
                  " ORDER BY last_ts DESC LIMIT ?)", (account, account, cap))


def record_chat(account, question, kind, answer_head, cap=300):
    """记录一次 AI 问财问答（管理员可在用户管理里看到用户问了什么）。"""
    q = (question or "").strip()[:200]
    if not q:
        return
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _LOCK, _conn() as c:
        c.execute("INSERT INTO chat_logs (account, question, kind, answer_head, created_at) "
                  "VALUES (?,?,?,?,?)",
                  (account, q, (kind or "")[:16], (answer_head or "").strip()[:200], now))
        c.execute("DELETE FROM chat_logs WHERE account=? AND id NOT IN "
                  "(SELECT id FROM chat_logs WHERE account=? ORDER BY id DESC LIMIT ?)",
                  (account, account, cap))


def chat_logs_of(account, limit=120):
    """某账号最近的 AI 提问记录（新的在前）。"""
    with _LOCK, _conn() as c:
        rows = c.execute("SELECT question, kind, answer_head, created_at FROM chat_logs "
                         "WHERE account=? ORDER BY id DESC LIMIT ?",
                         (account, max(1, min(int(limit or 120), 300)))).fetchall()
    return [dict(r) for r in rows]


def search_stats(account, limit=60):
    """某账号的搜索统计：总计次数 + 关键词明细（按次数降序）。"""
    with _LOCK, _conn() as c:
        rows = c.execute("SELECT keyword, cnt, last_ts FROM search_logs WHERE account=? "
                         "ORDER BY cnt DESC, last_ts DESC LIMIT ?",
                         (account, max(1, min(int(limit or 60), 200)))).fetchall()
        total = c.execute("SELECT COALESCE(SUM(cnt),0) n FROM search_logs WHERE account=?",
                          (account,)).fetchone()["n"]
    chats = chat_logs_of(account, limit=120)
    return {"total": int(total or 0), "items": [dict(r) for r in rows],
            "n_chat": len(chats), "chats": chats}


# ---------- 评分历史（每人自己的）----------
def add_history(account, records):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _LOCK, _conn() as c:
        for r in records:
            c.execute("INSERT INTO search_history (account,code,name,mode,total,payload,created_at) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (account, r.get("code", ""), r.get("name", ""), r.get("mode", ""),
                       r.get("total"), json.dumps(r.get("payload") or {}, ensure_ascii=False), now))


def get_history(account, code, mode, days):
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - days * 86400))
    with _LOCK, _conn() as c:
        rows = c.execute("SELECT total, created_at FROM search_history "
                         "WHERE account=? AND code=? AND mode=? AND created_at>=? "
                         "ORDER BY created_at ASC",
                         (account, code, mode, since)).fetchall()
        return [{"v": float(r["total"]), "t": r["created_at"]} for r in rows
                if r["total"] is not None]


def user_history(account, limit=30):
    with _LOCK, _conn() as c:
        rows = c.execute("SELECT code,name,mode,total,created_at FROM search_history "
                         "WHERE account=? ORDER BY created_at DESC LIMIT ?",
                         (account, limit)).fetchall()
        return [dict(r) for r in rows]


# ---------- 市场热度快照（全局共享）----------
def record_market_snapshot(ranked):
    """ranked: [{code,name,total,short:{total}}...]；当天幂等（主键去重）。"""
    today = datetime.now().strftime("%Y-%m-%d")
    rows = []
    for x in ranked or []:
        if x.get("total") is not None:
            rows.append((today, x.get("code", ""), x.get("name", ""), "long", x["total"]))
        st = (x.get("short") or {}).get("total")
        if st is not None:
            rows.append((today, x.get("code", ""), x.get("name", ""), "short", st))
    with _LOCK, _conn() as c:
        c.executemany("INSERT OR IGNORE INTO market_history (trade_date,code,name,mode,total) "
                      "VALUES (?,?,?,?,?)", rows)
    return len(rows)


def market_history_days(mode, days=15):
    """近 N 天每天的最高分走势（供后续趋势展示）。"""
    since = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
    with _LOCK, _conn() as c:
        rows = c.execute("SELECT trade_date, MAX(total) mx FROM market_history "
                         "WHERE mode=? AND trade_date>=? GROUP BY trade_date ORDER BY trade_date",
                         (mode, since)).fetchall()
        return [dict(r) for r in rows]


# ---------- 评分额度（普通用户 10 次，用完管理员加；管理员不限）----------
def check_quota(user):
    """评分入口调用。管理员直接放行；普通用户额度用完 → (False, 提示)。"""
    if user.get("is_admin"):
        return True, "ok"
    q = get_profile(user["account"])
    if not q:
        return False, "账号不存在"
    if q["quota"]["left"] <= 0:
        return False, (f"评分次数已用完（{q['quota']['used']}/{q['quota']['total']}），"
                       "请联系管理员增加次数。")
    return True, "ok"


def consume_quota(account, n=1):
    """评分成功后计一次。管理员不调用此函数。"""
    with _LOCK, _conn() as c:
        c.execute("UPDATE accounts SET quota_used = quota_used + ? "
                  "WHERE account=? AND is_admin=0", (max(1, int(n)), account))


def add_quota(account, n):
    """管理员给用户增加评分次数。返回 (ok, msg)。"""
    try:
        n = max(1, int(n))
    except (TypeError, ValueError):
        return False, "次数必须是正整数"
    with _LOCK, _conn() as c:
        if not c.execute("SELECT 1 FROM accounts WHERE account=?", (account,)).fetchone():
            return False, "用户不存在"
        c.execute("UPDATE accounts SET quota_total = quota_total + ? WHERE account=?",
                  (n, account))
    return True, f"已为 {account} 增加 {n} 次评分"


# ---------- 整库备份 / 恢复（管理员防意外重置的保险）----------
_BACKUP_TABLES = ("accounts", "invites", "search_history", "market_history")


def export_all():
    """导出全部账号相关数据（含密码哈希——恢复后用户无需重设密码）。"""
    with _LOCK, _conn() as c:
        data = {}
        for t in _BACKUP_TABLES:
            data[t] = [dict(r) for r in c.execute(f"SELECT * FROM {t}").fetchall()]
    data["_meta"] = {"app": "一枝花公司评分",
                     "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    return data


def import_all(data):
    """整库恢复：清空当前数据后写入备份内容。返回 (ok, msg)。"""
    if not isinstance(data, dict):
        return False, "备份文件格式不对"
    for t in _BACKUP_TABLES:
        if t not in data or not isinstance(data[t], list):
            return False, f"备份缺少 {t} 数据，不是本系统的备份文件"
    for r in data["accounts"]:
        if not all(k in r for k in ("account", "pwd_hash", "salt", "status")):
            return False, "备份的账号数据不完整（缺少密码哈希字段）"
    with _LOCK, _conn() as c:
        for t in _BACKUP_TABLES:
            c.execute(f"DELETE FROM {t}")
        for t in _BACKUP_TABLES:
            rows = data[t]
            if not rows:
                continue
            cols = [k for k in rows[0].keys()]
            ph = ",".join("?" * len(cols))
            c.executemany(f"INSERT INTO {t} ({','.join(cols)}) VALUES ({ph})",
                          [tuple(r.get(k) for k in cols) for r in rows])
    return True, "恢复完成，全部账号/邀请码/记录已还原"
