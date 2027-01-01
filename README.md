## 2027-01-02 更新（底部箱體分形影子記錄）

- 使用者批准把 J's Family 式判讀（大週期底部箱體＋下降趨勢線壓制＋突破觸發價才啟動）量化進影子記錄：新增 `bottom_box.py`，每筆訊號（寫入 `signal_features`）與可操作計畫 A/B 級（寫入 `actionable_plans`）新增 9 欄：`bottom_box_source`（daily_box_v1／unavailable）、`box_state`（in_box／breakout／below_box／no_box）、`box_top_pct`／`box_bottom_pct`（箱頂／箱底距現價帶號%）、`box_width_pct`、`box_position_pct`（現價在箱內相對位置，可 >100）、`box_days`、`desc_trendline_pct`（下降趨勢線距現價帶號%）、`breakout_trigger_pct`（觸發價距現價帶號%，正值還差多少、負值已突破）。既有 DB 自動補欄，舊列為 NULL。
- 定義：只用已收盤日線（與日線結構層共用同一份抓取與 as_of 切面，零新增請求），至少 60 根。箱體為最近一根之前最長 20~90 天區間，須同時滿足收盤區間寬度 <=45%、log 收盤斜率絕對值 <=0.3%/天、箱體中軸 <= 前高 75%（底部）；箱頂／箱底取 high 第 90／low 第 10 百分位。無合格箱體時以最近 20 天照算距離、state=no_box，不宣稱箱體成立。下降線由最高 fractal 波段高點連其後最近較低波段高點外推；觸發價取箱頂與趨勢線近者。資料不足 source=unavailable、其餘 NULL 不猜。
- `BOTTOM_BOX_ENABLED=0` 停用（欄位存 NULL／unavailable，其餘行為不變；與 DAILY_STRUCTURE_ENABLED 獨立，任一開啟即抓日線）。
- 只記錄：不進評分、不改強訊號門檻、不改進場／止損／TP、不新增推播。累積樣本後再評估底部箱體狀態與觸發距離的預測力，未評估前不當進場依據。限制：箱體門檻未經樣本驗證，寬於 45% 的山寨底部會記成 no_box。測試 571 題全過（原 556＋新增 15）。

## 2026-12-31 更新（ADX＋布林寬度百分位影子記錄）

- 使用者批准把 Gate 文章缺口分析剩下的兩項加進影子記錄：新增 `trend_volatility.py`，每筆訊號（寫入 `signal_features`）與可操作計畫 A/B 級（寫入 `actionable_plans`）新增 4 欄：`adx_15m`、`adx_1h`（ADX(14) 0~100）、`bbw_pct_15m`（布林帶寬 (上-下)/中軌%，Bollinger(20,2) 母體標準差）、`bbw_percentile_15m`（當前帶寬在過去最多 200 個帶寬值中的百分位，擠壓接近 0）。既有 DB 自動補欄，舊列為 NULL。
- ADX 公式與 `strategy53.adx` 完全一致（ewm alpha=1/14 平滑），`adx_1h` 與既有 `signal_features.adx` 同口徑同值，價值在 `actionable_plans` 補齊與兩表統一欄位；至少 50 根才算，資料不足 NULL 不猜。布林百分位回望 200 個帶寬值（約 50 小時，至少 100 個才算）：原建議 480 根需分頁多抓且會改變 evaluate 輸入長度，故兩路徑統一最近 220 根 15m 計算（計畫路徑抓取由 120 根增至 300 根，同一次請求），限制是擠壓基準約 2 天。
- 計畫路徑 1h K 線於確認時注入抓取（110 根、以 confirm_ts 切面）；`ADX_BBW_ENABLED=0` 停用（欄位存 NULL）。
- 只記錄：不進評分、不改強訊號門檻、不改進場／止損／TP、不新增推播。累積樣本後再評估趨勢強度與擠壓的預測力，未評估前不當進場依據。測試 556 題全過（原 538＋新增 18）。

## 2026-12-31 更新（日線結構層影子記錄）

