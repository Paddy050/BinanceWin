"""Independent public-data observation lane. No private exchange APIs or orders."""
import json
import logging
import math
import os
import random
import re
import sqlite3
import statistics
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import unescape
from threading import Thread
from zoneinfo import ZoneInfo
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.parse import urlencode

LOG = logging.getLogger("radar56")
TW = ZoneInfo("Asia/Taipei")
KST = ZoneInfo("Asia/Seoul")
# 市場資料源（2026-12-17 修復）：原 Binance fapi／fstream 在
# Railway 美西地區回 HTTP 451（Unavailable For Legal Reasons），
# 導致 feed 每約 10 秒重試刷 log。改與主掃描一致：OKX 為主、
# BingX 備援，皆為公開 REST（不需金鑰、不下單）。公告通道
# （Upbit／Bithumb／Binance 公告）維持原樣，失敗時已有單次警告。
OKX = "https://www.okx.com"
BINGX = "https://open-api.bingx.com"
UP = "https://api-manager.upbit.com/api/v1/announcements"
BI = "https://www.binance.com/bapi/composite/v1/public/cms/article"
HEADER = {"User-Agent": "Mozilla/5.0", "clienttype": "web", "lang": "en"}
SYMBOL = re.compile(r"[A-Z0-9]{1,24}USDT")
TOKEN = re.compile(r"\(([A-Z0-9]{2,14})\)|\b([A-Z0-9]{2,14})/USDT\b")
IGNORE = {"USD", "USDT", "USDC", "KRW", "BTC", "UTC", "KST", "ETF", "TGE"}


def get(url, params=None, html=False):
    url = url + ("?"+urlencode(params) if params else "")
    with urlopen(Request(url,headers=HEADER),timeout=7) as response:
        body=response.read(2_000_001)
    if len(body)>2_000_000:
        raise ValueError("oversized public response")
    return body.decode("utf-8") if html else json.loads(body)


def instant(x, tz=KST):
    if isinstance(x, (int, float)):
        return datetime.fromtimestamp(x / 1000, timezone.utc)
    t = datetime.fromisoformat(str(x).strip().replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=tz)


def tw(t):
    return t.astimezone(TW).strftime("%m/%d %H:%M:%S") if t else "未確認，請看原公告"


def words(body):
    if isinstance(body, str):
        try:
            return words(json.loads(body))
        except ValueError:
            return unescape(re.sub(r"<[^>]*>", " ", unescape(body)))
    if isinstance(body, dict):
        return body.get("text", "") + " " + " ".join(words(x) for x in body.get("child", []))
    return ""


def opening(body, tz, published=None):
    # Prefer explicit opening labels. Never interpret deposit times as trading starts.
    label = r"(?:거래\s*(?:지원\s*)?(?:개시|시작)\s*(?:시점|시간|일정)?|\btrading\s*(?:opens|open|start(?:s|\s+time)?|will open|will start)|\bopen trading)"
    dates = r"(20\d{2})\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})\s*일?\s*(?:\(\s*[^)]{1,12}\))?\s*(\d{1,2})[:시]\s*(\d{1,2})"
    s = re.sub(r"\s+", " ", words(body))
    if tz == timezone.utc:
        found = re.findall(dates + r"\s*\(UTC\)", s, re.I)
        if not re.search(label, s, re.I) or len(set(found)) != 1:
            return None
    else:
        found = []
        kr = r"(?:(20\d{2})\s*년\s*)?(\d{1,2})\s*월\s*(\d{1,2})\s*일\s*(?:\([^)]{1,12}\)\s*)?(오전|오후)?\s*(\d{1,2})\s*(?:시(?:\s*(\d{1,2})\s*분)?|[:：]\s*(\d{1,2}))"
        for hit in re.finditer(label, s, re.I):
            area = s[hit.end():hit.end()+165]
            area = re.split(r"입출금|입금\s*(?:지원|개시)|deposit",area,maxsplit=1,flags=re.I)[0]
            bt = re.search(r"(20\d{2})[./-](\d{1,2})[./-](\d{1,2})\s*(?:\([^)]{1,12}\)\s*)?(오전|오후)\s*(\d{1,2})[:：](\d{2})",area)
            if bt:
                yy,mm,dd,ampm,hh,minute=bt.groups()
                found.append((int(yy),int(mm),int(dd),int(hh)%12+(12 if ampm=="오후" else 0),int(minute)))
                continue
            m = re.search(dates,area,re.I)
            if m:
                found.append(tuple(map(int,m.groups())))
                continue
            m = re.search(kr,area)
            if not m:
                continue
            yy,mm,dd,ampm,hh,kminute,minute=m.groups()
            if not yy and published is None:
                continue
            year=int(yy) if yy else published.astimezone(tz).year
            hour=int(hh)
            if ampm:
                hour=hour%12+(12 if ampm=="오후" else 0)
            minute=int(kminute or minute or 0)
            try:
                stamp = datetime(year,int(mm),int(dd),hour,minute,tzinfo=tz)
                if not yy and published is not None and (published-stamp).days>183:
                    year+=1
            except ValueError:
                continue
            found.append((year,int(mm),int(dd),hour,minute))
        if len(set(found)) != 1:
            return None
    try:
        return datetime(*map(int, found[0]), tzinfo=tz)
    except (ValueError, IndexError):
        return None


