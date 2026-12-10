# BinanceWin 雷達優化 — Release Notes（2026-12-11）

基底：main，head `cddde2d2`（2026-12-10 刪除 Telegram 診斷行之後）。
本次一次做完三個階段，全部不動評分與門檻。

## 一、數據補齊（live：部署後開始記錄）

`signal_features` 新增 5 欄，`macd_4h` 開始有值：

- `oi_change_24h`：24 小時 OI 變化比率。來源是既有的 `oi53` 表，
  取 23–25 小時前最近一筆；沒有就存 NULL，絕不拿 1 小時的值假裝。
- `funding_pctile_7d`：當前資金費率在過去 7 天的分位（0~1）。
  新增 `funding53` 表，每次抓資金費都寫一筆；歷史樣本 < 10 筆就存 NULL。
- `cvd_proxy`：K 線量價代理（值域 -1~1）。最近 20 根已收盤 15m K 線，
  以收盤漲跌方向為符號、quote_volume 為權重加總再除以總成交額。
  **不是真正的 taker CVD**：公開 K 線沒有 taker 買賣拆分，目前沒有穩定
  公開來源，所以先用代理值記錄，絕不假裝它是 taker CVD。
- `rvol` / `change_24h`：爆發通道的成交額相對倍數與 24h 漲跌幅
  （`mode='explosive'` 的列才有）。
- `macd_4h`：`worker.evaluate()` 已把 4h MACD 柱放進結果，
  之前這欄一直是 NULL；舊列仍為 NULL，不回填。
- `spread_bps`：仍為 NULL（`scan_once()` 沒抓買賣盤，沒有可靠來源）。
- 既有資料庫：`init_signal_log()` 啟動時檢查 `PRAGMA table_info`，
  缺欄位就 `ALTER TABLE ADD COLUMN` 補上，舊列不受影響；
  `log_signal()` 改為具名欄位寫入（補欄位後的欄位順序與新建表不同）。
- `worker.derivatives()` 回傳值由 2 元組改為 4 元組
  `(oi_1h, funding, oi_24h, funding_pctile_7d)`；1h OI 與單點資金費
  的舊行為不變。

## 二、因子驗證（不調門檻）

詳見 `FACTOR_VALIDATION.md`（腳本 `scripts/validate_factors.py`，
stdlib only，可重跑）。方法：校準 `signals.csv` 去重到 balanced mode
10,632 筆，走前切分 70% 訓練／30% 測試（切點 2026-11-14）；
只有訓練與測試都正向、且每組樣本 ≥ 30 筆才算通過。

- ADX ≥ 25：訓練 gap +0.079、測試 gap +0.218，兩邊都正向，
  但訓練通過組平均 R 仍為負值（−0.121R）。**微弱正向，記錄、不調門檻。**
- check_room（room_r 為空或 ≥ 1.5R）：訓練 gap +0.039、測試 gap +0.155，
  兩邊都正向，同樣不足以改門檻。**記錄、不調門檻。**
- room_r 數值 ≥ 1.5R：測試通過組只有 9 筆、gap 翻轉為 −0.753。**不採用。**
- ADX ≥ 25 且 room_r ≥ 1.5R：測試通過組只有 6 筆。**不採用。**
- OI 變化 ≥ 0：訓練期完全沒有 OI 資料（全集只有 373 / 10,632 筆有 OI），
  無法走前驗證。**不採用。**
- 資金費通過（signed ≤ 0.0005）：未通過組訓練 23 筆、測試 9 筆，
  gap 方向翻轉。**不採用。**

結論：**90 / 80 / 70 門檻、評分權重、ADX / OI / 資金費 / 回踩門檻全部不變。**
新因子（24h OI、7 天資金費分位、CVD 代理）本次只上線記錄、尚未驗證，
等覆蓋率上來、樣本夠了再驗證，驗證前不進評分。

## 三、爆發通道整合（影子模式，不是強訊號）

- 新增 `explosive_radar.py`，把 `explosive.py` 接進 `radar56.py`
  `market_loop()` 的 1m 觀察迴圈。
