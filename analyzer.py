"""腾哥选股 AI 解读引擎 —— 三后端并存
后端优先级：云端 OpenAI 兼容 API  >  本地 Ollama  >  规则引擎降级
设计：
  - 云端：用户填 base_url + api_key（token），调用 OpenAI 兼容 /v1/chat/completions，效果最强
  - Ollama：本地离线免费，调 qwen2.5:7b 等
  - 规则：无模型可用时，按双路线框架生成确定性解读
三种后端输出结构一致，前端无感知切换。
"""
import os
import json
import socket
import urllib.request
import urllib.error

OLLAMA_TAGS = "http://localhost:11434/api/tags"
OLLAMA_GEN = "http://localhost:11434/api/generate"
DEFAULT_MODEL = "qwen2.5:7b"

# 云端默认配置（可被环境变量或请求参数覆盖）
CLOUD_BASE_URL = os.environ.get("LLM_CLOUD_BASE_URL", "").strip().rstrip("/")
CLOUD_API_KEY = os.environ.get("LLM_CLOUD_API_KEY", "").strip()
CLOUD_MODEL = os.environ.get("LLM_CLOUD_MODEL", "deepseek-chat").strip()

# ---------- 配置持久化（治「每次打开 token 就没了」）----------
# 存本机 llm_config.json（仅 127.0.0.1 可访问的服务读取）。
# 安全提示：明文存储，仅因这是用户本机、且服务只绑定回环地址才可接受。
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "llm_config.json")


def load_saved_config():
    """读本机保存的 LLM 配置；无则空 dict。"""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_config(cfg):
    """合并写入配置。规则：只覆盖「明确提供了值」的字段；
    **api_key 为空字符串时不覆盖**（否则前端一次不带 token 的自动保存会把已存的 key 抹掉）。
    返回落盘后的完整配置。"""
    cur = load_saved_config()
    for k, v in (cfg or {}).items():
        if v is None:
            continue
        if k == "api_key" and not str(v).strip():
            continue          # 空 token 不覆盖已有 token
        cur[k] = v
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return {"error": str(e), **cur}
    return cur


def safe_config_for_client():
    """给前端看的配置：**不含原始 token**，只给「是否已保存 + 尾号」。
    这样彻底避免 token 通过 HTTP 回传（防本机 API 窃取）。"""
    cur = load_saved_config()
    key = str(cur.get("api_key") or "")
    return {
        "backend": cur.get("backend", "auto"),
        "base_url": cur.get("base_url", ""),
        "model": cur.get("model", ""),
        "has_key": bool(key),
        "api_key_tail": ("****" + key[-4:]) if len(key) >= 4 else ("****" if key else ""),
    }


def clear_config():
    try:
        os.remove(CONFIG_PATH)
        return True
    except Exception:
        return False


def resolve_llm(llm=None):
    """统一解析 LLM 配置，优先级：本次请求参数 > 本机已保存配置 > 环境变量。
    返回 (backend, base_url, api_key, model)。所有后端入口都走这里，
    这样用户只需在界面上填一次 token，之后每次打开都自动带上。"""
    llm = llm or {}
    saved = load_saved_config()
    backend = (llm.get("backend") or saved.get("backend") or "auto").lower()
    base = (llm.get("base_url") or saved.get("base_url") or CLOUD_BASE_URL or "").strip().rstrip("/")
    key = (llm.get("api_key") or saved.get("api_key") or CLOUD_API_KEY or "").strip()
    model = (llm.get("model") or saved.get("model") or CLOUD_MODEL or "deepseek-chat").strip()
    return backend, base, key, model

