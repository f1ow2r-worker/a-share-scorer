# -*- coding: utf-8 -*-
"""AI 问财（对标同花顺问财的轻量版）。

设计要点（2026-09-15 重构，解决「答非所问」）：
  1. 先判话题（只答股票/财经），再判**意图**，最后**按意图取数**——
     问财报只给财报、问评分只给评分、问消息只给消息，不再一套数据糊弄所有问题。
  2. 市场/板块类问题会**按问题关键词去检索全球消息**（而不是固定返回最新 6 条）。
  3. 配了 AI 时，提示词强制「直接回答用户的问题」，数据只作依据，不得答非所问。
  4. 对外暴露 CAPABILITIES（能查什么），前端展示给用户。
"""
import re
import time

# ----------------------------------------------------------------------------
# 一、话题门禁：只答股票/财经
# ----------------------------------------------------------------------------
_FIN_KW = [
    # 市场与行情
    "股票", "个股", "大盘", "指数", "上证", "深证", "创业板", "科创", "北证", "沪深",
    "股价", "行情", "走势", "K线", "均线", "涨", "跌", "涨停", "跌停", "封板", "炸板",
    "成交", "量能", "换手", "量比", "振幅", "波动", "回调", "反弹", "新高", "新低",
    "资金", "主力", "北向", "南向", "龙虎榜", "席位", "流入", "流出", "两融", "融资",
    # 板块与题材
    "板块", "题材", "概念", "龙头", "补涨", "轮动", "主线", "赛道", "产业链",
    # 基本面与估值
    "财报", "业绩", "营收", "利润", "净利", "毛利", "ROE", "现金流", "负债", "报表",
    "估值", "市盈率", "PE", "市净率", "PB", "PEG", "市值", "股息", "分红", "增速",
    # 评分体系（本产品自带）
    "评分", "打分", "多少分", "几分", "中长线", "短线", "量化", "因子", "护城河", "定价权",
    # 事件与规则
    "减持", "增持", "回购", "质押", "商誉", "并购", "重组", "定增", "IPO", "新股", "打新",
    "解禁", "退市", "ST", "利好", "利空", "风险", "持仓", "建仓", "仓位", "止损",
    # 品种与宏观
    "基金", "ETF", "可转债", "债券", "期货", "期权", "黄金", "原油", "汇率", "美元",
    "美股", "港股", "纳斯达克", "道琼斯", "美联储", "加息", "降息", "CPI", "PPI", "PMI",
    "GDP", "关税", "央行", "政策", "注册制", "印花税",
    "A股", "B股", "H股", "财经", "股市", "消息面", "快讯", "隔夜", "全球市场", "盘面",
    "基本面", "盈利能力", "成长性", "前景", "净资产", "研发",
    "产能", "订单", "客户", "亏损", "盈利", "龙头股", "概念股", "打板", "接力",
    "情绪", "分歧", "退潮", "冰点", "溢价", "怎么样", "要不要", "值不值得",
]
# 明确的非财经话题（命中即拒，避免误答）
_OFF_TOPIC = [
    "写代码", "写作文", "翻译", "讲笑话", "写诗", "情书", "菜谱", "做饭", "游戏攻略",
    "旅游攻略", "看病", "症状", "吃药", "法律咨询", "论文", "作业", "算数学", "编故事",
    "朋友圈", "剧本", "起名", "减肥", "健身", "星座", "电影推荐", "歌曲",
]

REFUSE = ("抱歉，我只回答股票与财经相关的问题 🙂\n"
          "你可以这样问我：\n"
          "· 贵州茅台现在多少钱？最近 5 天走势如何？\n"
          "· 宁德时代的中长线评分是多少，各维度为什么是这个分？\n"
          "· 比亚迪最新的财报数据怎么样？ROE 和毛利率是多少？\n"
          "· 中际旭创有什么最新公告和消息？\n"
          "· 最近有哪些影响 A 股的全球消息？\n"
          "· 固态电池板块现在处于什么阶段？")

_STOCK_CODE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_ST_PREFIX = re.compile(r"(?<![a-zA-Z0-9])(sh|sz|bj)(\d{6})(?!\d)", re.I)


def is_finance(text):
    """判断问题是否属于股票/财经范畴。"""
    t = (text or "").strip()
    if len(t) < 2:
        return False
    if any(w in t for w in _OFF_TOPIC):
        return False
    if _STOCK_CODE.search(t) or _ST_PREFIX.search(t):
        return True
    if any(k in t for k in _FIN_KW):
        return True
    try:
        if _find_stock(t):
            return True
    except Exception:
        pass
    return False


