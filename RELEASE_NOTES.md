# BinanceWin 雷達即時 Telegram 通知 — Release Notes（2026-12-11）

基底：main，head `de1908ff`（2026-12-11 雷達優化三階段）。本次只修通知觸發路徑，
評分、門檻、權重、Telegram 文案（強訊號／爆發觀察／每小時狀態）全部不變。

## 稽核結果（用 GitHub API 讀 main 最新檔，逐項確認）

| 訊號 | 原本是不是即時 | 問題 |
|---|---|---|
| 強訊號（15m 掃描，前 3 名） | 是，但有漏洞 | 見修補 1 |
| 候選／觀察訊號 | 否，設計如此 | 每小時 digest 才發，冷卻 120 分鐘、最多 3 筆、只取 30 分鐘內新鮮的；本次依任務維持原規則，不升級為強訊號 |
| 爆發 Stage 1（1m 觀察） | 是，但有漏洞 | 見修補 2 |
| 爆發 Stage 2（回踩確認） | 否，設計如此 | 只寫 signal_features（候選訊號），不發 Telegram、不升強訊號；本次不改 |
| radar56 1m 量價異動（🟢／⚡） | 是 | send 在前、remember 在後，已是正確順序，不改 |
| 上市公告（🗞️） | 是 | send 在前、remember 在後，已是正確順序，不改 |
| 追蹤狀態變化（📍模擬成交／TP／SL） | 是 | tracking54.track_active 每分鐘檢查，狀態變化就發 Telegram，不改 |

另外發現 `worker.notify()`（v5）是死碼：全 repo 沒有任何呼叫點，
強訊號實際走 `scan_once()` 的 telegram，不是走 `notify()`。本次不刪除它，
只在測試裡把現況寫下來，避免之後有人誤以為改 `notify()` 就能改通知行為。

## 修補 1 — worker.py：強訊號通知與追蹤佇列脫鉤（主要問題）

舊寫法在 `scan_once()` 強訊號迴圈裡：
```python
if not queue_tracking(venue, symbol, r): continue
telegram(...)
```
`queue_tracking()` 在同一幣種已有 WAIT／OPEN 追蹤列時回傳 False，
於是 Telegram 直接被跳過。WAIT 60 分鐘失效、OPEN 最長 24 小時到期，
所以一個強訊號明明出現了，最長可能 24 小時都收不到通知，只會在
每小時狀態的「強訊號：N」計數裡看到數字。

新寫法：通知只看冷卻與事件封鎖，發完 Telegram、成功後才寫
`v53_alert_*` 狀態；`queue_tracking()` 改在通知後獨立 try/except
呼叫，失敗只寫 warning，不影響通知；追蹤仍照原規則每幣種同時只追一筆。
冷卻本身不變：`ALERT_COOLDOWN_MIN` 預設 120 分鐘（同一幣種＋方向），
只防短時間重複洗版；新增純函式 `_strong_alert_due()`，第一次通知
（無上次發送紀錄／紀錄無法解析）永遠不被冷卻擋住。

## 修補 2 — radar56.py：爆發 Stage 1 冷卻只在發送成功後登記

舊寫法先 `record_explosive()`（登記 60 分鐘冷卻／每日 2 次額度），
再 `send()` 發 Telegram。發送失敗（網路錯誤）也會消耗冷卻與額度，
該次觸發就永遠收不到通知。

新寫法：先寫 `signal_features`（資料記錄不受影響），再 `send()`，
成功後才 `record_explosive()`。發送失敗時外層 except 只記 warning，
不登記冷卻，下一根 K 線仍有機會重發。`flag()` 與 `announce_loop`
原本就是「先發送、後登記」，本次不改。

## 延遲上限（部署後，正常運作時）

- 強訊號：最慢 15 分鐘（15m 掃描週期）＋當輪掃描耗時。首次出現
  一定發；同一幣種＋方向重複出現時，最多再等 120 分鐘冷卻；
  每輪只通知前 3 名，第 4 名起只計入每小時狀態（原設計，不改）。
- 爆發 Stage 1：最快 1 分鐘（1m websocket 收到已收盤 K 線就檢查，
  觸發當下發送）；同一幣種冷卻 60 分鐘、每日上限 2 次；觸發期間
  （回踩窗最長 6 小時）同一幣種不重複發 Stage 1。
- 候選／觀察訊號：維持每小時 digest，最慢約 1 小時，且只取
  30 分鐘內的新鮮列、每小時最多 3 筆、冷卻 120 分鐘。
- 追蹤狀態變化（模擬成交／TP／SL／到期）：每分鐘檢查，狀態
  變化當下發送。

## 測試（全部通過）

- `test_radar_notify`：16 題（新增：`_strong_alert_due` 首次／冷卻內／
  冷卻後／損毀紀錄、scan_once 通知在佇列之前、冷卻預設 120 分鐘不變、
  前 3 名上限不變、文案不變、notify 死碼現況、爆發登記順序、Stage 2
  只記錄不發送、digest 無 Telegram 呼叫、每小時狀態仍用 digest）。
  測試只用 stdlib，用 ast 解析原始碼＋單獨 exec 純函式，不 import
  worker.py／radar56.py（它們 import requests／numpy／pandas 且模組
  頂層有副作用）。
- 舊測試對照：`test_signal_log` 16 題＋`test_explosive` 22 題＋
  `test_radar_optimize` 19 題＋`test_radar_notify` 16 題＝**73 題全過**。
- `ast.parse`：`worker.py`、`radar56.py`、`test_radar_notify.py` 通過。
- 沒有跑 `worker.py`／`radar56.py` 的即時迴圈、沒有跑 repo 測試、
  沒有下單、沒有接交易所 API key。`/tmp/BinanceWin` 完全沒有碰。

## 檔案清單（本次推送）

- `worker.py`（改：新增 `_strong_alert_due()`、強訊號通知與追蹤佇列脫鉤）
- `radar56.py`（改：爆發 Stage 1 先發送、成功後才登記冷卻）
- `test_radar_notify.py`（新增：16 題）
- `README.md`（改：頂部新增 2026-12-11 即時通知一節）
- `RELEASE_NOTES.md`（新增：本文件）
- `MANIFEST.txt`（新增：本次推送檔案清單）

## 部署後要檢查什麼（Railway 自動重新部署後）

1. Logs 正常啟動，無 `alert failed`／`tracking queue failed` 大量報錯
   （偶發 warning 屬正常：單一幣種通知或佇列失敗不應拖垮掃描）。
2. 下一個強訊號出現時，Telegram 在該輪 15m 掃描結束後立即收到
   🎯 訊息，不用等到整點的每小時狀態；每小時狀態的「已發通知」
   計數應同步增加。
3. 下一個爆發觸發時，Telegram 立即收到「🌋 爆發異動｜觀察中」，
   且 `signal_features` 有 `mode='explosive'` 的列。
4. 每小時狀態格式不變（候選／觀察摘要仍在，2026-12-10 已刪的
   診斷行不要回來）；候選訊號仍只出現在每小時 digest，不會
   單獨即時推送——這是刻意保留的原規則。
5. 若同一幣種已有 WAIT／OPEN 追蹤，新的強訊號現在仍會即時發
   Telegram（這就是本次修的主要問題），追蹤列本身仍只留舊的那一筆。
