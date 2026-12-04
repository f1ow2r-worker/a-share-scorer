"""全球市场消息 —— 每小时自动采集 + 分类（零依赖）

数据源（均实测可用）：
  ① 新浪 7×24 全球直播   zhibo.sina.com.cn   （全球财经实时，含美股/宏观/商品）
  ② 东方财富 7×24 快讯   np-listapi.eastmoney.com（A 股/国内财经快讯）

分类：关键词规则（零成本、可解释），落到 8 类：
  A股 / 中国市场、美股、港股、全球宏观、央行动态、大宗商品、科技产业、其他

存储：同目录 global_news.db（news 表，内容哈希去重）
调度：模块内线程池起一个 daemon 线程，启动即采一次，之后每小时一次
"""
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import urllib.request
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(_HERE, "global_news.db")
_LOCK = threading.Lock()
INTERVAL = 3600          # 每小时采集一次
MAX_ROWS = 800           # 单来源单次最多保留

CATEGORIES = ["A股", "美股", "港股", "全球宏观", "央行动态", "大宗商品", "科技产业", "其他"]

# 分类关键词（顺序即优先级；命中即归类）
_RULES = [
    ("央行动态", ["美联储", "央行", "加息", "降息", "议息", "鲍威尔", "公开市场操作",
                  "LPR", "MLF", "逆回购", "欧央行", "日本央行", "货币政策", "缩表"]),
    ("美股", ["美股", "纳斯达克", "道琼斯", "标普", "英伟达", "苹果", "微软", "特斯拉",
              "谷歌", "Meta", "亚马逊", "华尔街", "美债", "中概股", "费城半导体"]),
    ("港股", ["港股", "恒生", "恒生指数", "南向资金", "港交所", "恒生科技"]),
    ("A股", ["A股", "沪深", "上证", "创业板", "科创板", "北交所", "涨停", "跌停",
             "证监会", "上交所", "深交所", "北向资金", "两融", "融资余额", "IPO",
             "减持", "回购", "券商", "沪指", "深成指", "中证"]),
    ("大宗商品", ["原油", "黄金", "白银", "铜", "铝", "锂", "镍", "稀土", "煤炭",
                  "天然气", "铁矿石", "期货", "布伦特", "WTI", "OPEC", "碳酸锂"]),
    ("全球宏观", ["GDP", "CPI", "PPI", "PMI", "通胀", "非农", "失业率", "关税",
                  "贸易", "财政", "债券", "收益率", "汇率", "人民币", "美元指数",
                  "欧盟", "日本", "韩国", "印度", "欧元区"]),
    ("科技产业", ["半导体", "芯片", "人工智能", "AI", "算力", "机器人", "新能源",
                  "光伏", "储能", "固态电池", "光模块", "创新药", "商业航天", "低空经济"]),
]

# ---------- 相关性过滤（腾哥 2026-09-15：低相关内容不要展示）----------
# 明确与资本市场无关 → 命中即丢
_NOISE = [
    # 广告 / 运营话术
    "扫码", "点击下载", "点击查看", "下载APP", "下载 APP", "限时优惠", "免费领取",
    "优惠券", "抽奖", "有奖", "开户链接", "直播间福利", "领红包", "关注公众号",
    # 娱乐 / 体育
    "演唱会", "票房", "综艺", "明星", "进球", "球队", "联赛", "球赛", "夺冠",
    "世界杯", "奥运", "转会", "影视", "电视剧", "小说", "游戏皮肤",
    # 生活 / 民生 / 健康
    "养生", "感冒", "美食", "景区", "彩礼", "招聘会", "高考", "中考", "驾考",
    "天气预报", "气温", "穿衣指数", "快递", "外卖",
    # 人事 / 程序性公告（与题材炒作无关）
    "监事会决议", "职工代表大会", "独立董事辞职", "聘任证券事务代表",
    # 公职人事任免（非资本市场信息）
    "代理市长", "副市长", "州长", "省长", "县长", "市委书记", "人大常委会",
    "人民政府", "任免", "履新", "当选为", "任市委常委",
    # 公共卫生 / 社会民生（非投资信息）
    "狂犬病", "传染病", "疫情通报", "卫健委", "疾控中心", "食品安全抽检",
    "失踪", "溺水", "交通肇事",
]