# ----------------------------------------------------------------------------
# 二、从问句里识别股票
# ----------------------------------------------------------------------------
_GENERIC_WORDS = {
    "全球", "今天", "明天", "昨天", "现在", "最近", "中国", "美国", "日本", "韩国", "欧洲",
    "国际", "国内", "市场", "板块", "行业", "股市", "大盘", "指数", "什么", "怎么", "为什么",
    "哪里", "哪个", "多少", "帮我", "请问", "一下", "可以", "能不能", "要不要", "值得",
    "分析", "点评", "介绍", "对比", "我们", "你们", "他们", "情况", "问题", "消息",
}
_QWORDS = ["的走势", "走势", "怎么样", "怎样", "如何", "好不好", "多少分", "评分是多少",
           "评分多少", "多少", "评分", "分析一下", "分析", "点评", "看看", "查一下", "查查",
           "介绍一下", "介绍", "帮我", "请问", "什么样", "情况", "基本面", "前景", "消息面",
           "消息", "新闻", "公告", "财报", "业绩", "值得", "能不能", "要不要", "可以吗",
           "吗", "呢", "一下", "最近", "现在", "今天", "我", "的"]
# 宏观/行业概念词：识别个股前先剥离，避免"美联储"被模糊匹配成"美联新材"、
# "算力板块"被匹配成"国证算力"这类答非所问（2026-09-15 实测踩坑）
_BLOCK_WORDS = [
    "美联储", "美联", "央行", "大盘", "指数", "股市", "A股", "B股", "H股", "美股", "港股",
    "纳斯达克", "道琼斯", "全球", "隔夜", "宏观", "关税", "降息", "加息", "加息", "汇率",
    "北向", "外资", "CPI", "PPI", "PMI", "GDP", "非农", "失业率", "通胀",
    "半导体", "芯片", "人工智能", "算力", "新能源", "光伏", "锂电", "机器人", "军工",
    "医药", "消费", "地产", "银行", "有色", "煤炭", "石油", "黄金", "稀土", "证券",
    "保险", "白酒", "汽车", "电力", "化工", "钢铁", "建材", "机械", "农业", "旅游",
]


def _find_stock(text):
    """从问句里识别股票：6位代码 → 带前缀代码 → 剥掉问句修饰语后匹配名称（含前缀兜底）。"""
    t = (text or "").strip()
    m = _ST_PREFIX.search(t)
    if m:
        return autoscore_search(m.group(2))
    m = _STOCK_CODE.search(t)
    if m:
        return autoscore_search(m.group(1))
    cleaned = t
    for w in _QWORDS + _BLOCK_WORDS + ["板块", "题材", "概念", "产业链", "赛道", "行业"]:
        cleaned = cleaned.replace(w, " ")
    cands = []
    for seg in re.split(r"[\s,，。！!、；;：:？?]+", cleaned):
        seg = seg.strip()
        if len(seg) < 2 or seg in _GENERIC_WORDS:
            continue
        cands.append(seg)
        if len(seg) > 2:
            for L in (4, 3, 2):
                if len(seg) > L:
                    part = seg[:L]
                    if part not in _GENERIC_WORDS:
                        cands.append(part)
    seen = set()
    for c in cands:
        if c in seen:
            continue
        seen.add(c)
        hit = autoscore_search(c)
        if not hit:
            continue
        nm = (hit or {}).get("name") or ""
        # 名称核对：避免"全球"命中"全球芯片LOF"这类误判
        if nm and (c == nm or c in nm or nm in c):
            return hit
    return None


def autoscore_search(q):
    try:
        import autoscore
        hits = autoscore.search_stock((q or "").strip(), limit=1)
        return hits[0] if hits else None
    except Exception:
        return None


# ----------------------------------------------------------------------------
# 三、意图分类（重构核心：按问题类型取数，不再一套数据糊弄所有问题）
# ----------------------------------------------------------------------------
_INTENT_KW = [
    ("finance", ["财报", "财务", "业绩", "营收", "收入", "净利", "净利润", "利润", "毛利", "ROE",
                 "roe", "现金流", "负债", "资产负债", "分红", "股息", "派息", "估值", "市盈率",
                 "PE", "PB", "PEG", "净利率", "三季报", "中报", "年报", "季报", "报表",
                 "赚钱", "盈利能力", "毛利率"]),
    ("score", ["评分", "打分", "多少分", "几分", "得分", "中长线", "短线", "量化", "因子",
               "护城河", "定价权", "维度", "扣分", "加分", "档位"]),
    ("news", ["公告", "新闻", "消息", "利好", "利空", "催化", "事件", "重组", "并购", "减持",
              "增持", "回购", "订单", "中标", "签约", "合作", "定增", "解禁", "监管", "问询"]),
    ("quote", ["走势", "涨", "跌", "价格", "现价", "股价", "多少钱", "表现", "K线", "均线",
               "换手", "成交", "量能", "能不能买", "要不要买", "怎么样", "如何", "回调", "新高",
               "新低", "振幅", "波动", "支撑", "压力"]),
]
_SECTOR_KW = ["板块", "题材", "概念", "产业链", "赛道", "龙头", "轮动", "主线", "方向",
              "哪个行业", "哪些股", "什么阶段", "发酵", "情绪"]