- 背景：使用者看了 Telegram 頻道 J's Family 的 STRK 日線分析（日線 MACD 水下翻上、阻力區、條件式加倉），要求雷達學日線結構判讀；現行雷達全是 15 分鐘層。使用者批准先加影子記錄累積樣本，不直接改門檻。
- 新增 `daily_structure.py`，每筆訊號（寫入 `signal_features`）與可操作計畫 A/B 級（寫入 `actionable_plans`）新增 5 欄：`daily_macd_state`（above_zero/below_zero/crossing_up/crossing_down）、`daily_macd_hist_pct`（hist/收盤價%）、`daily_resistance_pct`（最近上方波段高點距現價%，正值；上方無波段高點為 NULL＝空間開放）、`daily_support_pct`（最近下方波段低點距現價%，負值）、`daily_trend`（日線收盤 vs EMA50：above/below）。既有 DB 自動補欄，舊列為 NULL。
- 定義：只用已收盤日線（抓 150 根、至少 60 根才算，資料不足全 NULL 不猜）；MACD(12,26,9) EMA 遞推與 worker 同公式；阻力/支撐為過去 90 根日線 fractal 波段高/低點（左右各 2 根）中距現價最近者，不做聚類平均。訊號以訊號 K 線收盤時點、計畫以確認時點為切面（as_of），不用切面後的日線。
- 抓取：只在有訊號/計畫時抓日線，(venue, symbol, UTC 日期) 快取同標的當日只抓一次，不增加全宇宙掃描請求。`DAILY_STRUCTURE_ENABLED=0` 停用（欄位存 NULL）。
- 只記錄：不進評分、不改強訊號門檻、不改進場／止損／TP、不新增推播。累積樣本後再評估「日線結構＋15 分鐘計畫」是否優於單 15 分鐘，未評估前不當進場依據。測試 538 題全過（原 521＋新增 17）。

## 2026-12-31 更新（影子特徵：RSI 背離＋清算代理記錄）

- 使用者批准把缺的兩項指標加進影子記錄：新增 `shadow_features.py`，每筆訊號（強訊號／每日候選／觀察，寫入 `signal_features`）與可操作計畫（A/B 級，寫入 `actionable_plans`）新增 8 欄：`rsi_divergence`（bearish/bullish/none）、`rsi_div_strength`（RSI 點數）、`rsi_div_extreme_pct`、`liq_proxy_source`、`liq_proxy_above_pct`、`liq_proxy_below_pct`、`liq_proxy_above_share`、`liq_proxy_below_share`。既有 DB 自動補欄，舊列為 NULL。
- RSI 背離定義：已收盤 15m、RSI(14) Wilder 平滑，回望 48 根（12 小時，不含最新根）；最新收盤創 48 根新高但 RSI 未創 48 根新高＝bearish，鏡像＝bullish，強度為 RSI 差距點數。資料不足存 NULL 不猜。
- 清算熱力圖：無免費公開 API（Coinglass API 無免費層、熱力圖端點需 Professional 方案；Binance 公開 allForceOrders 已停維護），不捏造清算密集區。改記誠實標明的成交量節點代理：最近 96 根 15m（24h）典型價以 quote_volume 加權分 24 bin，記錄現價上下成交量最大 bin 的距離%與佔比，`liq_proxy_source='volume_node_proxy_24h'`；資料不足為 'unavailable'。這不是真實清算價分布，不得解讀為清算磁吸位已證實。
- 只記錄：不進評分、不改強訊號門檻、不改進場／止損／TP、不新增推播。累積樣本後再評估預測力，未評估前不當進場依據。A 級確認 K 線抓取由 30 根增至 120 根（同一次請求）供回望計算，確認判定不變。測試 521 題全過（原 507＋新增 14）。

## 2026-12-26 更新（可操作計畫進場過期守門）

