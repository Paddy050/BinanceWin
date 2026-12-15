# signal_features：訊號特徵記錄表

本文件說明 `signal_log.py` 新增的 `signal_features` 表：
欄位是什麼、怎麼查、怎麼接到現有的校準流程。

> 背景：2026-12-10 的公開行情校準（90 天、OKX 前 30 大永續合約、
> 31,896 筆已結算交易）發現：整體平均 -0.13R、盈虧比 0.92，
> 沒有任何門檻調整能在訓練期和測試期同時變好，所以**不建議調門檻**。
> 另一個發現是 OI 缺資料 96.5%（OKX OI 歷史只給約 100 小時），
> 根本沒辦法判斷 OI 有沒有用。
> 這張表的目的就是把「每次訊號的完整特徵」攤平成可查詢的欄位，
> 讓下一次校準不用再解析 JSON payload，也能正確統計缺資料的比例。

---

## 1. Schema

表名：`signal_features`
主鍵：`(venue, symbol, t, mode, grade)` — 同一支標的、同一根訊號 K 線、
同一種模式、同一等級，只有一列。`v53` 的 3 種 exit_mode
（fixed / breakeven / trailing）是同一筆訊號的不同出場假設，
所以這裡不分 exit_mode；結算結果以 `fixed` 為準（見 `worker_patch.md`）。

| 欄位 | 型別 | 說明 |
|---|---|---|
| venue | TEXT | 交易所來源，例如 `OKX` / `BingX` |
| symbol | TEXT | 例如 `BTC-USDT-SWAP` |
| t | INTEGER | 訊號 K 線的 close_ms（毫秒時間戳） |
| direction | TEXT | `偏多` / `偏空` |
| mode | TEXT | `balanced` / `strict` / `retest` |
| grade | TEXT | `強訊號` / `候選訊號` / `觀察訊號` |
| score | INTEGER | 評分（0–100），權重公式不變，見 worker.py |
| adx | REAL | ADX（14），趨勢強度 |
| rsi | REAL | 15m RSI（14） |
| k / d / j | REAL | 15m KDJ |
| macd_1h | REAL | 1h MACD 柱（`r['macd']`） |
| macd_4h | REAL | 4h MACD 柱；2026-12-11 起 `worker.evaluate()` 已回傳，舊列仍為 NULL |
| volume_multiple | REAL | 放量倍數（`r['volume']`，相對過去 20 根 quote_volume 中位數） |
| atr | REAL | 15m ATR（絕對價格單位） |
| atr_pct | REAL | `100 * atr / price`；price <= 0 或缺資料時為 NULL |
| extension_atr | REAL | 收盤價偏離 EMA20 的 ATR 倍數（追價程度） |
| room_r | REAL | 到最近擺動高/低的盈虧空間（R 數） |
| retest | INTEGER | 1 = 有回踩確認，0 = 沒有 |
| oi_change | REAL | OI 變化比率（1 小時，例如 0.015 = +1.5%）；**缺資料存 NULL，絕不存 0** |
| oi_change_24h | REAL | OI 24 小時變化比率（2026-12-11 新增）；沒有 24 小時前的 OI 紀錄就存 NULL，絕不拿 1 小時的值假裝 |
| funding_rate | REAL | 資金費率（例如 0.0002）；**缺資料存 NULL，絕不存 0** |
| funding_pctile_7d | REAL | 當前資金費率在過去 7 天的分位（0~1，2026-12-11 新增）；歷史樣本 < 10 筆就存 NULL |
| cvd_proxy | REAL | K 線量價代理（2026-12-11 新增，值域 -1~1）：最近 20 根已收盤 15m K 線，以收盤漲跌方向為符號、quote_volume 為權重加總再除以總成交額。**不是真正的 taker CVD**（公開 K 線沒有 taker 買賣拆分），記錄用，不進評分 |
| rvol | REAL | 爆發通道成交額相對中位數倍數（`mode='explosive'` 的列才有） |
| change_24h | REAL | 爆發通道 24 小時漲跌幅（`mode='explosive'` 的列才有） |
| btc_direction | INTEGER | 1（多頭）/ -1（空頭）/ 0（震盪）/ NULL（缺資料） |
| regime | TEXT | `多頭` / `空頭` / `震盪` / `未知`（由 btc_direction 衍生） |
| spread_bps | REAL | 買賣價差（bps）；`scan_once()` 目前沒抓，先留 NULL |
| entry | REAL | 進場參考價（`r['price']`，訊號 K 線收盤價） |
| stop | REAL | 停損價 |
| target | REAL | 停利價（2R） |
| lo / hi | REAL | 進場允許區間（`price ± 0.25 ATR`） |
| outcome | TEXT | 結算結果：`TP` / `SL` / `TIME`（`24H` 會被寫成 `TIME`）/ `GAP` / `EXPIRED`；未結算為 NULL |
| net_pct | REAL | 結算淨報酬 %（已扣手續費加滑價，未含資金費實際結算） |
| r_multiple | REAL | 結算 R 倍數 |
| mfe | REAL | 完整持倉分鐘的最大有利偏移 %（只有 tracking54 才有） |
| mae | REAL | 完整持倉分鐘的最大不利偏移 %（只有 tracking54 才有） |
| exit_ms | INTEGER | 出場 K 線的 close_ms |
| created_utc | TEXT | 這列寫入的時間（UTC，ISO 8601） |