_MARKET_KW = ["大盘", "指数", "上证", "深证", "创业板", "科创", "美股", "港股", "纳斯达克",
              "道琼斯", "美联储", "加息", "降息", "央行", "CPI", "PPI", "PMI", "GDP", "关税",
              "全球", "隔夜", "宏观", "汇率", "美元", "人民币", "外资", "北向", "政策", "局势"]
_KNOW_KW = ["什么是", "什么叫", "怎么理解", "如何理解", "解释", "什么意思", "啥意思", "区别",
            "教我", "请教", "入门", "怎么算", "定义"]


def classify(text, st=None):
    """返回 (intent, topic)。"""
    t = (text or "").strip()
    if st:
        for name, kws in _INTENT_KW:
            if any(k in t for k in kws):
                return name, None
        return "general", None
    if any(k in t for k in _KNOW_KW):
        return "knowledge", None
    if any(k in t for k in _SECTOR_KW):
        return "sector", _sector_topic(t)
    if any(k in t for k in _MARKET_KW):
        return "market", _market_topic(t)
    return "general", _market_topic(t)


def _sector_topic(t):
    """从板块类问题里提取板块/概念名（去掉问句修饰）。"""
    c = t
    for w in _QWORDS:
        c = c.replace(w, " ")
    for w in ["板块", "题材", "概念", "产业链", "赛道", "现在", "处于", "什么", "阶段", "的",
              "如何", "怎么", "看看", "分析", "哪些", "哪个", "股票", "个股"]:
        c = c.replace(w, " ")
    for seg in re.split(r"[\s,，。！!、；;：:？?]+", c):
        seg = seg.strip()
        if 2 <= len(seg) <= 8:
            return seg
    return ""


def _market_topic(t):
    """提取用于检索消息的主题词：**具体概念/行业优先，泛词最后兜底**。

    否则「半导体有什么全球消息」会取到「全球」这种泛词，检索不到内容、
    退化成"最新 8 条"，又成了答非所问（2026-09-15 实测踩坑）。
    """
    _INDUSTRY = ["半导体", "芯片", "人工智能", "算力", "新能源", "光伏", "锂电", "机器人",
                 "军工", "医药", "消费电子", "消费", "地产", "银行", "有色", "煤炭", "石油",
                 "黄金", "稀土", "固态电池", "储能", "白酒", "汽车", "电力", "化工", "钢铁"]
    _MACRO = ["美联储", "央行", "CPI", "PPI", "PMI", "GDP", "关税", "降息", "加息", "汇率",
              "非农", "失业率", "通胀", "纳斯达克", "道琼斯", "美股", "港股", "大盘", "指数",
              "上证", "深证", "创业板", "科创", "北向", "外资", "人民币"]
    _GENERIC = ["全球", "隔夜", "宏观", "政策", "局势", "美元"]
    for group in (_INDUSTRY, _MACRO, _GENERIC):
        for k in group:
            if k in t:
                return k
    return ""