@dataclass(frozen=True)
class Notice:
    venue: str
    ident: str
    title: str
    published: datetime
    url: str

    @property
    def key(self):
        return f"{self.venue}:{self.ident}"

    @property
    def tickers(self):
        return sorted({(a or b) for a, b in TOKEN.findall(self.title)} - IGNORE)


def raw_notices(venue):
    if venue == "Upbit":
        return get(UP, {"os": "web", "page": 1, "per_page": 20, "category": "all"})["data"]["notices"]
    if venue == "Bithumb":
        try:
            d = get("https://api.bithumb.com/v1/notices")
            d = d.get("data") if isinstance(d, dict) else d
            if not isinstance(d, list):
                raise ValueError("notices schema")
            return d
        except (ValueError, OSError):
            s = get("https://feed.bithumb.com/notice", html=True)
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', s, re.S)
            return json.loads(m[1])["props"]["pageProps"]["noticeList"]
    return get(BI+"/list/query", {"type": 1, "catalogId": 48, "pageNo": 1, "pageSize": 10})["data"]["catalogs"][0]["articles"]


def parse_notices(source, rows):
    if not isinstance(rows, list):
        raise ValueError("no readable notice list")
    for x in rows:
        title = str(x["title"]).strip()
        if re.search(r"delist|remov|maintenance|suspend|airdrop|promotion|collateral|termination|지원 종료|거래유의|입출금|에어드랍|이벤트|기념|연기|변경", title, re.I):
            continue
        if source == "Upbit":
            if not re.search(r"디지털 자산\s*추가|신규\s*거래지원|market support", title, re.I):
                continue
            ident = str(x.get("uuid") or x["id"])
            if not re.fullmatch(r"[\da-f-]{1,40}", ident):
                continue
            when = x.get("first_listed_at") or x["listed_at"]
            url = "https://www.upbit.com/service_center/notice?id="+ident
        elif source == "Bithumb":
            cats = x.get("categories") or [x.get("categoryName1")]
            if not ("마켓추가" in [str(c).replace(" ", "") for c in cats] or re.search(r"마켓\s*추가|신규\s*거래지원", title)):
                continue
            ident = str(x.get("id") or str(x["pc_url"]).rstrip("/").split("/")[-1])
            if not ident.isdigit():
                continue
            when = x.get("published_at") or x["publicationDateTime"]
            url = "https://feed.bithumb.com/notice/"+ident
        else:
            if not re.search(r"\bwill list\b|\bwill launch\b.*\bperpetual\b|\badds\b.*trading pairs", title, re.I):
                continue
            ident = str(x["code"])
            if not re.fullmatch(r"[a-f0-9]{32}", ident):
                continue
            when = x["releaseDate"]
            url = "https://www.binance.com/en/support/announcement/detail/"+ident
        yield Notice(source, ident, title, instant(when), url)


def details(n):
    if n.venue == "Upbit":
        return get(f"{UP}/{n.ident}", {"os":"web"})["data"]["body"]
    if n.venue == "Bithumb":
        s = get(n.url, html=True)
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', s, re.S)
        props = json.loads(m[1])["props"]["pageProps"]
        vals = []
        def walk(o):
            if isinstance(o, dict):
                for k,v in o.items():
                    if k.lower() in {"content","contents","body","noticecontent","noticecontents"} and isinstance(v,str):
                        vals.append(v)
                    elif isinstance(v,(dict,list)):
                        walk(v)
            elif isinstance(o,list):
                for v in o:
                    walk(v)
        walk(props)
        return " ".join(vals)
    return get(BI+"/detail/query", {"articleCode":n.ident})["data"]["body"]


@dataclass(frozen=True)
class Bar:
    t: int
    high: float
    price: float
    quote: float
    closed: bool = True

    @classmethod
    def rest(cls, x):
        return cls(int(x[0]), float(x[2]), float(x[4]), float(x[7]))

    @classmethod
    def from_dict(cls, d):
        """由標準化 bar dict（t/o/h/l/c/q）建立 Bar（已收盤）。"""
        return cls(int(d["t"]), float(d["h"]), float(d["c"]), float(d["q"]))


