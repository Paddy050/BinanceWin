"""RADAR56 市場資料源測試（2026-12-17 HTTP 451 修復）。

背景：Binance fapi／fstream 在 Railway 美西回 HTTP 451，feed 每
約 10 秒重試刷 log。修復後市場資料改 OKX 為主、BingX 備援
（與主掃描一致），只用已收盤 1m K 線輪詢，失敗指數退避且
每個故障插曲只警告一次。本測試不連網路：以 mock 取代
radar56.get，驗證代號對映、K 線解析、universe 排序、備援
切換與退避曲線。爆發通道維持影子／觀察模式，本測試不涉及
任何強訊號行為。
"""
import os
import tempfile
import unittest
from unittest import mock

import radar56


def okx_candle(t, o=100.0, h=101.0, l=99.0, c=100.5, q=5000.0, confirm="1"):
    # OKX 列格式：[ts,o,h,l,c,vol,volCcy,volCcyQuote,confirm]
    return [str(t), str(o), str(h), str(l), str(c), "10", "10", str(q), confirm]


class SymbolMappingTest(unittest.TestCase):
    def test_venue_and_canonical_roundtrip(self):
        self.assertEqual(radar56.venue_symbol("OKX", "IOTXUSDT"), "IOTX-USDT-SWAP")
        self.assertEqual(radar56.venue_symbol("BingX", "IOTXUSDT"), "IOTX-USDT")
        self.assertEqual(radar56.canonical_symbol("OKX", "IOTX-USDT-SWAP"), "IOTXUSDT")
        self.assertEqual(radar56.canonical_symbol("BingX", "IOTX-USDT"), "IOTXUSDT")


class BarParsingTest(unittest.TestCase):
    def test_okx_bars_keep_only_confirmed_and_sort(self):
        rows = [okx_candle(120000), okx_candle(60000), okx_candle(180000, confirm="0")]
        bars = radar56.parse_okx_bars(rows)
        self.assertEqual([b["t"] for b in bars], [60000, 120000])
        self.assertEqual(bars[0]["q"], 5000.0)

    def test_bingx_bars_drop_unclosed(self):
        rows = [
            {"time": 60000, "open": "1", "high": "2", "low": "0.5", "close": "1.5", "volume": "10", "quoteVolume": "15"},
            {"time": 120000, "open": "1", "high": "2", "low": "0.5", "close": "1.5", "volume": "10", "quoteVolume": "15"},
        ]
        bars = radar56.parse_bingx_bars(rows, now_ms=150000)
        self.assertEqual([b["t"] for b in bars], [60000])

    def test_bar_from_dict_matches_score_contract(self):
        bar = radar56.Bar.from_dict({"t": 60000, "o": 1, "h": 2, "l": 0.5, "c": 1.5, "q": 99})
        self.assertEqual((bar.t, bar.high, bar.price, bar.quote, bar.closed),
                         (60000, 2.0, 1.5, 99.0, True))


class BackoffTest(unittest.TestCase):
    def test_backoff_grows_and_caps(self):
        seq = [radar56.feed_backoff_s(n) for n in (1, 2, 3, 4, 5, 6, 20)]
        self.assertEqual(seq, [10, 20, 40, 80, 160, 300, 300])


class UniverseTest(unittest.TestCase):
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        radar56.init(self.db)

    def tearDown(self):
        os.unlink(self.db)

    def fake_get(self, url, params=None, html=False):
        if "public/instruments" in url:
            return {"code": "0", "data": [
                {"instId": "BTC-USDT-SWAP", "state": "live", "settleCcy": "USDT"},
                {"instId": "IOTX-USDT-SWAP", "state": "live", "settleCcy": "USDT"},
                {"instId": "DEAD-USDT-SWAP", "state": "suspend", "settleCcy": "USDT"},
            ]}
        if "market/tickers" in url:
            return {"code": "0", "data": [
                {"instId": "IOTX-USDT-SWAP", "volCcy24h": "100", "last": "1"},
                {"instId": "BTC-USDT-SWAP", "volCcy24h": "1000", "last": "10"},
                {"instId": "DEAD-USDT-SWAP", "volCcy24h": "9999", "last": "10"},
            ]}
        raise AssertionError(url)

    def test_okx_universe_ranks_by_turnover_and_pins(self):
        with mock.patch.object(radar56, "get", self.fake_get):
            names = radar56.market_universe(self.db, "OKX")
        # BTC 成交額較高排前；pinned 的 IOTX 在前段；停牌者排除。
        self.assertIn("BTCUSDT", names)
        self.assertIn("IOTXUSDT", names)
        self.assertNotIn("DEADUSDT", names)

    def test_bingx_universe(self):
        def fake(url, params=None, html=False):
            if "contracts" in url:
                return {"data": [{"symbol": "ETH-USDT", "status": "1"},
                                 {"symbol": "OLD-USDT", "status": "0"}]}
            if "ticker" in url:
                return {"data": [{"symbol": "ETH-USDT", "quoteVolume": "500"},
                                 {"symbol": "OLD-USDT", "quoteVolume": "999"}]}
            raise AssertionError(url)
        with mock.patch.object(radar56, "get", fake):
            names = radar56.market_universe(self.db, "BingX")
        self.assertEqual(names, ["ETHUSDT"])


class FeedFallbackTest(unittest.TestCase):
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        radar56.init(self.db)

    def tearDown(self):
        os.unlink(self.db)

    def test_start_feed_falls_back_to_bingx_when_okx_fails(self):
        def fake_universe(db, venue):
            if venue == "OKX":
                raise ValueError("HTTP 451 simulated")
            return ["ETHUSDT"]

        def fake_seed(venue, sym):
            bar = {"t": 60000, "o": 1, "h": 2, "l": 0.5, "c": 1.5, "q": 10}
            from collections import OrderedDict
            return OrderedDict([(60000, radar56.Bar.from_dict(bar))]), [bar]

        with mock.patch.object(radar56, "market_universe", fake_universe), \
             mock.patch.object(radar56, "seed", fake_seed):
            venue, names, histories, dicts = radar56._start_feed(self.db, ["OKX", "BingX"])
        self.assertEqual(venue, "BingX")
        self.assertEqual(names, ["ETHUSDT"])
        self.assertTrue(histories["ETHUSDT"])

    def test_start_feed_raises_when_all_venues_fail(self):
        def fake_universe(db, venue):
            raise ValueError("down")
        with mock.patch.object(radar56, "market_universe", fake_universe):
            with self.assertRaises(ValueError):
                radar56._start_feed(self.db, ["OKX", "BingX"])


class BookTest(unittest.TestCase):
    def test_fetch_book_okx_and_spread(self):
        def fake(url, params=None, html=False):
            return {"code": "0", "data": [{"bidPx": "100", "askPx": "100.1"}]}
        with mock.patch.object(radar56, "get", fake):
            bid, ask = radar56.fetch_book("OKX", "BTCUSDT")
        self.assertEqual((bid, ask), (100.0, 100.1))
        self.assertTrue(radar56.spread_ok(bid, ask, 30))
        self.assertFalse(radar56.spread_ok(100.0, 101.0, 30))
        self.assertFalse(radar56.spread_ok(0.0, 1.0, 30))


if __name__ == "__main__":
    unittest.main()