# "其他"类需额外证据才保留（避免把无关内容塞进"其他"）
_GENERIC_OK = [
    "公司", "企业", "行业", "市场", "签约", "投资",
    "产能", "政策", "监管", "价格", "出口", "进口", "同比增长", "环比",
    "订单", "中标", "扩产", "投产", "重组", "并购", "融资",
    # 宏观数据口径（保留统计局/经济数据类）
    "统计局", "经济运行", "工业增加值", "社会消费品零售", "固定资产投资", "PMI", "CPI", "PPI",
    # 行情 / 宏观数据 / 产业动态（保留真·市场信息）
    "指数", "上涨", "下跌", "涨", "跌", "美元", "美元指数", "汇率", "收益率",
    "销量", "库存", "航运", "港口", "运价", "规划", "开工", "建设", "量产",
    "研报", "公告", "营收", "利润", "业绩", "毛利率", "市值", "估值",
]


def _dup_key(text):
    """归一化去重键：剥掉标点/书名号/空白后取前 34 字，用于识别"同一条消息不同来源"。"""
    t = re.sub(r"[【】\[\]（）()「」《》：:，,。.！!？?、；;\s\"'“”‘’\-—·…]+", "", (text or ""))
    return t[:34]


def relevance_ok(text, cat):
    """判断一条消息是否与投资/市场相关。返回 True 才展示。"""
    t = (text or "").strip()
    if len(t) < 12:                       # 过短（多为标题残片/无信息）
        return False
    for w in _NOISE:                      # 明确无关 → 丢
        if w in t:
            return False
    if cat and cat != "其他":             # 命中明确分类 → 视为相关
        return True
    # "其他"类：必须命中经营/行情/产业词才保留（原先"含数字即保留"过宽，会放进人事与民生新闻）
    return any(w in t for w in _GENERIC_OK)


def _http_json(url, timeout=12, headers=None):
    h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def classify(text):
    for cat, kws in _RULES:
        for k in kws:
            if k in (text or ""):
                return cat
    return "其他"


# ---------- 消息 → 强相关概念股（2026-09-15 腾哥要求）----------
# 规则：每条消息最多列 2 只；只有 1 只强相关就列 1 只；没有强相关就**不列**。
# 判定：公司名在正文里直接出现 = 强相关；否则仅当命中概念且是该概念的首选标的才列。
# 宽泛词：只命中这些词时，必须有"公司名直接出现"才算强相关，
# 否则"黄仁勋相关新闻""AI 话题"这类泛内容会被硬配上概念股。
_BROAD_KW = {
    "芯片", "算力", "GPU", "AI服务器", "智算", "英伟达", "NVIDIA",
    "液冷", "散热", "组件", "券商", "证券公司", "房地产", "楼市", "地产",
    "油价", "原油", "金价", "黄金", "铜价", "锂价", "煤炭", "动力煤", "焦煤",
    "机器人", "创新药", "军工", "白酒", "消费电子", "果链", "折叠屏",
    "数据中心", "IDC",
}

