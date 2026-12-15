## 2026-12-11 更新（雷達訊號即時 Telegram 通知）

- 強訊號通知與追蹤佇列脫鉤：舊寫法在 `scan_once()` 用 `queue_tracking()` 的回傳值擋 Telegram，同一幣種已有 WAIT／OPEN 追蹤列時直接跳過通知，最長可擋 24 小時；現在通知只看 120 分鐘冷卻與事件封鎖，發完才寫狀態，佇列失敗不影響通知。新增純函式 `_strong_alert_due()`，第一次通知永遠不被冷卻擋住。
- 爆發 Stage 1 冷卻只在 Telegram 成功發出後才登記：舊寫法先登記冷卻再發送，發送失敗也會消耗 60 分鐘冷卻與每日 2 次額度；現在先發送、成功後才登記。
- 候選／觀察訊號維持每小時 digest，不升級為強訊號；爆發 Stage 2 仍只記錄不發送。評分、門檻、權重、通知文案全部不變。詳見 `RELEASE_NOTES.md`。基底版本：main，head de1908ff5e54e01f558a10a92049ba7677fd5e6d（2026-12-11 雷達優化三階段）。

## 2026-12-11 更新（雷達優化，三階段一次做完）

- 數據補齊：`signal_features` 新增 `oi_change_24h`（24h OI 變化）、`funding_pctile_7d`（7 天資金費分位）、`cvd_proxy`（K 線量價代理，不是真正的 taker CVD）、`rvol`／`change_24h`（爆發通道）；`macd_4h` 改由 `worker.evaluate()` 回傳，不再是 NULL。既有資料庫由 `init_signal_log()` 用 `ALTER TABLE` 補欄位，舊列不受影響。缺資料存 NULL，絕不造假。評分、90 / 80 / 70 門檻、權重全部不變。
- 因子驗證：詳見 `FACTOR_VALIDATION.md`。ADX ≥ 25、check_room 兩邊都微弱正向但不足以改門檻；其餘（room_r 數值 ≥ 1.5R、ADX＋空間組合、OI ≥ 0、資金費通過）全部不採用。沒有改任何門檻。
- 爆發通道整合（影子模式）：`explosive_radar.py` 把 `explosive.py` 接進 `radar56.py` 的 1m 觀察迴圈；Stage 1 只發「🌋 爆發異動｜觀察中」訊息並寫 `signal_features`（`mode='explosive'`），Stage 2 只寫 `signal_features`，不發強訊號。`radar56.score()` 的零成交額中位數問題已修（IOTX 第一根噴發曾因此漏掉）。每幣種冷卻 60 分鐘、每日上限 2 次。
- 詳見 `RELEASE_NOTES.md`。基底版本：main，head cddde2d2494e76bc08b0663954d3e3df169f75d9（2026-12-10 刪除 Telegram 診斷行之後）。

## 2026-12-10 更新

- 新增 `signal_features` 訊號特徵記錄表（`signal_log.py`）：每次訊號把 ADX、RSI、KDJ、MACD、放量、ATR%、回踩、OI 變化、資金費率、BTC 方向、市場環境、進場／停損／停利攤平成欄位，缺資料存 NULL，結算時再把 TP / SL / TIME、net%、R、MFE / MAE 補回。只加記錄，不改評分、門檻或通知。
- 新增爆發型異動通道（`explosive.py`，影子／觀察模式）：獨立模組與說明文件，尚未接入 `worker.py` 或 `radar56.py`，不發進場通知。IOTX 2026-12-08／09 單一事件回測見 `backtest_iotx.md`（n=1，不能推論期望值）。
- 詳見 `RELEASE_NOTES.md`。基底版本：main，head 6973fd63585209906d75c767819b32b59c812ece（2026-12-09T15:04:11Z）。

# BinanceWin V5.4 精準進場追蹤研究版
1. 先備份 GitHub V5.3 與 SQLite。解壓 ZIP，將根目錄檔案上傳原 GitHub main，覆蓋同名檔案並新增 tracking54.py。Railway Start Command 保持 python worker.py。
2. 原 Telegram 變數、ONCE=0、TOP_N=30 保留。若已有 Volume，沿用 DB_PATH；沒有 Volume 時先取回舊資料庫，再把 Volume 掛載到 /app/data（程式會自動改用 /app/data/scanner.sqlite3，備份在 /app/data/backups；也可明確設定 DB_PATH=/app/data/scanner.sqlite3）。啟動時若 /app/data 的 DB 尚無資料、舊暫存 DB 還在，程式會自動遷移複製過去。無法取回舊檔就不能保證歷史保留。備份不是異地備份。
3. 確認 Railway Deployment successful、Logs 顯示 V5.4，Telegram 每小時狀態不再列人工核准與未驗證名單。九個指定合約仍需人工驗證，不能僅靠代號核准。原有 VERIFIED_EQUITY_CONTRACTS 不變。
4. 15分鐘掃描，強訊號前三名與冷卻保留。新增獨立 tracking54 表，每分鐘嘗試取得原交易所已收盤1m K線；訊號建立後下一完整分鐘起，開盤落在區間且至少1.5R才假設成交，訊號K線後60分鐘失效，24小時到期。固定原停損停利，遇同根雙觸及停損優先，缺K線停止結算。MFE/MAE 排除退出分鐘。報酬扣估計費用與滑價，未含實際資金費。不是實際成交。掃描或網路延遲可能使通知晚於一分鐘。若同分鐘成交並結算，只發結算通知。
5. 每日報告中文前三名，30筆以下標示樣本不足；原 v53 三策略模擬及歷史資料保留，與新增追蹤分開。市場環境為 BTC MACD 方向簡易分類。舊版回測仍用15m，不等於新增1m追蹤。原版美股驗證及事件手動黑名單保留。
限制：未接入美股獨立行情/交易日曆、實際資金費結算、策略自動淘汰、新權重、RSI/OI背離或完整市場環境分類；新增追蹤尚未做真實行情回測或 Railway/API 實測。既有 app.py 非 Railway worker，未修改。Telegram 網路重試可能重複通知。不要把評分當勝率。測試見 TEST_RESULTS.txt。