- 背景：LIT A 級計畫 04:47 推播（進場區 2.62111–2.629），使用者 04:56 截圖現價 2.6071、剛衝高 2.7067，指出推播到達時價格已脫離進場區、計畫不可執行。根因：攝取窗 6 小時內的舊觸發也會進待確認池，確認判定取觸發後第一根確認 15m 的收盤價為基準，舊觸發的確認根可能早已收盤，基準價回溯數小時仍照推 A 級，紙上開倉亦回溯 confirm_ts。
- 修復（預先登記機械規則）：A 級候選推播前加進場過期守門（`stale_guard`）——確認年齡 >20 分鐘（`ACTIONABLE_CONFIRM_MAX_AGE_MIN`），或推播前即時價（OKX ticker）超出進場區邊緣 > min(1.5%, 0.5R)（`ACTIONABLE_STALE_MAX_DEV_PCT`），或即時價不可得（fail-closed），即降 B 級、記 `reason_code=entry_stale`，不推播、不開紙上倉、不消耗冷卻，每小時摘要 B 級行標記 entry_stale。不重算進場區：紙上結算進場價維持確認收盤、與推播計畫一致，過期樣本直接排除保乾淨。A 級訊息新增觸發／確認時間與推播現價（距基準 %）一行。`actionable_plans` 新增 reason_code/live_price/deviation_pct/trigger_ts 欄（既有 DB 自動補欄）。
- 其他門檻、共振評分、確認條件、紙上結算規則均未改。測試 507 題全過（原 497＋新增 10）。

## 2026-12-26 更新（圖表斐波那契判讀層）

- 使用者要求雷達訊號圖表套上斐波那契型態判斷：強訊號／每日候選／可操作計畫 A 級圖新增斐波那契回撤 0.382/0.5/0.618 與延伸 1.272 細點線（左側標籤 `Fib 0.618 <價位>`，避開右側 Entry/SL/TP 標籤叢），caption 附一行事實敘述（進場距最近回撤位距離、末段 TP 與 1.272 延伸位先後）。機械定義：以圖表可見區間（預設 120 根 1h）最高 high／最低 low（影線）為波段極值，極值先後決定上行／下行波段，回撤與延伸依標準比例計算（見 `signal_chart.fibonacci_levels`）。延伸只畫 1.272（1.618 多在 Y 軸外，畫了壓扁 K 線）；位階落在 K 線價格範圍外時不畫線、不擴張 Y 軸，caption 仍提及。早期突破 REF 量測圖不畫（保持乾淨）。
- 純呈現與判讀輔助：不改變任何訊號門檻、進場、止損、止盈或紙上結算，斐波那契位階未經本系統驗證預測力，caption 明示。`FIBONACCI_CHART_ENABLED=0` 只關此層。測試 497 題全過（原 490＋新增 7）。

## 2026-12-25 更新（影子通道降噪：推播只留可操作）

- 使用者定案「推播上來的就是可以操作的，不然通知太多看到就想操作」：五條影子通道（早期突破、加速異動、放量殺盤竭盡、蓄勢觀察、EVAA 型軋空候選）觸發照常記錄 DB／量測／冷卻，但預設不即時推播 Telegram。即時推播只保留 v2 強訊號與可操作計畫 A 級；每日候選名單維持早上推，候選／觀察本來就只進每小時摘要。
- env 逐通道恢復即時推播（1/true/yes/on）：`SHADOW_NOTIFY_EARLY_BREAKOUT`、`SHADOW_NOTIFY_VELOCITY`、`SHADOW_NOTIFY_CAPITULATION`、`SHADOW_NOTIFY_ACCUM`、`SHADOW_NOTIFY_EVAA`；`SHADOW_NOTIFY_ALL=1` 一次全恢復，個別開關優先。見 `shadow_notify.py`。
- 抑制時各通道記帳與冷卻照常消耗（gate 回傳 True，`notified=1` 代表觸發已記錄、冷卻已消耗，不保證已推播；早期突破另以 `notify_suppressed=1` 標記）。可操作計畫層讀觸發表，不受影響。
- 每小時摘要新增一行影子觸發統計（各通道本小時觸發數＋標的清單截斷，無觸發不顯示）。啟動 log 印 `shadow notify (instant push per shadow lane): early_breakout=off velocity=off capitulation=off accum=off evaa=off`。
- 觸發條件、門檻、紙上結算、可操作計畫邏輯均未改。測試 490 題全過（原 479＋新增 11）。

## 2026-12-25 更新（可操作計畫層，影子驗證）