def score(history, bar, min_quote, factor, require_break=True):
    """Only previous completed candles. Partial volume is compared to full baseline."""
    prev = sorted((x for x in history if x.closed and x.t < bar.t), key=lambda x:x.t)[-60:]
    if len(prev) != 60 or any(x.t != bar.t - (60-i)*60000 for i,x in enumerate(prev)):
        return None
    values = [bar.price,bar.quote,*(x.high for x in prev),*(x.quote for x in prev)]
    if any(not math.isfinite(x) or x<0 for x in values) or not bar.price or bar.quote < min_quote:
        return None
    # 成交額基線：取前 60 根「非零成交額」的中位數。薄市場常有零成交
    # 的 1m K 線，若含零取中位數會得到 0，導致爆發當下反而判讀失敗
    # （IOTX 2026-12-09 11:40 UTC 第一根噴發就是因此被漏掉；
    # explosive.detect_stage1 已用同樣邏輯修過，這裡同步修正）。
    # 非零樣本 < 10 根時改用非零均值；仍為 0 則無可信基線，不觸發。
    nonzero = [x.quote for x in prev if x.quote > 0]
    if len(nonzero) >= 10:
        med = statistics.median(nonzero)
    elif nonzero:
        med = sum(nonzero) / len(nonzero)
    else:
        return None
    if med <= 0:  # no trustworthy relative volume baseline
        return None
    level = max(x.high for x in prev[-30:])
    multiple = bar.quote / med
    if (require_break and bar.price <= level) or multiple < factor:
        return None
    return level, multiple


def db_open(db):
    return sqlite3.connect(db, timeout=5)


def init(db):
    with db_open(db) as c:
        c.execute("CREATE TABLE IF NOT EXISTS radar56 (key TEXT PRIMARY KEY, kind TEXT NOT NULL, sym TEXT, ts REAL NOT NULL, payload TEXT NOT NULL)")
        c.execute("CREATE INDEX IF NOT EXISTS radar56_cooldown ON radar56(kind,sym,ts)")


def present(db,key):
    with db_open(db) as c:
        return c.execute("SELECT 1 FROM radar56 WHERE key=?", (key,)).fetchone() is not None


def remember(db,key,kind,sym,payload):
    with db_open(db) as c:
        c.execute("INSERT OR IGNORE INTO radar56 VALUES (?,?,?,?,?)",(key,kind,sym,time.time(),json.dumps(payload,ensure_ascii=False)))


def recent(db, kind, symbol, secs):
    with db_open(db) as c:
        return c.execute("SELECT 1 FROM radar56 WHERE kind=? AND sym=? AND ts>=? LIMIT 1",(kind,symbol,time.time()-secs)).fetchone() is not None


def announce_loop(db, send):
    interval = max(15,int(os.getenv("RADAR56_NEWS_SEC","20")))
    delay = max(1,int(os.getenv("RADAR56_NEWS_MAX_AGE_MIN","15")))*60
    state = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        while True:
            started = time.monotonic()
            def one(source):
                rows = list(parse_notices(source,raw_notices(source)))
                for n in sorted(rows,key=lambda n:n.published):
                    age = time.time() - n.published.timestamp()
                    if not -30 <= age <= delay or present(db,n.key):
                        continue
                    body = ""
                    try:
                        body = details(n)
                    except Exception as e:
                        LOG.warning("%s opening details unavailable: %s",source,type(e).__name__)
                    start = opening(body,KST if source!="Binance" else timezone.utc,n.published)
                    if start and start < n.published - timedelta(minutes=5):
                        start = None
                    send(f"🗞️ 上市公告｜{source}｜{' / '.join(n.tickers) or '標的請核對原文'}\n{n.title[:440]}\n"
                         f"公告：{tw(n.published)} 台灣\n預計開盤：{tw(start)}"
                         f"（台灣時間；以原公告為準）\n{n.url}\n僅觀察，公告不是買入訊號。")
                    remember(db,n.key,"news",None,{"tickers":n.tickers,"url":n.url,"published":n.published.isoformat(),"opening":start.isoformat() if start else None})
                return len(rows)
            jobs = {v:pool.submit(one,v) for v in ("Upbit","Bithumb","Binance")}
            for source, f in jobs.items():
                try:
                    count=f.result()
                    if state.get(source) is not True:
                        LOG.info("RADAR56 notice %s ready (%d listing headlines)",source,count)
                    state[source]=True
                except Exception as e:
                    if state.get(source) is not False:
                        LOG.warning("RADAR56 notice %s unavailable: %s",source,type(e).__name__)
                    state[source]=False
            time.sleep(max(1,interval-(time.monotonic()-started)))


def venue_symbol(venue, sym):
    """內部代號（例如 IOTXUSDT）→ 各交易所的合約代號。"""
    base = sym[:-4] if sym.endswith("USDT") else sym
    return f"{base}-USDT-SWAP" if venue == "OKX" else f"{base}-USDT"