_CONCEPT_STOCKS = [
    (["固态电池", "半固态"], [("300750", "宁德时代"), ("002460", "赣锋锂业")]),
    (["锂电", "锂电池", "动力电池"], [("300750", "宁德时代"), ("002074", "国轩高科")]),
    (["碳酸锂", "盐湖提锂", "锂矿", "锂价"], [("002460", "赣锋锂业"), ("000792", "盐湖股份")]),
    (["半导体设备", "光刻机", "光刻胶"], [("002371", "北方华创"), ("688012", "中微公司")]),
    (["芯片", "晶圆", "集成电路"], [("688981", "中芯国际"), ("603986", "兆易创新")]),
    (["存储芯片", "存储涨价", "DRAM", "NAND"], [("002049", "紫光国微"), ("688766", "普冉股份")]),
    (["碳化硅", "SiC"], [("688396", "华润微"), ("300316", "晶盛机电")]),
    (["氮化镓", "GaN"], [("600460", "士兰微"), ("300046", "台基股份")]),
    (["磷化铟", "InP", "化合物半导体"], [("300346", "南大光电"), ("688048", "长光华芯")]),
    (["电子级红磷", "高纯磷", "红磷"], [("600078", "澄星股份"), ("300346", "南大光电")]),
    (["培育钻石", "金刚石"], [("600172", "黄河旋风"), ("300185", "通裕重工")]),
    (["玻璃基板", "玻璃基"], [("600707", "彩虹股份"), ("000012", "南玻A")]),
    (["氧化锆", "锆"], [("002167", "东方锆业"), ("600549", "厦门钨业")]),
    (["碲化铋", "热电材料"], [("600206", "有研新材"), ("600111", "北方稀土")]),
    (["稀土", "永磁"], [("600111", "北方稀土"), ("000831", "中国稀土")]),
    (["算力", "AI服务器", "GPU", "智算"], [("000977", "浪潮信息"), ("603019", "中科曙光")]),
    (["算力租赁", "IDC", "数据中心"], [("300383", "光环新网"), ("603881", "数据港")]),
    (["光模块", "CPO", "800G"], [("300308", "中际旭创"), ("300502", "新易盛")]),
    (["液冷", "散热"], [("002837", "英维克"), ("300682", "朗新集团")]),
    (["英伟达", "NVIDIA"], [("300308", "中际旭创"), ("002837", "英维克")]),
    (["机器人", "人形机器人", "减速器"], [("002472", "双环传动"), ("688017", "绿的谐波")]),
    (["光伏", "组件", "硅料", "硅片"], [("601012", "隆基绿能"), ("688599", "天合光能")]),
    (["储能", "工商业储能"], [("300274", "阳光电源"), ("300750", "宁德时代")]),
    (["风电", "海上风电"], [("002202", "金风科技"), ("601615", "明阳智能")]),
    (["核电", "核聚变", "可控核聚变"], [("601985", "中国核电"), ("688122", "西部超导")]),
    (["氢能", "电解槽", "绿氢"], [("600875", "东方电气"), ("002080", "中材科技")]),
    (["创新药", "ADC", "PD-1"], [("600276", "恒瑞医药"), ("688180", "君实生物")]),
    (["CXO", "医药外包"], [("603259", "药明康德"), ("300347", "泰格医药")]),
    (["军工", "航空发动机", "军贸"], [("600760", "中航沈飞"), ("000768", "中航西飞")]),
    (["低空经济", "eVTOL", "飞行汽车"], [("300719", "安达维尔"), ("002526", "山东矿机")]),
    (["商业航天", "卫星互联网", "火箭"], [("600118", "中国卫星"), ("688568", "中科星图")]),
    (["白酒"], [("600519", "贵州茅台"), ("000858", "五粮液")]),
    (["券商", "证券公司"], [("600030", "中信证券"), ("601995", "中金公司")]),
    (["房地产", "楼市", "地产"], [("600048", "保利发展"), ("001979", "招商蛇口")]),
    (["原油", "油价", "OPEC", "布伦特", "WTI"], [("601857", "中国石油"), ("600028", "中国石化")]),
    (["黄金", "金价"], [("600547", "山东黄金"), ("600489", "中金黄金")]),
    (["铜价", "铜矿"], [("600362", "江西铜业"), ("000630", "铜陵有色")]),
    (["煤炭", "动力煤", "焦煤"], [("601088", "中国神华"), ("601001", "晋控煤业")]),
    (["猪肉", "生猪"], [("000876", "新希望"), ("002714", "牧原股份")]),
    (["消费电子", "果链", "折叠屏"], [("002475", "立讯精密"), ("002241", "歌尔股份")]),
]