寫入時 outcome / net_pct / r_multiple / mfe / mae / exit_ms 都是 NULL，
等 `settle53()` 或 `tracking54.track_active()` 結算後才用
`update_outcome()` 補上。終端結果（TP / SL / TIME）一旦寫入就不會被覆寫。

---

## 2. 快速健康檢查

```python
from signal_log import feature_summary
print(feature_summary(conn))
```

回傳範例：

```python
{
    'total': 1234,
    'by_grade': {'強訊號': 103, '候選訊號': 791, '觀察訊號': 340},
    'by_mode': {'balanced': 412, 'strict': 411, 'retest': 411},
    'by_regime': {'多頭': 300, '空頭': 400, '震盪': 534},
    'null_oi_change': 1190,     # OI 缺資料筆數：預期接近 total，見下方
    'null_funding_rate': 12,
    'null_oi_change_24h': 1200, # 2026-12-11 新增計數（部署初期幾乎全缺）
    'null_funding_pctile_7d': 1200,
    'null_cvd_proxy': 0,        # cvd_proxy 只要有 K 線就能算，幾乎不缺
    'with_outcome': 900,
    'terminal_outcome': 850,
}
```

**預期現象（不是 bug）：** `null_oi_change` 會接近 `total`，
因為 OKX 的 OI 歷史只給最近約 100 小時，90 天裡大部分訊號本來就拿不到 OI。
如果有一天 `null_oi_change` 明顯下降，代表 OI 來源換了（例如改用 Binance），
那時候才能認真評估 OI 這個因子。

---

## 3. 校準查詢範例

以下查詢都假設你只看「已結算」的列（`outcome IS NOT NULL`），
並且每個分組至少 30 筆才下結論（`HAVING COUNT(*) >= 30`）。
少於 30 筆的組別要標示「樣本不足」，不要調門檻。
`net_pct` 是每筆的淨報酬 %，`r_multiple` 是 R 倍數；
盈虧比（profit factor）= 正報酬總和 / 負報酬總和的絕對值。

### 3.1 整體、各 mode、各等級、各市場環境

```sql
-- 整體
SELECT COUNT(*) AS n,
       AVG(CASE WHEN net_pct > 0 THEN 1.0 ELSE 0.0 END) AS win_rate,
       AVG(r_multiple) AS avg_r,
       AVG(net_pct) AS avg_net_pct
FROM signal_features
WHERE outcome IN ('TP', 'SL', 'TIME');

-- 各 mode × 等級（只看樣本 >= 30 的組）
SELECT mode, grade, COUNT(*) AS n,
       AVG(CASE WHEN net_pct > 0 THEN 1.0 ELSE 0.0 END) AS win_rate,
       AVG(r_multiple) AS avg_r,
       SUM(CASE WHEN net_pct > 0 THEN net_pct ELSE 0 END)
         / NULLIF(ABS(SUM(CASE WHEN net_pct < 0 THEN net_pct ELSE 0 END)), 0)
         AS profit_factor
FROM signal_features
WHERE outcome IN ('TP', 'SL', 'TIME')
GROUP BY mode, grade
HAVING COUNT(*) >= 30
ORDER BY avg_r DESC;

-- 各市場環境
SELECT regime, COUNT(*) AS n,
       AVG(CASE WHEN net_pct > 0 THEN 1.0 ELSE 0.0 END) AS win_rate,
       AVG(r_multiple) AS avg_r
FROM signal_features
WHERE outcome IN ('TP', 'SL', 'TIME')
GROUP BY regime
HAVING COUNT(*) >= 30;
```

