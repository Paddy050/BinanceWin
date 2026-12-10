"""Independent public-data observation lane. No private exchange APIs or orders."""
import json
import logging
import math
import os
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
from urllib.parse import urlencode

import websocket

LOG = logging.getLogger("radar56")
TW = ZoneInfo("Asia/Taipei")
KST = ZoneInfo("Asia/Seoul")
FUT = "https://fapi.binance.com"
SPOT = "https://api.binance.com"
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
    def stream(cls, k):
        return cls(int(k["t"]), float(k["h"]), float(k["c"]), float(k["q"]), k["x"] is True)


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


def universe(db):
    instruments=get(FUT+"/fapi/v1/exchangeInfo")["symbols"]
    available={x["symbol"] for x in instruments if x.get("status")=="TRADING" and x.get("contractType")=="PERPETUAL" and x.get("quoteAsset")=="USDT" and SYMBOL.fullmatch(x["symbol"])}
    rows=get(FUT+"/fapi/v1/ticker/24hr")
    top=max(1,min(80,int(os.getenv("RADAR56_TOP_N","35"))))
    pinned=[x.strip().upper() for x in os.getenv("RADAR56_PINNED","IOTXUSDT").split(",") if x.strip()]
    with db_open(db) as c:
        data=c.execute("SELECT payload FROM radar56 WHERE kind='news' AND ts>=? ORDER BY ts DESC LIMIT 20",(time.time()-6*3600,)).fetchall()
    news=[t+"USDT" for (s,) in data for t in json.loads(s).get("tickers",[])]
    ranks=sorted((x for x in rows if x["symbol"] in available),key=lambda x:float(x["quoteVolume"]),reverse=True)[:top]
    return list(dict.fromkeys(x for x in news+pinned+[v["symbol"] for v in ranks] if x in available))[:100]


def spread_ok(book, limit):
    try:
        bid,ask=float(book["bidPrice"]),float(book["askPrice"])
        return math.isfinite(bid) and math.isfinite(ask) and 0<bid<=ask and 10000*(ask-bid)/((bid+ask)/2)<=limit
    except (KeyError, ValueError, TypeError):
        return False


def spot_status(sym,t,minq,mult):
    try:
        raw=get(SPOT+"/api/v3/klines",{"symbol":sym,"interval":"1m","limit":61,"endTime":t+59999})
        bars=[Bar.rest(x) for x in raw]
        curr=bars[-1]
        if curr.t!=t:
            return "未確認"
        return "同步突破放量" if score(bars[:-1],curr,minq,mult) else "未同步確認"
    except Exception:
        return "未確認（無對應現貨或資料暫不可用）"


def flag(db,send,sym,bar,hit,cooldown,minq,mult,maxspread):
    key=f"move:{sym}:{bar.t}"
    if present(db,key) or recent(db,"move",sym,cooldown) or time.time()*1000-bar.t>90000:
        return
    book=get(FUT+"/fapi/v1/ticker/bookTicker",{"symbol":sym})
    if not spread_ok(book,maxspread):
        return
    observed=int(time.time()*1000)
    spot=spot_status(sym,bar.t,max(1000,minq/5),mult)
    if time.time()*1000-bar.t>90000:
        return
    level,ratio=hit
    at=datetime.fromtimestamp(bar.t/1000,timezone.utc)
    stamp=datetime.now(TW).strftime("%H:%M:%S")
    send(f"{'🟢 量價優先' if spot=='同步突破放量' else '⚡ 異動預警'}｜{sym}｜幣安永續 1 分\n"
         f"{tw(at)} K 線（{'已收' if bar.closed else '未收，可能縮回'}）｜訊號價 {bar.price:g}｜前 30 分高 {level:g}\n"
         f"成交額 {bar.quote:,.0f} U（前 60 分中位數 {ratio:.1f}×）｜現貨：{spot}\n"
         f"檢查時買一／賣一 {book['bidPrice']} / {book['askPrice']}｜台灣 {stamp}\n僅觀察，不是進場訊號；先看回踩。")
    remember(db,key,"move",sym,{"price":bar.price,"closed":bar.closed,"level":level,"quote":bar.quote,"ratio":ratio,
                             "bid":book["bidPrice"],"ask":book["askPrice"],"spot":spot,"observed_ms":observed})


def seed(sym):
    t0=int(time.time()*1000)//60000*60000
    bars=get(FUT+"/fapi/v1/klines",{"symbol":sym,"interval":"1m","limit":61,"endTime":t0-1})
    return OrderedDict((x.t,x) for x in map(Bar.rest,bars) if x.t<t0)