def related_stocks(text):
    """从消息正文找强相关概念股。返回 [{code,name,direct}]，最多 2 只；无强相关返回 []。"""
    t = (text or "").strip()
    if not t:
        return []
    cand = []
    for kws, stocks in _CONCEPT_STOCKS:
        hit = [k for k in kws if k in t]
        if not hit:
            continue
        # 是否命中了"具体概念词"（非宽泛词）
        specific = any(k not in _BROAD_KW for k in hit)
        for idx, (code, nm) in enumerate(stocks[:2]):
            if nm and nm in t:                 # 公司名直接出现在正文 = 最强
                cand.append((100 - idx, code, nm, True))
            elif specific:                     # 概念命中 → 该概念的龙头都算（2026-09-15 放宽）
                cand.append((60 - idx * 5, code, nm, False))
            elif idx == 0:                     # 只命中宽泛词 → 仍列首选龙头（有炒作过也算）
                cand.append((42, code, nm, False))
    if not cand:
        return []
    seen, out = set(), []
    for score, code, nm, direct in sorted(cand, key=lambda x: -x[0]):
        if code in seen:
            continue
        seen.add(code)
        out.append({"code": code, "name": nm, "direct": direct})
        if len(out) >= 2:
            break
    return out


def _conn():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _init():
    with _LOCK, _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS news (
          hash      TEXT PRIMARY KEY,
          source    TEXT NOT NULL,
          title     TEXT NOT NULL,
          content   TEXT,
          category  TEXT NOT NULL,
          url       TEXT,
          ts        TEXT,               -- 消息时间
          fetched_at TEXT NOT NULL      -- 采集时间
        );
        CREATE INDEX IF NOT EXISTS idx_news_cat_ts ON news (category, ts DESC);
        CREATE TABLE IF NOT EXISTS news_meta (
          k TEXT PRIMARY KEY, v TEXT
        );
        """)


def _strip_html(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    return re.sub(r"\s+", " ", s).strip()


def fetch_sina(limit=60):
    """新浪 7×24 全球直播。"""
    out = []
    try:
        d = _http_json("https://zhibo.sina.com.cn/api/zhibo/feed"
                       f"?page=1&page_size={limit}&zhibo_id=152&tag_id=0&dire=f&dpc=1",
                       headers={"Referer": "https://finance.sina.com.cn/"})
        items = (((d.get("result") or {}).get("data") or {}).get("feed") or {}).get("list") or []
        for it in items:
            text = _strip_html(it.get("rich_text") or "")
            if not text:
                continue
            title = text if len(text) <= 80 else text[:80] + "…"
            out.append({"source": "新浪全球直播", "title": title, "content": text,
                        "url": it.get("docurl") or "", "ts": it.get("create_time") or ""})
    except Exception:
        pass
    return out


def fetch_eastmoney(limit=60):
    """东方财富 7×24 财经快讯。"""
    out = []
    try:
        d = _http_json("https://np-listapi.eastmoney.com/comm/web/getFastNewsList"
                       f"?client=web&biz=web_724&fastColumn=102&sortEnd=&pageSize={limit}&req_trace=1")
        items = ((d.get("data") or {}).get("fastNewsList")) or []
        for it in items:
            text = _strip_html(it.get("summary") or it.get("title") or "")
            if not text:
                continue
            out.append({"source": "东财7×24", "title": text if len(text) <= 80 else text[:80] + "…",
                        "content": text, "url": it.get("code") and
                        f"https://finance.eastmoney.com/a/{it.get('code')}.html" or "",
                        "ts": it.get("showTime") or ""})
    except Exception:
        pass
    return out


def collect_once():
    """采集一轮 → 分类 → 入库（去重）。返回新增条数。"""
    _init()
    items = fetch_sina() + fetch_eastmoney()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    added = 0
    with _LOCK, _conn() as c:
        # 近 3 天已有消息的归一化键 → 跨来源去重（同一条消息不同时间戳/来源只留一条）
        _seen = set()
        try:
            for r in c.execute("SELECT title FROM news WHERE fetched_at >= datetime('now','-3 day')"):
                _seen.add(_dup_key(r["title"]))
        except Exception:
            pass
        for it in items:
            # 相关性过滤：低相关（娱乐/广告/民生/无信息）不入库
            _full = (it.get("title") or "") + " " + (it.get("content") or "")
            _cat = classify(_full)
            if not relevance_ok(_full, _cat):
                continue
            _dk = _dup_key(it["title"])
            if _dk and _dk in _seen:          # 同一条消息（不同来源/时间戳）→ 跳过
                continue
            if _dk:
                _seen.add(_dk)
            h = hashlib.md5((it["title"] + (it.get("ts") or "")).encode("utf-8")).hexdigest()
            try:
                c.execute("INSERT OR IGNORE INTO news (hash,source,title,content,category,url,ts,fetched_at) "
                          "VALUES (?,?,?,?,?,?,?,?)",
                          (h, it["source"], it["title"], it.get("content", ""),
                           _cat, it.get("url", ""), it.get("ts", ""), now))
                if c.total_changes:
                    added += 1
            except Exception:
                pass
        c.execute("INSERT OR REPLACE INTO news_meta (k,v) VALUES ('last_fetch',?)", (now,))
        # 控制总量：只保留最近 2000 条
        c.execute("DELETE FROM news WHERE hash NOT IN "
                  "(SELECT hash FROM news ORDER BY fetched_at DESC, ts DESC LIMIT 2000)")
    return added


def list_news(category="", limit=120):
    """分类读取。category 空 = 全部；返回 {categories:[...], items:{cat:[...]}}"""
    _init()
    limit = max(1, min(int(limit or 120), 400))
    _fetch = min(limit * 2, 800)          # 多取一倍，过滤后仍够数
    with _LOCK, _conn() as c:
        if category:
            rows = c.execute("SELECT * FROM news WHERE category=? "
                             "ORDER BY ts DESC, fetched_at DESC LIMIT ?",
                             (category, _fetch)).fetchall()
        else:
            rows = c.execute("SELECT * FROM news ORDER BY ts DESC, fetched_at DESC LIMIT ?",
                             (_fetch,)).fetchall()
        meta = {r["k"]: r["v"] for r in c.execute("SELECT * FROM news_meta").fetchall()}
    # 相关性二次过滤（含历史脏数据）
    rows = [r for r in rows
            if relevance_ok((r["title"] or "") + " " + (r["content"] or ""), r["category"])]
    # 归一化去重（同一条消息不同来源/时间戳只留最新一条）
    _dupset, _uniq = set(), []
    for r in rows:
        k = _dup_key(r["title"])
        if k and k in _dupset:
            continue
        if k:
            _dupset.add(k)
        _uniq.append(r)
    rows = _uniq[:limit]
    items = {}
    for r in rows:
        _txt = (r["title"] or "") + " " + (r["content"] or "")
        items.setdefault(r["category"], []).append({
            "title": r["title"], "content": r["content"], "source": r["source"],
            "url": r["url"], "ts": r["ts"], "category": r["category"],
            "stocks": related_stocks(_txt),      # 强相关概念股（最多 2 只，无则不显示）
        })
    return {"categories": CATEGORIES, "items": items,
            "last_fetch": meta.get("last_fetch", ""), "total": len(rows)}


def start_scheduler():
    """后台线程：启动即采一次，之后每小时一次（daemon，随进程退出）。"""
    def loop():
        while True:
            try:
                collect_once()
            except Exception:
                pass
            time.sleep(INTERVAL)

    t = threading.Thread(target=loop, name="global-news", daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    n = collect_once()
    print("新增", n, "条")
    d = list_news(limit=200)
    print("最近采集:", d["last_fetch"], "| 分类分布:",
          {k: len(v) for k, v in d["items"].items()})
    for cat, arr in d["items"].items():
        if arr:
            print(f"  [{cat}] {arr[0]['title'][:60]}")