# ----------------------------------------------------------------------------
# 四、能力清单（列给用户看：我能查什么）
# ----------------------------------------------------------------------------
CAPABILITIES = [
    {
        "icon": "📈", "title": "个股行情",
        "desc": "实时价格与近期走势（数据来自东财/新浪公开行情接口）",
        "items": ["现价、今日涨跌幅", "近 5 日 / 20 日累计涨跌", "换手率、成交额、流通市值",
                  "本轮上涨天数与累计涨幅"],
        "examples": ["贵州茅台现在多少钱", "宁德时代最近5天表现怎么样"],
    },
    {
        "icon": "🎯", "title": "三套评分（本产品特色）",
        "desc": "中长线 V5.0 / 短线 V1.4 / 量化 Q1.0，含每个维度的得分与判定依据",
        "items": ["中长线 V5.0：产业趋势、竞争格局、盈利能力、业绩成长、现金流、财务安全、"
                  "护城河与定价权、机构认可度、估值、流动性、治理风险",
                  "短线 V1.4：主动性、资金强度、持续性、稳固度、板块内排名、量能",
                  "量化 Q1.0：价值、质量、动量、低波动（全市场横截面排名）"],
        "examples": ["宁德时代的中长线评分是多少，为什么", "贵州茅台短线现在是启动还是退潮"],
    },
    {
        "icon": "📊", "title": "财报与财务指标",
        "desc": "近 5 年年报 + 最近几期季报（数据来自东财财报接口）",
        "items": ["营收、净利润及同比增速", "ROE（近5年）、毛利率、净利率",
                  "经营现金流 / 净利润、股息率", "最近几期季报明细"],
        "examples": ["比亚迪最新的财报数据怎么样", "贵州茅台的ROE和毛利率是多少",
                     "宁德时代的现金流健康吗"],
    },
    {
        "icon": "📰", "title": "公司新闻与公告",
        "desc": "个股相关快讯与交易所公告",
        "items": ["近期新闻标题与要点", "公告列表（减持/增持/重组/订单/业绩预告等）"],
        "examples": ["中际旭创有什么最新公告", "宁德时代最近有什么消息"],
    },
    {
        "icon": "🌍", "title": "全球市场消息",
        "desc": "每小时自动采集的全球财经快讯（新浪7×24 + 东财7×24，已按相关性过滤）",
        "items": ["按主题检索：美联储/央行、美股港股、宏观数据、大宗商品、科技产业",
                  "消息底部还会标注强相关的 A 股概念股"],
        "examples": ["最近有哪些影响A股的全球消息", "美联储最近的动向",
                     "关于半导体有什么全球消息"],
    },
    {
        "icon": "🧩", "title": "板块与题材",
        "desc": "结合全球消息与个股数据看板块景气",
        "items": ["板块相关最新消息", "该题材的强相关概念股", "板块内个股的位置（龙头/跟风）"],
        "examples": ["固态电池板块现在处于什么阶段", "算力板块有什么消息"],
    },
    {
        "icon": "📚", "title": "财经概念解释",
        "desc": "财经名词与方法的通俗解释（需在「AI 设置」里配置 AI 后端）",
        "items": ["什么是 PEG / ROE / PMI、护城河怎么看", "打板、接力、退潮这些短线术语"],
        "examples": ["什么是PEG估值", "退潮是什么意思"],
    },
]


def capabilities():
    """返回能力清单（前端展示「我能查什么」）。"""
    return {"ok": True, "groups": CAPABILITIES,
            "note": "所有数据来自公开接口，仅供信息参考，不构成投资建议。"}


# ----------------------------------------------------------------------------
# 五、取数：按意图按需抓（省时间，也避免给用户无关数据）
# ----------------------------------------------------------------------------
def _market_news(limit=8, kw=None):
    """取全球消息；给了 kw 就按关键词检索（这才是「针对性」的关键）。"""
    try:
        import news
        d = news.list_news(limit=300)
        rows = []
        for _c, arr in (d.get("items") or {}).items():
            for x in arr:
                rows.append(x)
        rows.sort(key=lambda x: _ts_str(x.get("ts")), reverse=True)   # 统一按字符串时间倒序
        if kw:
            kws = [kw] if isinstance(kw, str) else list(kw)
            hit = [x for x in rows
                   if any(k and k in ((x.get("title") or "") + (x.get("content") or "")) for k in kws)]
            if hit:
                return hit[:limit], True
        return rows[:limit], False
    except Exception:
        return [], False


def _ts_str(ts):
    """把消息时间统一成 MM-DD HH:MM。兼容时间戳（数字）与字符串两种格式。"""
    try:
        if isinstance(ts, (int, float)) and ts > 0:
            return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))
        if isinstance(ts, str) and ts.strip():
            s2 = ts.strip().replace("T", " ")
            if len(s2) >= 16:
                return s2[5:16]           # '2026-09-15 15:18:06' -> '09-15 15:18'
            return s2[:16]
    except Exception:
        pass
    return ""


def _fmt_news(rows):
    out = []
    for x in rows:
        tm = _ts_str(x.get("ts"))
        cat = x.get("category") or "综合"
        out.append("· [%s]%s %s" % (cat, (" " + tm) if tm else "", (x.get("title") or "").strip()[:70]))
    return "\n".join(out)


def quant_score(code6):
    import quant
    return quant.quant_score(code6) or {}