def canonical_symbol(venue, symbol):
    """各交易所合約代號 → 內部代號（例如 IOTXUSDT），維持既有 DB 鍵。"""
    if venue == "OKX":
        return symbol.replace("-USDT-SWAP", "USDT")
    return symbol.replace("-USDT", "USDT")


def okx_data(path, params=None):
    data = get(OKX + path, params)
    if not isinstance(data, dict) or str(data.get("code")) != "0" or not isinstance(data.get("data"), list):
        raise ValueError("Unexpected OKX response")
    return data["data"]


def bingx_data(path, params=None):
    data = get(BINGX + path, params)
    if not isinstance(data, dict):
        raise ValueError("Unexpected BingX response")
    return data.get("data")


def market_universe(db, venue):
    """依 24h 成交額排序的永續合約名單（內部代號），與主掃描同邏輯。"""
    if venue == "OKX":
        instruments = okx_data("/api/v5/public/instruments", {"instType": "SWAP"})
        available = {canonical_symbol(venue, x["instId"]) for x in instruments
                     if x.get("state") == "live" and x.get("settleCcy") == "USDT"
                     and x.get("instId", "").endswith("-USDT-SWAP")}
        rows = []
        for t in okx_data("/api/v5/market/tickers", {"instType": "SWAP"}):
            sym = canonical_symbol(venue, t.get("instId", ""))
            if sym not in available:
                continue
            try:
                turnover = float(t.get("volCcy24h") or 0) * float(t.get("last") or 0)
            except (TypeError, ValueError):
                continue
            if turnover > 0:
                rows.append((turnover, sym))
    else:
        contracts = bingx_data("/openApi/swap/v2/quote/contracts")
        tickers = bingx_data("/openApi/swap/v2/quote/ticker")
        if isinstance(contracts, dict):
            contracts = [contracts]
        if isinstance(tickers, dict):
            tickers = [tickers]
        if not isinstance(contracts, list) or not isinstance(tickers, list):
            raise ValueError("Unexpected BingX universe")
        available = {canonical_symbol(venue, x["symbol"]) for x in contracts
                     if x.get("symbol", "").endswith("-USDT")
                     and str(x.get("status", "1")) in ("1", "TRADING")}
        rows = []
        for t in tickers:
            sym = canonical_symbol(venue, t.get("symbol", ""))
            if sym not in available:
                continue
            try:
                turnover = float(t.get("quoteVolume") or 0)
            except (TypeError, ValueError):
                continue
            if turnover > 0:
                rows.append((turnover, sym))
    if not rows:
        raise ValueError(f"empty {venue} universe")
    top = max(1, min(80, int(os.getenv("RADAR56_TOP_N", "35"))))
    pinned = [x.strip().upper() for x in os.getenv("RADAR56_PINNED", "IOTXUSDT").split(",") if x.strip()]
    with db_open(db) as c:
        data = c.execute("SELECT payload FROM radar56 WHERE kind='news' AND ts>=? ORDER BY ts DESC LIMIT 20", (time.time() - 6 * 3600,)).fetchall()
    news = [t + "USDT" for (s,) in data for t in json.loads(s).get("tickers", [])]
    ranks = [sym for _, sym in sorted(rows, reverse=True)[:top]]
    return list(dict.fromkeys(x for x in news + pinned + ranks if x in available))[:100]


def parse_okx_bars(rows):
    """OKX K 線列 → 標準化 bar dict 清單（只留已收盤、依時間升序）。"""
    bars = []
    for x in rows or []:
        if len(x) < 9 or str(x[8]) != "1":
            continue
        bars.append({"t": int(x[0]), "o": float(x[1]), "h": float(x[2]),
                     "l": float(x[3]), "c": float(x[4]), "q": float(x[7])})
    return sorted(bars, key=lambda b: b["t"])


def parse_bingx_bars(rows, now_ms):
    """BingX K 線列 → 標準化 bar dict 清單（只留已收盤、依時間升序）。"""
    bars = []
    for x in rows or []:
        t = int(x["time"])
        if t + 60000 > now_ms:
            continue
        close = float(x["close"])
        quote = float(x.get("quoteVolume") or float(x.get("volume") or 0) * close)
        bars.append({"t": t, "o": float(x["open"]), "h": float(x["high"]),
                     "l": float(x["low"]), "c": close, "q": quote})
    return sorted(bars, key=lambda b: b["t"])


def _err_desc(e):
    """錯誤簡述：HTTPError 帶狀態碼（先前只記型別名，429 與其他
    4xx/5xx 無從分辨，2026-12-18 排查時只能推測）。"""
    if isinstance(e, HTTPError):
        return f"HTTPError {e.code}"
    return type(e).__name__