- 使用者批准建「可操作計畫層（影子驗證）」：新增 `actionable_plan.py`，背景執行緒每 5 分鐘輪詢四條影子通道觸發表（`early_breakout_log`／`velocity_triggers`／`accum_alerts`，只攝取最近 6 小時內觸發），不改既有通道觸發／門檻／通知。觸發先進待確認池，下一根起至多 4 根已收盤 15m K 線內確認才升級：竭盡=收盤站上 EMA50 或回測低點不破形成更高低點；早期突破=回測突破位不破或收盤續創高；加速=回踩不破觸發區；蓄勢=收盤突破觸發價+0.5%（快照未存區間高點的代理門檻）。收盤跌破參考低點立即失效作廢，逾 4 根未確認逾時作廢，皆記錄。
- 共振評分寫死：同標的同方向 6 小時內通道分 1 通道=1、2 通道=3、3 通道=5、4 通道=7，品質分（竭盡 RVOL>=10／反彈>=1% 各 +1；早期突破 RVOL>=3／順勢各 +1；加速 RVOL>=5／15m>=4% 各 +1；蓄勢總分>=8／>=9 各 +1）總和上限 +2。確認通過且總分>=4 為 A 級即時推播（附進場區、止損、分段止盈 1R/2R、倉位公式範例風險 25 USDT、倉位框圖，明示影子驗證非進場指令），同標的冷卻 12 小時；單通道最高 3 分必為 B 級，只記錄＋每小時狀態摘要一行，不新增即時推播。
- A 級計畫進紙上層獨立 tier `actionable_shadow`（每筆風險 0.25%，照既有紙上規則結算：止損優先、費用、24h 過期），與強訊號／候選分開統計，不計入兩層合計月上限與合計單日停手，自身單日 -2R 與月上限 500 雙口徑獨立判定。預先登記評估：累積 40 筆結算，平均淨 R>0 且勝率>=40% 才討論升級，平均淨 R<-0.30 討論停用，未滿不下結論；週檢討新增影子段（無紀錄時空字串）。
- 環境變數：`ACTIONABLE_PLAN_ENABLED` 預設開啟（0/false/no/off 停用：不建表、不輪詢）；`ACTIONABLE_CONFIRM_BARS`（4）、`ACTIONABLE_RESONANCE_WINDOW_H`（6）、`ACTIONABLE_A_SCORE_MIN`（4）、`ACTIONABLE_A_COOLDOWN_H`（12）、`ACTIONABLE_INTERVAL_MIN`（5）、`PAPER_ACTIONABLE_RISK_PCT`（0.25）。部署驗證看 log：啟動行 `actionable plan shadow layer enabled`、每輪 `actionable cycle ingested=... A=[...] B=[...]`、A 級行 `actionable confirmed A <SYMBOL> score=... notified=...`。測試 479 題全過（原 456＋新增 23）。

## 2026-12-25 更新（圖表倉位框樣式）

- 使用者批准升級成 TradingView 倉位工具樣式：強訊號／候選圖新增倉位框——綠框 Entry→分段止盈末段（通常 TP3=2R，結構封頂時為封頂價）、紅框 Entry→SL，框體在最後一根 K 線右側留白區、半透明，框內標 R 倍數與百分比（如 +2.0R (+6.0%)／-1.0R (-3.0%)），右軸 Entry／SL／TP1–TP3 價位標籤保留；caption 說明行同步註明綠／紅框含意。早期突破圖的 REF 區帶改同款倉位框（綠框 Entry→+5%、紅框 -3%→Entry，只標 % 不標 R，REF 與非指令明示不變，Breakout／EMA50 標籤保留）。目標價一律用本系統分段止盈與量測門檻，不外推。Y 軸涵蓋框體但擴張上限 K 線範圍 60%/側（交易計畫）／35%/側（REF）。觸發、門檻、紙上結算未改。測試 456 題全過（原 451＋新增 5）。

## 2026-12-25 更新（早期突破圖表量測參考區）

- 使用者要求圖表圖示更完善（止盈區域在哪）：早期突破影子圖新增量測參考區帶——綠帶 Entry→REF target +5%（量測命中線）、紅帶 REF invalid -3%（量測失效線）→Entry、Breakout 突破位虛線、EMA50 現值標籤；caption 加一行明示為量測參考區、非止盈／止損指令（本層不開倉）。Y 軸涵蓋區帶但擴張上限為 K 線範圍 35%/側，超出軸範圍截斷、標籤貼軸緣標示實際數值。蓄勢／加速／竭盡／EVAA 通道為純文字通知、無圖表，未套用。觸發條件、門檻、紙上結算、其他通知文字未改。測試 451 題全過（原 448＋新增 3）。