def _stock_facts(st, need):
    """按 need 组装该股的真实数据；返回 (body文本, 明细dict, 名称)。"""
    import autoscore
    code = st["code"]
    code6 = code[-6:]
    hard = {}
    detail = {}
    facts = []

    if need & {"quote", "score", "general"}:
        try:
            hard = autoscore.fetch_stock_data(code) or {}
        except Exception:
            hard = {}
    name = hard.get("name") or st.get("name") or code6

    if "quote" in need and hard:
        detail["quote"] = hard
        # 字段名以 fetch_stock_data 实际返回为准：latest_price / change_pct / avg_turn_yi
        px = hard.get("latest_price")
        if px is None:
            px = hard.get("price")
        cp = hard.get("change_pct")
        if cp is None:
            cp = hard.get("chg_pct")
        body = ("【行情】%s %s：现价 %s，今日 %s%%，5日 %s%%，20日 %s%%，换手 %s%%，流通市值 %s 亿"
                % (name, code, px, cp, hard.get('chg_5d'),
                   hard.get('chg_20d'), hard.get('turnover_rate'), hard.get('float_cap_yi')))
        amt = hard.get("avg_turn_yi") or hard.get("amount_yi")
        if amt:
            body += "，成交额 %s 亿" % amt
        if hard.get("day_low") and hard.get("day_high"):
            body += "，今日区间 %s~%s" % (hard.get("day_low"), hard.get("day_high"))
        if hard.get("pe_ttm"):
            body += "，PE(TTM) %s" % hard.get("pe_ttm")
        if hard.get("recent_low_20d") and hard.get("recent_high_20d"):
            body += "，近20日区间 %s~%s" % (hard.get("recent_low_20d"), hard.get("recent_high_20d"))
        facts.append(body)

    if "score" in need or "general" in need:
        try:
            q = quant_score(code6)
            if q.get("ok"):
                detail["quant"] = q
                facts.append("【量化分 Q1.0】%s/100（%s），行业 %s"
                             % (q.get('total'), q.get('grade'), q.get('industry')))
        except Exception:
            pass
        try:
            sh = autoscore.short_for(code, hard)
            if sh:
                detail["short"] = sh
                bo = sh.get("board") or {}
                tr = sh.get("trend") or {}
                seg = "【短线 V1.4】%s 分（%s），板块 %s" % (
                    sh.get('total'), sh.get('state_label'), bo.get('board_name') or '-')
                if bo.get("rank"):
                    seg += "，板块内排名 %s/%s" % (bo.get('rank'), bo.get('board_total'))
                if tr.get("days") is not None:
                    seg += "，本轮已走 %s 日/累计 %s%%" % (tr.get('days'), tr.get('gain'))
                facts.append(seg)
        except Exception:
            pass

    if "score" in need:
        try:
            import scorer_v50
            import research
            am = research.fetch_annual_metrics(code6) or {}
            v50 = {"roe5": am.get("roe5"), "gross3": am.get("gross3"), "net3": am.get("net3")}
            v50 = dict((k, v) for k, v in v50.items() if v is not None)
            if v50:
                r = scorer_v50.score_v50({"v50": v50})
                detail["v50"] = r
                bd = "，".join("%s %s" % (k, v) for k, v in list(r.get("breakdown", {}).items())[:6])
                facts.append("【中长线 V5.0（部分参数由真实财务代入）】%s 分（%s）；维度得分：%s"
                             % (r.get('total'), r.get('grade'), bd))
                if r.get("missing"):
                    facts.append("（注：%d 项参数缺失、按中性计，完整评分请在「中长线评分」页操作）"
                                 % len(r.get('missing')))
        except Exception:
            pass

    if "finance" in need:
        try:
            import research
            am = research.fetch_annual_metrics(code6) or {}
            detail["annual"] = am
            seg = []
            if am.get("roe5") is not None:
                seg.append("近5年平均ROE %s%%" % am['roe5'])
            if am.get("gross3") is not None:
                seg.append("近3年平均毛利率 %s%%" % am['gross3'])
            if am.get("net3") is not None:
                seg.append("近3年平均净利率 %s%%" % am['net3'])
            if am.get("rev_cagr3") is not None:
                seg.append("营收3年CAGR %s%%" % am['rev_cagr3'])
            if am.get("profit_cagr3") is not None:
                seg.append("净利3年CAGR %s%%" % am['profit_cagr3'])
            if am.get("ocf_ratio") is not None:
                seg.append("经营现金流/净利润 %s" % am['ocf_ratio'])
            if am.get("dividend_yield") is not None:
                seg.append("股息率 %s%%" % am['dividend_yield'])
            if am.get("industry"):
                seg.append("所属行业 %s" % am['industry'])
            if seg:
                facts.append("【财务指标（近5年年报口径）】" + "；".join(seg))
        except Exception:
            pass
        try:
            import research
            f = research.fetch_financials(code6, periods=4) or {}
            pers = f.get("periods") or []
            if pers:
                detail["periods"] = pers
                seg = ["%s：营收 %s 亿，净利 %s 亿" % (str(p.get('period'))[:10],
                                                    p.get('revenue_yi'), p.get('profit_yi'))
                       for p in pers[:4]]
                facts.append("【分期业绩】" + "；".join(seg))
        except Exception:
            pass

    if "news" in need:
        try:
            import research
            ns = research.fetch_news(name or code6, limit=6) or []
            if ns:
                detail["news"] = ns
                facts.append("【近期新闻】" + "；".join(
                    (n.get("title") or "").strip()[:46] for n in ns[:5]))
        except Exception:
            pass
        try:
            import research
            anns = research.fetch_announcements(code6, limit=8) or []
            if anns:
                detail["anns"] = anns
                facts.append("【近期公告】" + "；".join(
                    "%s %s" % (x.get('date'), (x.get('title') or '').strip()[:40]) for x in anns[:5]))
        except Exception:
            pass

    if not facts:
        facts = ["（暂未取到 %s 的公开数据，稍后再试）" % name]
    return "\n".join(facts), detail, name