def _fetch_bars_once(venue, sym, limit=100):
    vsym = venue_symbol(venue, sym)
    if venue == "OKX":
        # 2026-12-18 修復：改用 /market/candles（近期資料端點）。
        # 舊版用 history-candles，與主掃描 candles() 共用同一
        # 限流桶（20 req/2s/IP）；主掃描每輪約 148 次請求且自帶
        # 重試，RADAR56 無重試而被擠掉，seed 順序前段標的
        # （BTC/ETH/SOL 等）長期抓不到。candles 端點限流桶
        # 獨立且額度較高（40 req/2s），回傳格式相同。
        rows = okx_data("/api/v5/market/candles",
                        {"instId": vsym, "bar": "1m", "limit": min(limit, 300)})
        return parse_okx_bars(rows)
    rows = bingx_data("/openApi/swap/v3/quote/klines",
                      {"symbol": vsym, "interval": "1m", "limit": limit})
    if not isinstance(rows, list):
        raise ValueError("Unexpected BingX candles")
    return parse_bingx_bars(rows, int(time.time() * 1000))


def fetch_bars(venue, sym, limit=100, attempts=3):
    """抓某標的最近 limit 根已收盤 1m K 線（標準化 bar dict）。

    失敗以 1s／3s 加抖動重試（attempts 次含首次）；全部失敗
    拋最後一個錯誤，由呼叫端決定逐標的備援或整輪退避。
    """
    last = None
    for i in range(max(1, attempts)):
        try:
            return _fetch_bars_once(venue, sym, limit)
        except Exception as e:
            last = e
            if i < attempts - 1:
                time.sleep((1.0, 3.0)[min(i, 1)] + random.uniform(0, 0.5))
    raise last


def bingx_available():
    """BingX 有上架的 USDT 永續合約內部代號集合（逐標的備援用）。

    查不到就回空集合：備援只是第二道防線，主源修復才是根本。
    """
    try:
        contracts = bingx_data("/openApi/swap/v2/quote/contracts")
        if isinstance(contracts, dict):
            contracts = [contracts]
        return {canonical_symbol("BingX", x["symbol"]) for x in contracts
                if x.get("symbol", "").endswith("-USDT")
                and str(x.get("status", "1")) in ("1", "TRADING")}
    except Exception:
        return set()


def fetch_book(venue, sym):
    """回傳 (bid, ask) float；取不到或不合理時拋錯由呼叫端處理。"""
    vsym = venue_symbol(venue, sym)
    if venue == "OKX":
        row = okx_data("/api/v5/market/ticker", {"instId": vsym})[0]
        bid, ask = float(row["bidPx"]), float(row["askPx"])
    else:
        row = bingx_data("/openApi/swap/v2/quote/ticker", {"symbol": vsym})
        if isinstance(row, list):
            row = row[0]
        bid, ask = float(row["bidPrice"]), float(row["askPrice"])
    if not (math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask):
        raise ValueError("invalid book")
    return bid, ask


def spread_ok(bid, ask, limit):
    try:
        return 0 < bid <= ask and 10000 * (ask - bid) / ((bid + ask) / 2) <= limit
    except (TypeError, ValueError, ZeroDivisionError):
        return False


def spot_status(sym, t, minq, mult):
    """現貨同步確認（輔助資訊）：用 OKX 現貨 1m K 線，失敗回未確認。"""
    try:
        base = sym[:-4] if sym.endswith("USDT") else sym
        rows = okx_data("/api/v5/market/candles",
                        {"instId": f"{base}-USDT", "bar": "1m", "limit": 61})
        bars = [Bar.from_dict(b) for b in parse_okx_bars(rows)]
        curr = next((b for b in bars if b.t == t), None)
        if curr is None:
            return "未確認"
        return "同步突破放量" if score(bars, curr, minq, mult) else "未同步確認"
    except Exception:
        return "未確認（無對應現貨或資料暫不可用）"


def flag(db, send, venue, sym, bar, hit, cooldown, minq, mult, maxspread):
    key = f"move:{sym}:{bar.t}"
    if present(db, key) or recent(db, "move", sym, cooldown) or time.time() * 1000 - bar.t > 90000:
        return
    bid, ask = fetch_book(venue, sym)
    if not spread_ok(bid, ask, maxspread):
        return
    observed = int(time.time() * 1000)
    spot = spot_status(sym, bar.t, max(1000, minq / 5), mult)
    if time.time() * 1000 - bar.t > 90000:
        return
    level, ratio = hit
    at = datetime.fromtimestamp(bar.t / 1000, timezone.utc)
    stamp = datetime.now(TW).strftime("%H:%M:%S")
    send(f"{'🟢 量價優先' if spot == '同步突破放量' else '⚡ 異動預警'}｜{sym}｜{venue} 永續 1 分\n"
         f"{tw(at)} K 線（已收）｜訊號價 {bar.price:g}｜前 30 分高 {level:g}\n"
         f"成交額 {bar.quote:,.0f} U（前 60 分中位數 {ratio:.1f}×）｜現貨：{spot}\n"
         f"檢查時買一／賣一 {bid:g} / {ask:g}｜台灣 {stamp}\n僅觀察，不是進場訊號；先看回踩。")
    remember(db, key, "move", sym, {"price": bar.price, "closed": bar.closed, "level": level, "quote": bar.quote, "ratio": ratio,
                             "bid": bid, "ask": ask, "spot": spot, "observed_ms": observed})