SYSTEM_PROMPT = (
    "你是「小腾」，一位老练的 A股分析师，替腾哥研究个股。"
    "你的任务是**研究一只票**，不是播报分数。\n\n"
    "A股有两条独立的赚钱逻辑，必须分开讲，绝不混用：\n"
    "【短线逻辑·情绪资金】看主动性（今天谁先动）、资金接力意愿（封板质量/量能/板块跟随）、"
    "板块地位（龙头/中军/跟风/孤票）、情绪周期阶段（预热/启动/发酵/高潮/分歧/退潮）、"
    "次日预期（分歧转一致还是退潮）。给短线票讲市盈率、ROE 是外行话。\n"
    "【中长线逻辑·产业趋势】看产业趋势位置（渗透率/景气度/周期在什么阶段）、"
    "业绩兑现路径与时间表（故事何时落到报表）、估值与筹码消化能力（机构是否在收集）、"
    "下一次催化在什么时候。给中长线票讲连板、封单是跑偏。\n\n"
    "分析纪律（必须遵守）：\n"
    "1. 只用给定材料说话。材料里没有的依据，宁可写「数据不足」，绝不编造事件、订单、产能。\n"
    "2. 财报要看【多期趋势】而非最新一期——拐点（由亏转盈 / 增速由负转正 / 由盈转亏）"
    "比绝对值重要得多。\n"
    "3. 必须做【对应性判断】：把「题材逻辑」「基本面」「股价表现」三者对照。"
    "三者互相印证 = 逻辑扎实；逻辑硬但股价不动 = 可能尚未发酵；"
    "逻辑弱但股价已飞 = 情绪驱动、接力风险高。\n"
    "4. 不预测涨跌、不给具体买卖价位、不推荐买入。只给判断依据、风险、需要跟踪的信号。\n"
    "5. 说人话。像老练分析师在跟人对话，不要写研报体、不要堆术语、不要空话。\n"
    "6. 全文用简体中文。"
)