# ----------------------------------------------------------------------------
# 六、分意图生成回答
# ----------------------------------------------------------------------------
_TASK_HINT = {
    "quote": "用户想了解这只股票最近的走势和价格表现。请围绕行情数据回答：现在处于什么位置、"
             "近期是涨还是跌、量能怎么样、短线节奏如何；不要展开讲财报、估值等用户没问的内容。",
    "score": "用户想了解这只股票的评分及其原因。请逐项解释各维度得分说明了什么，"
             "指出最强的项和最短的板，并说明这个分数意味着什么；不要复述行情数字。",
    "finance": "用户想了解这只股票的财务与业绩。请围绕营收、净利、ROE、毛利率、现金流、"
               "分红等数据讲清楚赚钱能力和变化趋势；不要讲行情走势与短线情绪。",
    "news": "用户想了解这只股票的消息面与公告。请把相关新闻/公告讲清楚（发生了什么、"
            "属于什么性质），并说明对公司的意义；不要罗列行情与财务数字。",
    "general": "请用这些数据直接回答用户的问题，挑与问题最相关的部分讲，不要面面俱到。",
}
_TITLE = {"quote": "%s（%s）的行情与走势", "score": "%s（%s）的评分解读",
          "finance": "%s（%s）的财务与业绩", "news": "%s（%s）的消息面",
          "general": "%s（%s）的情况"}


def _stock_answer(st, intent, llm=None):
    """个股问答：按意图取数 → 生成针对性回答。"""
    need = {"quote": {"quote"}, "score": {"score"}, "finance": {"finance"},
            "news": {"news"}, "general": {"quote", "score", "finance", "news"}}[intent]
    facts, _detail, name = _stock_facts(st, need)
    code = st["code"]
    q = st.get("question") or ""
    tail = "\n\n（数据来自公开行情/财报接口，仅供信息参考，不构成投资建议）"
    ans = "**%s**\n\n%s%s" % (_TITLE[intent] % (name, code), facts, tail)

    ai = _ask_ai(
        "用户的问题：%s\n\n"
        "【回答要求】%s\n"
        "直接回答用户的问题，不要写「根据提供的资料」这类套话，不要罗列与问题无关的数据；"
        "下面的数据是你唯一可用的信息，不得编造任何数字；口语化中文，250 字以内；"
        "不要加免责声明（系统会统一加）。\n\n"
        "【可用数据】\n%s" % (q, _TASK_HINT[intent], facts),
        llm)
    if ai:
        ans = ai + tail
    return ans, {"intent": intent, "name": name, "code": code}