## 2026-12-25 更新（早期突破恢復逆勢通知）

- 早期突破觀察 100 次評估（整體命中 22/100、順勢 8/61（13.1%）、逆勢 14/39（35.9%））後，使用者定案「恢復逆勢通知，關閉過濾」：`EARLY_BREAKOUT_FILTER_COUNTER_TREND` 預設改為關閉，順勢／逆勢觸發都發 Telegram；env 設 1/true/yes/on 可重新開啟過濾（逆勢只影子記錄、`notify_suppressed=1`）。1h EMA50 分組與 `trend_class`／`ema50_1h`／`ema50_dist_pct`／`notify_suppressed` 記錄不變，EMA50 資料不足仍 fail-open 照常通知。啟動 log 顯示 `counter-trend filter off`。觸發條件（RVOL/24h/冷卻）、強訊號門檻、候選層、紙上層、其他影子通道均未改，維持影子量測、不升級。測試 448 題全過（原 446＋新增 2）。

## 2026-12-23 更新（蓄勢觀察＋加速異動影子通道、EVAA 訊息顯示修復）

- 背景：ZEC 2026-12-23 03:45–04:00 單根 15m K 線 +9.2%（602.6→658.07），早期突破 04:01 通知（順勢，RVOL 12.81×）；事前重建顯示拉升前 6 小時無埋伏前兆（OI 微降、費率微負、空單僅約 30%）。使用者問「有什麼辦法讓我在之前埋伏」，定案兩條影子通道都建，另追加「放量殺到低點也可以通知嗎」（ZEC 拉升前 02:00 放量殺到低點附近 RVOL 4.41）。
- 新增 `accumulation_watch.py`（蓄勢觀察）：每 1 小時掃描 OKX 加密永續宇宙（24h 成交額 >= $1M 過濾），蓄勢評分滿分 10——價格壓縮 0–3（24h 區間寬度 <=4% 給 2、<=7% 給 1，ATR14 百分位 <=0.25 再給 1）、OI 堆積 0–3（OI 24h >=+25%/+15%/+8% 給 3/2/1，且 24h 漲幅 <+5% 才算；OI 對照以本通道每小時快照比 24 小時前，首日暖機缺數據）、空單擁擠 0–2（>70% 給 2、>60% 給 1，多空比只抓初步分數前 60 名）、費率偏負 0–1（< -0.03%/8h）、位置 0–1（距 1h EMA50 -3%～+5%）。總分 >=7 通知，同標的冷卻 24 小時；快照全記錄（`accum_snapshots`），被通知者追蹤 24h/72h MFE/MAE 與 72h 內 +5% 先於 -3% 命中。抓的是有前兆的蓄勢型，ZEC 那種無前兆單根拉升抓不到，不宣稱能抓。
- 新增 `velocity_alert.py`（加速異動＋放量殺盤竭盡）：每 5 分鐘 tickers 快篩（24h 成交額 >= $5M、24h 漲幅 <+20%，依成交額取前 80 名）逐檔抓 5m 已收盤 K 線。上行觸發：5m 漲幅 >=+2.5% 且 RVOL >=3（前 48 根量中位數），或 15m 累計 >=+4% 且 3 根量合計 RVOL >=3；最新根須 12 分鐘內收盤。下行變體放量殺盤竭盡：RVOL >=3＋該根低點距 24h 低點 <1%＋收盤自低點反彈（下影線佔振幅 >=40% 或反彈 >=+1%），24h 跌幅 <=-20% 排除（深跌放量多為清算連鎖）；上行成立同輪不另發竭盡，冷卻與上行分開計（各 4 小時）。觸發全記錄（`velocity_triggers`），被通知者追蹤 4h/12h/24h MFE/MAE 與 24h 內 +5% 先於 -3% 命中。覆蓋限制：成交額前 80 名以外小幣不在偵測範圍。
- 預先登記評估（不憑感覺調門檻）：三條樣本線各累積 40 次已定案通知後判定，命中定義 +5% 先於 -3%（ambiguous 不計分母）。蓄勢：命中率 >=35% 且 72h 中位 MFE >=+5% 討論升級，<15% 討論停用或收緊。加速上行：>=40% 且 4h 中位 MFE >=+3% 討論升級，<20% 討論停用或收緊。放量殺盤竭盡：>=35% 討論升級，<15% 討論停用或收緊。其間維持影子延長至 80 次。週檢討新增兩段影子段（無快照/無觸發時空字串、週檢討逐字不變）。不開紙上倉、不下單，強訊號門檻、候選層、紙上層、早期突破、EVAA 通道邏輯均未改。
- 修復 EVAA 掃描訊息逐項顯示：舊版逐項（絕對/校準）欄 OI 比以外各項校準欄誤印該項滿分（如 HOME 首輪「費率 0/1｜DEX薄 –/2｜無幣安現貨 0/1」），改印校準得分；評分邏輯與總分本來正確，未動。
- 環境變數：`ACCUM_WATCH_ENABLED`／`VELOCITY_ALERT_ENABLED` 預設開啟（設 0/false/no/off 停用：不建表、不掃描、不通知）；`ACCUM_WATCH_INTERVAL_HOURS`（1）、`ACCUM_WATCH_INITIAL_DELAY_SEC`（120）、`ACCUM_WATCH_SCORE_MIN`（7）、`ACCUM_WATCH_COOLDOWN_HOURS`（24）、`ACCUM_WATCH_MIN_VOL_USD_24H`（1000000）、`ACCUM_WATCH_LS_TOP_N`（60）；`VELOCITY_ALERT_INTERVAL_MIN`（5）、`VELOCITY_ALERT_INITIAL_DELAY_SEC`（90）、`VELOCITY_ALERT_MIN_VOL_USD_24H`（5000000）、`VELOCITY_ALERT_MAX_SYMBOLS`（80）、`VELOCITY_ALERT_CHANGE_5M_MIN_PCT`（2.5）、`VELOCITY_ALERT_CHANGE_15M_MIN_PCT`（4）、`VELOCITY_ALERT_RVOL_MIN`（3）、`VELOCITY_ALERT_MAX_24H_PCT`（20）、`VELOCITY_ALERT_COOLDOWN_HOURS`（4）、`VELOCITY_CAP_ENABLED`（開）、`VELOCITY_CAP_RVOL_MIN`（3）、`VELOCITY_CAP_MIN_24H_PCT`（-20）。部署驗證看 log：啟動行 `accum watch shadow lane enabled`／`velocity alert shadow lane enabled`、每輪 `accum watch scan complete: ...`／`velocity alert scan complete: ...`、通知行 `accum watch alert notified: <SYMBOL> score=...`／`velocity alert notified: <SYMBOL> type=...`（竭盡 type=capitulation）。測試 446 題全過（原 398＋新增 48）。