def market_loop(db,send):
    minq=max(1000,float(os.getenv("RADAR56_MIN_QUOTE","30000")))
    mult=max(1,float(os.getenv("RADAR56_RVOL","3")))
    spread=max(1,float(os.getenv("RADAR56_MAX_SPREAD_BPS","30")))
    cool=max(60,int(os.getenv("RADAR56_COOLDOWN_MIN","30"))*60)
    wsbase=os.getenv("RADAR56_WS","wss://fstream.binance.com/market/stream?streams=")
    attempted={}
    # 爆發通道（影子模式）：每幣種一份 1m 全 K 線歷史（o/h/l/c/q，
    # Bar 沒有 open/low 所以另外存）與 Stage 2 追蹤狀態。
    # 開關：RADAR56_EXPLOSIVE_ENABLED，預設開啟（只觀察、不發強訊號）。
    explosive_enabled = os.getenv("RADAR56_EXPLOSIVE_ENABLED", "1") == "1"
    expl_bars = {}
    expl_state = {}
    with ThreadPoolExecutor(max_workers=6) as seeds, ThreadPoolExecutor(max_workers=3) as checks:
        queue={}
        while True:
            ws=None
            try:
                names=universe(db)
                if not names:
                    raise ValueError("empty Binance universe")
                histories={}
                tasks={s:seeds.submit(seed,s) for s in names}
                for sym, f in tasks.items():
                    try:
                        histories[sym]=f.result()
                    except Exception:
                        histories[sym]=OrderedDict()
                LOG.info("RADAR56 seeded %d/%d futures; starting 1m feed",sum(bool(h) for h in histories.values()),len(names))
                ws=websocket.create_connection(wsbase+"/".join(f"{s.lower()}@kline_1m" for s in names),timeout=18)
                until=time.monotonic()+900
                while time.monotonic()<until:
                    m=json.loads(ws.recv())
                    k=m.get("data",m).get("k")
                    if not isinstance(k,dict) or k.get("s") not in histories or k.get("i")!="1m":
                        continue
                    sym=k["s"]; b=Bar.stream(k); hist=histories[sym]
                    if b.closed:
                        hist[b.t]=b
                        while len(hist)>64:
                            hist.popitem(last=False)
                    # --- 爆發通道（影子／觀察模式）---
                    # 只在已收盤的 1m K 線上跑 Stage 1 / Stage 2；
                    # 任何例外都只寫 warning，絕不能拖垮原本的雷達迴圈。
                    if explosive_enabled:
                        try:
                            from explosive_radar import (
                                check_explosive_pullback, check_explosive_trigger,
                                explosive_cooldown_ok, explosive_daily_ok,
                                kline_to_bar, log_explosive_entry,
                                log_explosive_stage1, record_explosive,
                            )
                            _bar = kline_to_bar(k)
                            if _bar is not None and b.closed:
                                _bars = expl_bars.setdefault(sym, [])
                                if not _bars or _bars[-1]["t"] != _bar["t"]:
                                    _bars.append(_bar)
                                    while len(_bars) > 1500:
                                        _bars.pop(0)
                                _idx = len(_bars) - 1
                                _state = expl_state.get(sym)
                                if _state is None:
                                    if explosive_cooldown_ok(db, sym, _bar["t"]) and explosive_daily_ok(db, sym, _bar["t"]):
                                        _trig = check_explosive_trigger(_bars, _idx)
                                        if _trig:
                                            try:
                                                with db_open(db) as _c:
                                                    log_explosive_stage1(_c, "Binance", sym, _trig)
                                            except Exception:
                                                LOG.warning("RADAR56 explosive log failed %s", sym)
                                            _chg = _trig.get("change_24h")
                                            _chg_txt = f"{_chg:+.0%}" if _chg is not None else "未知"
                                            send(f"🌋 爆發異動｜觀察中｜{sym}｜1m 收 {_trig['price']:g}｜突破 {_trig['breakout_level']:g}\n"
                                                 f"成交額 {_trig['quote']:,.0f} U（{_trig['rvol']:.1f}×）｜24h {_chg_txt}\n"
                                                 f"僅觀察，不是進場訊號；先看回踩。")
                                            # 2026-12-11 即時通知修正：冷卻／每日上限只在
                                            # Telegram 成功發出後才登記。舊寫法先登記再
                                            # 發送，發送失敗（網路錯誤）也會消耗 60 分鐘
                                            # 冷卻與每日 2 次額度，該次觸發就永遠收不到
                                            # 通知。發送失敗時外層 except 會記 warning，
                                            # 不登記冷卻，下一根 K 線仍有機會重發。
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
                                                    log_explosive_entry(_c, "Binance", sym, _state["trigger"], _res)
                                            except Exception:
                                                LOG.warning("RADAR56 explosive entry log failed %s", sym)
                                        expl_state.pop(sym, None)
                                    elif _bars[-1]["t"] > _state["trigger"]["t"] + 360 * 60_000:
                                        # 超過 6 小時回踩窗仍未完成：放棄本次觸發。
                                        expl_state.pop(sym, None)
                        except Exception:
                            LOG.warning("RADAR56 explosive check failed %s", sym)
                    for s, f in list(queue.items()):
                        if f.done():
                            del queue[s]
                            try:
                                f.result()
                            except Exception as e:
                                LOG.warning("RADAR56 %s observation skipped: %s",s,type(e).__name__)
                    if len(queue)>=9 or sym in queue or attempted.get(sym)==b.t or time.time()*1000-b.t>90000:
                        continue
                    hit=score(hist.values(),b,minq,mult)
                    if hit:
                        attempted[sym]=b.t
                        queue[sym]=checks.submit(flag,db,send,sym,b,hit,cool,minq,mult,spread)
            except Exception as e:
                LOG.warning("RADAR56 feed retry: %s",type(e).__name__)
                time.sleep(10)
            finally:
                if ws:
                    ws.close()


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