- Stage 1 觸發：寫 `radar56` 表（`kind='explosive'`）、寫
  `signal_features`（`mode='explosive'`、`grade='觀察訊號'`），
  並發一則「🌋 爆發異動｜觀察中」Telegram 訊息（明確寫「僅觀察，
  不是進場訊號；先看回踩」）。
- Stage 2 回踩確認完成：只寫 `signal_features`
  （`grade='候選訊號'`），不發 Telegram、不升為強訊號。
  放棄／否決／風險過小也只清狀態。
- 每幣種冷卻 60 分鐘、每日上限 2 次。
- 修 `radar56.score()` 的零成交額中位數 bug：取前 60 根「非零成交額」
  的中位數（非零樣本 < 10 根時改用非零均值，全為零則不觸發）。
  IOTX 2026-12-09 11:40 UTC 第一根噴發就是因此被漏掉。
- 隔離：爆發檢查包在 try/except 裡，任何例外只寫 warning，
  絕不能拖垮原本的雷達迴圈；可用 `RADAR56_EXPLOSIVE_ENABLED=0` 關掉。
- 注意：24h 漲跌幅需要 1,440 根 1m K 線（24 小時）才能算，
  部署初期 `change_24h` 會是 NULL，Stage 1 會跳過 24h 漲幅檢查
  （只看突破＋成交額），等歷史累積滿 24 小時後才開始檢查。

## 測試（全部通過，57 題）

- `test_signal_log`：16 題（舊，資料記錄模組）
- `test_explosive`：22 題（舊，爆發通道純函式）
- `test_radar_optimize`：19 題（新增：signal_log 遷移＋新欄位、
  cvd_proxy／funding 分位純函式、radar56 零成交額中位數修正、
  explosive_radar 冷卻／每日上限／kline 轉換／signal_features 寫入、
  evaluate() 回傳 macd_4h／cvd_proxy）
- `ast.parse`：全部 Python 檔案通過。
- 沒有跑 `worker.py` / `radar56.py` 的即時迴圈、沒有跑 repo 測試、
  沒有下單、沒有接交易所 API key。

## 部署後要檢查什麼（Railway 自動重新部署後）

1. Logs 顯示 worker 正常啟動，沒有 `derivatives` / `signal_log` 報錯。
2. 下一次 15m 掃描後，`signal_features` 新列的 `macd_4h` 不再是 NULL，
   `cvd_proxy` 有值（−1~1）；`oi_change_24h` 部署初期仍多為 NULL
   （需要 24 小時 OI 歷史才有值），`funding_pctile_7d` 需要 ≥ 10 筆
   資金費樣本才有值，這是預期的。
3. `SELECT * FROM signal_features WHERE mode='explosive'` 開始有列
   （Stage 1 觸發時寫入）；Telegram 出現「🌋 爆發異動｜觀察中」訊息時，
   確認它沒有被寫成強訊號。
4. 每小時 Telegram 狀態格式不變（2026-12-10 已刪掉的診斷行不要回來）。
5. 影子累積目標：爆發觸發 ≥ 20 次、一般訊號 ≥ 100 筆後，
   再用 `FACTOR_VALIDATION.md` 的方法重新走前驗證一次，
   驗證前不要動任何門檻。

## 檔案清單（本次推送）

- `worker.py`（改：evaluate 回傳 macd_4h／cvd_proxy、derivatives 回 4 元組、
  funding53 表、scan_once 寫入新因子）
- `radar56.py`（改：score 零成交額中位數修正、market_loop 接入爆發通道）
- `signal_log.py`（改：5 個新欄位、舊庫 ALTER TABLE 遷移、具名寫入、
  feature_summary 新計數）
- `explosive_radar.py`（新增：爆發通道接線層）
- `test_radar_optimize.py`（新增：19 題）
- `scripts/validate_factors.py`（新增：走前驗證腳本）
- `FACTOR_VALIDATION.md`（新增：因子驗證報告）
- `README_signal_log.md`（改：新欄位說明、2026-12-11 更新一節）
- `explosive_spec.md`（改：新增「2026-12-11 接入 radar56」一節）
- `README.md`（改：頂部新增 2026-12-11 更新一節）
- `RELEASE_NOTES.md`（新增：本文件）
- `MANIFEST.txt`（新增：本次推送檔案清單）