## 2026-12-22 更新（EVAA 型軋空候選掃描影子通道）

- 新增 `evaa_screener.py`：每 6 小時掃描 OKX USDT 永續加密宇宙（instCategory=1，排除代幣化股票/ETF 與穩定幣），以 EVAA 軋空簽名評分（滿分 10，解鎖項無免費數據源不評分）：OI／流通量比、空單帳戶占比、負資金費率、DEX 流動性／市值薄、無幣安現貨、低流通占比。評分與數據管道沿用 2026-12-22 首次全市場掃描（281 標的最高 5/10，今天沒有第二個 EVAA）。數據口徑：幣安 fapi 在 Railway 同樣 geo-block，OI／多空比／資金費率為 OKX 單家口徑（系統性低估全市場 OI，只在幣安/Gate/KuCoin 有大 OI、OKX 未上合約的幣不在宇宙內）；幣安現貨有無用 data-api.binance.vision 鏡像；流通量用 CoinGecko；DEX 流動性用 DexScreener（只查初步分數前 40 名，含同名假幣池防護）；多空比只抓初步分數前 120 名。缺數據項一律 0 分並標記，不造假。核心數據源（OKX 宇宙／CoinGecko）失敗該輪跳過並 log；其餘來源失敗缺項降級，log 標記 `degraded=`。掃描在背景執行緒跑，不阻塞 15 分鐘主掃描。
- 雙層通知（Telegram，標明影子量測、非進場訊號，附逐項得分、關鍵數字與機械判讀一句）：絕對警報（EVAA 級）為原門檻總分 ≥7、或 OI／流通量比 >0.5、或空單占比 >75% 任一觸發（同標的冷卻 24 小時，預期極少觸發）；相對觀察（OKX 校準，OI 比門檻 >0.20→3、>0.10→2、>0.05→1，其餘不變）校準總分 ≥6 通知，同標的冷卻 7 天；相對冷卻中升級絕對警報不受阻擋，通知失敗不消耗冷卻、下一輪重試。每輪全宇宙快照寫入 `evaa_screener_snapshots`，被通知候選寫入 `evaa_screener_alerts` 並追蹤通知後 7d/14d MFE/MAE（4h 已收盤 K 線）與 +50%/+100% 是否觸及；週檢討新增影子段（本週前 10 名、通知次數、被通知候選後續摘要，無快照時段落為空、週檢討逐字不變）。滿 20 次觸發或 8 週後評估門檻是否有效。不開紙上倉、不下單，強訊號門檻、候選層、紙上層、早期突破通道均未改。
- 環境變數：`EVAA_SCREENER_ENABLED` 預設開啟（1/true/yes/on，設 0/false/no/off 停用：不建表、不掃描、不通知）；`EVAA_SCREENER_INTERVAL_HOURS`（預設 6）、`EVAA_SCREENER_INITIAL_DELAY_SEC`（預設 60）、`EVAA_SCREENER_ABS_SCORE_MIN`（預設 7）、`EVAA_SCREENER_ABS_OI_RATIO`（預設 0.5）、`EVAA_SCREENER_ABS_SHORT_PCT`（預設 75）、`EVAA_SCREENER_REL_SCORE_MIN`（預設 6）、`EVAA_SCREENER_COOLDOWN_DAYS`（預設 7）、`EVAA_SCREENER_ABS_COOLDOWN_HOURS`（預設 24）、`EVAA_SCREENER_LS_TOP_N`（預設 120）、`EVAA_SCREENER_DEX_TOP_N`（預設 40）。部署驗證看 log：啟動行 `evaa screener shadow lane enabled`、每輪 `evaa screener scan complete: universe=... matched=... top=... degraded=...`、通知行 `evaa screener alert notified: <SYMBOL> tier=...`。測試 398 題全過（原 370＋新增 28）。