def seed(venue, sym):
    """種子歷史：回傳 (Bar OrderedDict, bar dict 清單)，皆為已收盤 1m。"""
    dicts = fetch_bars(venue, sym, limit=100)
    return OrderedDict((d["t"], Bar.from_dict(d)) for d in dicts), dicts


def feed_backoff_s(failures):
    """feed 連續失敗的退避秒數：10→20→40→80→160→300 上限（純函式）。"""
    return min(300, 10 * 2 ** min(max(int(failures) - 1, 0), 5))


def _start_feed(db, venue_order):
    """依序嘗試各資料源：universe＋種子成功才算啟動；全失敗拋最後錯誤。

    2026-12-18 修復：seed 併發由 6 降為 3 並靠 fetch_bars 重試，
    避免啟動突發撞限流；OKX 為主源時，個別標的 seed 失敗且
    BingX 有上架者，逐標的改由 BingX 種子（sym_venue 記錄），
    不再等整輪全滅才切換備援。BingX 未上架的標的（股票型
    永續、XAU 等）只能靠 OKX 重試，失敗照實記錄。
    回傳 (venue, names, histories, dicts_by_sym, sym_venue)。
    """
    last = None
    for venue in venue_order:
        try:
            names = market_universe(db, venue)
            fb_available = bingx_available() if venue == "OKX" else set()
            histories, dicts_by_sym, sym_venue = {}, {}, {}

            def seed_one(sym):
                try:
                    h, d = seed(venue, sym)
                    return sym, venue, h, d, None
                except Exception as e:
                    if sym in fb_available:
                        try:
                            h, d = seed("BingX", sym)
                            return sym, "BingX", h, d, e
                        except Exception as e2:
                            return sym, venue, OrderedDict(), [], e2
                    return sym, venue, OrderedDict(), [], e

            with ThreadPoolExecutor(max_workers=3) as pool:
                for sym, v, h, d, err in pool.map(seed_one, names):
                    histories[sym], dicts_by_sym[sym], sym_venue[sym] = h, d, v
                    if err is not None and d:
                        LOG.warning("RADAR56 %s seed via %s failed (%s); seeded via %s",
                                    sym, venue, _err_desc(err), v)
                    elif err is not None:
                        LOG.warning("RADAR56 %s seed failed on %s (%s)",
                                    sym, venue, _err_desc(err))
            seeded = sum(bool(h) for h in histories.values())
            if not seeded:
                raise ValueError(f"no {venue} symbol seeded")
            n_fb = sum(1 for s in names if sym_venue[s] != venue and histories[s])
            LOG.info("RADAR56 seeded %d/%d futures (primary %s %d, fallback BingX %d, failed %d); starting 1m poll feed",
                     seeded, len(names), venue, seeded - n_fb, n_fb,
                     len(names) - seeded)
            return venue, names, histories, dicts_by_sym, sym_venue
        except Exception as e:
            last = e
            LOG.warning("RADAR56 %s feed unavailable: %s", venue, _err_desc(e))
    raise last or ValueError("no feed venue available")


