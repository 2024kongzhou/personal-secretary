#!/usr/bin/env python3
"""Personal Secretary API v0.5 — 安全加固版
- 添加 Bearer Token 认证
- 限制 CORS 为白名单
- 添加运行日志 (RotatingFileHandler)
- 添加数据导出接口
- 统一异常处理
"""
import json
import base64
import email
import mimetypes
import os
import pathlib
import re
import shutil
import uuid
import html
import urllib.request
import urllib.error
import urllib.parse
import struct
import sys
import math
import gzip
import hmac
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import zipfile
import threading
import time
import webauthn_server as wa

# ========== 配置 ==========
DATA_DIR = pathlib.Path(os.environ.get("SECRETARY_ROOT", "/data"))
WEB_DIR  = pathlib.Path(os.environ.get("SECRETARY_WEB",  "/web"))
CONFIG_FILE = DATA_DIR / "config.json"
MAX_BYTES = 100 * 1024 * 1024

# 认证令牌：优先从环境变量读取，否则使用默认（应尽快更换）
# 认证令牌：环境变量 > data/auth_token.txt 文件 > 初始默认值
# 轮换方式：修改 data/auth_token.txt 后重启容器即可，无需改代码
def _load_auth_token():
    env_token = os.environ.get("SECRETARY_TOKEN")
    if env_token:
        return env_token
    tf = pathlib.Path(os.environ.get("SECRETARY_ROOT", "/data")) / "auth_token.txt"
    try:
        t = tf.read_text(encoding="utf-8").strip()
        if t:
            return t
    except Exception:
        pass
    return "Binzhou123"

AUTH_TOKEN = _load_auth_token()
# CORS 白名单：仅允许本机/局域网访问
CORS_ORIGINS = {
    "http://192.168.1.100:18765",
    "http://localhost:18765",
    "http://127.0.0.1:18765",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
}

# 日志设置
LOG_DIR = DATA_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LF_DIR = DATA_DIR / "liangfang"
LF_REC = LF_DIR / "records"
LF_IMG = LF_DIR / "images"
LF_FILES = LF_DIR / "files"
LF_REC.mkdir(parents=True, exist_ok=True)
LF_IMG.mkdir(parents=True, exist_ok=True)
LF_FILES.mkdir(parents=True, exist_ok=True)
LF_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
LF_FOLDER_PART = re.compile(r"^[\w\u4e00-\u9fff .\-]{1,40}$")


def _lf_safe_folder(name):
    """量房宝 NAS 文件夹：相对路径，支持 a/b 多级；拒绝 .. 和非法字符。"""
    name = str(name or "量房宝").strip().strip("/")
    parts = [x for x in name.split("/") if x]
    if not parts or len(parts) > 4:
        raise ValueError("文件夹名不合法")
    for x in parts:
        if x in (".", "..") or not LF_FOLDER_PART.match(x):
            raise ValueError("文件夹名不合法")
    return "/".join(parts)


def _lf_safe_filename(name):
    name = str(name or "").replace("\\", "/").split("/")[-1].strip()
    name = re.sub(r'[\\:*?"<>|]', "-", name)
    if not name or len(name) > 80:
        raise ValueError("文件名不合法")
    if not name.lower().endswith((".jpg", ".jpeg", ".png")):
        name += ".jpg"
    return name
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        RotatingFileHandler(
            LOG_DIR / "app.log",
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8"
        )
    ]
)
logger = logging.getLogger("personal-secretary")

# ========== 今日简报 (实时行情/天气/新闻) ==========
# 铁律: 所有数据必须来自真实接口,任何失败如实标注,绝不编造/模拟/猜测
BRIEFING_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
_news_cache = {"data": None, "ts": 0, "ttl": 1800}  # 新闻缓存30分钟

def _http_get_json(url, timeout=10):
    """抓取URL返回JSON,失败抛异常(不吞错误)"""
    req = urllib.request.Request(url, headers=BRIEFING_UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


QUOTE_ORDER = ["上证指数", "恒生指数", "COMEX黄金", "COMEX白银"]
_quote_cache = {"ts": 0, "quotes": None}


# ========== 本地多源容灾(A股实时,国内直连,不依赖甲骨文) ==========
def _sh_tencent():
    """腾讯实时: 现价v[3] 昨收v[4](GBK)"""
    raw = _http_get_text("https://qt.gtimg.cn/q=sh000001")
    v = re.search(r'v_sh000001="([^"]*)"', raw).group(1).split("~")
    return {"name": "上证指数", "price": v[3], "change_pct": _safe_pct(v[3], v[4])}

def _sh_sina():
    """新浪实时: 现价f[3] 昨收f[2](GBK)"""
    raw = _http_get_text("https://hq.sinajs.cn/list=sh000001",
                         ref="https://finance.sina.com.cn")
    f = re.search(r'hq_str_sh000001="([^"]*)"', raw).group(1).split(",")
    return {"name": "上证指数", "price": f[3], "change_pct": _safe_pct(f[3], f[2])}

def _sh_ths():
    """同花顺实时: last字段 日期,今开,最高,最低,现价,... 取现价/昨收=前日现价"""
    raw = _http_get_text("https://d.10jqka.com.cn/v6/line/hs_1A0001/01/last.js",
                         ref="https://stockpage.10jqka.com.cn")
    m = re.search(r'"data":"([^"]*)"', raw)
    days = m.group(1).split(";")
    if len(days) < 2:
        raise ValueError("ths insufficient")
    cur = days[-1].split(",")   # 最新日: 今开,最高,最低,现价
    prev = days[-2].split(",")  # 前一日现价=昨收
    return {"name": "上证指数", "price": cur[4], "change_pct": _safe_pct(cur[4], prev[4])}

def _safe_pct(cur, prev):
    try:
        cur, prev = float(cur), float(prev)
        return round((cur - prev) / prev * 100, 2) if prev else 0
    except Exception:
        return 0

def _http_get_text(url, ref=None, timeout=8):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    if ref:
        headers["Referer"] = ref
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    try:
        return raw.decode("utf-8")
    except Exception:
        return raw.decode("gbk", "ignore")

# 上证实时3采集点: 按实测稳定度排序(腾讯最稳>新浪>同花顺)
_SH_SOURCES = [("腾讯", _sh_tencent), ("新浪", _sh_sina), ("同花顺", _sh_ths)]
_sh_health = {n: {"ok": 0, "fail": 0, "last_err": None} for n, _ in _SH_SOURCES}

def _get_sh_local():
    """上证实时本地多源容灾: 按序尝试,成功即返回,全部失败返回None。"""
    for name, fn in _SH_SOURCES:
        try:
            d = fn()
            if d and d.get("price"):
                _sh_health[name]["ok"] += 1
                d["_source"] = name
                return d
        except Exception as e:
            _sh_health[name]["fail"] += 1
            _sh_health[name]["last_err"] = str(e)[:50]
    return None


# ========== 港股(本地双源:腾讯/新浪,国内直连) ==========
def _fetch_tencent_hk(code):
    """腾讯港股实时: v_hk00700 现价v[3] 昨收v[4](GBK)"""
    raw = _http_get_text(f"https://qt.gtimg.cn/q={code}")
    v = re.search(r'v_\w+="([^"]*)"', raw).group(1).split("~")
    return {"price": v[3], "prev": v[4]}

def _fetch_sina_hk(code):
    """新浪港股实时: rt_hk00700 现价f[6] 昨收f[3]"""
    raw = _http_get_text(f"https://hq.sinajs.cn/list=rt_{code}",
                         ref="https://finance.sina.com.cn")
    f = re.search(r'hq_str_\w+="([^"]*)"', raw).group(1).split(",")
    return {"price": f[6], "prev": f[3]}

def _get_hk(name, code):
    """港股单只: 本地双源容灾(腾讯→新浪)。"""
    for fn in (_fetch_tencent_hk, _fetch_sina_hk):
        try:
            d = fn(code)
            if d and d.get("price"):
                return {"name": name, "price": str(d["price"]),
                        "change_pct": _safe_pct(d["price"], d["prev"]), "ok": True}
        except Exception:
            continue
    return {"name": name, "ok": False, "error": "获取失败"}

# ========== 外盘金银(本地双源:腾讯/新浪 hf_,国内直连) ==========
def _fetch_tencent_metal(code):
    raw = _http_get_text(f"https://qt.gtimg.cn/q={code}")
    v = re.search(r'v_\w+="([^"]*)"', raw).group(1).split(",")
    return {"price": v[0], "prev": v[8]}

def _fetch_sina_metal(code):
    raw = _http_get_text(f"https://hq.sinajs.cn/list={code}",
                         ref="https://finance.sina.com.cn")
    f = re.search(r'hq_str_\w+="([^"]*)"', raw).group(1).split(",")
    return {"price": f[0], "prev": f[8]}

_usdcny_cache = {"ts": 0, "rate": None}

def _get_usdcny():
    """美元兑人民币汇率,本地双源(腾讯→新浪)。缓存10分钟。
    腾讯 whUSDCNY 外汇格式: v[..]="310~美元人民币~USDCNY~现价~...",现价在[3]。
    新浪 fx_susdcny 格式: "时间,现价,...",现价在[1]。"""
    now = time.time()
    if _usdcny_cache["rate"] and now - _usdcny_cache["ts"] < 600:
        return _usdcny_cache["rate"]
    import urllib.request
    def fetch(url, ref=None, pat=None):
        h = {"User-Agent": "Mozilla/5.0"}
        if ref: h["Referer"] = ref
        raw = urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=8).read().decode("gbk", "ignore")
        return re.search(pat, raw).group(1).split(",")
    for url, ref, pat, idx in (
        ("https://qt.gtimg.cn/q=whUSDCNY", None, r'v_\w+="([^"]*)"', 3),
        ("https://hq.sinajs.cn/list=fx_susdcny", "https://finance.sina.com.cn", r'hq_str_\w+="([^"]*)"', 1),
    ):
        try:
            f = fetch(url, ref, pat)
            rate = float(f[idx])
            if 5 < rate < 10:  # 合理区间校验
                _usdcny_cache["rate"], _usdcny_cache["ts"] = rate, now
                return rate
        except Exception:
            continue
    return _usdcny_cache["rate"]  # 失败返回上次缓存(可能None)

OZ_TO_GRAM = 31.1035  # 1金衡盎司=31.1035克

def _get_metal(name, code):
    """金银: 本地双源容灾(腾讯→新浪)。美元/盎司换算成人民币/克显示。"""
    for fn in (_fetch_tencent_metal, _fetch_sina_metal):
        try:
            d = fn(code)
            if d and d.get("price"):
                rate = _get_usdcny()
                if rate:
                    gram = float(d["price"]) / OZ_TO_GRAM * rate
                    return {"name": name, "price": str(round(gram, 2)),
                            "change_pct": _safe_pct(d["price"], d["prev"]), "ok": True}
                # 汇率拿不到就退回原美元价
                return {"name": name, "price": str(d["price"]),
                        "change_pct": _safe_pct(d["price"], d["prev"]), "ok": True}
        except Exception:
            continue
    return {"name": name, "ok": False, "error": "获取失败"}


def _get_quotes():
    """实时行情 — 全本地直连,不依赖甲骨文。
    上证:本地三源(腾讯/新浪/同花顺);港股:本地双源(腾讯/新浪);
    黄金/白银:本地双源(腾讯/新浪 hf_)。缓存60s。"""
    now = time.time()
    if _quote_cache["quotes"] is not None and now - _quote_cache["ts"] < 60:
        return _quote_cache["quotes"]

    quotes = {n: {"name": n, "ok": False, "error": "获取失败"} for n in QUOTE_ORDER}

    # 1) 上证: 本地三源容灾
    sh = _get_sh_local()
    if sh:
        quotes["上证指数"] = {"name": "上证指数", "price": str(sh["price"]),
                             "change_pct": sh["change_pct"], "ok": True}

    # 2) 港股: 本地双源(只保留恒生指数)
    quotes["恒生指数"] = _get_hk("恒生指数", "hkHSI")

    # 3) 黄金/白银: 本地双源
    quotes["COMEX黄金"] = _get_metal("COMEX黄金", "hf_GC")
    quotes["COMEX白银"] = _get_metal("COMEX白银", "hf_SI")

    result = [quotes[n] for n in QUOTE_ORDER]
    if any(q.get("ok") for q in result):
        _quote_cache["quotes"], _quote_cache["ts"] = result, now
    return result



def _lunar_info(dt=None):
    """农历日期 + 当天节气/节日（**只在当天显示**，像纸质月份牌）。

    节气：今天正好是节气日才返回；过了就不显示。
    节日：法定节日 + 常见农历节日（元宵/腊八/重阳/七夕/中元/小年/除夕）当天才返回。
    佛诞、大帝诞这类杂项已过滤。
    """
    try:
        vdir = str(DATA_DIR / "vendor")
        if vdir not in sys.path:
            sys.path.insert(0, vdir)
        import cnlunar
        now = dt or datetime.now()
        a = cnlunar.Lunar(now, godType='8char')
        month_names = ['正', '二', '三', '四', '五', '六', '七', '八', '九', '十', '冬', '腊']
        mi = int(a.lunarMonth) - 1
        mname = (month_names[mi] + '月') if 0 <= mi < 12 else ''
        if getattr(a, 'isLunarLeapMonth', False):
            mname = '闰' + mname

        # 节气：只在当天
        term = ''
        t = getattr(a, 'todaySolarTerms', '') or ''
        if t and t != '无':
            term = t

        # 节日：法定 + 常见农历节日（过滤宗教杂项）
        WL = {"元宵节", "腊八节", "重阳节", "七夕", "中元节", "小年", "除夕"}
        fest = ''
        for fn in ('get_legalHolidays', 'get_otherLunarHolidays'):
            try:
                v = getattr(a, fn)() or ''
            except Exception:
                v = ''
            if not v:
                continue
            for seg in str(v).split('-'):
                seg = seg.strip()
                if seg and (fn == 'get_legalHolidays' or seg in WL):
                    fest = seg
                    break
            if fest:
                break
        # 除夕：cnlunar 只在腊月三十标，腊月小年（廿九）要自己判
        if not fest:
            try:
                tmr = cnlunar.Lunar(now + timedelta(days=1), godType='8char')
                if tmr.lunarMonth == 1 and tmr.lunarDay == 1:
                    fest = '除夕'
            except Exception:
                pass

        return {
            'ok': True,
            'month_cn': mname,
            'day_cn': getattr(a, 'lunarDayCn', ''),
            'zodiac': getattr(a, 'chineseYearZodiac', ''),
            'ganzhi': getattr(a, 'year8Char', ''),
            'term_today': term,      # 只在节气当天有值
            'festival_today': fest,  # 只在节日当天有值
            'term': term,            # 兼容旧字段（= term_today）
        }
    except Exception as e:
        logger.warning(f"农历计算失败: {e}")
        return {'ok': False}


def _get_weather():
    """滨州天气 - 多源容灾: wttr.in > open-meteo, 任一可用即返回真实数据"""
    # 源1: wttr.in (字段全,含湿度/体感/最高最低)
    try:
        d = _http_get_json("https://wttr.in/Binzhou?format=j1&lang=zh")
        cur = d["current_condition"][0]
        today = d["weather"][0]
        return {
            "city": "滨州",
            "temp": cur["temp_C"],
            "feels": cur.get("FeelsLikeC"),
            "desc": cur.get("lang_zh", [{}])[0].get("value") or cur["weatherDesc"][0]["value"],
            "humidity": cur["humidity"],
            "wind": cur.get("windspeedKmph"),
            "max": today.get("maxtempC"), "min": today.get("mintempC"),
            "ok": True
        }
    except Exception:
        pass
    # 源2: open-meteo (wttr.in挂时兜底,无湿度/体感则留空)
    try:
        d = _http_get_json("https://api.open-meteo.com/v1/forecast?"
                           "latitude=37.38&longitude=117.97&current_weather=true"
                           "&hourly=relative_humidity_2m&forecast_days=1&timezone=auto")
        cw = d["current_weather"]
        # 湿度：open-meteo 在 hourly 里，取当前小时
        try:
            hum_list = d.get("hourly", {}).get("relative_humidity_2m", [])
            hum_now = hum_list[0] if hum_list else None
        except Exception:
            hum_now = None
        wc = int(cw.get("weathercode", 0))
        wmap = {0:"晴",1:"多云",2:"多云",3:"阴",45:"雾",48:"雾",51:"毛毛雨",53:"小雨",
                55:"小雨",61:"中雨",63:"中雨",65:"大雨",71:"小雪",73:"中雪",75:"大雪",
                80:"阵雨",81:"阵雨",82:"强阵雨",95:"雷阵雨",96:"雷阵雨",99:"雷阵雨"}
        return {
            "city": "滨州",
            "temp": str(round(cw.get("temperature", 0))),
            "feels": None,
            "desc": wmap.get(wc, "多云"),
            "humidity": hum_now,
            "wind": str(round(cw.get("windspeed", 0))),
            "max": None, "min": None,
            "ok": True
        }
    except Exception:
        return {"city": "滨州", "ok": False, "error": "获取失败"}