def _market_answer(text, intent, topic, llm=None):
    """市场 / 板块 / 概念知识类问答（按关键词检索消息，针对性回答）。"""
    tails = {"market": "\n\n（信息来源为公开财经快讯，仅供信息参考，不构成投资建议）",
             "sector": "\n\n（数据来自公开快讯与行情接口，仅供信息参考，不构成投资建议）",
             "general": "\n\n（信息来源为公开财经快讯，仅供信息参考，不构成投资建议）",
             "knowledge": "\n\n（以上为公开财经知识科普，仅供信息参考，不构成投资建议）"}

    if intent == "knowledge":
        ai = _ask_ai(
            "用户的问题：%s\n\n"
            "【回答要求】这是财经概念/方法类问题。请用通俗易懂的语言直接解释清楚，可以举例；"
            "不涉及个股推荐、不预测涨跌；300 字以内；不要加免责声明。"
            "如果这不是财经相关概念，只回复「这属于非财经问题，我无法回答」。" % text,
            llm)
        if ai:
            return ai + tails["knowledge"], {"intent": "knowledge"}
        return ("这是个财经概念问题，需要 AI 后端来讲解 🙂\n\n"
                "去「AI 设置」配置云端 API 或本地 Ollama 后，我就能解释了。\n"
                "现在也可以问我数据类的问题，比如某只股票的行情、评分、财报，"
                "或者「最近有哪些影响A股的全球消息」。" + tails["knowledge"],
                {"intent": "knowledge"})

    rows, hit = _market_news(limit=8, kw=topic or None)
    kwtxt = "「%s」相关的" % topic if (topic and hit) else "最近的"

    stk_line = ""
    if intent == "sector" and topic:
        try:
            import news as _news
            rel = _news.related_stocks(topic) or []
            if not rel:
                rows2, _h = _market_news(limit=80, kw=topic)
                for r in rows2[:12]:
                    rel = _news.related_stocks(r.get("title") or "")
                    if rel:
                        break
            if rel:
                stk_line = "\n\n【相关概念股（仅供参考，非推荐）】" + "、".join(
                    "%s（%s）" % (x['name'], x['code']) for x in rel[:3])
        except Exception:
            pass

    body = _fmt_news(rows) if rows else "暂时没抓到相关快讯，稍后再试。"
    head = {"market": "帮你查了%s全球市场快讯：" % kwtxt,
            "sector": "关于「%s」板块，我查到这些%s最新消息：" % (topic, kwtxt),
            "general": "帮你查了%s财经快讯：" % kwtxt}[intent]
    ans = head + "\n\n" + body + stk_line + tails[intent]

    task = {"market": "用户想了解市场/宏观层面的动向。请基于这些快讯讲清楚发生了什么、"
                      "对 A 股可能意味着什么（用「可能」「从历史看」这类审慎表述，不预测涨跌）；"
                      "只挑与用户问题相关的讲，不要逐条复述标题。",
            "sector": "用户想了解「%s」板块的情况。请基于这些消息判断这个题材的驱动逻辑与"
                      "所处阶段（刚发酵/主升/退潮），并提示需要跟踪什么；不要复述每条标题。" % topic,
            "general": "用户问了一个财经问题。请基于这些快讯直接回答，挑相关的讲。"}[intent]
    ai = _ask_ai(
        "用户的问题：%s\n\n【回答要求】%s\n"
        "不得编造事实与数字，只能使用下面的快讯内容；不推荐个股、不预测涨跌、不承诺收益；"
        "口语化中文，250 字以内；不要加免责声明。\n\n【可用快讯】\n%s%s"
        % (text, task, body, stk_line),
        llm)
    if ai:
        ans = ai + stk_line + tails[intent]
    return ans, {"intent": intent, "topic": topic, "hit": hit}


# ----------------------------------------------------------------------------
# 七、AI 调用（系统提示词强调「直接回答问题」）
# ----------------------------------------------------------------------------
_SYS = ("你是「一枝花公司评分」内置的A股财经助手，面向 A 股投资者。"
        "无论用户问什么，都要**尽量从投资与财经角度**给出客观、克制的回答（与投资无关的，"
        "简短说明后引导回财经话题）；"""
        "回答必须直接针对用户的问题，不得答非所问；只能使用用户消息中提供的已核实数据，"
        "严禁编造任何数字或事件；不推荐个股、不预测涨跌、不承诺收益；客观中立、不夸张、不煽情；"
        "口语化中文。")


_LAST_AI_ERR = {"err": "", "ts": 0}


def ai_last_error():
    """最近一次 AI 调用失败原因（诊断用；成功则为空）。"""
    return dict(_LAST_AI_ERR)