def _explosive_on_closed_bar(db, send, venue, sym, bar_dict, expl_bars, expl_state, check=True):
    """爆發通道（影子／觀察模式）：對一根已收盤 1m K 線跑 Stage 1/2。

    Stage 1 只發觀察訊息；冷卻／每日上限只在 Telegram 成功發出後
    才登記（2026-12-11 修正，維持不變）。Stage 2 只寫
    signal_features，不發 Telegram、不升為強訊號。
    check=False 只把 K 線 append 進歷史不跑檢查（歷史回補用，
    避免對舊 K 線誤發過期 Stage 1）；即時 K 線行為不變。
    """
    from explosive_radar import (
        check_explosive_pullback, check_explosive_trigger,
        explosive_cooldown_ok, explosive_daily_ok,
        kline_to_bar, log_explosive_entry,
        log_explosive_stage1, record_explosive,
    )
    _bar = kline_to_bar(bar_dict)
    if _bar is None:
        return
    _bars = expl_bars.setdefault(sym, [])
    if not _bars or _bars[-1]["t"] != _bar["t"]:
        _bars.append(_bar)
        while len(_bars) > 1500:
            _bars.pop(0)
    if not check:
        return
    _idx = len(_bars) - 1
    _state = expl_state.get(sym)
    if _state is None:
        if explosive_cooldown_ok(db, sym, _bar["t"]) and explosive_daily_ok(db, sym, _bar["t"]):
            _trig = check_explosive_trigger(_bars, _idx)
            if _trig:
                try:
                    with db_open(db) as _c:
                        log_explosive_stage1(_c, venue, sym, _trig)
                except Exception:
                    LOG.warning("RADAR56 explosive log failed %s", sym)
                _chg = _trig.get("change_24h")
                _chg_txt = f"{_chg:+.0%}" if _chg is not None else "未知"
                send(f"🌋 爆發異動｜觀察中｜{sym}｜1m 收 {_trig['price']:g}｜突破 {_trig['breakout_level']:g}\n"
                     f"成交額 {_trig['quote']:,.0f} U（{_trig['rvol']:.1f}×）｜24h {_chg_txt}\n"
                     f"僅觀察，不是進場訊號；先看回踩。")
                record_explosive(db, sym, _trig)
                expl_state[sym] = {"trigger": _trig, "start_idx": _idx + 1}
    else:
        _res = check_explosive_pullback(_bars, _state["trigger"], _state["start_idx"])
        if _res is not None:
            # Stage 2 完成只寫 signal_features（候選訊號），
            # 不發 Telegram、不升為強訊號；放棄／否決／跳過也清狀態。
            if "entry" in _res:
                try:
                    with db_open(db) as _c:
                        log_explosive_entry(_c, venue, sym, _state["trigger"], _res)
                except Exception:
                    LOG.warning("RADAR56 explosive entry log failed %s", sym)
            expl_state.pop(sym, None)
        elif _bars[-1]["t"] > _state["trigger"]["t"] + 360 * 60_000:
            # 超過 6 小時回踩窗仍未完成：放棄本次觸發。
            expl_state.pop(sym, None)