### 3.2 單一因子有沒有分出好壞（以 ADX 為例）

```sql
-- ADX >= 25 vs ADX < 25：兩邊都要 >= 30 筆，差距才值得看
SELECT CASE WHEN adx >= 25 THEN 'ADX>=25' ELSE 'ADX<25' END AS bucket,
       COUNT(*) AS n,
       AVG(CASE WHEN net_pct > 0 THEN 1.0 ELSE 0.0 END) AS win_rate,
       AVG(r_multiple) AS avg_r
FROM signal_features
WHERE outcome IN ('TP', 'SL', 'TIME') AND adx IS NOT NULL
GROUP BY bucket
HAVING COUNT(*) >= 30;
```

同樣的寫法可以套到其他因子，門檻照專案現況：
`rsi >= 52`（偏多）/ `rsi <= 48`（偏空）、`volume_multiple >= 1.8`、
`room_r >= 1.5`、`retest = 1`、`oi_change >= 0`、`funding_rate` 區間。
**注意：** `oi_change` 的分組要先排除 NULL（`oi_change IS NOT NULL`），
不然缺資料的列會被誤算成某一邊；而且 OI 有資料的筆數很少時，
即使差距看起來大，也要先標示樣本不足。

### 3.3 OI / 資金費率的缺資料比例（每次校準都要先報）

```sql
SELECT COUNT(*) AS total,
       SUM(CASE WHEN oi_change IS NULL THEN 1 ELSE 0 END) AS null_oi,
       SUM(CASE WHEN oi_change_24h IS NULL THEN 1 ELSE 0 END) AS null_oi_24h,
       SUM(CASE WHEN funding_rate IS NULL THEN 1 ELSE 0 END) AS null_funding,
       SUM(CASE WHEN funding_pctile_7d IS NULL THEN 1 ELSE 0 END) AS null_funding_pctile,
       100.0 * SUM(CASE WHEN oi_change IS NULL THEN 1 ELSE 0 END) / COUNT(*)
         AS null_oi_pct
FROM signal_features;
```

新因子的驗證條件（見 `FACTOR_VALIDATION.md`）：只有在訓練期和測試期
都正向、且每組樣本 ≥ 30 筆時才算通過；`oi_change_24h` /
`funding_pctile_7d` / `cvd_proxy` 在 2026-12-11 還沒有足夠樣本，
**本次只上線記錄，尚未驗證，不進評分**。

### 3.4 Walk-forward 切分（時間切分，不要隨機切分）

```sql
-- 以某個切分點（例如 2026-11-14）把訓練期和測試期分開算，
-- 門檻只在訓練期找，測試期只驗證，不要用全部資料同時找門檻又驗證。
SELECT CASE WHEN t < 1792000000000 THEN 'train' ELSE 'test' END AS split,
       COUNT(*) AS n,
       AVG(r_multiple) AS avg_r
FROM signal_features
WHERE outcome IN ('TP', 'SL', 'TIME')
GROUP BY split;
```

（切分點請換成實際的毫秒時間戳；`t` 是訊號 K 線的 close_ms。）

---

## 4. 匯出給現有校準流程

現有的校準流程在 `~/workspace/binancewin-calibration/`，
吃的是 `signals.csv`。`signal_features` 可以直接匯出成同樣欄位對照的 CSV：