def _post_chat(url, headers, payload, timeout=60, tries=3):
    """调用 OpenAI 兼容的 /chat/completions，带重试（网络抖动、偶发限流）。

    2026-09-15 实测：线上偶发一次失败就会退回规则模板，用户看到的就是「没走 AI」，
    所以这里必须重试——失败原因记录在 _LAST_AI_ERR 里便于排查。
    """
    import json as _json
    import urllib.request
    last = ""
    for i in range(max(1, tries)):
        try:
            req = urllib.request.Request(url, method="POST",
                                         data=_json.dumps(payload).encode(), headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = _json.loads(r.read().decode("utf-8", "ignore"))
            txt = ((d.get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
            if txt:
                _LAST_AI_ERR["err"] = ""
                return txt
            last = "模型返回空内容"
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, str(e)[:110])
            time.sleep(0.8 * (i + 1))
    _LAST_AI_ERR["err"] = last
    _LAST_AI_ERR["ts"] = time.time()
    return None


def _ask_ai(prompt, llm=None):
    """调用已配置的 AI 后端（云端优先→本地 Ollama）。未配置/失败返回 None（调用方回退规则层）。"""
    try:
        import analyzer
        llm = llm or {}
        backend, cu, ck, cm = analyzer.resolve_llm(llm)
        messages = [{"role": "system", "content": _SYS},
                    {"role": "user", "content": prompt}]
        if backend in ("auto", "cloud") and cu and ck:
            url = cu.rstrip("/")
            if not url.endswith("/chat/completions"):
                url = url + "/chat/completions"
            txt = _post_chat(url,
                             {"Content-Type": "application/json", "Authorization": "Bearer " + ck},
                             {"model": cm, "messages": messages, "temperature": 0.35})
            if txt:
                return txt
        if backend in ("auto", "ollama"):
            ok, _m, _ = analyzer.detect_ollama(analyzer.DEFAULT_MODEL)
            if ok:
                txt = _post_chat("http://127.0.0.1:11434/api/chat",
                                 {"Content-Type": "application/json"},
                                 {"model": analyzer.DEFAULT_MODEL, "messages": messages,
                                  "stream": False}, timeout=90, tries=1)
                if txt:
                    return txt
                # Ollama 的返回结构不同，单独兼容
                import json as _json
                import urllib.request
                try:
                    req = urllib.request.Request(
                        "http://127.0.0.1:11434/api/chat", method="POST",
                        data=_json.dumps({"model": analyzer.DEFAULT_MODEL, "messages": messages,
                                          "stream": False}).encode(),
                        headers={"Content-Type": "application/json"})
                    with urllib.request.urlopen(req, timeout=90) as r:
                        d = _json.loads(r.read().decode("utf-8", "ignore"))
                    return ((d.get("message") or {}).get("content") or "").strip() or None
                except Exception:
                    return None
    except Exception:
        return None
    return None


# ----------------------------------------------------------------------------
# 八、主入口
# ----------------------------------------------------------------------------
def offtopic_answer(text, llm=None):
    """非财经问题：不生硬拒答，而是让 AI 从**投资/财经角度**客观回应并引导（腾哥要求：
    不管问什么都往财经方向答）。没有可用 AI 时退回引导式提示。"""
    ai = _ask_ai(
        "用户的问题：%s\n\n"
        "【回答要求】这个问题可能不属于股票/财经范畴，但你要**尽量从投资与财经角度**回应：\n"
        "1. 用 1~2 句话客观说明它与投资的关系——例如可能影响哪些行业、板块、原材料或宏观变量；"
        "若确实与投资毫无关系，就直说「这跟股票投资关系不大」。\n"
        "2. 不闲聊、不给非财经领域的建议、不编造数据与事件、不做价值判断。\n"
        "3. 最后自然引导用户提出财经问题（某只票的行情/评分/财报，或最近的市场消息）。\n"
        "4. 语气客观平和，120 字以内，不要加免责声明。" % text, llm)
    if ai:
        return {"ok": True, "kind": "offtopic",
                "answer": ai + "\n\n（仅供信息参考，不构成投资建议）",
                "stock": None, "intent": "offtopic"}
    return {"ok": True, "kind": "refuse", "answer": REFUSE,
            "stock": None, "intent": "refuse"}


def answer(text, llm=None):
    """问财主入口。返回 {ok, kind, answer, stock, intent}。kind: refuse / stock / market"""
    q = (text or "").strip()
    if not is_finance(q):
        return offtopic_answer(q, llm)
    st = _find_stock(q)
    if st:
        st = dict(st)
        st["question"] = q
        intent, _topic = classify(q, st)
        ans, meta = _stock_answer(st, intent, llm)
        out = {"ok": True, "kind": "stock", "stock": st, "answer": ans}
        out.update(meta)
        return out
    intent, topic = classify(q, None)
    ans, meta = _market_answer(q, intent, topic, llm)
    out = {"ok": True, "kind": "market", "stock": None, "answer": ans}
    out.update(meta)
    return out