def _get_news():
    """过去24小时财经要闻,缓存30分钟。返回真实标题,失败如实标注"""
    now = time.time()
    if _news_cache["data"] and (now - _news_cache["ts"]) < _news_cache["ttl"]:
        return _news_cache["data"]
    items = _fetch_news_real()
    _news_cache["data"] = items
    _news_cache["ts"] = now
    return items

# ============================================================
# 新闻类目 ↔ 数据源（每一项都实测过能取到真实数据）
#   ("sina", lid)    新浪滚动新闻
#   ("wscn", channel) 华尔街见闻频道
#   ("html", url)     本地新闻站首页解析
#   ("kw",  类目名)   从宽频道池里按关键词筛（教育/汽车/AI 这类没有独立源的）
# ============================================================
NEWS_SOURCES = {
    # —— 综合 ——
    "要闻":     ("sina", 2509),
    "国内":     ("sina", 2510),
    "国际":     ("sina", 2511),
    "社会":     ("sina", 2510),   # 2510 含民生社会
    # —— 分领域 ——
    "体育":     ("sina", 2512),
    "娱乐":     ("sina", 2513),
    "军事":     ("sina", 2514),   # 含国际军事+国内军事
    "科技":     ("sina", 2515),
    "财经":     ("sina", 2517),   # 含大陆+全球财经
    # —— 金融细分（华尔街见闻）——
    "A股":      ("wscn", "a-stock-channel"),
    "港股":     ("wscn", "hk-stock-channel"),
    "美股":     ("wscn", "us-stock-channel"),
    "国际财经": ("wscn", "global-channel"),
    "外汇":     ("wscn", "forex-channel"),
    "商品":     ("wscn", "commodity-channel"),
    "债券":     ("wscn", "bond-channel"),
    # —— 本地（山东/滨州）——
    "山东":     ("html", "https://sd.sina.com.cn/"),
    "滨州":     ("html", "http://binzhou.iqilu.com/"),
    # —— 垂直频道（新浪教育/汽车频道首页，实测可用）——
    "教育":     ("html", "https://edu.sina.com.cn/"),
    "汽车":     ("html", "https://auto.sina.com.cn/"),
    # —— 关键词派生（宽频道池筛选）——
    "AI":       ("kw", "AI"),
}
NEWS_CATS_ALL = list(NEWS_SOURCES.keys())

# 关键词派生类的词典
NEWS_KW_DICT = {
    "教育": ["教育", "学校", "高校", "大学", "高考", "中考", "招生", "教师",
             "学生", "留学", "考研", "培训", "校园", "课程"],
    "汽车": ["汽车", "车企", "新车", "电动", "新能源车", "比亚迪", "特斯拉",
             "蔚来", "小鹏", "理想", "续航", "智驾", "车市", "车型"],
    "AI":   ["人工智能", "AI", "大模型", "算力", "智能体", "GPT", "算法",
             "机器人", "深度学习", "神经网络"],
}

_HTML_BOILER = ("版权声明", "白名单", "公开招聘", "启事", "联系我们", "关于我们",
                "广告服务", "网站地图", "隐私", "登录", "注册")


def _news_cats_enabled():
    """用户勾选的类目；没配过就全选"""
    try:
        cfg = load_config()
        cats = cfg.get("news_cats")
        if isinstance(cats, list) and cats:
            return [c for c in cats if c in NEWS_CATS_ALL] or NEWS_CATS_ALL
    except Exception:
        pass
    return NEWS_CATS_ALL


def _src_sina(lid, limit=30):
    out = []
    try:
        url = ("https://feed.mix.sina.com.cn/api/roll/get?pageid=153"
               f"&lid={lid}&num={limit}&page=1")
        d = _http_get_json(url)
        for it in ((d.get("result") or {}).get("data") or [])[:limit]:
            t = (it.get("title") or "").strip()
            if t:
                ts = it.get("ctime") or it.get("mtime") or 0
                tm = ""
                try:
                    tm = time.strftime("%H:%M", time.localtime(int(ts)))
                except Exception:
                    pass
                out.append({"title": t[:90], "source": "新浪", "time": tm})
    except Exception as e:
        logger.warning(f"新浪 lid={lid} 失败: {e}")
    return out


def _src_wscn(channel, limit=25):
    out = []
    try:
        url = ("https://api-one-wscn.awtmt.com/apiv1/content/lives"
               f"?channel={channel}&limit={limit}")
        d = _http_get_json(url)
        for it in (d.get("data") or {}).get("items", [])[:limit]:
            t = (it.get("content_text") or it.get("title") or "").strip()
            if not t:
                continue
            dt = it.get("display_time") or ""
            if isinstance(dt, (int, float)):
                tm = time.strftime("%H:%M", time.localtime(dt))
            elif isinstance(dt, str) and len(dt) >= 16:
                tm = dt[11:16]
            else:
                tm = ""
            out.append({"title": t[:90], "source": "华尔街见闻", "time": tm})
    except Exception as e:
        logger.warning(f"见闻 {channel} 失败: {e}")
    return out


def _src_html(url, limit=20):
    """解析新闻站首页的 <a> 标题（本地新闻用）"""
    out = []
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"})
        html_txt = urllib.request.urlopen(req, timeout=12).read().decode("utf-8", "ignore")
        seen = set()
        for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>([^<]{10,45})</a>', html_txt):
            t = html.unescape(m.group(2)).strip()
            if not t or len(t) < 10:
                continue
            if not re.search(r'[\u4e00-\u9fa5]{6,}', t):
                continue
            if any(b in t for b in _HTML_BOILER):
                continue
            if t in seen:
                continue
            seen.add(t)
            out.append({"title": t[:90], "source": url.split("//")[-1].split("/")[0], "time": ""})
            if len(out) >= limit:
                break
    except Exception as e:
        logger.warning(f"HTML源 {url} 失败: {e}")
    return out


def _fetch_news_real():
    """按用户勾选的类目抓新闻。每条带 cat 标签，前端本地筛选。"""
    enabled = _news_cats_enabled()
    ban = ["体育", "足球", "篮球", "赛事", "联赛", "夺冠", "球员", "中超", "NBA",
           "世界杯", "奥运", "欧冠", "电竞", "游戏", "胜", "负", "战平", "进球",
           "娱乐", "明星", "影视", "电影", "综艺", "演唱会", "偶像", "出道",
           "宗教", "教会", "信仰", "寺庙", "祈祷"]

    # 需要关键词派生类目时，先拉一次宽频道池（2510国内 / 2515科技 / 2517财经）
    pool = []
    kw_cats = [c for c in enabled if NEWS_SOURCES.get(c, ("",))[0] == "kw"]
    if kw_cats:
        for lid in (2510, 2515, 2517):
            pool.extend(_src_sina(lid, 50))

    jobs = []
    for cat in enabled:
        spec = NEWS_SOURCES.get(cat)
        if not spec:
            continue
        kind = spec[0]
        if kind == "sina":
            jobs.append((cat, _src_sina, spec[1]))
        elif kind == "wscn":
            jobs.append((cat, _src_wscn, spec[1]))
        elif kind == "html":
            jobs.append((cat, _src_html, spec[1]))

    results = {}
    if jobs:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(fn, arg): cat for cat, fn, arg in jobs}
            for f in futs:
                cat = futs[f]
                try:
                    results[cat] = f.result(timeout=20)
                except Exception:
                    results[cat] = []

    collected = []
    for cat, items in results.items():
        for it in items:
            it2 = dict(it)
            it2["cat"] = cat
            collected.append(it2)

    # 关键词派生类目
    for cat in kw_cats:
        kws = NEWS_KW_DICT.get(cat, [])
        for it in pool:
            if any(k in it["title"] for k in kws):
                it2 = dict(it)
                it2["cat"] = cat
                collected.append(it2)

    # 过滤（体育/娱乐类目本身不适用黑名单）
    keep = {"体育", "娱乐"}
    filtered = [n for n in collected
                if n["cat"] in keep or not any(b in n["title"] for b in ban)]

    seen, uniq = set(), []
    for n in filtered:
        # 按 (类目, 标题) 去重：同一篇稿可同时归入「国内」和「财经」等
        key = (n.get("cat"), n["title"][:30])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(n)

    # 按类目分组，每类各取前 PER_CAT 条 —— 否则总量截断会把整个类目砍没
    PER_CAT = 15
    grouped = {}
    for n in uniq:
        grouped.setdefault(n["cat"], []).append(n)
    final = []
    for cat in enabled:
        bucket = grouped.get(cat, [])
        bucket.sort(key=lambda x: x.get("time") or "", reverse=True)
        final.extend(bucket[:PER_CAT])
    cats = [c for c in enabled if grouped.get(c)]
    return {"items": final, "ok": len(final) > 0,
            "total": len(uniq), "cats": cats}


# ========== 默认配置 ==========
DEFAULT_CONFIG = {
    "project_list": [],
    "news_cats": NEWS_CATS_ALL[:],  # 日报新闻类目（设置页可勾选）
    "account_categories": ["日常餐饮", "差旅交通", "工程采购", "办公开销"],
    "paths": {
        "inbox": "inbox",
        "A工地": "projects/工地",
        "随想": "ideas",
        "记账": "accounting",
        "记账凭证": "accounting",
        "derived": "derived",
        "logs": "logs"
    },
    "ai": {
        "url": "https://token.sensenova.cn/v1",
        "key": os.environ.get("AI_API_KEY", ""),
        "model": "sensenova-6.8-flash-lite",
        "enabled": True
    },
    "webdav": {
        "enabled": False,
        "url": "",
        "username": "",
        "password": "",
        "encrypt": True
    },
    "push": {
        "enabled": False,
        "channel": "wecom",       # wecom=企业微信机器人 / serverchan=Server酱 / bark=Bark / webhook=通用
        "webhook": "",
        "bark_key": ""
    }
}

def load_config():
    if CONFIG_FILE.is_file():
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            merged = DEFAULT_CONFIG.copy()
            merged.update(cfg)
            return merged
        except Exception as e:
            logger.error(f"加载配置失败: {e}")
    return DEFAULT_CONFIG

def save_config(cfg):
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

CONFIG = load_config()

REMINDERS_FILE = DATA_DIR / "reminders.json"