```bash
sqlite3 /app/data/scanner.sqlite3 <<'SQL'
.headers on
.mode csv
.output signal_features.csv
SELECT venue, symbol, t, direction, mode, grade, score,
       adx, rsi, k, d, j, macd_1h, macd_4h, volume_multiple,
       atr, atr_pct, extension_atr, room_r, retest,
       oi_change, oi_change_24h, funding_rate, funding_pctile_7d,
       cvd_proxy, rvol, change_24h, btc_direction, regime, spread_bps,
       entry, stop, target, lo, hi,
       outcome, net_pct, r_multiple, mfe, mae, exit_ms, created_utc
FROM signal_features
ORDER BY t;
SQL
```

注意：
- 請對 SQLite **副本**下查詢，不要直接對 Railway 線上正在寫入的
  `/app/data/scanner.sqlite3` 下長時間查詢；先備份再查。
- `outcome` 為 NULL 的列是「還沒結算」，匯出時要保留，不要刪掉，
  校準時再用 `WHERE outcome IN ('TP','SL','TIME')` 過濾。
- `spread_bps` 目前幾乎都是 NULL，這是預期的，
  不要拿它們去填 0 或拿其他欄位的值來補。`macd_4h` 自 2026-12-11 起
  已由 `worker.evaluate()` 回傳，部署後的新列不再是 NULL；
  舊列的 `macd_4h` 仍為 NULL，不要回填。

---

## 5. 2026-12-11 更新（雷達優化，三階段一次做完）

- **數據補齊（不動評分與門檻）：** `signal_features` 新增
  `oi_change_24h`、`funding_pctile_7d`、`cvd_proxy`、`rvol`、`change_24h`
  五欄；`macd_4h` 改由 `worker.evaluate()` 回傳（之前是 NULL）。
  既有資料庫由 `init_signal_log()` 用 `ALTER TABLE` 補欄位，舊列不受影響。
  `worker.derivatives()` 現在回傳 4 元組
  `(oi_1h, funding, oi_24h, funding_pctile_7d)`；OI 24h 變化取
  23–25 小時前最近一筆 `oi53` 紀錄，沒有就存 NULL；資金費分位用
  `funding53` 表（每次抓資金費都寫一筆）算過去 7 天的分位，
  樣本 < 10 筆就存 NULL。`spread_bps` 仍為 NULL（沒有可靠來源）。
  真正的 taker CVD 沒有穩定公開來源，所以 `cvd_proxy` 是 K 線量價代理，
  不是 taker CVD。
- **因子驗證（不調門檻）：** 詳見 `FACTOR_VALIDATION.md`。
  ADX ≥ 25、check_room 兩邊都微弱正向但不足以改門檻；
  其餘（room_r 數值 ≥ 1.5R、ADX＋空間組合、OI ≥ 0、資金費通過）
  全部不採用。90 / 80 / 70 門檻、權重、ADX / OI / 資金費 / 回踩門檻不變。
- **爆發通道整合（影子模式）：** 詳見 `explosive_spec.md` 新增的
  「2026-12-11 接入 radar56」一節。`explosive_radar.py` 把
  `explosive.py` 接進 `radar56.py` 的 1m 觀察迴圈；
  Stage 1 只發「🌋 爆發異動｜觀察中」訊息並寫 `signal_features`
 （`mode='explosive'`、`grade='觀察訊號'`），Stage 2 只寫
  `signal_features`（`grade='候選訊號'`），不發強訊號。
  `radar56.score()` 的零成交額中位數問題已修（IOTX 第一根噴發曾因此漏掉）。
  每幣種冷卻 60 分鐘、每日上限 2 次。

## 6. 不在這次 PR 做的事情

- 舊資料回填：`v53` / `tracking54` 的舊 payload 不會自動轉進這張表。
  如果之後要回填，需要另外寫一次性腳本，並且要處理舊 payload
  缺 `btc_direction` / `regime` / `spread_bps` 的問題。
- 門檻調整：這張表只是讓校準「有資料可算」，不代表任何門檻應該改。
  門檻要改之前，必須先有 walk-forward 驗證（訓練期和測試期同時變好，
  且每組樣本 >= 30 筆）。
- OI 來源更換：OKX OI 歷史只有約 100 小時是已知的限制，
  換 Binance OI 是另一個 PR，不在這次範圍內。