def market_loop(db, send):
    minq = max(1000, float(os.getenv("RADAR56_MIN_QUOTE", "30000")))
    mult = max(1, float(os.getenv("RADAR56_RVOL", "3")))
    spread = max(1, float(os.getenv("RADAR56_MAX_SPREAD_BPS", "30")))
    cool = max(60, int(os.getenv("RADAR56_COOLDOWN_MIN", "30")) * 60)
    poll_s = max(5, int(os.getenv("RADAR56_POLL_S", "15")))
    venue_order = [v.strip() for v in os.getenv("RADAR56_VENUE_ORDER", "OKX,BingX").split(",") if v.strip() in ("OKX", "BingX")] or ["OKX", "BingX"]
    # 爆發通道（影子模式）：每幣種一份 1m 全 K 線歷史（o/h/l/c/q）
    # 與 Stage 2 追蹤狀態。開關：RADAR56_EXPLOSIVE_ENABLED，
    # 預設開啟（只觀察、不發強訊號）。
    explosive_enabled = os.getenv("RADAR56_EXPLOSIVE_ENABLED", "1") == "1"
    expl_bars = {}
    expl_state = {}
    attempted = {}
    failures = 0

    def rebuild_explosive(sym, dicts):
        """標的切換資料源時以新源歷史重建爆發通道狀態，避免
        兩源成交額尺度混在同一基線；Stage 2 追蹤一併重置。"""
        if not explosive_enabled:
            return
        from explosive_radar import kline_to_bar
        bars = []
        for d in dicts:
            b = kline_to_bar(d)
            if b is not None:
                bars.append(b)
        expl_bars[sym] = bars[-1500:]
        expl_state.pop(sym, None)

    with ThreadPoolExecutor(max_workers=3) as checks:
        queue = {}
        while True:
            try:
                venue, names, histories, dicts_by_sym, sym_venue = _start_feed(db, venue_order)
                if failures:
                    LOG.info("RADAR56 feed recovered via %s after %d failed attempt(s)", venue, failures)
                failures = 0
                fb_available = bingx_available() if venue == "OKX" else set()
                last_seen = {}
                for sym in names:
                    seed_dicts = dicts_by_sym.get(sym) or []
                    last_seen[sym] = seed_dicts[-1]["t"] if seed_dicts else 0
                    if explosive_enabled and seed_dicts:
                        merged = {d["t"]: d for d in expl_bars.get(sym, [])}
                        merged.update({d["t"]: d for d in seed_dicts})
                        expl_bars[sym] = [merged[t] for t in sorted(merged)][-1500:]
                warned_syms = set()
                coverage_logged = None
                round_no = 0
                until = time.monotonic() + 900
                while time.monotonic() < until:
                    round_started = time.monotonic()
                    round_no += 1
                    round_ok = 0
                    for sym in names:
                        v = sym_venue.get(sym, venue)
                        # 備援中的標的每 20 輪試回主源：成功就切回
                        # 並以主源歷史重建（不混兩源成交額基線）。
                        if v == "BingX" and venue == "OKX" and round_no % 20 == 0:
                            try:
                                back = fetch_bars("OKX", sym, limit=100, attempts=1)
                            except Exception:
                                back = []
                            if back:
                                sym_venue[sym] = "OKX"
                                histories[sym] = OrderedDict(
                                    (d["t"], Bar.from_dict(d)) for d in back)
                                last_seen[sym] = back[-1]["t"]
                                rebuild_explosive(sym, back)
                                LOG.info("RADAR56 %s back on OKX", sym)
                                round_ok += 1
                                continue
                        # 歷史不足 61 根（seed 失敗或剛切換）時抓
                        # 100 根回補，讓 score() 的 60 根連續基線
                        # 盡快成立，不必逐根等 60 輪。
                        limit = 100 if len(histories[sym]) < 61 else 5
                        try:
                            fresh = fetch_bars(v, sym, limit=limit, attempts=2)
                        except Exception as e:
                            switched = False
                            if v == "OKX" and sym in fb_available:
                                try:
                                    back = fetch_bars("BingX", sym, limit=100, attempts=2)
                                except Exception:
                                    back = []
                                if back:
                                    sym_venue[sym] = "BingX"
                                    histories[sym] = OrderedDict(
                                        (d["t"], Bar.from_dict(d)) for d in back)
                                    last_seen[sym] = back[-1]["t"]
                                    rebuild_explosive(sym, back)
                                    LOG.warning("RADAR56 %s switched to BingX (%s)", sym, _err_desc(e))
                                    switched = True
                            if switched:
                                round_ok += 1
                                continue
                            if sym not in warned_syms:
                                LOG.warning("RADAR56 %s %s bars unavailable: %s", v, sym, _err_desc(e))
                                warned_syms.add(sym)
                            continue
                        warned_syms.discard(sym)
                        round_ok += 1
                        hist = histories[sym]
                        backfill = limit == 100
                        for d in fresh:
                            if d["t"] <= last_seen[sym]:
                                continue
                            last_seen[sym] = d["t"]
                            b = Bar.from_dict(d)
                            hist[b.t] = b
                            while len(hist) > 64:
                                hist.popitem(last=False)
                            # 回補的舊 K 線只進歷史不跑檢查；只有
                            # 最新一根（即時）才跑爆發與 score。
                            live_bar = (not backfill) or d["t"] == fresh[-1]["t"]
                            if explosive_enabled:
                                try:
                                    _explosive_on_closed_bar(db, send, v, sym, d, expl_bars, expl_state, check=live_bar)
                                except Exception:
                                    LOG.warning("RADAR56 explosive check failed %s", sym)
                            if not live_bar:
                                continue
                            for s, f in list(queue.items()):
                                if f.done():
                                    del queue[s]
                                    try:
                                        f.result()
                                    except Exception as e:
                                        LOG.warning("RADAR56 %s observation skipped: %s", s, type(e).__name__)
                            if len(queue) >= 9 or sym in queue or attempted.get(sym) == b.t or time.time() * 1000 - b.t > 90000:
                                continue
                            hit = score(hist.values(), b, minq, mult)
                            if hit:
                                attempted[sym] = b.t
                                queue[sym] = checks.submit(flag, db, send, v, sym, b, hit, cool, minq, mult, spread)
                    if names and round_ok == 0:
                        raise ValueError(f"all {venue} symbols failed")
                    coverage = (sum(1 for s in names if len(histories[s]) >= 61),
                                sum(1 for s in names if sym_venue.get(s, venue) == "BingX"))
                    if coverage != coverage_logged:
                        coverage_logged = coverage
                        LOG.info("RADAR56 coverage %d/%d scoreable (BingX fallback %d)",
                                 coverage[0], len(names), coverage[1])
                    time.sleep(max(1, poll_s - (time.monotonic() - round_started)))
            except Exception as e:
                failures += 1
                if failures == 1:
                    LOG.warning("RADAR56 feed unavailable: %s; retrying with backoff", type(e).__name__)
                time.sleep(feed_backoff_s(failures))


def start(db, make_sender):
    if not (os.getenv("RADAR56_NEWS_ENABLED","1")=="1" or os.getenv("RADAR56_MOVE_ENABLED","1")=="1"):
        return []
    dry=os.getenv("RADAR56_DRY_RUN","0")=="1"
    if dry:
        db=str(db)+".radar56-dry.sqlite3"
    init(db)
    def sender(msg):
        if dry:
            LOG.info("RADAR56 DRY RUN %s",msg.replace("\n"," | "))
        else:
            make_sender(msg)
    threads=[]
    for env, fn in (("RADAR56_NEWS_ENABLED",announce_loop),("RADAR56_MOVE_ENABLED",market_loop)):
        if os.getenv(env,"1")=="1":
            t=Thread(target=fn,args=(db,sender),daemon=True,name=fn.__name__)
            t.start()
            threads.append(t)
    return threads