## 2026-12-22 更新（早期突破逆勢通知過濾）

- 早期突破觀察 40 次評估（整體命中 5/40、順勢 5/33、逆勢 0/7 且 24h 中位 MAE -20.44%）後，使用者定案「過濾逆勢通知（繼續影子記錄），順勢延長到 100 次再判」。觸發時以 1h EMA50 分組（2026-12-20 預先登記定義：觸發時刻之前最後一根已收盤 1h 的 EMA50，SMA50 種子、k=2/51；trigger_close >= EMA50 順勢、< EMA50 逆勢）：逆勢觸發照常寫入 `early_breakout_log` 並追蹤 MFE/MAE 與命中旗標，但不發 Telegram，log 印 `counter-trend filtered（逆勢過濾，通知已抑制）` 一行含標的、觸發價、EMA50、距離 %。EMA50 資料不足（已收盤 1h < 60 根或抓取失敗）視同順勢照常通知，log 標記 `ema50_missing`。`early_breakout_log` 新增 `trend_class`、`ema50_1h`、`ema50_dist_pct`、`notify_suppressed` 欄（舊 DB 自動 ALTER TABLE 補欄，舊列不回填）。週檢討影子段新增順勢／逆勢／未分類與被過濾筆數。環境變數 `EARLY_BREAKOUT_FILTER_COUNTER_TREND` 預設開啟（1/true/yes/on），設 0/false/no/off 恢復全部通知（分組仍照常記錄）。觸發條件（RVOL/24h/冷卻）、強訊號門檻、候選層、紙上層均未改。測試 370 題全過（原 354＋新增 16）。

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
