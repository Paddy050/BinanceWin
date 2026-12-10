# BinanceWin 2026-12-10 更新說明

## 基底版本

- 來源：GitHub `Paddy050/BinanceWin`，branch `main`
- Head SHA：`6973fd63585209906d75c767819b32b59c812ece`
- Head commit：2026-12-09T15:04:11Z，`Add files via upload`
- 本次快照的 `worker.py`、`tracking54.py`、`radar56.py`、`README.md` 皆直接取自上述 head 的 GitHub API，未經本地複製或修改（除以下說明的接線與 README 章節外）。

## 本次包含的內容

### 1. 數據記錄升級（已接線，會實際生效）

新增 `signal_features` 訊號特徵記錄表（`signal_log.py`），並已按 `worker_patch.md` 接入：

- `worker.py` `main()`：啟動時建立新表。
- `worker.py` `scan_once()`：每次訊號寫入 `v53` 後，順便把特徵攤平寫一列（每個 mode 一列，不含 exit_mode）。
- `worker.py` `settle53()`：只用 `fixed` 出場寫結算結果，`24H` 統一寫成 `TIME`。
- `tracking54.py` `track_active()`：追蹤結算時把 TP / SL / TIME、net%、R、MFE / MAE 補回。

記錄的欄位包括 ADX、RSI、KDJ、MACD、放量倍數、ATR%、回踩、OI 變化、資金費率、BTC 方向、市場環境、進場／停損／停利。OI 與資金費率缺資料時存 NULL，絕不存 0。終端結果寫入後不會被覆寫。記錄失敗只寫 warning log，不會中斷掃描。

新表在下次部署、worker 啟動時自動建立（`CREATE TABLE IF NOT EXISTS`），舊表不受影響。舊的 `v53` / `tracking54` payload 不會自動回填，新表只記錄上線之後的訊號。

### 2. 爆發型異動通道（影子／觀察模式，獨立模組，尚未接線）

新增 `explosive.py`、`test_explosive.py`、`explosive_spec.md`、`backtest_iotx.md`、`backtest_iotx.json`，專門處理 IOTX 這類「一分鐘內暴漲、RSI 衝到 80」的標的：

- Stage 1 只觀察不進場（1m 突破前 30 分高點＋RVOL ≥ 3×＋24h 漲幅 ≥ +20%＋成交額 ≥ 30,000 USDT＋價差 ≤ 30 bps）。
- Stage 2 等回踩（回吐 38.2% 後再突破）才確認進場，跌破突破位就放棄。
- Stage 3 停損用回踩低點結構，目標 2R，24h 到期。

IOTX 2026-12-08／09 回測（見 `backtest_iotx.md`）：第一次觸發 12/9 19:40 台北時間，回踩進場 0.004184，TP +2.00R，持有 10 分鐘。**樣本只有一個事件（n=1），不能推論成期望值、勝率或獲利保證。** 回測用的是 Binance 公開現貨 1m K 線（合約 API 在此環境回 451 地區限制），現貨頂 0.006000 高於截圖的合約 24h 高 0.004699，合約上的觸發時間可能差 1~2 根 K 線。

## 明確沒有改的東西

- 評分權重、90 / 80 / 70 門檻、ADX / OI / 資金費率 / 回踩條件：全部不動。
- Telegram 通知文字、每日報告、每小時狀態：不動。
- 交易邏輯：本來就沒有下單，本次也不加任何下單程式碼。
- 舊表（`observations`、`performance`、`v5_signals`、`v53`、`oi53`、`tracking54`、`radar56`、`alerts`、`scans`）：不動。
- `backtest.py`、`radar56.py`、`app.py`：未包含在本快照的修改範圍內（`radar56.py` 為取自 head 的原檔，未修改）。

## 尚未接線（已知後續工作）

- **爆發型通道尚未接入即時迴圈**：`explosive.py` 是獨立模組，`worker.py` 與 `radar56.py` 都沒有呼叫它。上線方式為影子／觀察模式：Stage 1 只發觀察提醒，Stage 2 完成只記 `signal_features`（`mode='explosive'`，`grade='候選訊號'`），不升為強訊號。累積至少 20 次觸發後再檢討是否升級。
- **`radar56.py` 的 `med <= 0` 守衛尚未修**：回測發現零成交額會讓 RVOL 基線中位數變 0、漏掉第一根噴發，`radar56.py` 的 `score()` 有同樣的守衛。接入爆發型通道時應一併修，但本次快照刻意不動 `radar56.py`，留作後續 PR。
- `macd_4h` 與價差（`spread_bps`）欄位：目前訊號沒有這些資料來源，先留 NULL，不會用 1h MACD 或編造的價差填補。

## 怎麼測試

只跑新增的兩個測試檔，不要跑專案原本的測試：

```bash
python3 -m unittest test_signal_log test_explosive -v
```

預期：`test_signal_log` 16 個測試、`test_explosive` 22 個測試，全部通過。

上線後第一次掃描，可用 `feature_summary()` 快速檢查：`total` 應隨掃描次數成長；`null_oi_change` 預期接近全部（OKX OI 歷史只有約 100 小時造成的已知缺口，不是 bug）。

## 覆蓋方式

本快照是「直接覆蓋成最新版」用的完整檔案集合：取自 head 的原檔加上本次修改，請用同名檔案覆蓋 GitHub main 的對應檔案，並新增本快照中的新檔案（`signal_log.py`、`test_signal_log.py`、`README_signal_log.md`、`explosive.py`、`test_explosive.py`、`explosive_spec.md`、`backtest_iotx.md`、`backtest_iotx.json`、`RELEASE_NOTES.md`、`MANIFEST.txt`）。覆蓋前請先備份原 repo 與 SQLite（見 README.md 原有第 1 點）。