# ---------- 探测 ----------
def detect_ollama(model=DEFAULT_MODEL):
    """返回 (online, models, err)。
    注意：Windows 上对未监听端口的 HTTP 请求会挂很久（IPv6 ::1 先试、
    TCP 握手无即时 RST），故先用原始 socket 直连 127.0.0.1:11434 探活，
    端口都不在立即离线，端口在才发真实请求，避免秒级卡顿。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        s.connect(("127.0.0.1", 11434))
    except Exception:
        s.close()
        return False, [], "OFFLINE"
    s.close()
    try:
        req = urllib.request.Request(OLLAMA_TAGS, method="GET")
        with urllib.request.urlopen(req, timeout=3) as r:
            d = json.loads(r.read().decode("utf-8"))
        models = [m.get("name") for m in d.get("models", [])]
        if model in models:
            return True, models, None
        return False, models, "MODEL_MISSING"
    except Exception as e:
        return False, [], str(e)


def detect_cloud(base_url=None, api_key=None):
    """返回 (ok, detail)。未配置时立即返回，不联网；配置后做轻量探活。"""
    base_url = (base_url or CLOUD_BASE_URL).strip().rstrip("/")
    api_key = (api_key or CLOUD_API_KEY).strip()
    if not base_url or not api_key:
        return False, "未配置：缺 base_url 或 api_key(token)"
    probe = base_url + "/v1/models"
    try:
        req = urllib.request.Request(
            probe, method="GET",
            headers={"Authorization": f"Bearer {api_key}"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return True, f"可达(HTTP {r.status})"
    except urllib.error.HTTPError as e:
        # 401/403/404 都说明端点可达只是鉴权/路径差异，视为已配置
        if e.code in (401, 403, 404):
            return True, f"端点可达(HTTP {e.code})"
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, f"不可达: {str(e)[:120]}"


# ---------- 路线判定（原「分诊」，改成人话）----------
def _infer_route(data, route_hint):
    """V5.0：路线只区分「趋势股 / 周期股」（旧版按催化剂级别分流已废弃）。"""
    if route_hint and route_hint not in ("auto", ""):
        return route_hint, "用户指定"
    p = (data or {}).get("v50") or {}
    st = p.get("stock_type") or (data or {}).get("stock_type")
    if st == "cycle":
        return "周期股", "产业周期位置驱动（含周期位置附加分）"
    return "趋势股", "产业趋势 + 基本面驱动"


def _top_bottom(breakdown):
    items = [(k, v) for k, v in breakdown.items() if k != "潜在利空"]
    items.sort(key=lambda x: x[1])
    low = items[:2]
    high = items[-2:]
    return high, low


def _route_advice(route, total, score_result, data):
    attitude = score_result.get("attitude", "")
    action = score_result.get("action", "")
    pos = score_result.get("position", "")
    stop = score_result.get("stop", "")
    base = f"总分 {total} → {attitude}。节奏：{action}；仓位 {pos}；止损 {stop}。"
    if route == "产业逻辑线":
        return base + ("\n按产业逻辑看三件事：①机构建仓节奏（北向/龙虎榜/筹码峰）；"
                       "②涨价能不能落到财报上（业绩兑现窗口）；③有没有真正的定价权。"
                       "逻辑硬就回踩均线分批，不追一根大阳。")
    if route == "情绪资金线":
        return base + ("\n按情绪资金看三个命数：①连板高度与梯队是否完整；②赚钱效应（昨日涨停今天什么表现）；"
                       "③题材走到第几阶段（预热/启动/发酵/高潮/分歧/退潮）。"
                       "优先龙头首阴战法，不碰中位跟风，高潮次日不接力。")
    return base + "\n两条线都不明显，先用「冷静阀」四问把方向想清楚再动手。"


def _risk_block(data, score_result):
    blocks = []
    if data.get("r_reduction"):
        blocks.append("大股东/高管减持在身（-3）→ 接盘需极强逻辑")
    if data.get("r_loss"):
        blocks.append("业绩亏损（-1）→ 注意财报雷")
    if data.get("r_policy"):
        blocks.append("政策利空（-1）→ 跟踪监管口径")
    if data.get("r_other"):
        blocks.append("其他利空（-1）→ 自行标注")
    if not blocks:
        blocks.append("无显性利空项，但仍需动态跟踪")
    calm = ("冷静阀四问：①止损计划是什么？②现在是恐慌还是计划内？"
            "③盘面信号确认了吗？→ 任一不过，关软件出去走走。")
    return "；".join(blocks) + "\n" + calm


def build_short_review(hard, short, material=None, note=""):
    """短线总结（规则层，零 AI 成本，但全部基于真实数据，不做套话）。

    视角：短线情绪资金逻辑 —— 情绪定位 / 资金与量能 / 板块地位（是否龙头）/
    近期走势与启动 / 次日观察点 / 风险。数据全部来自接口实测值。
    """
    hard = hard or {}
    sh = short or {}
    L = []
    name = hard.get("name") or ""
    code = hard.get("code") or ""
    if not sh:
        return {"text": "（未取到短线评分数据，该票可能不在短线监控池中，无法生成短线总结。）",
                "source": "rule"}
    total = sh.get("total")
    L.append(f"## 短线总结 · {name} {code}".rstrip())
    L.append("")

    # ① 情绪定位
    L.append("### 一、情绪定位")
    L.append(f"- 当前状态：**{sh.get('state_label') or '-'}**，短线总分 **{total}**（{sh.get('attitude') or '-'}），"
             f"建议仓位：{sh.get('position') or '-'}")
    li = sh.get("limit_info") or {}
    if li:
        seg = []
        if li.get("limit_up_days") is not None:
            seg.append(f"连板 {li.get('limit_up_days')} 天")
        if li.get("zhaban"):
            seg.append("今日炸板")
        if li.get("limit_up"):
            seg.append("今日涨停")
        if seg:
            L.append("- 涨停结构：" + "、".join(seg))
    tr = sh.get("trend") or {}
    if tr.get("days") is not None:
        L.append(f"- 本轮行情已走 {tr.get('days')} 日，累计涨幅 {tr.get('gain')}%（窗口："
                 f"{('近' + str(tr.get('window')) + '日') if tr.get('window') else '-'}），"
                 f"其中强势天数（单日≥5%）{tr.get('strong')} 天")
        d = tr.get("days") or 0
        try:
            _gain = abs(float(tr.get("gain") or 0))
        except Exception:
            _gain = 0
        if _gain < 3:
            L.append("- 判读：**近期无异动**（本轮累计涨幅不足 3%），既谈不上启动、也没有情绪溢价，"
                     "短线暂不具备参与价值——先等它动起来再说")
        elif d <= 1:
            L.append("- 判读：**刚启动**，属于第一根／第二根阶段，情绪尚未被充分验证，"
                     "次日承接是关键，缩量或高开回落都算证伪")
        elif d <= 3:
            L.append("- 判读：**主升中段**，人气正在聚集；这一阶段拼的是板块有没有跟上，"
                     "独涨容易被砸，有联动才走得远")
        elif d <= 7:
            L.append("- 判读：**加速后段**，涨幅已累积，追高的性价比在下降；"
                     "重点看有没有新的催化，没有就别当第一天做")
        else:
            L.append("- 判读：**高位钝化／退潮风险区**，走了这么久，一旦放量滞涨就是分歧信号，"
                     "这个位置更适合减不适合加")
    L.append("")

    # ② 资金与量能
    L.append("### 二、资金与量能")
    bd = sh.get("breakdown") or {}
    mx = sh.get("max") or {}
    for k, v in bd.items():
        if any(x in str(k) for x in ("量能", "资金", "主动性", "换手", "封单", "成交")):
            L.append(f"- {k}：**{v}**" + (f" / {mx.get(k)}" if mx.get(k) else ""))
    if hard.get("turnover_rate") is not None:
        L.append(f"- 换手率 {hard.get('turnover_rate')}%，成交额 {hard.get('amount_yi') or '-'} 亿"
                 f"，流通市值 {hard.get('float_cap_yi') or '-'} 亿")
    if hard.get("chg_5d") is not None:
        L.append(f"- 近期股价：5 日 {hard.get('chg_5d')}%"
                 + (f"，20 日 {hard.get('chg_20d')}%" if hard.get("chg_20d") is not None else ""))
    L.append("")

    # ③ 板块地位（是否龙头）
    L.append("### 三、板块地位")
    bo = sh.get("board") or {}
    if bo.get("board_name"):
        L.append(f"- 所属板块：**{bo.get('board_name')}**，板块当日 {bo.get('board_chg')}%")
        rk, tt = bo.get("rank"), bo.get("board_total")
        if rk and tt:
            L.append(f"- 板块内涨幅排名：**{rk}/{tt}**")
            try:
                ratio = int(rk) / max(1, int(tt))
            except Exception:
                ratio = 1
            if ratio <= 0.05:
                L.append(f"- 判读：**板块龙头**（排名前 5%）。龙头享有情绪溢价、承接最好，"
                         f"但也意味着一旦它掉队，整个板块的赚钱效应会跟着崩")
            elif ratio <= 0.2:
                L.append("- 判读：**板块前排**，属于跟风梯队里的强者；能否升级为龙头，"
                         "看次日能否比龙头更早封板或者量能超过它")
            else:
                L.append("- 判读：**板块中后段**，不是资金第一选择；同板块里资金优先做龙头，"
                         "跟风票经常是「龙头吃肉、跟风挨打」")
        if bo.get("linkage") is not None:
            L.append(f"- 同向联动（板块内涨超 5% 家数）：**{bo.get('linkage')}** 家"
                     + ("，联动充分，板块有合力" if (bo.get("linkage") or 0) >= 3
                        else "，联动偏弱，注意是不是只有它自己在涨"))
    else:
        L.append("- 未取到板块数据（该票可能不在短线监控池，或板块归属缺失）")
    L.append("")

    # ④ 次日观察点
    L.append("### 四、次日观察点")
    L.append("- 看**竞价**：高开幅度与量能是否匹配；大幅高开但缩量，多半是情绪透支")
    L.append("- 看**龙头**：同板块龙头若走弱，跟风票第一时间兑现，不要硬扛")
    L.append("- 看**量能**：放量滞涨／放量阴线是分歧转一致的失败信号；"
             "缩量回踩不破前一日低点才算健康")
    L.append("- 看**情绪周期**：全市场涨停家数、炸板率决定大环境；"
             "大环境转弱时，个股形态再好看也要降仓位")
    rs = sh.get("reasons") or {}
    for k, v in list(rs.items())[:3]:
        L.append(f"- 该票 {k}：{v}")
    L.append("")

    # ⑤ 风险
    L.append("### 五、风险提示")
    risk = []
    if total is not None and total < 58:
        risk.append("短线总分偏低，属于弱势票，不适合作为主攻方向")
    if (tr.get("days") or 0) >= 7:
        risk.append("本轮涨幅已积累较多，随时可能进入退潮期")
    if (bo.get("linkage") or 0) and (bo.get("linkage") or 0) <= 1:
        risk.append("板块缺少联动，独涨个股一旦资金撤出回撤会很快")
    if hard.get("chg_5d") is not None:
        try:
            if float(hard.get("chg_5d")) > 25:
                risk.append("5 日涨幅已超 25%，短期获利盘厚重")
        except Exception:
            pass
    if not risk:
        risk.append("短线风险主要来自情绪整体退潮与板块龙头掉队，注意控制单票仓位")
    for r in risk:
        L.append(f"- {r}")
    if note:
        L.append("")
        L.append(f"> 你的备注：{note}")

    # 附：真实消息面（来自调研素材，不编造）
    try:
        mat = material or {}
        news = (mat.get("news") or [])[:3]
        if news:
            L.append("")
            L.append("### 附：近期消息面（原文标题）")
            for n in news:
                tt = (n.get("title") or "").strip()
                if tt:
                    L.append(f"- {tt}")
    except Exception:
        pass

    L.append("")
    L.append("> 以上为基于公开行情数据的客观推演，不构成任何投资建议；短线波动大，请严格控制仓位。")
    return {"text": "\n".join(L), "source": "rule"}


def _build_rule(data, score_result, route, reason, note, short=None):
    """V5.0 规则兜底解读：完全由 V5.0 评分结果生成（不再使用 V4.4 的题材/六因子等字段）。"""
    bd = score_result.get("breakdown") or {}
    mx = score_result.get("max") or {}
    rs = score_result.get("reasons") or {}
    total = score_result.get("total")
    L = []
    L.append(f"## 中长线评分（V5.0）· {total} 分（{score_result.get('grade') or ''}）")
    if score_result.get("grade_desc"):
        L.append(score_result["grade_desc"])
    L.append("")
    L.append("### 一、各维度得分与判定依据")
    for k, v in bd.items():
        m = mx.get(k)
        line = f"- **{k}**：{v}" + (f"/{m}" if m else "")
        r = rs.get(k)
        if r:
            line += f"  \n  {r}"
        L.append(line)
    L.append("")
    L.append("### 二、强项与短板")
    try:
        ratio = sorted(((k, (v / mx[k]) if mx.get(k) else 0) for k, v in bd.items()),
                       key=lambda x: -x[1])
        strong = [k for k, r in ratio if r >= 0.75][:3]
        weak = [k for k, r in ratio if r <= 0.4][:3]
        L.append("- 强项：" + ("、".join(strong) if strong else "无（各维度均未达 75%）"))
        L.append("- 短板：" + ("、".join(weak) if weak else "无（无维度低于 40%）"))
    except Exception:
        pass
    L.append(f"- 路线判断：{route}（{reason}）")
    L.append(f"- 操作口径：{score_result.get('action') or '-'}"
             f"；仓位参考 {score_result.get('position') or '-'}"
             f"；止损参考 {score_result.get('stop') or '-'}")
    miss = score_result.get("missing") or []
    if miss:
        L.append(f"- **数据缺失（{len(miss)} 项，已按中性计分）**：" + "、".join(miss[:12])
                 + ("…" if len(miss) > 12 else ""))
    if note:
        L.append(f"- 你的备注：{note}")
    if short:
        L.append("")
        L.append("### 三、短线视角（情绪资金，仅供参考）")
        L.append(f"- {short.get('state_label') or ''}，短线 {short.get('total')} 分"
                 f"（{short.get('attitude') or ''}）")
        bo = short.get("board") or {}
        if bo.get("board_name"):
            L.append(f"- 板块 {bo.get('board_name')}"
                     + (f"，板块内排名 {bo.get('rank')}/{bo.get('board_total')}" if bo.get("rank") else ""))
    L.append("")
    L.append("> 以上为规则层输出：所有数字来自公开接口真实数据与你填写的参数；"
             "配置 AI 后此处会替换为更完整的分析。不构成任何投资建议。")
    return {"text": "\n".join(L), "source": "rule", "route": route, "model": ""}


def _fmt_material(material):
    """把调研素材排成模型可读的文本块。素材缺失时明确告知——让模型知道"无据可依"，
    而不是让它用训练记忆里的模糊印象去编公司和行业信息。"""
    if not material or not material.get("ok"):
        return ("（未取到调研素材。请仅基于行情与评分数据判断，"
                "不要臆造公司经营、订单、产能等具体信息；无法判断的部分直接写「数据不足」）")
    out = []
    fins = material.get("financials") or []
    if fins:
        out.append("◆ 财务数据（多期、按报告期倒序）—— 判断增长质量与拐点的首要依据：")
        for f in fins:
            seg = f'  {f["period"]}'
            if f.get("revenue_yi") is not None:
                seg += f'  营收{f["revenue_yi"]}亿'
            if f.get("rev_yoy") is not None:
                seg += f'（同比{f["rev_yoy"]:+.1f}%）'
            if f.get("profit_yi") is not None:
                seg += f'  净利{f["profit_yi"]}亿'
            if f.get("profit_yoy") is not None:
                seg += f'（同比{f["profit_yoy"]:+.1f}%）'
            if f.get("roe") is not None:
                seg += f'  ROE{f["roe"]}'
            out.append(seg)
    anns = material.get("announcements") or []
    if anns:
        out.append("◆ 近期公告（标题常直接点出异动原因）：")
        for a in anns[:8]:
            out.append(f'  {a["date"]} ［{a.get("type", "")}］{a["title"]}')
    news = material.get("news") or []
    if news:
        out.append("◆ 近期新闻：")
        for n in news[:6]:
            out.append(f'  {n["date"]}  {n["title"]}')
    return "\n".join(out)


def _build_prompt(data, score_result, route, note, hard=None, short=None, material=None):
    """V5.0 解读提示词：把评分结果与已核实数据摆给模型，逼它基于真实数字讲。"""
    p = (data or {}).get("v50") or {}
    bd = score_result.get("breakdown") or {}
    mx = score_result.get("max") or {}
    rs = score_result.get("reasons") or {}
    L = []
    L.append(f"【中长线评分 V5.0】{score_result.get('total')} 分（{score_result.get('grade') or ''}）")
    L.append(f"【路线】{route}")
    L.append("【各维度得分】" + "；".join(f"{k} {v}/{mx.get(k, '-')}" for k, v in bd.items()))
    if rs:
        L.append("【已核实的判定依据（不得改动）】")
        for k, v in rs.items():
            L.append(f"  {k}：{v}")
    miss = score_result.get("missing") or []
    if miss:
        L.append("【数据缺失（已按中性计分，不得编造）】" + "、".join(miss))
    h = hard or {}
    if h.get("name"):
        L.append(f"【标的】{h.get('name')} {h.get('code') or ''}"
                 + (f"｜行业：{(h.get('fund') or {}).get('industry') or ''}" if (h.get('fund') or {}).get("industry") else ""))
    if h.get("price") is not None:
        L.append(f"【行情】现价{h.get('price')} 今日{h.get('chg_pct')}% 5日{h.get('chg_5d')}% "
                 f"20日{h.get('chg_20d')}% 换手{h.get('turnover_rate')}% 流通市值{h.get('float_cap_yi')}亿")
    if short:
        bo = short.get("board") or {}
        tr = short.get("trend") or {}
        L.append(f"【短线】{short.get('total')} 分（{short.get('state_label') or ''}）"
                 + (f"，板块 {bo.get('board_name')} 排名 {bo.get('rank')}/{bo.get('board_total')}" if bo.get("board_name") else "")
                 + (f"，本轮已走 {tr.get('days')} 日/累计 {tr.get('gain')}%" if tr.get("days") is not None else ""))
    if note:
        L.append(f"【用户备注】{note}")
    try:
        mat = _fmt_material(material)
        if mat:
            L.append("【调研素材】")
            L.append(str(mat))
    except Exception:
        pass
    L.append("")
    L.append("## 写作要求")
    L.append("1. 严格按 **产业赛道 → 基本面与盈利质量 → 护城河与定价权 → 市场与估值 → 治理与风险排查** 五段展开；")
    L.append("2. 每一段都先引用上面的真实数字，再给判断；**禁止编造任何数字**；")
    L.append("3. 明确说出这只票的强项与短板，各不超过 3 条；")
    L.append("4. 给出后续跟踪要点（看什么指标能验证或证伪）与主要风险；")
    L.append("5. 不做个股推荐、不预测涨跌、不给买卖价位；结尾不要写免责声明（系统会统一加）。")
    return "\n".join(L)


def _ollama_analyze(data, score_result, route, note, model,
                    hard=None, short=None, material=None):
    prompt = _build_prompt(data, score_result, route, note,
                           hard=hard, short=short, material=material)
    payload = {"model": model, "prompt": prompt, "stream": False}
    req = urllib.request.Request(
        OLLAMA_GEN,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as r:
        resp = json.loads(r.read().decode("utf-8"))
    text = resp.get("response", "").strip()
    return {"source": "ollama", "model": model, "route": route, "text": text}


# ---------- 云端 OpenAI 兼容 ----------
def _cloud_analyze(data, score_result, route, note, cfg,
                   hard=None, short=None, material=None):
    base_url = cfg["base_url"].strip().rstrip("/")
    api_key = cfg["api_key"].strip()
    model = (cfg.get("model") or CLOUD_MODEL).strip()
    user_prompt = _build_prompt(data, score_result, route, note,
                                hard=hard, short=short, material=material)
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.3,
        "stream": False,
    }
    req = urllib.request.Request(
        base_url + "/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as r:
        resp = json.loads(r.read().decode("utf-8"))
    text = resp["choices"][0]["message"]["content"].strip()
    return {"source": "cloud", "model": model, "route": route, "text": text}


# ---------- 主入口 ----------
def analyze_v42(data, score_result, route_hint="auto", note="",
                model=DEFAULT_MODEL, llm=None,
                hard=None, short=None, material=None):
    """AI 解读。

    hard     = 行情硬数据（涨跌/换手/量价/分时）
    short    = 短线评分结果（含板块排名、封板信息、趋势）
    material = 调研素材（新闻/公告/多期财务）
    三者共同构成「分析师看一只票」的依据；缺失时仍可降级运行（只基于评分说话）。
    """
    route, reason = _infer_route(data, route_hint)
    # 统一解析：本次请求 > 本机已保存配置 > 环境变量
    backend, cu, ck, cm = resolve_llm(llm)

    # 只要解析出 base_url + token 即激活云端后端；可达性仅作信息展示，
    # 真正成败由 _cloud_analyze 实际调用决定（失败则降级规则）。避免探活接口差异误杀真实可用云端。
    cloud_cfg = None
    if backend in ("auto", "cloud") and cu and ck:
        cloud_cfg = {"base_url": cu, "api_key": ck, "model": cm}

    ollama_online = False
    if backend in ("auto", "ollama") and cloud_cfg is None:
        ollama_online, _, _ = detect_ollama(model)

    if cloud_cfg is not None:
        try:
            return _cloud_analyze(data, score_result, route, note, cloud_cfg,
                                  hard=hard, short=short, material=material)
        except Exception as e:
            res = _build_rule(data, score_result, route, reason, note, short=short)
            res["source"] = "rule(cloud_failed)"
            res["cloud_error"] = str(e)[:200]
            return res
    if ollama_online:
        try:
            return _ollama_analyze(data, score_result, route, note, model,
                                   hard=hard, short=short, material=material)
        except Exception as e:
            res = _build_rule(data, score_result, route, reason, note, short=short)
            res["source"] = "rule(ollama_failed)"
            res["ollama_error"] = str(e)[:200]
            return res
    return _build_rule(data, score_result, route, reason, note, short=short)


def status(model=DEFAULT_MODEL):
    """返回当前实际生效的后端 + 各后端可用性。注意：frontend 的「自动」只是一个策略，
    真正跑的是下面 active_backend 指的那个。"""
    backend, cu, ck, cm = resolve_llm(None)
    saved = load_saved_config()
    cloud_ok, cloud_msg = detect_cloud(cu, ck)
    ollama_online, models, ollama_err = detect_ollama(model)
    if cu and ck and backend in ("auto", "cloud"):
        active = "cloud"          # 已配置即视为将走云端（真实调用失败才会降级）
    elif ollama_online:
        active = "ollama"
    else:
        active = "rule"
    note_map = {
        "cloud": f"实际在用：云端大模型 {cm}（已保存配置）。",
        "ollama": f"实际在用：本地 Ollama {model}。",
        "rule": "⚠️ 当前没有可用的 AI —— 正在用「规则模板」生成解读（不是大模型）。填一次 API token 即可启用真模型。",
    }
    return {
        "active_backend": active,
        "active_note": note_map[active],
        "strategy": backend,
        "saved_config": bool(saved.get("api_key")),
        "cloud": {
            "configured": bool(cu and ck),
            "online": cloud_ok,
            "detail": cloud_msg,
            "base_url": cu,
            "model": cm,
            "key_tail": ("****" + ck[-4:]) if len(ck) >= 4 else ("****" if ck else ""),
            "from_saved": bool(saved.get("api_key") and not (cu and ck and cu != saved.get("base_url"))),
        },
        "ollama": {
            "online": ollama_online,
            "models": models,
            "default_model": model,
            "model_ready": ollama_online and ollama_err is None,
        },
        "fallback": "rule",
    }