def load_reminders():
    if REMINDERS_FILE.is_file():
        try:
            return json.loads(REMINDERS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []

def save_reminders(items):
    REMINDERS_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

def build_ask_context(cfg=None):
    """聚合工作台数据摘要，供自然语言问答使用（控制体积）。"""
    cfg = cfg or load_config()
    parts = []
    try:
        rems = load_reminders()
        if rems:
            lines = []
            for r in rems[:30]:
                if isinstance(r, dict):
                    lines.append("- " + str(r.get("text") or r.get("title") or r)[:80])
                else:
                    lines.append("- " + str(r)[:80])
            if lines:
                parts.append("【待办/提醒】\n" + "\n".join(lines))
    except Exception:
        pass
    try:
        plist = cfg.get("project_list", [])
        if plist:
            parts.append("【项目】\n" + "\n".join("- " + str(x)[:80] for x in plist[:20]))
    except Exception:
        pass
    try:
        adir = DATA_DIR / "accounting"
        rows = []
        inc = exp = 0.0
        for fp in sorted(adir.glob("*.json"))[-40:]:
            try:
                d = json.loads(fp.read_text(encoding="utf-8"))
                if not isinstance(d, dict):
                    continue
                cf = ((d.get("analysis") or {}).get("candidate_fields") or {})
                try:
                    amt = float(cf.get("amount") or 0)
                except (TypeError, ValueError):
                    amt = 0.0
                direction = (cf.get("direction") or "expense").lower()
                if amt > 0:
                    if direction == "income":
                        inc += amt
                    else:
                        exp += amt
                day = (d.get("received_at") or "")[:10]
                who = cf.get("merchant") or (d.get("original_text") or "")[:24]
                rows.append("- %s %s %.2f元 %s" % (
                    day, "收入" if direction == "income" else "支出", amt, str(who)[:24]))
            except Exception:
                pass
        if rows:
            parts.append("【账本】共%d笔，累计收入%.2f元、支出%.2f元、结余%.2f元\n近期明细：\n%s"
                         % (len(rows), inc, exp, inc - exp, "\n".join(rows[-20:])))
    except Exception:
        pass
    try:
        recs = load_recent_records(20)
        if recs:
            lines = []
            for rec in recs:
                t = rec.get("original_text", "") if isinstance(rec, dict) else str(rec)
                lines.append("- " + str(t)[:100])
            if lines:
                parts.append("【最近记录】\n" + "\n".join(lines))
    except Exception:
        pass
    return "\n\n".join(parts) if parts else "（暂无数据）"


def get_destination(route):
    cfg = load_config()
    if route.startswith("project:"):
        proj_name = route.split(":", 1)[1]
        folder = DATA_DIR / "projects" / safe_name(proj_name)
    elif route in cfg.get("project_list", ["A工地"]):
        folder = DATA_DIR / "projects" / safe_name(route)
    else:
        sub = cfg.get("paths", {}).get(route, route)
        folder = DATA_DIR / sub
    folder.mkdir(parents=True, exist_ok=True)
    return folder

ROUTE_ALIASES = {
    "inbox": "inbox", "project": "A工地", "idea": "随想",
    "accounting": "记账", "receipt": "记账凭证",
}

def safe_name(value):
    value = pathlib.Path(value or "attachment").name
    value = re.sub(r"[^\w一-龥. -]+", "_", value, flags=re.UNICODE).strip(" .")
    return value[:120] or "attachment"

def now_stamp():
    return datetime.now(timezone.utc).astimezone().strftime("%Y%m%d-%H%M%S")

def write_record(route, text, filename=None, content_type=None, raw_path=None, files_list=None, client_geo=None):
    folder = get_destination(route)
    stamp = now_stamp()
    record_id = f"{stamp}-{uuid.uuid4().hex[:8]}"
    
    attached_files = []
    if files_list:
        for item in files_list:
            attached_files.append({
                "path": str(item["raw_path"].relative_to(DATA_DIR)) if item.get("raw_path") else None,
                "filename": item.get("filename"),
                "content_type": item.get("content_type")
            })
    elif raw_path:
        attached_files.append({
            "path": str(raw_path.relative_to(DATA_DIR)),
            "filename": filename,
            "content_type": content_type
        })

    primary_file = attached_files[0]["path"] if attached_files else None
    primary_name = attached_files[0]["filename"] if attached_files else None
    primary_type = attached_files[0]["content_type"] if attached_files else None

    record = {
        "id": record_id,
        "received_at": datetime.now(timezone.utc).isoformat(),
        "route": route,
        "original_text": text or "",
        "original_filename": primary_name,
        "content_type": primary_type,
        "raw_file": primary_file,
        "files": attached_files,
        "processing": {"state": "captured", "level": "L0", "derived": False},
    }
    # 定位：优先用客户端上传时实时取的定位（照片经 canvas 压缩后 EXIF 会丢），
    # 其次才解析文件里的 EXIF
    exif = {}
    for af in attached_files:
        p = af.get("path") or ""
        if re.search(r"\.(jpg|jpeg)$", p, re.I):
            try:
                exif = _read_exif(DATA_DIR / p)
            except Exception as e:
                logger.warning(f"EXIF 解析失败 {p}: {e}")
            if exif:
                break
    if exif:
        record["exif"] = exif

    geo = {}
    try:
        if client_geo:
            la = float(client_geo.get("geo_lat") or 0)
            lo = float(client_geo.get("geo_lon") or 0)
            if la and lo:
                geo = {"lat": round(la, 6), "lon": round(lo, 6), "source": client_geo.get("geo_src") or "device"}
                alt = client_geo.get("geo_alt")
                if alt:
                    try:
                        geo["alt"] = round(float(alt), 1)
                    except Exception:
                        pass
    except Exception:
        geo = {}
    if not geo and exif.get("lat") is not None and exif.get("lon") is not None:
        geo = {"lat": exif["lat"], "lon": exif["lon"], "source": "exif"}
        if exif.get("alt") is not None:
            geo["alt"] = exif["alt"]
    if geo:
        addr = _reverse_geocode(geo["lat"], geo["lon"])
        geo["address"] = addr
        geo["label"] = addr or f"{geo['lat']}, {geo['lon']}"
        record["location"] = geo
    (folder / f"{record_id}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info(f"记录创建: {record_id} route={route}")
    return record

def all_records():
    for p in DATA_DIR.glob("**/*.json"):
        if p == CONFIG_FILE:
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if data.get("id"):
                yield p, data
        except Exception:
            continue

def find_record(record_id):
    for path, record in all_records():
        if record.get("id") == record_id:
            return path, record
    return None, None

def load_recent_records(limit=25):
    """返回最近写入的记录列表（按 received_at 降序）。"""
    items = []
    for p, data in all_records():
        try:
            items.append(data)
        except Exception:
            continue
    items.sort(key=lambda r: r.get("received_at", ""), reverse=True)
    return items[:limit]

def analyze_with_rules(record):
    text   = record.get("original_text", "")
    route  = record.get("route", "inbox")
    labels = []
    evidence = []
    uncertainties = []
    if route == "inbox":
        if re.search(r"灵感|想法|点子|创意|突然想到|构思", text):
            labels.append({"destination": "随想", "confidence": "high", "reason": "包含个人随想或创意点子"})
            evidence.append("包含灵感表达")
        if re.search(r"工地|现场|施工|材料|进度|客户|工长|安全|图纸|砌筑", text):
            labels.append({"destination": "A工地", "confidence": "high", "reason": "属于工地现场及施工事务"})
            evidence.append("包含工地工程词汇")
        if re.search(r"元|￥|¥|发票|收据|付款|支付|报销|转账|买|花", text):
            labels.append({"destination": "记账", "confidence": "high", "reason": "涉及款项交易或收支凭证"})
            evidence.append("包含金额收支词汇")
        if re.search(r"提醒|待办|要做|记得|安排|截止|联系|购买", text):
            labels.append({"destination": "待办候选", "confidence": "medium", "reason": "包含后续行动提示"})
            uncertainties.append("不能仅凭关键词自动生成正式日历提醒")
    if not labels:
        labels.append({"destination": "inbox", "confidence": "low", "reason": "信息不充分，默认留存收件箱"})

    candidate_fields = {}
    if route in ("记账", "记账凭证", "inbox"):
        amount = re.search(r"(?:￥|¥)?\s*(\d+(?:\.\d{1,2})?)\s*元?", text)
        candidate_fields = {
            "amount": amount.group(1) if amount else None,
            "merchant": None,
            "direction": "expense" if re.search(r"支出|花费|付款|购买|消费|买|付", text) else "income",
            "payment_method": "微信" if "微信" in text else ("支付宝" if "支付宝" in text else ("银行卡" if "银行" in text else "现金")),
        }
        if amount:
            evidence.append(f"提取出金额: {amount.group(1)}元")
    return {
        "candidate_labels": labels,
        "candidate_fields": candidate_fields,
        "evidence": evidence,
        "uncertainties": uncertainties,
    }

def _read_exif(img_path):
    """纯 Python 解析 JPEG EXIF：GPS 经纬度、拍摄时间、机型。零依赖。"""
    try:
        with open(img_path, 'rb') as f:
            data = f.read()
    except Exception:
        return {}
    if len(data) < 4 or data[0:2] != b'\xff\xd8':
        return {}
    i = 2
    exif = None
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            break
        marker = data[i + 1]
        if marker in (0xD8, 0xD9):
            i += 2
            continue
        seg_len = struct.unpack('>H', data[i + 2:i + 4])[0]
        if marker == 0xE1 and data[i + 4:i + 9] == b'Exif\x00':
            exif = data[i + 10:i + 2 + seg_len]
            break
        if marker == 0xDA:
            break
        i += 2 + seg_len
    if not exif or len(exif) < 8:
        return {}
    if exif[0:2] == b'II':
        en = '<'
    elif exif[0:2] == b'MM':
        en = '>'
    else:
        return {}
    ifd0_off = struct.unpack(en + 'I', exif[4:8])[0]

    def read_ifd(off):
        out = {}
        if off + 2 > len(exif):
            return out
        cnt = struct.unpack(en + 'H', exif[off:off + 2])[0]
        p = off + 2
        for _ in range(cnt):
            if p + 12 > len(exif):
                break
            tag, typ, n = struct.unpack(en + 'HHI', exif[p:p + 8])
            out[tag] = (typ, n, p + 8)
            p += 12
        return out

    def raw(typ, n, val_off):
        sizes = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}
        size = sizes.get(typ, 1) * n
        if size <= 4:
            return exif[val_off:val_off + size]
        off = struct.unpack(en + 'I', exif[val_off:val_off + 4])[0]
        return exif[off:off + size]

    def get_str(typ, n, val_off):
        return raw(typ, n, val_off).split(b'\x00')[0].decode('ascii', 'ignore').strip()

    def get_rationals(typ, n, val_off):
        b = raw(typ, n, val_off)
        vals = []
        for k in range(n):
            num = struct.unpack(en + 'I', b[k * 8:k * 8 + 4])[0]
            den = struct.unpack(en + 'I', b[k * 8 + 4:k * 8 + 8])[0]
            vals.append(num / den if den else 0.0)
        return vals

    ifd0 = read_ifd(ifd0_off)
    result = {}
    if 0x010F in ifd0:
        result['make'] = get_str(*ifd0[0x010F])
    if 0x0110 in ifd0:
        result['model'] = get_str(*ifd0[0x0110])
    if 0x8769 in ifd0:
        t, n, o = ifd0[0x8769]
        sub_off = struct.unpack(en + 'I', exif[o:o + 4])[0]
        sub = read_ifd(sub_off)
        if 0x9003 in sub:
            result['datetime'] = get_str(*sub[0x9003])
    if 0x8825 in ifd0:
        t, n, o = ifd0[0x8825]
        gps_off = struct.unpack(en + 'I', exif[o:o + 4])[0]
        gps = read_ifd(gps_off)
        lat = lon = None
        lat_ref = lon_ref = ''
        if 0x0001 in gps:
            lat_ref = get_str(*gps[0x0001])
        if 0x0002 in gps:
            r = get_rationals(*gps[0x0002])
            if len(r) >= 3:
                lat = r[0] + r[1] / 60.0 + r[2] / 3600.0
        if 0x0003 in gps:
            lon_ref = get_str(*gps[0x0003])
        if 0x0004 in gps:
            r = get_rationals(*gps[0x0004])
            if len(r) >= 3:
                lon = r[0] + r[1] / 60.0 + r[2] / 3600.0
        if lat is not None and lon is not None:
            if lat_ref.upper().startswith('S'):
                lat = -lat
            if lon_ref.upper().startswith('W'):
                lon = -lon
            result['lat'] = round(lat, 6)
            result['lon'] = round(lon, 6)
        # 海拔
        if 0x0006 in gps:
            try:
                r = get_rationals(*gps[0x0006])
                if r:
                    alt = r[0]
                    below = False
                    if 0x0005 in gps:
                        b = raw(*gps[0x0005])
                        below = bool(b and b[0] == 1)
                    result['alt'] = round(-alt if below else alt, 1)
            except Exception:
                pass
    return result


def _reverse_geocode(lat, lon):
    """坐标→中文地址（BigDataCloud 免key）。失败返回空串。"""
    try:
        url = (f"https://api.bigdatacloud.net/data/reverse-geocode-client"
               f"?latitude={lat}&longitude={lon}&localityLanguage=zh")
        req = urllib.request.Request(url, headers={"User-Agent": "XiaoyaAssistant/1.0"})
        with urllib.request.urlopen(req, timeout=5) as r:
            d = json.loads(r.read().decode())
        parts = []
        prov = (d.get("principalSubdivision") or "").replace("山東省", "山东省")
        city = d.get("city") or ""
        loc = d.get("locality") or ""
        for x in (prov, city, loc):
            if x and x not in parts:
                parts.append(x)
        return "".join(parts)
    except Exception:
        return ""


_POI_CACHE = {}


def _poi_locate(lat, lon, radius=600):
    """用 OSM Overpass 查最近的小区/路口/地点。失败返回 {}。结果按坐标粗粒度缓存。"""
    key = f"{round(lat, 3)},{round(lon, 3)}"
    if key in _POI_CACHE:
        return _POI_CACHE[key]
    q = (f"[out:json][timeout:12];("
         f'way(around:{radius},{lat},{lon})["name"]["landuse"="residential"];'
         f'way(around:{radius},{lat},{lon})["name"]["building"];'
         f'node(around:{radius},{lat},{lon})["name"]["place"];'
         f'way(around:{radius},{lat},{lon})["name"]["highway"];'
         f'node(around:{radius},{lat},{lon})["name"]["shop"];'
         f'node(around:{radius},{lat},{lon})["name"]["amenity"];'
         f");out center 60;")
    data = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                "https://overpass-api.de/api/interpreter",
                data=urllib.parse.urlencode({"data": q}).encode(),
                headers={"User-Agent": "XiaoyaAssistant/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode())
            break
        except Exception as e:
            if attempt == 2:
                logger.warning(f"POI 查询失败({key}): {e}")
                return {}
            time.sleep(2)

    def meters(la1, lo1, la2, lo2):
        dx = (lo2 - lo1) * 111320 * math.cos(math.radians((la1 + la2) / 2))
        dy = (la2 - la1) * 110540
        return math.hypot(dx, dy)

    area, road, poi = [], [], []
    for el in (data or {}).get("elements", []):
        tags = el.get("tags") or {}
        nm = tags.get("name")
        if not nm:
            continue
        c = el.get("center") or el
        ela, elo = c.get("lat"), c.get("lon")
        if ela is None or elo is None:
            continue
        dd = int(meters(lat, lon, ela, elo))
        if tags.get("landuse") == "residential" or tags.get("place") in ("neighbourhood", "suburb", "quarter"):
            area.append((dd, nm))
        elif tags.get("highway"):
            road.append((dd, nm))
        elif tags.get("shop") or tags.get("amenity") or tags.get("building"):
            poi.append((dd, nm))
    area.sort()
    road.sort()
    poi.sort()
    out = {}
    if area:
        out["area"] = area[0][1]
        out["area_dist"] = area[0][0]
    if road:
        out["road"] = road[0][1]
        out["road_dist"] = road[0][0]
    if poi:
        out["nearby"] = poi[0][1]
        out["nearby_dist"] = poi[0][0]
    if out:
        _POI_CACHE[key] = out
    return out


def _enrich_poi_bg(record_id):
    """后台补小区/路口（不阻塞上传）。"""
    try:
        rpath, record = find_record(record_id)
        if not record or rpath is None:
            return
        loc = record.get("location") or {}
        la, lo = loc.get("lat"), loc.get("lon")
        if la is None or lo is None:
            return
        poi = _poi_locate(la, lo)
        if not poi:
            return
        loc["poi"] = poi
        seg = [loc.get("address") or ""]
        if poi.get("area"):
            seg.append(poi["area"])
        if poi.get("road"):
            seg.append(poi["road"])
        loc["label"] = " · ".join([s for s in seg if s]) or f"{la}, {lo}"
        record["location"] = loc
        rpath.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info(f"POI 补全 {record_id[:20]}: {loc['label']}")
    except Exception as e:
        logger.warning(f"POI 补全失败 {record_id}: {e}")


def _record_image(record):
    """返回记录里第一张图片的绝对路径(Path)，无图返回 None。"""
    try:
        files = record.get("files") or []
        for f in files:
            p = f.get("path") if isinstance(f, dict) else None
            if p and re.search(r"\.(jpg|jpeg|png|webp)$", p, re.I):
                fp = DATA_DIR / p
                if fp.is_file():
                    return fp
        rf = record.get("raw_file")
        if rf and re.search(r"\.(jpg|jpeg|png|webp)$", rf, re.I):
            fp = DATA_DIR / rf
            if fp.is_file():
                return fp
    except Exception:
        pass
    return None


def _img_data_url(path):
    """把本地图片转成 data URL，供视觉模型读取。超大图跳过。"""
    try:
        if path.stat().st_size > 8 * 1024 * 1024:  # 超8MB不传
            return None
        ext = path.suffix.lower().lstrip(".")
        mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "webp": "webp"}.get(ext, "jpeg")
        b64 = base64.b64encode(path.read_bytes()).decode()
        return f"data:image/{mime};base64,{b64}"
    except Exception:
        return None


def _ai_msg_text(res):
    """取模型回复文本。推理模型可能把 token 全花在 reasoning 上，content 缺失或为空"""
    try:
        ch = res["choices"][0]
        msg = ch["message"]
        c = (msg.get("content") or "").strip()
        if not c:
            logger.warning(f"AI 返回 content 为空: finish_reason={ch.get('finish_reason')} reasoning长度={len(msg.get('reasoning') or '')}")
        return c
    except Exception:
        return ""


def analyze(record):
    cfg = load_config()
    text = record.get("original_text", "")
    route = record.get("route", "inbox")
    ai_cfg = cfg.get("ai", {})
    ai_result = None
    model_used = "rules-v0"

    if ai_cfg.get("enabled") and ai_cfg.get("key") and (text or _record_image(record)):
        try:
            _projs = [str(n).strip() for n in (cfg.get("project_list") or []) if str(n).strip()]
            proj_hint = ""
            if _projs:
                proj_hint = ("\n- 具体项目：用户现有项目为「" + "、".join(_projs) + "」。"
                             "若内容明确属于其中某个项目（提到该项目名、或客户/地点与之对应），"
                             "destination 直接填该项目名本身（不要填 A工地）；对不上任何项目才填 A工地。")
            prompt = f"""你是「小雅」工作台的分类器。用户是山东滨州做窗帘/墙布/墙面饰面的装修老板。

把下面这条内容分类到【A工地】【随想】【记账】【inbox】之一，并提取可能的时间点，只输出JSON。

分类规则（按优先级）：
- 记账：提到钱、金额、付款、收款、转账、发票、报销、买了什么花了多少 → 记账
- A工地：提到客户、量尺、施工、安装、送货、样品、报价、工地、项目名、上门、窗帘/墙布/墙面相关的具体工作 → A工地
- 随想：灵感、想法、随笔、感慨、不是具体任务的记录 → 随想
- inbox：以上都不明显、需要人工再看 → inbox{proj_hint}

重要：带时间地点的工作安排（如"明天9点去某地量尺寸"）属于 A工地，不要因为它像日程就丢进 inbox。

时间提取规则（due_time 字段）：
- 今天是 {datetime.now().strftime('%Y-%m-%d %A')}（北京时间）
- 如果内容里有明确要做的时间（"明天下午3点""周五上午""12月28日""下周一开始"），转成 "YYYY-MM-DDTHH:MM" 格式，如 "2026-12-26T15:00"
- 只有日期没具体时间，默认 09:00，如 "2026-12-26T09:00"
- 没有任何时间指向（如"买了个卷尺"），due_time 留空字符串 ""

输出格式：
{{"candidate_labels":[{{"destination":"分类名","confidence":"high/medium/low","reason":"简短理由"}}],"candidate_fields":{{"amount":"","merchant":"","direction":"expense或income","payment_method":"","due_time":""}},"evidence":[],"uncertainties":[]}}

只输出JSON，不要解释。内容：{text}"""
            # 构造 user content：有图则多模态（文本+图片），无图则纯文本
            _img = _record_image(record)
            _img_url = _img_data_url(_img) if _img else None
            if _img_url:
                user_content = [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": _img_url}}
                ]
            else:
                user_content = prompt
            payload = json.dumps({
                "model": ai_cfg.get("model", "SenseChat-5"),
                "messages": [
                    {"role": "system", "content": "你是文本分类器。直接输出JSON，不要任何思考过程或解释文字。confidence用high/medium/low三个词。如果是图片，先看清图片内容（是窗帘/墙布/墙面/工地照片/票据/样品等），再按规则分类。"},
                    {"role": "user", "content": user_content}
                ],
                "temperature": 0.1,
                "max_tokens": 2000
            }).encode()
            req = urllib.request.Request(
                f"{ai_cfg.get('url')}/chat/completions",
                data=payload,
                headers={"Authorization": f"Bearer {ai_cfg.get('key')}", "Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                res = json.loads(r.read().decode())
                content = _ai_msg_text(res)
                content = re.sub(r"^```(?:json)?\s*", "", content)
                content = re.sub(r"\s*```$", "", content)
                ai_result = json.loads(content)
                model_used = f"sensenova/{ai_cfg.get('model')}"
        except Exception as e:
            logger.warning(f"AI 分析失败，使用规则回退: {e}")

    if not ai_result:
        fallback = analyze_with_rules(record)
        labels = fallback["candidate_labels"]
        candidate_fields = fallback["candidate_fields"]
        evidence = fallback["evidence"]
        uncertainties = fallback["uncertainties"]
    else:
        labels = ai_result.get("candidate_labels", [])
        candidate_fields = ai_result.get("candidate_fields", {})
        evidence = ai_result.get("evidence", [])
        uncertainties = ai_result.get("uncertainties", [])

    record["analysis"] = {
        "state": "candidate",
        "level": "L1",
        "candidate_labels": labels,
        "candidate_fields": candidate_fields,
        "evidence": evidence,
        "uncertainties": uncertainties,
        "model": model_used,
        "analyzed_at": datetime.now(timezone.utc).isoformat(),
    }
    record.setdefault("processing", {})["derived"] = True
    return record


# ========== AI 周复盘 (review) ==========
def _collect_week_data():
    """收集本周数据：已完成的待办、最近记录、项目进度"""
    data = {"done_tasks": [], "records": [], "projects": []}
    # 已完成待办（本地 localStorage 由前端传入，这里取最近记录）
    try:
        rec = load_recent_records(limit=30)
        for r in rec:
            route = r.get("route", "")
            txt = (r.get("original_text") or r.get("content") or "").strip()
            if txt:
                data["records"].append(f"[{route}] {txt[:60]}")
    except Exception as e:
        logger.warning(f"收集记录失败: {e}")
    # 项目进度
    try:
        cfg = load_config()
        prog = cfg.get("project_progress", {})
        for name, pct in prog.items():
            data["projects"].append(f"{name}: {pct}%")
    except Exception:
        pass
    return data


def _collect_today_data():
    """收集今日洞察所需数据：未完成待办、项目进度、最近记账"""
    data = {"reminders": [], "projects": [], "money": []}
    # 未完成待办
    try:
        rpath = pathlib.Path(os.environ.get("SECRETARY_ROOT", "/data")) / "reminders.json"
        if rpath.exists():
            items = json.loads(rpath.read_text(encoding="utf-8"))
            for it in items:
                if not it.get("done"):
                    due = it.get("due_time", "")
                    data["reminders"].append(f"{it.get('content','')}" + (f" (截止 {due})" if due else ""))
    except Exception as e:
        logger.warning(f"收集待办失败: {e}")
    # 项目进度
    try:
        cfg = load_config()
        for name, pct in cfg.get("project_progress", {}).items():
            data["projects"].append(f"{name}: {pct}%")
    except Exception:
        pass
    # 最近记账
    try:
        root = pathlib.Path(os.environ.get("SECRETARY_ROOT", "/data")) / "accounting"
        if root.exists():
            files = sorted(root.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:5]
            for f in files:
                rec = json.loads(f.read_text(encoding="utf-8"))
                txt = (rec.get("original_text") or "").strip()
                if txt:
                    data["money"].append(txt[:50])
    except Exception as e:
        logger.warning(f"收集记账失败: {e}")
    return data


def _generate_insight():
    """生成今日洞察：基于待办/项目/记账给3条务实建议。AI不可用时降级本地规则"""
    cfg = load_config()
    ai_cfg = cfg.get("ai", {})
    today = _collect_today_data()

    reminders_str = "\n".join(f"- {r}" for r in today["reminders"][:10]) or "（无未完成待办）"
    projects_str = "\n".join(f"- {p}" for p in today["projects"]) or "（无进行中项目）"
    money_str = "\n".join(f"- {m}" for m in today["money"][:5]) or "（无近期记账）"

    ai_result = None
    if ai_cfg.get("enabled") and ai_cfg.get("key"):
        prompt = f"""你是用户的高效私人助理。根据以下数据，给出今天最值得做的3条务实建议。
要求：每条一句话，具体可执行，别空话套话。只输出3条，用数字1.2.3.编号，不要标题。

【未完成待办】
{reminders_str}

【项目进度】
{projects_str}

【近期记账】
{money_str}"""
        try:
            payload = json.dumps({
                "model": ai_cfg.get("model", "SenseChat-5"),
                "messages": [
                    {"role": "system", "content": "直接输出最终建议，不要任何思考过程或解释文字。"},
                    {"role": "user", "content": prompt}
                ],
                "temperature": 0.6,
                "max_tokens": 2000
            }).encode()
            req = urllib.request.Request(
                f"{ai_cfg.get('url')}/chat/completions",
                data=payload,
                headers={"Authorization": f"Bearer {ai_cfg.get('key')}", "Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                res = json.loads(r.read().decode())
                ai_result = _ai_msg_text(res)
        except Exception as e:
            logger.warning(f"AI 洞察生成失败，降级本地规则: {e}")

    if ai_result:
        return {"ok": True, "insight": ai_result, "model": ai_cfg.get("model")}

    # 降级：本地规则生成
    tips = []
    n_rem = len(today["reminders"])
    if n_rem > 0:
        tips.append(f"今天有 {n_rem} 项待办没完成，先挑最急的一件动手")
    else:
        tips.append("今天待办清空了，可以推进一个进行中的项目")
    # 找进度最低的项目
    if today["projects"]:
        lowest = min(today["projects"], key=lambda p: int(p.split(":")[-1].replace("%","").strip() or 0))
        tips.append(f"{lowest.split(':')[0]} 进度偏低，抽半小时推一推")
    else:
        tips.append("还没有项目在跟进，可以新建一个开始记录")
    if today["money"]:
        tips.append("记账有更新，注意核对金额和分类")
    else:
        tips.append("最近没记账，记得把开销随手记上")
    text = "\n".join(f"{i+1}. {t}" for i, t in enumerate(tips[:3]))
    return {"ok": True, "insight": text, "model": "本地规则"}


def _generate_review(done_tasks=None):
    """生成复盘。优先调 SenseNova；AI 不可用时降级为本地统计复盘"""
    cfg = load_config()
    ai_cfg = cfg.get("ai", {})

    # 收集数据
    week = _collect_week_data()
    tasks_str = "\n".join(f"- {t}" for t in (done_tasks or [])[:20]) or "（本周暂无已完成待办）"
    records_str = "\n".join(f"- {r}" for r in week["records"][:15]) or "（暂无近期记录）"
    projects_str = "\n".join(f"- {p}" for p in week["projects"]) or "（暂无项目进度）"

    ai_result = None
    if ai_cfg.get("enabled") and ai_cfg.get("key"):
        prompt = f"""你是一个高效的个人助理。请根据以下本周工作数据，生成一段简洁的复盘（200字以内）。
要求：①先总结完成情况（1-2句）；②提炼2-3个亮点或进展；③给出1-2条下周建议。语气务实、鼓励，别空话。

【本周已完成待办】
{tasks_str}

【近期记录】
{records_str}

【项目进度】
{projects_str}

直接输出复盘正文，不要标题，不要 markdown。"""
        try:
            payload = json.dumps({
                "model": ai_cfg.get("model", "SenseChat-5"),
                "messages": [
                    {"role": "system", "content": "直接输出复盘正文，不要任何思考过程或解释文字。"},
                    {"role": "user", "content": prompt}
                ],
                "temperature": 0.7,
                "max_tokens": 2000
            }).encode()
            req = urllib.request.Request(
                f"{ai_cfg.get('url')}/chat/completions",
                data=payload,
                headers={"Authorization": f"Bearer {ai_cfg.get('key')}", "Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                res = json.loads(r.read().decode())
                ai_result = _ai_msg_text(res)
        except Exception as e:
            logger.warning(f"AI 复盘生成失败，降级本地统计: {e}")

    if ai_result:
        return {"ok": True, "review": ai_result, "model": ai_cfg.get("model")}

    # 降级：本地统计复盘
    n_tasks = len(done_tasks or [])
    n_records = len(week.get("records", []))
    proj_lines = week.get("projects", [])
    avg = 0
    if proj_lines:
        try:
            avg = sum(int(p.split(":")[1].strip().rstrip("%")) for p in proj_lines) // len(proj_lines)
        except Exception:
            avg = 0
    parts = [f"本周完成待办 {n_tasks} 项，沉淀记录 {n_records} 条。"]
    if proj_lines:
        parts.append(f"在推进 {len(proj_lines)} 个项目，平均进度约 {avg}%。")
    if n_tasks == 0 and n_records == 0:
        parts.append("本周记录较少，下周可以从一个小目标开始，保持节奏。")
    else:
        parts.append("保持这个推进节奏，下周建议聚焦未完成的高优先级事项，把最关键的一件事先落地。")
    review = "".join(parts)
    return {"ok": True, "review": review, "model": "local-stats", "ai_available": False}


# ========== 自动归类落盘 (auto-file) ==========
# 置信度阈值: high/medium 自动归档, low 留在 inbox 等人工确认
AUTO_FILE_CONFIDENCE = {"high", "medium"}

def _match_project(record):
    """从记录文本/定位里匹配用户已有的项目名。命中返回项目名，否则 None。

    用途：AI 只会分到笼统的「A工地」，但用户的项目是「中海日立」这类具体名。
    这里按文本 + 定位（小区名/地址）去对 project_list，命中就把记录落到具体项目文件夹，
    这样工地页按项目名才查得到。
    """
    try:
        cfg = load_config()
        names = [str(n).strip() for n in (cfg.get("project_list") or []) if str(n).strip()]
        if not names:
            return None
        loc = record.get("location") or {}
        poi = loc.get("poi") or {}
        hay = " ".join([
            record.get("original_text") or "",
            loc.get("label") or "",
            loc.get("address") or "",
            poi.get("area") or "",
            poi.get("nearby") or "",
        ])
        if not hay.strip():
            return None
        # 长名字优先，避免短名把长名吃掉
        for nm in sorted(names, key=len, reverse=True):
            if len(nm) < 2:
                continue
            if nm.isdigit():
                # 纯数字项目名容易误伤，要求作为独立数字片段出现
                if re.search(r"(?<![0-9])" + re.escape(nm) + r"(?![0-9])", hay):
                    return nm
            elif nm in hay:
                return nm
        return None
    except Exception:
        return None


def auto_file_record(record, rpath=None):
    """对单条 inbox 记录做 AI 分析并自动归类落盘。
    返回 (状态, 目标route)。状态: filed=已自动归档, skipped=置信度低保留inbox, error=异常。
    rpath 为记录 JSON 文件当前路径（调用方传入，用于移动和写回）。
    """
    if record.get("route") != "inbox":
        return ("skipped", record.get("route"))
    # 已确认的不再动
    if record.get("review", {}).get("state") == "confirmed":
        return ("skipped", record.get("route"))
    # 记录可能已被删除（并发删除）→ 不再落盘，避免把删掉的记录复活
    if rpath is not None and not rpath.is_file():
        return ("skipped", "deleted")

    # 确保 analysis 存在（优先复用已有分析，节省 AI 调用）
    analysis = record.get("analysis") or {}
    labels = analysis.get("candidate_labels") or []
    if not labels:
        record = analyze(record)
        labels = record.get("analysis", {}).get("candidate_labels") or []

    if not labels:
        return ("skipped", "inbox")

    # 取第一个高/中置信度的目标
    target = None
    for lab in labels:
        if lab.get("confidence") in AUTO_FILE_CONFIDENCE:
            dest = lab.get("destination", "")
            # 跳过"待办候选"等非落盘目标
            if dest and dest not in ("inbox", "待办候选"):
                target = ROUTE_ALIASES.get(dest, dest)
                break

    if not target:
        # 置信度不够，留在 inbox，但把分析结果写回磁盘（便于人工确认时直接看）
        # 注意：analyze() 期间记录可能已被删除，写回前再查一次文件是否还在
        if rpath is not None and rpath.is_file():
            try:
                rpath.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception as e:
                logger.error(f"auto-file 写回分析失败: {e}")
        return ("skipped", "inbox")

    # 工地类目标：尝试精确匹配用户已有项目名（AI 只会给笼统的 A工地）
    if target:
        base = target.split(":", 1)[1] if target.startswith("project:") else target
        if base in ("A工地", "工地"):
            matched = _match_project(record)
            if matched:
                logger.info(f"项目名匹配: {base} -> {matched}")
                target = matched

    # 落盘到目标文件夹
    try:
        dest_folder = get_destination(target)
        record["route"] = target
        record["review"] = {
            "state": "auto_filed",
            "filed_at": datetime.now(timezone.utc).isoformat(),
            "destination": target,
            "method": "auto-file",
        }
        # 真正移动文件 + 写回元数据（仅当传入 rpath 时）
        if rpath is not None and rpath.is_file():
            new_path = dest_folder / rpath.name
            rpath.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            if rpath.resolve() != new_path.resolve():
                shutil.move(str(rpath), str(new_path))
        # 自动建提醒：若分析里提取到时间点，创建一条待办提醒
        try:
            _auto_create_reminder(record, target)
        except Exception as e:
            logger.warning(f"自动建提醒失败: {e}")
        return ("filed", target)
    except Exception as e:
        logger.error(f"auto-file 落盘失败: {e}")
        return ("error", target)


def _push_send(title, body):
    """向配置的推送渠道发送一条消息。返回 (ok, detail)。"""
    cfg = load_config()
    push = cfg.get("push", {}) or {}
    if not push.get("enabled"):
        return (False, "推送未启用")
    channel = (push.get("channel") or "wecom").strip()
    try:
        if channel == "wecom":
            url = push.get("webhook", "").strip()
            if not url:
                return (False, "企业微信webhook为空")
            data = json.dumps({"msgtype": "text", "text": {"content": f"{title}\n{body}"}}).encode()
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10)
            return (True, "wecom ok")
        elif channel == "serverchan":
            key = push.get("webhook", "").strip()  # 存 SCT key
            if not key:
                return (False, "Server酱key为空")
            qs = urllib.parse.urlencode({"title": title, "desp": body})
            url = f"https://sctapi.ftqq.com/{key}.send?{qs}"
            urllib.request.urlopen(url, timeout=10)
            return (True, "serverchan ok")
        elif channel == "bark":
            key = (push.get("bark_key") or push.get("webhook") or "").strip()
            if not key:
                return (False, "Bark key为空")
            url = f"https://api.day.app/{key}/{urllib.parse.quote(title)}/{urllib.parse.quote(body)}"
            urllib.request.urlopen(url, timeout=10)
            return (True, "bark ok")
        else:  # webhook 通用
            url = push.get("webhook", "").strip()
            if not url:
                return (False, "webhook为空")
            data = json.dumps({"title": title, "body": body}).encode()
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10)
            return (True, "webhook ok")
    except Exception as e:
        return (False, f"推送失败: {e}")


def _next_repeat(it):
    """根据 repeat 规则算出下一次待办（daily/weekly/monthly），due_time 顺延。"""
    rep = it.get("repeat")
    due = (it.get("due_time") or "").strip()
    if rep in (None, "", "none") or not due:
        return None
    try:
        base = datetime.strptime(due.replace(" ", "T")[:16], "%Y-%m-%dT%H:%M")
    except Exception:
        return None
    if rep == "daily":
        nxt = base + timedelta(days=1)
    elif rep == "weekly":
        nxt = base + timedelta(days=7)
    elif rep == "monthly":
        # 月份顺延，日数超界则用当月最后一天
        y, m = base.year, base.month + 1
        if m > 12:
            y, m = y + 1, 1
        import calendar
        d = min(base.day, calendar.monthrange(y, m)[1])
        nxt = base.replace(year=y, month=m, day=d)
    else:
        return None
    return {
        "id": f"rem-{now_stamp()}-{uuid.uuid4().hex[:6]}",
        "content": it.get("content", ""),
        "due_time": nxt.strftime("%Y-%m-%dT%H:%M"),
        "category": it.get("category", "待办"),
        "priority": it.get("priority", "normal"),
        "repeat": rep,
        "done": False,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "repeat_of": it.get("id", ""),
    }


def _reminder_watcher():
    """后台线程：每60秒检查到期未完成提醒，到点推送（服务端推送，不依赖浏览器开着）。"""
    notified = set()
    while True:
        try:
            items = load_reminders()
            now = datetime.now()
            for it in items:
                if not isinstance(it, dict) or it.get("done"):
                    continue
                rid = it.get("id", "")
                due = (it.get("due_time") or "").strip()
                if not due or rid in notified:
                    continue
                try:
                    t = datetime.strptime(due.replace(" ", "T")[:16], "%Y-%m-%dT%H:%M")
                except Exception:
                    continue
                # 到点且未推送
                if t <= now:
                    ok, detail = _push_send("⏰ 小雅待办到点", f"{it.get('content','')}\n截止 {due}")
                    notified.add(rid)
                    logger.info(f"提醒推送[{rid[:12]}]: {ok} {detail}")
        except Exception as e:
            logger.warning(f"提醒watch异常: {e}")
        time.sleep(60)


def _auto_create_reminder(record, target):
    """根据记录分析里的 due_time 自动创建一条待办提醒。已有提醒不重复创建。"""
    analysis = record.get("analysis") or {}
    fields = analysis.get("candidate_fields") or {}
    due_time = (fields.get("due_time") or "").strip()
    if not due_time:
        return
    # 简单格式校验：至少要 YYYY-MM-DD 开头
    if not re.match(r"^\d{4}-\d{2}-\d{2}", due_time):
        logger.warning(f"自动建提醒跳过，due_time 格式异常: {due_time}")
        return
    text = (record.get("original_text") or "").strip()
    if not text:
        return
    # 幂等：同一条记录（source_record_id）不重复建提醒
    rec_id = record.get("id", "")
    items = load_reminders()
    for it in items:
        if isinstance(it, dict) and it.get("source_record_id") == rec_id:
            return
    new_item = {
        "id": f"rem-{now_stamp()}-{uuid.uuid4().hex[:6]}",
        "content": text[:80],
        "due_time": due_time,
        "category": target,
        "done": False,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_record_id": rec_id,
        "auto": True,
    }
    items.insert(0, new_item)
    save_reminders(items)
    logger.info(f"自动建提醒: {new_item['id']} 截止 {due_time} <- 记录 {rec_id[:8]}")


def _bg_autofile_by_id(record_id):
    """后台线程：按 id 重新定位记录并自动归类落盘（收集后异步触发用）。"""
    try:
        # 先补小区/路口再归档，避免两个线程抢同一个文件互相覆盖
        _enrich_poi_bg(record_id)
        rpath, rec = find_record(record_id)
        if not rec:
            return
        if rec.get("route") != "inbox":
            return
        status, target = auto_file_record(rec, rpath=rpath)
        logger.info(f"capture 自动归类[{record_id[:8]}]: {status} -> {target}")
    except Exception as e:
        logger.error(f"capture 自动归类异常[{record_id[:8]}]: {e}")


# ---- 电脑屏幕（PC 端 pc_screen_agent.py 推流，小雅内嵌 MJPEG）----
SCREEN = {"frame": b"", "seq": 0, "ts": 0.0, "fps": 0.0, "want_w": 0, "want_fps": 0}
SCREEN_COND = threading.Condition()
SCREEN_MAX_BYTES = 8 * 1024 * 1024

# 远程操控指令队列（PC 端轮询取走）
SCREEN_CMDS = []
SCREEN_CMDS_LOCK = threading.Lock()
SCREEN_CMDS_MAX = 200


class Handler(BaseHTTPRequestHandler):
    server_version = "PersonalSecretary/0.1.35"

    def log_message(self, fmt, *args):
        return

    # ========== 认证 ==========
    def check_auth(self):
        """检查 Bearer Token 认证。健康检查和无API静态资源无需认证。"""
        path = urlparse(self.path).path
        if not path.startswith("/api/"):
            return True  # 静态资源无需认证
        if path == "/api/health":
            return True  # 健康检查无需认证
        # Passkey 生物识别登录：本身即认证手段，放行（注册仍需已登录）
        if path in ("/api/passkey/login/begin", "/api/passkey/login/finish"):
            return True
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
            return hmac.compare_digest(token, AUTH_TOKEN)
        # 摄像头 / 文件：<img>、<video>、<audio> 加载媒体带不了 Authorization 头，
        # 允许 ?token= 查询串（仅限这两个前缀，其他接口仍强制 Bearer）
        if path.startswith("/api/camera/") or path.startswith("/api/files/") or path.startswith("/api/screen/"):
            tk = (parse_qs(urlparse(self.path).query).get("token") or [""])[0]
            if tk:
                return hmac.compare_digest(tk, AUTH_TOKEN)
        return False

    # ========== 商业级：登录失败限流 ==========
    # 同一 IP 连续失败 5 次 → 锁 60 秒（防止暴力破解）
    _auth_fail = {}          # ip -> (count, first_ts)
    _AUTH_MAX_FAIL = 5
    _AUTH_LOCK_SEC = 60

    def _auth_rate_limited(self):
        ip = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip() or self.client_address[0]
        cnt, ts = self._auth_fail.get(ip, (0, 0))
        if cnt >= self._AUTH_MAX_FAIL and (time.time() - ts) < self._AUTH_LOCK_SEC:
            return True
        if (time.time() - ts) > self._AUTH_LOCK_SEC:
            self._auth_fail.pop(ip, None)
        return False

    def _auth_clear(self):
        ip = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip() or self.client_address[0]
        self._auth_fail.pop(ip, None)

    def _auth_record_fail(self):
        ip = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip() or self.client_address[0]
        cnt, ts = self._auth_fail.get(ip, (0, time.time()))
        if (time.time() - ts) > self._AUTH_LOCK_SEC:
            cnt, ts = 0, time.time()
        self._auth_fail[ip] = (cnt + 1, ts)

    def require_auth(self):
        # 先认证：成功就放行并清零失败计数（不能因为之前输错过一次就锁住合法用户）
        if self.check_auth():
            self._auth_clear()
            return True
        # 失败才计次，超限才锁
        if self._auth_rate_limited():
            self.send_json(429, {"ok": False, "error": "认证失败次数过多，请 60 秒后再试"})
            return False
        self._auth_record_fail()
        self.send_json(401, {"ok": False, "error": "未认证，请提供有效的 Bearer Token"})
        return False

    # ========== CORS ==========
    # ========== 商业级：安全响应头 ==========
    def set_security_headers(self):
        """安全响应头（商业级基线）。

        CSP 里 script/style 允许 inline：小雅页面有 2 段内联脚本 + 581 处内联样式，
        收紧会直接把功能打坏。但 default-src 收紧到 'self'，外部脚本/图片仍被拦。
        """
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Permissions-Policy", "geolocation=(self), microphone=(self), camera=(self)")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; "
                         "script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; "
                         "img-src 'self' data: blob:; "
                         "media-src 'self' blob:; "
                         "connect-src 'self'; "
                         "frame-ancestors 'self'; "
                         "base-uri 'self'")

    # ========== 商业级：gzip 压缩 ==========
    def _maybe_gzip(self, body, content_type):
        """文本类响应按需 gzip（index.html 371KB → 85KB）。"""
        if "gzip" not in (self.headers.get("Accept-Encoding") or "").lower():
            return body, False
        if len(body) < 1024:
            return body, False
        ct = (content_type or "").lower()
        if not any(x in ct for x in ("text/", "application/json", "javascript", "xml", "svg")):
            return body, False
        try:
            out = gzip.compress(body, compresslevel=6)
            if len(out) < len(body):
                return out, True
        except Exception:
            pass
        return body, False

    def set_cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin in CORS_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type,X-Secretary-Route,Authorization")
            self.send_header("Access-Control-Max-Age", "86400")
        # 如果不在白名单，不设置 CORS 头，浏览器会阻止跨域

    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        ct = "application/json; charset=utf-8"
        body, gz = self._maybe_gzip(body, ct)
        self.send_response(status)
        self.send_header("Content-Type", ct)
        if gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.set_cors_headers()
        self.set_security_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---- 摄像头（宿主机 camera_service.py 提供 MJPEG 流，容器经网桥代理）----
    CAMERA_SVC = os.environ.get("CAMERA_SVC_URL", "http://172.17.0.1:18900")

    def _cam_proxy_json(self, sub):
        try:
            req = urllib.request.Request(self.CAMERA_SVC + sub)
            with urllib.request.urlopen(req, timeout=5) as r:
                body = r.read()
            return self.send_json(200, json.loads(body.decode("utf-8", "ignore")))
        except Exception as e:
            return self.send_json(503, {"ok": False, "error": f"摄像头服务不可用: {e}"})

    def _cam_snapshot(self):
        try:
            req = urllib.request.Request(self.CAMERA_SVC + "/snapshot")
            with urllib.request.urlopen(req, timeout=8) as r:
                data = r.read()
        except Exception as e:
            return self.send_json(503, {"ok": False, "error": f"摄像头不可用: {e}"})
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _cam_stream(self):
        try:
            req = urllib.request.Request(self.CAMERA_SVC + "/stream")
            up = urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            return self.send_json(503, {"ok": False, "error": f"摄像头不可用: {e}"})
        try:
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                chunk = up.read(4096)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except Exception:
            pass
        finally:
            try:
                up.close()
            except Exception:
                pass

    def _cam_proxy_post(self, sub, timeout=20):
        try:
            req = urllib.request.Request(self.CAMERA_SVC + sub, data=b"{}", method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "ignore"))
        except Exception as e:
            return {"ok": False, "error": f"摄像头服务不可用: {e}"}

    def _cam_record_start(self):
        return self.send_json(200, self._cam_proxy_post("/record/start"))

    def _cam_record_stop(self):
        d = self._cam_proxy_post("/record/stop", timeout=30)
        if not d.get("ok"):
            return self.send_json(200, d)
        rel = d.get("file") or ""
        raw = DATA_DIR / rel
        if not rel or not raw.exists():
            return self.send_json(200, {"ok": False, "error": "录像文件不存在"})
        text = "摄像头录像 " + datetime.now().strftime("%Y/%m/%d %H:%M:%S")
        try:
            rec = write_record("inbox", text, files_list=[{
                "raw_path": raw,
                "filename": d.get("name") or raw.name,
                "content_type": "video/mp4",
            }], client_geo={})
        except Exception as e:
            return self.send_json(200, {"ok": False, "error": f"保存录像失败: {e}"})
        return self.send_json(200, {"ok": True, "id": rec.get("id"), "file": rel,
                                    "duration": d.get("duration"), "size": d.get("size")})

    # ---- 电脑屏幕（PC 推流 -> 小雅 MJPEG）----
    def _screen_push(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        if n <= 0 or n > SCREEN_MAX_BYTES:
            return self.send_json(400, {"ok": False, "error": "空帧或帧过大"})
        data = self.rfile.read(n)
        if not data.startswith(b"\xff\xd8\xff"):
            return self.send_json(400, {"ok": False, "error": "不是 JPEG"})
        now = time.time()
        with SCREEN_COND:
            prev = SCREEN["ts"]
            SCREEN["frame"] = data
            SCREEN["seq"] += 1
            if prev and now > prev:
                inst = 1.0 / (now - prev)
                SCREEN["fps"] = round(inst if SCREEN["fps"] <= 0 else SCREEN["fps"] * 0.8 + inst * 0.2, 1)
            SCREEN["ts"] = now
            SCREEN_COND.notify_all()
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _screen_status(self):
        with SCREEN_COND:
            age = (time.time() - SCREEN["ts"]) if SCREEN["ts"] else -1
            alive = bool(SCREEN["frame"]) and age < 5
            return self.send_json(200, {"ok": True, "alive": alive,
                                        "fps": SCREEN["fps"],
                                        "age": round(age, 1) if age >= 0 else None,
                                        "size": len(SCREEN["frame"]),
                                        "want_w": SCREEN.get("want_w", 0),
                                        "want_fps": SCREEN.get("want_fps", 0)})

    def _screen_stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        seen = -1
        try:
            while True:
                with SCREEN_COND:
                    if SCREEN["seq"] == seen:
                        SCREEN_COND.wait(timeout=15)   # 无新帧时等一会，防死循环
                    data, seen = SCREEN["frame"], SCREEN["seq"]
                if data:
                    self.wfile.write(
                        b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                        + str(len(data)).encode()
                        + b"\r\n\r\n" + data + b"\r\n"
                    )
                    self.wfile.flush()
        except Exception:
            pass

    def _screen_snapshot(self):
        with SCREEN_COND:
            data = SCREEN["frame"]
        if not data:
            return self.send_json(404, {"ok": False, "error": "还没有画面，先在 PC 上运行 pc_screen_agent.py"})
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    # ---- 远程操控：指令入队 / PC 取走 ----
    def _screen_cmd_post(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8")) if 0 < n <= 65536 else {}
        except Exception:
            body = {}
        cmd = body.get("cmd") if isinstance(body, dict) else None
        if not isinstance(cmd, dict) or not cmd.get("type"):
            return self.send_json(400, {"ok": False, "error": "指令格式不对"})
        with SCREEN_CMDS_LOCK:
            if len(SCREEN_CMDS) >= SCREEN_CMDS_MAX:
                SCREEN_CMDS.pop(0)
            SCREEN_CMDS.append(cmd)
        return self.send_json(200, {"ok": True})

    def _screen_config(self):
        """前端按显示尺寸告诉后端需要多高的推流分辨率（全屏/横屏 → hi）"""
        qs = parse_qs(urlparse(self.path).query)
        mode = (qs.get("mode") or [""])[0]
        if mode == "hi":
            SCREEN["want_w"] = 2560
            SCREEN["want_fps"] = 8
        elif mode == "lo":
            SCREEN["want_w"] = 1280
            SCREEN["want_fps"] = 12
        return self.send_json(200, {"ok": True, "want_w": SCREEN.get("want_w", 0),
                                    "want_fps": SCREEN.get("want_fps", 0)})

    def _screen_cmds_get(self):
        with SCREEN_CMDS_LOCK:
            cmds = list(SCREEN_CMDS)
            SCREEN_CMDS.clear()
        return self.send_json(200, {"ok": True, "cmds": cmds,
                                    "want_w": SCREEN.get("want_w", 0),
                                    "want_fps": SCREEN.get("want_fps", 0)})

    def do_OPTIONS(self):
        self.send_response(204)
        self.set_cors_headers()
        self.end_headers()

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if not self.require_auth():
            return

        try:
            if path == "/api/liangfang/folders":
                folders = []
                if LF_FILES.is_dir():
                    for d in sorted(LF_FILES.iterdir()):
                        if d.is_dir():
                            folders.append(d.name)
                            for sub in sorted(d.iterdir()):
                                if sub.is_dir():
                                    folders.append(d.name + "/" + sub.name)
                return self.send_json(200, {"ok": True, "folders": folders})

            if path == "/api/liangfang/list":
                recs = []
                for f in sorted(LF_REC.glob("*.json")):
                    try:
                        d = json.loads(f.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    recs.append({
                        "id": d.get("id") or f.stem,
                        "project": d.get("project") or "",
                        "createdAt": d.get("createdAt") or 0,
                        "syncedAt": d.get("syncedAt") or 0,
                        "annotations": len(d.get("annotations") or []),
                        "hasImage": (LF_FILES / str(d.get("folder") or "量房宝") / (f.stem + ".jpg")).is_file() or (LF_IMG / (f.stem + ".jpg")).is_file(),
                    })
                recs.sort(key=lambda r: r.get("createdAt") or 0, reverse=True)
                return self.send_json(200, {"ok": True, "records": recs})

            if path == "/api/camera/status":
                return self._cam_proxy_json("/status")
            if path == "/api/camera/snapshot":
                return self._cam_snapshot()
            if path == "/api/camera/stream":
                return self._cam_stream()
            if path == "/api/screen/status":
                return self._screen_status()
            if path == "/api/screen/stream":
                return self._screen_stream()
            if path == "/api/screen/snapshot":
                return self._screen_snapshot()
            if path == "/api/screen/cmds":
                return self._screen_cmds_get()
            if path == "/api/screen/config":
                return self._screen_config()

            if path == "/api/logs":
                log_entries = []
                log_file = LOG_DIR / "app.log"
                if log_file.exists():
                    with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
                        lines = f.readlines()
                        log_entries = [l.strip() for l in lines[-100:]]
                if not log_entries:
                    records = load_recent_records(limit=25)
                    for r in records:
                        t = r.get("received_at", "")[:19].replace("T", " ")
                        rt = r.get("route", "inbox")
                        txt = (r.get("original_text") or r.get("original_filename") or "多媒体数据")[:30]
                        log_entries.append(f"[{t}] [CAPTURE:{rt}] {txt} (ID: {r.get('id','')[:8]})")
                return self.send_json(200, {"ok": True, "logs": log_entries})

            if path == "/api/accounts":
                cfg = load_config()
                alist = cfg.get("account_categories", ["日常餐饮", "差旅交通", "工程采购", "办公开销"])
                return self.send_json(200, {"ok": True, "categories": alist})

            m = re.fullmatch(r"/api/records/([^/]+)", path)
            if m:
                rpath, record = find_record(m.group(1))
                if not record:
                    return self.send_json(404, {"ok": False, "error": "record not found"})
                return self.send_json(200, {"ok": True, "record": record})

            if path == "/api/accounting-summary":
                # 记账汇总：按月/分类/方向统计。金额在 analysis.candidate_fields
                from collections import defaultdict
                qs = parse_qs(parsed.query)
                month_filter = qs.get("month", [""])[0]  # YYYY-MM，空=全部
                rows = []
                adir = DATA_DIR / "accounting"
                if adir.is_dir():
                    for fp in adir.glob("*.json"):
                        try:
                            d = json.loads(fp.read_text(encoding="utf-8"))
                        except Exception:
                            continue
                        cf = ((d.get("analysis") or {}).get("candidate_fields") or {})
                        amt_raw = cf.get("amount")
                        try:
                            amt = float(amt_raw) if amt_raw not in (None, "", "null") else 0.0
                        except (ValueError, TypeError):
                            amt = 0.0
                        if amt <= 0:
                            continue
                        received = d.get("received_at", "") or ""
                        month = received[:7]  # YYYY-MM
                        if month_filter and month != month_filter:
                            continue
                        direction = (cf.get("direction") or "expense").lower()
                        rows.append({
                            "id": d.get("id"),
                            "month": month,
                            "amount": amt,
                            "direction": direction,
                            "merchant": cf.get("merchant") or "",
                            "payment_method": cf.get("payment_method") or "",
                            "text": (d.get("original_text") or "")[:60],
                        })
                total_income = sum(r["amount"] for r in rows if r["direction"] == "income")
                total_expense = sum(r["amount"] for r in rows if r["direction"] != "income")
                by_month = defaultdict(lambda: {"income": 0.0, "expense": 0.0, "count": 0})
                for r in rows:
                    m2 = by_month[r["month"]]
                    if r["direction"] == "income":
                        m2["income"] += r["amount"]
                    else:
                        m2["expense"] += r["amount"]
                    m2["count"] += 1
                by_pay = defaultdict(float)
                for r in rows:
                    if r["direction"] != "income":
                        by_pay[r["payment_method"] or "未标注"] += r["amount"]
                months = [
                    {"month": k, "income": round(v["income"], 2), "expense": round(v["expense"], 2), "count": v["count"]}
                    for k, v in sorted(by_month.items(), reverse=True)
                ]
                pay_list = [{"method": k, "amount": round(v, 2)} for k, v in sorted(by_pay.items(), key=lambda x: -x[1])]
                return self.send_json(200, {
                    "ok": True,
                    "count": len(rows),
                    "total_income": round(total_income, 2),
                    "total_expense": round(total_expense, 2),
                    "balance": round(total_income - total_expense, 2),
                    "by_month": months,
                    "by_payment": pay_list,
                })
            if path == "/api/projects":
                cfg = load_config()
                plist = cfg.get("project_list", ["A工地"])
                prog = cfg.get("project_progress", {})
                return self.send_json(200, {"ok": True, "projects": plist,
                                            "progress": {p: int(prog.get(p, 0)) for p in plist}})

            if path == "/api/health":
                cfg = load_config()
                return self.send_json(200, {
                    "ok": True, "service": "personal-secretary",
                    "version": "0.1.35", "capture": "L0",
                    "ai_enabled": cfg.get("ai", {}).get("enabled", False)
                })

            if path == "/api/media-audit":
                """媒体库体检报告（media_audit.py 生成）"""
                try:
                    mp = DATA_DIR / "media-audit.json"
                    if mp.is_file():
                        import json as _json
                        payload = _json.loads(mp.read_text(encoding="utf-8"))
                        return self.send_json(200, {"ok": True, "report": payload})
                    return self.send_json(200, {"ok": False, "error": "尚无体检报告"})
                except Exception as e:
                    return self.send_json(200, {"ok": False, "error": str(e)})

            if path == "/api/nas-health":
                """NAS 健康巡检数据（由 nas-health.service 每 5 分钟生成）"""
                try:
                    hp = DATA_DIR / "nas-health.json"
                    if hp.is_file():
                        import json as _json
                        payload = _json.loads(hp.read_text(encoding="utf-8"))
                        return self.send_json(200, {"ok": True, "health": payload})
                    return self.send_json(200, {"ok": False, "error": "尚无巡检数据"})
                except Exception as e:
                    return self.send_json(200, {"ok": False, "error": str(e)})

            if path == "/api/passkeys":
                """已注册的 Passkey 列表（不含敏感公钥）"""
                keys = wa.list_passkeys()
                slim = [{"id": k["id"], "created_at": k.get("created_at"), "rp_id": k.get("rp_id")}
                        for k in keys]
                return self.send_json(200, {"ok": True, "passkeys": slim})

            if path == "/api/briefing":
                """今日简报: 实时行情+天气+新闻,并行抓取,失败项如实标注"""
                results = {}
                def run(key, fn):
                    try:
                        results[key] = fn()
                    except Exception as e:
                        results[key] = {"ok": False, "error": "获取失败"}
                        logger.warning(f"简报-{key}失败: {e}")
                threads = [
                    threading.Thread(target=run, args=("quotes", _get_quotes)),
                    threading.Thread(target=run, args=("weather", _get_weather)),
                    threading.Thread(target=run, args=("news", _get_news)),
                ]
                for t in threads: t.start()
                for t in threads: t.join(timeout=15)
                quotes = results.get("quotes", [])
                return self.send_json(200, {
                    "ok": True,
                    "quotes": quotes if isinstance(quotes, list) else [],
                    "weather": results.get("weather", {"ok": False, "error": "获取失败"}),
                    "news": results.get("news", {"ok": False, "items": [], "error": "获取失败"}),
                    "lunar": _lunar_info(),
                    "updated_at": datetime.now().strftime("%H:%M"),
                })


            if path == "/api/config":
                cfg = load_config()
                safe_cfg = json.loads(json.dumps(cfg))
                if safe_cfg.get("ai", {}).get("key"):
                    k = safe_cfg["ai"]["key"]
                    safe_cfg["ai"]["key_masked"] = k[:6] + "..." + k[-4:] if len(k) > 10 else "***"
                    safe_cfg["ai"]["key"] = ""  # 不返回完整 key
                safe_cfg["news_cats_all"] = NEWS_CATS_ALL  # 前端据此渲染勾选框
                return self.send_json(200, {"ok": True, "config": safe_cfg})

            if path == "/api/reminders":
                items = load_reminders()
                _prio = {"high": 0, "normal": 1, "low": 2}
                items.sort(key=lambda x: (x.get("done", False), _prio.get(x.get("priority", "normal"), 1), x.get("due_time", "") or "9999"))
                return self.send_json(200, {"ok": True, "reminders": items})

            if path == "/api/recent":
                qs = parse_qs(parsed.query)
                limit = min(int(qs.get("limit", ["50"])[0]), 500)
                route_filter = qs.get("route", [None])[0]
                kw = qs.get("q", [""])[0].strip().lower()

                records = []
                for p, data in all_records():
                    if route_filter and data.get("route") != route_filter:
                        continue
                    if kw:
                        txt = (data.get("original_text") or "").lower()
                        fname = (data.get("original_filename") or "").lower()
                        route_s = (data.get("route") or "").lower()
                        if kw not in txt and kw not in fname and kw not in route_s:
                            continue
                    records.append(data)
                records.sort(key=lambda x: x.get("received_at", ""), reverse=True)
                return self.send_json(200, {"ok": True, "records": records[:limit], "total": len(records)})

            if path == "/api/export":
                # 导出全部数据为 JSON（含元数据，不含原始附件内容）
                records = list(all_records())
                exported = {
                    "exported_at": datetime.now(timezone.utc).isoformat(),
                    "version": "0.1.35",
                    "config": load_config(),
                    "reminders": load_reminders(),
                    "records": [data for _, data in records],
                }
                return self.send_json(200, {"ok": True, "export": exported})
            if path == "/api/backup":
                cfg = load_config()
                wdav = cfg.get("webdav", {})
                backup_log = DATA_DIR / "logs" / "backup.log"
                last_line = ""
                if backup_log.exists():
                    lines = backup_log.read_text(errors='replace').strip().splitlines()
                    last_line = lines[-1] if lines else ""
                return self.send_json(200, {
                    "ok": True,
                    "webdav_enabled": wdav.get("enabled", False),
                    "webdav_url": wdav.get("url", ""),
                    "last_backup": last_line,
                })



            if path.startswith("/api/files/"):
                rel = path[len("/api/files/"):]
                fpath = DATA_DIR / rel
                if fpath.is_file() and fpath.resolve().is_relative_to(DATA_DIR.resolve()):
                    data = fpath.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", mimetypes.guess_type(str(fpath))[0] or "application/octet-stream")
                    self.set_cors_headers()
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                return self.send_error(404)

            if path.startswith("/api/"):
                return self.send_json(404, {"ok": False, "error": "接口不存在"})

            host = (self.headers.get("Host") or "").split(":")[0].lower()
            fpath = (path.lstrip("/") or "index.html")
            if host.startswith("lf.") and fpath in ("index.html",):
                fpath = "liangfang/index.html"
            if fpath in ("liangfang", "liangfang/"):
                fpath = "liangfang/index.html"
            file = WEB_DIR / fpath
            if not file.is_file() or not file.resolve().is_relative_to(WEB_DIR.resolve()):
                return self.send_error(404)
            data = file.read_bytes()
            ct = mimetypes.guess_type(str(file))[0] or "application/octet-stream"
            data, gz = self._maybe_gzip(data, ct)
            self.send_response(200)
            self.send_header("Content-Type", ct)
            if gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.set_cors_headers()
            self.set_security_headers()
            # HTML 入口禁缓存，确保改动即时生效（根治手机端缓存旧版）
            if fpath == "index.html" or fpath.endswith(".html"):
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
            else:
                self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        except Exception as e:
            logger.error(f"GET 异常: {path} - {e}")
            self.send_json(500, {"ok": False, "error": str(e)})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if not self.require_auth():
            return

        if path == "/api/session/cookie":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length > 0:
                    self.rfile.read(length)
                self.send_response(200)
                self.send_header("Set-Cookie",
                    "xy_tk=" + AUTH_TOKEN +
                    "; Domain=.keyi.de5.net; Path=/; Max-Age=31536000; Secure; SameSite=Lax")
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                body = json.dumps({"ok": True}).encode()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            except Exception as e:
                return self.send_json(500, {"ok": False, "error": str(e)})

        if path == "/api/liangfang/upload":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 60 * 1024 * 1024:
                    return self.send_json(413, {"ok": False, "error": "请求体过大或为空"})
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                rec_id = str(body.get("id") or "")
                if not LF_ID_RE.match(rec_id):
                    return self.send_json(400, {"ok": False, "error": "id 不合法"})
                m = re.match(r"^data:image/(jpeg|jpg|png|webp);base64,(.+)$", str(body.get("image") or ""), re.S)
                if not m:
                    return self.send_json(400, {"ok": False, "error": "image 不是合法图片"})
                raw = base64.b64decode(m.group(2))
                if len(raw) > 12 * 1024 * 1024:
                    return self.send_json(413, {"ok": False, "error": "图片超过 12MB"})
                folder = _lf_safe_folder(body.get("folder") or "量房宝")
                dest = LF_FILES / folder
                dest.mkdir(parents=True, exist_ok=True)
                (dest / (rec_id + ".jpg")).write_bytes(raw)
                meta = {k: body.get(k) for k in ("id", "project", "createdAt", "w", "h",
                                                "annotations", "calibration", "thumb")}
                meta["id"] = rec_id
                meta["folder"] = folder
                meta["syncedAt"] = int(time.time())
                (LF_REC / (rec_id + ".json")).write_text(
                    json.dumps(meta, ensure_ascii=False), encoding="utf-8")
                return self.send_json(200, {"ok": True, "id": rec_id, "size": len(raw)})
            except Exception as e:
                return self.send_json(500, {"ok": False, "error": str(e)})

        if path == "/api/liangfang/photo":
            """把带标注/水印的成品 JPEG 存到 NAS 指定文件夹。"""
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 30 * 1024 * 1024:
                    return self.send_json(413, {"ok": False, "error": "请求体过大或为空"})
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                folder = _lf_safe_folder(body.get("folder") or "量房宝")
                filename = _lf_safe_filename(body.get("filename") or "liangfang.jpg")
                m = re.match(r"^data:image/(jpeg|jpg|png);base64,(.+)$", str(body.get("image") or ""), re.S)
                if not m:
                    return self.send_json(400, {"ok": False, "error": "image 不是合法图片"})
                raw = base64.b64decode(m.group(2))
                if len(raw) > 15 * 1024 * 1024:
                    return self.send_json(413, {"ok": False, "error": "图片超过 15MB"})
                dest = LF_FILES / folder
                dest.mkdir(parents=True, exist_ok=True)
                (dest / filename).write_bytes(raw)
                rel = "liangfang/files/" + folder + "/" + filename
                return self.send_json(200, {"ok": True, "path": rel, "folder": folder,
                                            "filename": filename, "size": len(raw)})
            except ValueError as e:
                return self.send_json(400, {"ok": False, "error": str(e)})
            except Exception as e:
                return self.send_json(500, {"ok": False, "error": str(e)})

        if path == "/api/liangfang/delete":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                rec_id = str(body.get("id") or "")
                if not LF_ID_RE.match(rec_id):
                    return self.send_json(400, {"ok": False, "error": "id 不合法"})
                for f in (LF_REC / (rec_id + ".json"), LF_IMG / (rec_id + ".jpg")):
                    try:
                        f.unlink()
                    except FileNotFoundError:
                        pass
                return self.send_json(200, {"ok": True, "id": rec_id})
            except Exception as e:
                return self.send_json(500, {"ok": False, "error": str(e)})

        if path == "/api/camera/record/start":
            return self._cam_record_start()
        if path == "/api/camera/record/stop":
            return self._cam_record_stop()
        if path == "/api/screen/push":
            return self._screen_push()
        if path == "/api/screen/cmd":
            return self._screen_cmd_post()

        # ========== Passkey / WebAuthn 端点 ==========
        def _rp_id():
            """RP ID = 浏览器访问的主机名（Passkey 严格绑定域名）"""
            host = (self.headers.get("Host") or "").split(":")[0]
            return host

        def _read_body():
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                # 畸形 JSON 直接当空体处理，交给调用方返回 400，而不是抛 500
                return {}

        if path == "/api/ask":
            """自然语言查询：基于工作台真实数据回答问题"""
            length = int(self.headers.get("Content-Length", "0"))
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                question = (body.get("question") or "").strip()
                if not question:
                    return self.send_json(400, {"ok": False, "error": "问题不能为空"})
                cfg = load_config()
                ai_cfg = cfg.get("ai", {})
                if not (ai_cfg.get("enabled") and ai_cfg.get("key")):
                    return self.send_json(200, {"ok": False, "error": "AI 未启用，请先在设置中配置 API Key"})
                context = build_ask_context(cfg)
                prompt = (
                    "你是个人工作台助手「小雅」。请严格根据用户提供的真实数据回答问题，"
                    "不要编造数据；数据里没有的就说不知道。回答简洁、口语化、用中文。\n\n"
                    "【工作台数据】\n" + context[:6000] + "\n\n【用户问题】\n" + question
                )
                payload = json.dumps({
                    "model": ai_cfg.get("model", "sensenova-6.8-flash-lite"),
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.3,
                    "max_tokens": 2000
                }).encode()
                req = urllib.request.Request(
                    f"{ai_cfg.get('url')}/chat/completions",
                    data=payload,
                    headers={"Authorization": f"Bearer {ai_cfg.get('key')}", "Content-Type": "application/json"}
                )
                with urllib.request.urlopen(req, timeout=60) as r:
                    res = json.loads(r.read().decode())
                answer = _ai_msg_text(res)
                return self.send_json(200, {"ok": True, "answer": answer, "model": ai_cfg.get("model")})
            except Exception as e:
                return self.send_json(200, {"ok": False, "error": str(e)})

        if path == "/api/jarvis-brief":
            """小雅先开口：基于真实数据说一句今天该关注的事。"""
            try:
                today = datetime.now().strftime("%Y-%m-%d")
                rems = [r for r in load_reminders() if isinstance(r, dict) and not r.get("done")]
                today_items = [r for r in rems if (r.get("due_time") or "").startswith(today)]
                overdue = [r for r in rems if (r.get("due_time") or "")[:10] and (r.get("due_time") or "")[:10] < today]
                later = [r for r in rems if (r.get("due_time") or "")[:10] and (r.get("due_time") or "")[:10] > today]

                def brief_of(r):
                    return {
                        "id": r.get("id"),
                        "content": (r.get("content") or "")[:60],
                        "due_time": r.get("due_time") or "",
                        "category": r.get("category") or "",
                    }

                if overdue:
                    line = "有 %d 件已经过期没处理，先看这个：" % len(overdue)
                    items = [brief_of(r) for r in overdue[:3]]
                elif today_items:
                    line = "今天有 %d 件事要做：" % len(today_items)
                    items = [brief_of(r) for r in today_items[:3]]
                elif later:
                    nxt = sorted(later, key=lambda r: r.get("due_time") or "")[0]
                    line = "今天没安排。最近一件是 %s：%s" % (
                        (nxt.get("due_time") or "")[:16].replace("T", " "), (nxt.get("content") or "")[:30])
                    items = []
                else:
                    line = "今天没安排，也没有欠着的待办。有事直接跟我说。"
                    items = []
                return self.send_json(200, {"ok": True, "line": line, "items": items,
                                            "counts": {"today": len(today_items), "overdue": len(overdue), "later": len(later)}})
            except Exception as e:
                return self.send_json(200, {"ok": False, "error": str(e)})

        if path == "/api/jarvis":
            """一句话进来：自动判断「办事」还是「问事」，办完直接回话。"""
            length = int(self.headers.get("Content-Length", "0"))
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                msg = (body.get("message") or "").strip()
                if not msg:
                    return self.send_json(400, {"ok": False, "error": "说点什么"})
                cfg = load_config()

                # ---- 意图判断 ----
                ask_words = ("多少", "哪些", "哪个", "几笔", "怎么样", "如何", "什么时候", "谁", "为什么",
                             "还剩", "还差", "欠", "查一下", "统计", "汇总", "有没有", "是不是", "多少钱")
                cmd_words = ("提醒我", "记一下", "记住", "帮我记", "安排", "通知")
                is_ask = (msg.endswith("?") or msg.endswith("？") or any(w in msg for w in ask_words))
                if any(w in msg for w in cmd_words):
                    is_ask = False

                # ---- 用户在回答我的反问：把补充说明合并后重新判断 ----
                pending = (body.get("pending_record") or "").strip()
                if pending:
                    rpath, rec = find_record(pending)
                    if rec:
                        merged = (rec.get("original_text") or "") + "  【补充说明】" + msg
                        rec["original_text"] = merged
                        rec["route"] = "inbox"
                        rec.pop("review", None)
                        if rpath is not None:
                            rpath.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
                        rec = analyze(rec)
                        status, target = auto_file_record(rec, rpath=rpath)
                        if status == "filed":
                            reply = "明白了，记到「%s」了。" % target
                        else:
                            reply = "还是没看准。你说的是要记账、记工地，还是留作备忘？"
                        return self.send_json(200, {"ok": True, "intent": "record", "reply": reply,
                                                    "target": target, "status": status,
                                                    "need_ask": status != "filed", "pending_record": rec.get("id")})
                    return self.send_json(200, {"ok": True, "intent": "record",
                                                "reply": "那条我找不到了，你再发一次吧。"})

                if is_ask:
                    ai_cfg = cfg.get("ai", {})
                    if not (ai_cfg.get("enabled") and ai_cfg.get("key")):
                        return self.send_json(200, {"ok": True, "intent": "ask",
                                                    "reply": "AI 还没配好，我现在答不了。去设置里填一下 API Key。"})
                    context = build_ask_context(cfg)
                    prompt = ("你是个人助手「小雅」。严格根据下面的真实数据回答，不要编造；数据里没有就说不知道。"
                              "回答口语化、一两句话、用中文。\n\n【工作台数据】\n" + context[:6000] +
                              "\n\n【用户问题】\n" + msg)
                    payload = json.dumps({
                        "model": ai_cfg.get("model", "sensenova-6.8-flash-lite"),
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.3, "max_tokens": 2000
                    }).encode()
                    req = urllib.request.Request(
                        f"{ai_cfg.get('url')}/chat/completions", data=payload,
                        headers={"Authorization": f"Bearer {ai_cfg.get('key')}", "Content-Type": "application/json"})
                    with urllib.request.urlopen(req, timeout=60) as r:
                        res = json.loads(r.read().decode())
                    answer = _ai_msg_text(res)
                    return self.send_json(200, {"ok": True, "intent": "ask", "reply": answer})

                # ---- 办事：写记录 + 同步分类归档 ----
                rec = write_record("inbox", msg, files_list=[], client_geo={})
                rpath = None
                for p, d in all_records():
                    if d.get("id") == rec.get("id"):
                        rpath = p
                        break
                status, target = auto_file_record(rec, rpath=rpath)
                if status == "filed":
                    reply = "记到「%s」了。" % target
                    need_ask = False
                else:
                    reply = "这个我没看准——是哪个工地的？还是记账，或者先留个备忘？"
                    need_ask = True
                return self.send_json(200, {"ok": True, "intent": "record", "reply": reply,
                                            "target": target, "status": status,
                                            "need_ask": need_ask, "pending_record": rec.get("id")})
            except Exception as e:
                logger.error(f"jarvis 失败: {e}")
                if isinstance(e, json.JSONDecodeError):
                    return self.send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                return self.send_json(500, {"ok": False, "error": str(e)})

        if path == "/api/passkey/register/begin":
            try:
                existing = [k["id"] for k in wa.list_passkeys()]
                opts, skey = wa.begin_registration(_rp_id(), "xiaoya", existing)
                return self.send_json(200, {"ok": True, "options": opts, "session": skey})
            except Exception as e:
                logger.error(f"passkey register begin 失败: {e}")
                return self.send_json(500, {"ok": False, "error": str(e)})

        if path == "/api/passkey/register/finish":
            try:
                b = _read_body()
                cred = wa.finish_registration(
                    b.get("session", ""),
                    b.get("clientDataJSON", ""),
                    b.get("attestationObject", ""),
                )
                return self.send_json(200, {"ok": True, "credentialId": cred["id"]})
            except Exception as e:
                logger.error(f"passkey register finish 失败: {e}")
                return self.send_json(400, {"ok": False, "error": str(e)})

        if path == "/api/passkey/login/begin":
            try:
                opts, skey = wa.begin_authentication(_rp_id())
                return self.send_json(200, {"ok": True, "options": opts, "session": skey})
            except Exception as e:
                logger.error(f"passkey login begin 失败: {e}")
                return self.send_json(500, {"ok": False, "error": str(e)})

        if path == "/api/passkey/login/finish":
            try:
                b = _read_body()
                wa.finish_authentication(
                    b.get("session", ""),
                    b.get("clientDataJSON", ""),
                    b.get("authenticatorData", ""),
                    b.get("signature", ""),
                    b.get("credentialId", ""),
                    b.get("userHandle", ""),
                )
                # 验证通过 → 签发正式访问令牌（前端存入并进入工作台）
                return self.send_json(200, {"ok": True, "token": AUTH_TOKEN})
            except Exception as e:
                logger.error(f"passkey login finish 失败: {e}")
                return self.send_json(401, {"ok": False, "error": str(e)})

        if path == "/api/passkey/delete":
            try:
                b = _read_body()
                n = wa.delete_passkey(b.get("id", ""))
                return self.send_json(200, {"ok": True, "deleted": n})
            except Exception as e:
                return self.send_json(400, {"ok": False, "error": str(e)})
        # ========== Passkey 端点结束 ==========

        try:
            if path == "/api/auto-file":
                """批量自动归类：遍历 inbox 待归档记录，AI 判定高/中置信度的自动落盘。"""
                filed, skipped, errors = [], [], []
                for p, rec in list(all_records()):
                    if rec.get("route") != "inbox":
                        continue
                    if rec.get("review", {}).get("state") == "confirmed":
                        continue
                    try:
                        status, target = auto_file_record(rec, rpath=p)
                        rid = rec.get("id", p.stem)
                        if status == "filed":
                            filed.append({"id": rid, "destination": target})
                        elif status == "error":
                            errors.append({"id": rid, "destination": target})
                        else:
                            skipped.append(rid)
                    except Exception as e:
                        errors.append({"id": rec.get("id", p.stem), "error": str(e)})
                logger.info(f"auto-file: 归档{len(filed)} 跳过{len(skipped)} 错误{len(errors)}")
                return self.send_json(200, {
                    "ok": True,
                    "filed_count": len(filed),
                    "skipped_count": len(skipped),
                    "error_count": len(errors),
                    "filed": filed,
                    "errors": errors,
                })

            if path == "/api/reminders":
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    action = body.get("action", "add")
                    items = load_reminders()
                    
                    if action == "add":
                        content = (body.get("content") or "").strip()
                        if not content:
                            return self.send_json(400, {"ok": False, "error": "内容不能为空"})
                        prio = (body.get("priority") or "normal").strip()
                        if prio not in ("high", "normal", "low"):
                            prio = "normal"
                        rep = (body.get("repeat") or "none").strip()
                        if rep not in ("none", "daily", "weekly", "monthly"):
                            rep = "none"
                        # 优先用前端传来的 id：否则本地一个 id、服务端另生成一个，同步回来就是两条
                        _cid = (body.get("id") or "").strip()
                        if not _cid or any(it.get("id") == _cid for it in items):
                            _cid = f"rem-{now_stamp()}-{uuid.uuid4().hex[:6]}"
                        new_item = {
                            "id": _cid,
                            "content": content,
                            "due_time": body.get("due_time", ""),
                            "category": body.get("category", "待办"),
                            "priority": prio,
                            "repeat": rep,
                            "done": False,
                            "created_at": datetime.now(timezone.utc).isoformat()
                        }
                        items.insert(0, new_item)
                        save_reminders(items)
                        logger.info(f"提醒创建: {new_item['id']}")
                        return self.send_json(201, {"ok": True, "reminder": new_item})
                    
                    elif action == "toggle":
                        rem_id = body.get("id")
                        hit = None
                        for it in items:
                            if it.get("id") == rem_id:
                                hit = it
                                it["done"] = not it.get("done", False)
                                it["completed_at"] = datetime.now(timezone.utc).isoformat() if it["done"] else None
                                break
                        # 重复任务：标记完成时生成下一次（原任务保留为已完成）
                        if hit and hit.get("done") and hit.get("repeat") not in (None, "", "none"):
                            nxt = _next_repeat(hit)
                            if nxt:
                                items.insert(0, nxt)
                                logger.info(f"重复任务已排期: {nxt['id']} due={nxt.get('due_time')}")
                        save_reminders(items)
                        return self.send_json(200, {"ok": True, "reminders": items})
                    
                    elif action == "delete":
                        rem_id = body.get("id")
                        items = [it for it in items if it.get("id") != rem_id]
                        save_reminders(items)
                        return self.send_json(200, {"ok": True, "reminders": items})
                    
                    return self.send_json(400, {"ok": False, "error": "未知 action"})
                except Exception as e:
                    if isinstance(e, json.JSONDecodeError):
                        return self.send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                    return self.send_json(500, {"ok": False, "error": str(e)})

            if path == "/api/review":
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                    done_tasks = body.get("done_tasks") or []
                    result = _generate_review(done_tasks)
                    return self.send_json(200, result)
                except Exception as e:
                    if isinstance(e, json.JSONDecodeError):
                        return self.send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                    return self.send_json(500, {"ok": False, "error": str(e)})

            if path == "/api/insight":
                try:
                    result = _generate_insight()
                    return self.send_json(200, result)
                except Exception as e:
                    if isinstance(e, json.JSONDecodeError):
                        return self.send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                    return self.send_json(500, {"ok": False, "error": str(e)})

            if path == "/api/polish":
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    text = (body.get("text") or "").strip()
                    if not text:
                        return self.send_json(400, {"ok": False, "error": "文本不能为空"})
                    
                    clean_text = re.sub(r"[啊呃嗯呀那个然后就是说]+", "", text)
                    clean_text = re.sub(r"\s+", " ", clean_text).strip()
                    
                    summary = clean_text[:40] + ("..." if len(clean_text) > 40 else "")
                    action_items = []
                    for sentence in re.split(r"[，。！？；\n]", clean_text):
                        s = sentence.strip()
                        if s and any(k in s for k in ["记得", "安排", "通知", "确认", "购买", "报销", "联系", "提交", "验收"]):
                            action_items.append(s)
                    
                    polished = f"【要点摘要】\n{clean_text}\n"
                    if action_items:
                        polished += "\n【提取事项】\n" + "\n".join(f"- {item}" for item in action_items)
                    
                    return self.send_json(200, {
                        "ok": True,
                        "original": text,
                        "polished": polished,
                        "action_items": action_items
                    })
                except Exception as e:
                    if isinstance(e, json.JSONDecodeError):
                        return self.send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                    return self.send_json(500, {"ok": False, "error": str(e)})

            if path == "/api/parse_receipt":
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    text = (body.get("text") or "").strip()
                    
                    amount_match = re.search(r"(?:金额|合计|总计|实付|消费|￥|¥|支付)?[:：\s]*([0-9]+(?:\.[0-9]{1,2})?)\s*(?:元|块)?", text)
                    amount = amount_match.group(1) if amount_match else ""
                    
                    date_match = re.search(r"(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?)", text)
                    date_str = date_match.group(1) if date_match else datetime.now().strftime("%Y-%m-%d")
                    
                    merchant_match = re.search(r"(?:收款方|商户|商家|店铺|公司|在)(?:名称)?[:：\s]*([\u4e00-\u9fa5A-Za-z0-9（）()]+?)(?:[，,\s\n]|$)", text)
                    merchant = merchant_match.group(1) if merchant_match else "未指定商户"
                    
                    cat = "日常餐饮"
                    if any(k in text for k in ["加油", "打车", "高铁", "机票", "停车", "路桥", "交通"]):
                        cat = "差旅交通"
                    elif any(k in text for k in ["水泥", "钢筋", "五金", "砂石", "租赁", "材料", "工程"]):
                        cat = "工程采购"
                    elif any(k in text for k in ["打印", "办公", "电脑", "纸张", "耗材", "快递"]):
                        cat = "办公开销"
                    
                    return self.send_json(200, {
                        "ok": True,
                        "data": {
                            "amount": amount,
                            "date": date_str,
                            "merchant": merchant,
                            "category": cat,
                            "confidence": "high" if amount else "medium"
                        }
                    })
                except Exception as e:
                    if isinstance(e, json.JSONDecodeError):
                        return self.send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                    return self.send_json(500, {"ok": False, "error": str(e)})

            if path == "/api/accounts":
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    action = body.get("action")
                    name = (body.get("name") or "").strip()
                    cfg = load_config()
                    alist = list(cfg.get("account_categories", ["日常餐饮", "差旅交通", "工程采购", "办公开销"]))

                    if action == "add":
                        if not name:
                            return self.send_json(400, {"ok": False, "error": "分类名称不能为空"})
                        if name in alist:
                            return self.send_json(400, {"ok": False, "error": "分类已存在"})
                        alist.append(name)
                    elif action == "delete":
                        if name in alist and name not in ("日常餐饮", "差旅交通", "工程采购", "办公开销"):
                            alist.remove(name)

                    cfg["account_categories"] = alist
                    save_config(cfg)
                    return self.send_json(200, {"ok": True, "categories": alist})
                except Exception as e:
                    if isinstance(e, json.JSONDecodeError):
                        return self.send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                    return self.send_json(500, {"ok": False, "error": str(e)})

            if path == "/api/projects":
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    action = body.get("action")
                    name = (body.get("name") or "").strip()
                    old_name = (body.get("old_name") or "").strip()
                    cfg = load_config()
                    plist = list(cfg.get("project_list", ["A工地"]))

                    if action == "add":
                        if not name:
                            return self.send_json(400, {"ok": False, "error": "项目名称不能为空"})
                        if name in plist:
                            return self.send_json(400, {"ok": False, "error": "项目已存在"})
                        plist.append(name)
                        (DATA_DIR / "projects" / safe_name(name)).mkdir(parents=True, exist_ok=True)
                    elif action == "edit":
                        if not name or not old_name:
                            return self.send_json(400, {"ok": False, "error": "参数不完整"})
                        if old_name in plist:
                            idx = plist.index(old_name)
                            plist[idx] = name
                            old_p = DATA_DIR / "projects" / safe_name(old_name)
                            new_p = DATA_DIR / "projects" / safe_name(name)
                            if old_p.exists() and not new_p.exists():
                                old_p.rename(new_p)
                    elif action == "reorder":
                        new_plist = body.get("projects")
                        if isinstance(new_plist, list):
                            plist = new_plist
                    elif action == "progress":
                        # 更新项目进度百分比(0-100)
                        try:
                            pct = int(body.get("progress", 0))
                        except (TypeError, ValueError):
                            pct = 0
                        pct = max(0, min(100, pct))
                        prog = cfg.setdefault("project_progress", {})
                        if name in plist:
                            prog[name] = pct
                    elif action == "delete":
                        if name in plist:
                            plist.remove(name)
                            cfg.get("project_progress", {}).pop(name, None)

                    cfg["project_list"] = plist
                    save_config(cfg)
                    prog_out = {p: int(cfg.get("project_progress", {}).get(p, 0)) for p in plist}
                    return self.send_json(200, {"ok": True, "projects": plist, "progress": prog_out})
                except Exception as e:
                    if isinstance(e, json.JSONDecodeError):
                        return self.send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                    return self.send_json(500, {"ok": False, "error": str(e)})

            if path == "/api/config":
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    new_cfg = json.loads(self.rfile.read(length).decode("utf-8"))
                    cfg = load_config()
                    if "paths" in new_cfg:
                        cfg["paths"].update(new_cfg["paths"])
                        for p in cfg["paths"].values():
                            (DATA_DIR / p).mkdir(parents=True, exist_ok=True)
                    if "ai" in new_cfg:
                        if new_cfg["ai"].get("key"):
                            cfg["ai"]["key"] = new_cfg["ai"]["key"]
                        if new_cfg["ai"].get("url"):
                            cfg["ai"]["url"] = new_cfg["ai"]["url"]
                        if new_cfg["ai"].get("model"):
                            cfg["ai"]["model"] = new_cfg["ai"]["model"]
                        if "enabled" in new_cfg["ai"]:
                            cfg["ai"]["enabled"] = new_cfg["ai"]["enabled"]
                    if "webdav" in new_cfg:
                        cfg["webdav"].update(new_cfg["webdav"])
                    if "push" in new_cfg:
                        cfg.setdefault("push", {}).update(new_cfg["push"])
                    if "news_cats" in new_cfg:
                        cats = new_cfg["news_cats"]
                        if isinstance(cats, list):
                            cfg["news_cats"] = [c for c in cats if c in NEWS_CATS_ALL]
                            # 改了类目必须清新闻缓存，否则 30 分钟内还返回旧结果
                            _news_cache["data"] = None
                            _news_cache["ts"] = 0
                    save_config(cfg)
                    logger.info("配置已更新")
                    return self.send_json(200, {"ok": True, "message": "配置已保存生效", "config": cfg})
                except Exception as e:
                    if isinstance(e, json.JSONDecodeError):
                        return self.send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                    return self.send_json(400, {"ok": False, "error": str(e)})

            if path == "/api/push-test":
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    if length:
                        body = json.loads(self.rfile.read(length).decode("utf-8"))
                        # 允许直接带配置测试（未保存时）
                        if body.get("channel") or body.get("webhook"):
                            cfg = load_config()
                            cfg.setdefault("push", {})
                            if body.get("channel"):
                                cfg["push"]["channel"] = body["channel"]
                            if body.get("webhook"):
                                cfg["push"]["webhook"] = body["webhook"]
                            if body.get("bark_key"):
                                cfg["push"]["bark_key"] = body["bark_key"]
                            cfg["push"]["enabled"] = True
                            save_config(cfg)
                    ok, detail = _push_send("小雅推送测试", "这是一条测试消息，收到说明推送配置成功。")
                    return self.send_json(200, {"ok": ok, "detail": detail})
                except Exception as e:
                    if isinstance(e, json.JSONDecodeError):
                        return self.send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                    return self.send_json(500, {"ok": False, "error": str(e)})

            m = re.fullmatch(r"/api/records/([^/]+)/analyze", path)
            if m:
                rpath, record = find_record(m.group(1))
                if not record:
                    return self.send_json(404, {"ok": False, "error": "record not found"})
                record = analyze(record)
                rpath.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
                return self.send_json(200, {"ok": True, "record": record})

            m = re.fullmatch(r"/api/records/([^/]+)/confirm", path)
            if m:
                rpath, record = find_record(m.group(1))
                if not record:
                    return self.send_json(404, {"ok": False, "error": "record not found"})
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    payload = {}
                target = ROUTE_ALIASES.get(payload.get("destination", ""), payload.get("destination", ""))
                new_folder = get_destination(target)
                new_path = new_folder / rpath.name
                record["route"] = target
                if payload.get("confirmed_fields"):
                    record.setdefault("analysis", {})["confirmed_fields"] = payload["confirmed_fields"]
                record["review"] = {
                    "state": "confirmed",
                    "confirmed_at": datetime.now(timezone.utc).isoformat(),
                    "destination": target,
                }
                rpath.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
                if rpath != new_path:
                    shutil.move(str(rpath), str(new_path))
                return self.send_json(200, {"ok": True, "record": record})

            m = re.fullmatch(r"/api/records/([^/]+)/update", path)
            if m:
                rpath, record = find_record(m.group(1))
                if not record:
                    return self.send_json(404, {"ok": False, "error": "record not found"})
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    payload = {}
                
                if "text" in payload:
                    record["original_text"] = payload["text"]
                if "title" in payload:
                    record["title"] = payload["title"]
                if "route" in payload and payload["route"]:
                    new_route = payload["route"]
                    target = ROUTE_ALIASES.get(new_route, new_route)
                    new_folder = get_destination(target)
                    new_path = new_folder / rpath.name
                    record["route"] = target
                    if rpath != new_path:
                        shutil.move(str(rpath), str(new_path))
                        rpath = new_path
                
                record["updated_at"] = datetime.now(timezone.utc).isoformat()
                rpath.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
                return self.send_json(200, {"ok": True, "record": record})

            m = re.fullmatch(r"/api/records/([^/]+)/delete", path)
            if m:
                rpath, record = find_record(m.group(1))
                if not record:
                    return self.send_json(404, {"ok": False, "error": "record not found"})
                try:
                    if record.get("raw_file"):
                        rf = DATA_DIR / record["raw_file"]
                        if rf.is_file():
                            rf.unlink()
                    if rpath.is_file():
                        rpath.unlink()
                    logger.info(f"记录删除: {m.group(1)}")
                    return self.send_json(200, {"ok": True, "deleted": m.group(1)})
                except Exception as e:
                    if isinstance(e, json.JSONDecodeError):
                        return self.send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                    return self.send_json(500, {"ok": False, "error": str(e)})

            
            if path == "/api/import":
                """导入 /api/export 导出的 JSON。merge 模式只补不覆盖，replace 模式先清空。"""
                length = int(self.headers.get("Content-Length", "0"))
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    payload = body.get("export") or body
                    mode = (body.get("mode") or "merge").strip()
                    if mode not in ("merge", "replace"):
                        return self.send_json(400, {"ok": False, "error": "mode 只能是 merge 或 replace"})
                    if not isinstance(payload, dict) or not isinstance(payload.get("records"), list):
                        return self.send_json(400, {"ok": False, "error": "格式不对：需要 /api/export 导出的 JSON"})

                    # 先备份当前数据（导入是不可逆操作，必须留退路）
                    backup_dir = DATA_DIR / "backups"
                    backup_dir.mkdir(parents=True, exist_ok=True)
                    stamp = now_stamp()
                    backup_zip = backup_dir / f"pre_import_{stamp}.zip"
                    try:
                        import zipfile
                        with zipfile.ZipFile(backup_zip, "w", zipfile.ZIP_DEFLATED) as zf:
                            for f in DATA_DIR.rglob("*"):
                                if f.is_file() and "backups" not in f.parts:
                                    zf.write(f, f.relative_to(DATA_DIR))
                    except Exception as e:
                        logger.warning(f"导入前备份失败: {e}")

                    # 收集现有记录 id
                    existing = {}
                    for p, data in all_records():
                        if data.get("id"):
                            existing[data["id"]] = p

                    imported, skipped, failed = 0, 0, 0
                    for rec in payload["records"]:
                        if not isinstance(rec, dict) or not rec.get("id"):
                            failed += 1
                            continue
                        rid = rec["id"]
                        if rid in existing:
                            if mode == "merge":
                                skipped += 1
                                continue
                            # replace 模式：覆盖同名文件
                        route = rec.get("route") or "inbox"
                        try:
                            folder = get_destination(route)
                            folder.mkdir(parents=True, exist_ok=True)
                            (folder / f"{safe_name(rid)}.json").write_text(
                                json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
                            imported += 1
                        except Exception as e:
                            logger.warning(f"导入记录 {rid} 失败: {e}")
                            failed += 1

                    # 提醒：按 id 合并
                    rem_imported = 0
                    if isinstance(payload.get("reminders"), list):
                        cur = load_reminders()
                        cur_ids = {x.get("id") for x in cur}
                        for it in payload["reminders"]:
                            if isinstance(it, dict) and it.get("id") and it["id"] not in cur_ids:
                                cur.append(it)
                                rem_imported += 1
                        save_reminders(cur)

                    return self.send_json(200, {
                        "ok": True, "mode": mode,
                        "imported": imported, "skipped": skipped, "failed": failed,
                        "reminders_imported": rem_imported,
                        "backup": str(backup_zip.relative_to(DATA_DIR)) if backup_zip.exists() else "",
                    })
                except Exception as e:
                    if isinstance(e, json.JSONDecodeError):
                        return self.send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                    return self.send_json(500, {"ok": False, "error": str(e)})

            if path == "/api/backup":
                cfg_data = load_config()
                wdav = cfg_data.get("webdav", {})
                if not wdav.get("enabled") or not wdav.get("url"):
                    return self.send_json(400, {"ok": False, "error": "WebDAV未配置，请先在设置中填写WebDAV地址"})
                def do_backup():
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                    zip_path = DATA_DIR / "backups" / f"backup_{ts}.zip"
                    zip_path.parent.mkdir(parents=True, exist_ok=True)
                    log_path = DATA_DIR / "logs" / "backup.log"
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
                            for root, dirs, files in os.walk(DATA_DIR):
                                dirs[:] = [d for d in dirs if d != 'backups']
                                for f in files:
                                    fp = pathlib.Path(root) / f
                                    zf.write(fp, fp.relative_to(DATA_DIR))
                        wdav_url = wdav.get("url", "").rstrip("/")
                        fname = f"secretary_backup_{ts}.zip"
                        upload_url = f"{wdav_url}/{fname}"
                        req = urllib.request.Request(upload_url, method="PUT")
                        if wdav.get("username"):
                            cred = base64.b64encode(f"{wdav['username']}:{wdav.get('password','')}".encode()).decode()
                            req.add_header("Authorization", f"Basic {cred}")
                        req.add_header("Content-Type", "application/zip")
                        with open(zip_path, 'rb') as fz:
                            data_bytes = fz.read()
                        req.add_header("Content-Length", str(len(data_bytes)))
                        resp = urllib.request.urlopen(req, data=data_bytes, timeout=120)
                        msg = f"{datetime.now().isoformat()} OK: 上传成功 {fname} ({len(data_bytes)//1024}KB) HTTP {resp.status}"
                        existing = log_path.read_text(errors='replace').splitlines() if log_path.exists() else []
                        log_path.write_text("\n".join((existing + [msg])[-20:]) + "\n")
                        baks = sorted(pathlib.Path(DATA_DIR / "backups").glob("backup_*.zip"))
                        for old in baks[:-5]:
                            old.unlink(missing_ok=True)
                    except Exception as e:
                        msg = f"{datetime.now().isoformat()} ERR: {e}"
                        existing = log_path.read_text(errors='replace').splitlines() if log_path.exists() else []
                        log_path.write_text("\n".join((existing + [msg])[-20:]) + "\n")
                        zip_path.unlink(missing_ok=True)
                t = threading.Thread(target=do_backup, daemon=True)
                t.start()
                return self.send_json(200, {"ok": True, "message": "备份任务已启动，请稍后查看状态"})

            if not path.startswith("/api/capture"):
                return self.send_json(404, {"ok": False, "error": "接口不存在"})

            length = int(self.headers.get("Content-Length", "0"))
            if length > MAX_BYTES:
                return self.send_json(413, {"ok": False, "error": "file too large"})

            ctype = self.headers.get("Content-Type", "")
            route = self.headers.get("X-Secretary-Route", "inbox").strip() or "inbox"
            route = ROUTE_ALIASES.get(route, route)

            text = ""
            files_list = []
            client_geo = {}

            if "multipart/form-data" in ctype.lower():
                body = self.rfile.read(length)
                msg  = email.message_from_bytes(
                    (f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n").encode() + body)
                for part in msg.walk():
                    if part.is_multipart():
                        continue
                    disp = part.get("Content-Disposition", "")
                    field_m = re.search(r'name="([^"]+)"', disp)
                    if not field_m:
                        continue
                    field = field_m.group(1)
                    file_m = re.search(r'filename="([^"]*)"', disp)
                    value = part.get_payload(decode=True) or b""

                    if field == "route":
                        c = value.decode("utf-8", "replace").strip()
                        route = ROUTE_ALIASES.get(c, c) or route
                        continue
                    if field in ("geo_lat", "geo_lon", "geo_alt", "geo_src"):
                        client_geo[field] = value.decode("utf-8", "replace").strip()
                        continue
                    if file_m and file_m.group(1):
                        fname = safe_name(file_m.group(1))
                        ftype = part.get_content_type()
                        folder = get_destination(route)
                        r_path = folder / f"{now_stamp()}-{uuid.uuid4().hex[:8]}-{fname}"
                        r_path.write_bytes(value)
                        files_list.append({
                            "raw_path": r_path,
                            "filename": fname,
                            "content_type": ftype
                        })
                    elif field == "text":
                        text = value.decode(part.get_content_charset() or "utf-8", "replace")
            else:
                body = self.rfile.read(length)
                try:
                    data = json.loads(body.decode("utf-8"))
                    text = str(data.get("text", ""))
                    route = ROUTE_ALIASES.get(data.get("route", route), data.get("route", route))
                except Exception:
                    # 声明是 JSON 却解析不了：直接 400，别再当纯文本存成一条空记录
                    if "json" in ctype.lower():
                        return self.send_json(400, {"ok": False, "error": "请求体不是合法 JSON"})
                    text = body.decode("utf-8", "replace")

            if not (text or "").strip() and not files_list:
                return self.send_json(400, {"ok": False, "error": "内容不能为空"})

            record = write_record(route, text, files_list=files_list, client_geo=client_geo)
            # 有定位就在后台补小区/路口（inbox 记录由归档线程内部先补，避免抢文件）
            if record.get("location") and record.get("route") != "inbox":
                threading.Thread(
                    target=_enrich_poi_bg,
                    args=(record.get("id"),),
                    daemon=True,
                ).start()
            # 收集箱内容：异步触发 AI 自动归类落盘（不阻塞前端响应）
            if record.get("route") == "inbox":
                threading.Thread(
                    target=_bg_autofile_by_id,
                    args=(record.get("id"),),
                    daemon=True,
                ).start()
            self.send_json(201, {"ok": True, "record": record})

        except Exception as e:
            logger.error(f"POST 异常: {path} - {e}")
            self.send_json(500, {"ok": False, "error": str(e)})

# ========== 启动 ==========
DATA_DIR.mkdir(parents=True, exist_ok=True)
for p in CONFIG.get("paths", {}).values():
    (DATA_DIR / p).mkdir(parents=True, exist_ok=True)

port = int(os.environ.get("PORT", "8080"))
logger.info(f"服务启动，端口: {port}，认证: {'启用' if AUTH_TOKEN else '禁用'}")
# 启动提醒推送后台线程（服务端定时检查，关掉浏览器也能推）
threading.Thread(target=_reminder_watcher, daemon=True).start()
logger.info("提醒推送线程已启动")
ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
