"""Telegram 發送：長逾時＋有限重試＋單行失敗 log（2026-12-16）。

背景：Railway log 在整點（06:00、07:00、08:00）反覆出現
api.telegram.org ReadTimeoutError（read timeout=12.0）與 traceback。
舊 telegram() 用 timeout=12 且完全不重試，逾時直接往上拋；
radar56_telegram() 的讀取逾時更只有 7 秒。

本模組只負責「把一則訊息送出去」：
- 逾時 (connect 5s, read 30s)，比舊設定寬鬆，整點尖峰比較不容易誤殺。
- 失敗重試：只重試 timeout／連線錯誤與 HTTP 5xx（含 Telegram
  error_code >= 500），間隔 2s、5s、10s 遞增，共 4 次嘗試；
  4xx（含 429）不重試，直接失敗。
- 最終失敗：寫一行 warning（Telegram delivery failed kind=...），
  再拋 TelegramDeliveryError。呼叫端維持「成功才寫冷卻／狀態」
  的既有語意：強訊號冷卻、hourly 心跳、tracking notice 清除
  都只在發送成功後才發生，所以同一次呼叫內的重試不會造成
  下一輪掃描重複發送。注意：read timeout 發生時伺服器可能已
  處理該訊息，Telegram sendMessage 沒有 idempotency key，
  理論上仍有極小機率重複一則；這是 API 本身的限制。
- 不 import 專案其他模組；post／sleep 可注入，方便測試。

2026-12-20 紙上結算通知重複一則（同一結算訊息 08:16 連送兩次，
記帳只有一筆）：單一發送點、結算先 commit 才通知，唯一能產生
第二份的路徑是本模組重試——第一次嘗試 read timeout 時
Telegram 已處理、回應未在 30 秒內回來，重試便送出第二份。
為此新增「失敗可否確認」分類與 retry_ambiguous 開關：
connect timeout／連線建立失敗／收到 HTTP 5xx 或 Telegram
5xx error_code 等「確認未送達」的失敗照舊重試 4 次；read
timeout／連線中途重置／2xx 但回應無法解析等「可能已送達」
的模糊失敗，retry_ambiguous=False 時不再重試，改拋
TelegramDeliveryError(uncertain=True) 並寫 delivery uncertain
warning，由呼叫端以持久化 claim 決定不再補發（紙上結算
通知走此模式，結算結果另有每小時摘要與週檢討可查）。
預設 retry_ambiguous=True，其餘既有呼叫端行為不變。
"""
import logging
import time

import requests

LOG = logging.getLogger('binancewin')

TG_TIMEOUT = (5.0, 30.0)          # (connect, read) 秒
TG_RETRY_DELAYS = (2.0, 5.0, 10.0)


class TelegramDeliveryError(RuntimeError):
    """Telegram 最終發送失敗（已寫過單行 warning log）。

    uncertain=True 表示最後一次失敗屬於「可能已送達」的模糊
    失敗（read timeout、連線中途重置、2xx 回應無法解析）：
    Telegram 可能已處理該訊息，呼叫端若要避免重複送達，
    應視為可能已送達、不要補發。
    """

    def __init__(self, message, uncertain=False):
        super().__init__(message)
        self.uncertain = bool(uncertain)


def _retryable_status(status):
    return status is not None and status >= 500


# 連線建立階段就失敗的跡象：請求根本沒送出，確認未送達、可安全重試。
_CONNECT_FAILURE_MARKERS = (
    'NewConnectionError', 'ConnectTimeoutError', 'NameResolutionError',
    'Failed to establish a new connection', 'Name or service not known',
    'Temporary failure in name resolution', 'nodename nor servname',
)


def _exception_chain_text(exc):
    parts = []
    seen = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        parts.append(f'{type(cur).__name__}: {cur}')
        cur = cur.__cause__ or cur.__context__
    return ' | '.join(parts)


def _classify_exception(exc):
    """回傳 (retryable, ambiguous)。

    ambiguous=True 表示請求可能已被 Telegram 處理（read timeout、
    連線中途重置）：重試可能造成重複送達。connect timeout 與
    連線建立失敗（DNS／拒絕連線）請求未送出，屬確認未送達。
    """
    if isinstance(exc, requests.ConnectTimeout):
        return True, False
    if isinstance(exc, requests.ReadTimeout):
        return True, True
    if isinstance(exc, requests.ConnectionError):
        text = _exception_chain_text(exc)
        if any(marker in text for marker in _CONNECT_FAILURE_MARKERS):
            return True, False
        return True, True
    if isinstance(exc, requests.Timeout):
        return True, True
    return False, False


def _deliver(kind, attempt_fn, sleep, retry_delays, retry_ambiguous=True):
    """共用重試迴圈：attempt_fn() 回傳 response 物件。

    重試政策與 sendMessage 相同：timeout／連線錯誤與 HTTP 5xx
    （含 Telegram error_code >= 500）重試，間隔 retry_delays；
    4xx 直接失敗。成功回 True，最終失敗寫單行 warning 後拋
    TelegramDeliveryError。

    retry_ambiguous=False 時，「可能已送達」的模糊失敗（read
    timeout、連線中途重置、2xx 回應無法解析）不再重試，立即
    拋 TelegramDeliveryError(uncertain=True)，避免重試送出
    第二份；「確認未送達」的失敗（connect timeout、連線建立
    失敗、收到 5xx 回應）照舊重試至 attempts 次。
    """
    attempts = len(retry_delays) + 1
    last_error = 'unknown'
    last_ambiguous = False
    for i in range(attempts):
        retryable = False
        ambiguous = False
        try:
            r = attempt_fn()
        except (requests.Timeout, requests.ConnectionError) as e:
            last_error = f'{type(e).__name__}: {e}'
            retryable, ambiguous = _classify_exception(e)
        except requests.RequestException as e:
            last_error = f'{type(e).__name__}: {e}'
        else:
            status = getattr(r, 'status_code', None)
            if _retryable_status(status):
                # 收到 5xx 回應：Telegram 未接受本次嘗試，確認未送達。
                last_error = f'HTTP {status}'
                retryable = True
            elif status is not None and status >= 400:
                last_error = f'HTTP {status}'
            else:
                try:
                    result = r.json()
                except Exception:
                    result = None
                if isinstance(result, dict) and result.get('ok'):
                    return True
                if isinstance(result, dict):
                    code = result.get('error_code')
                    last_error = (f"Telegram error {code}: "
                                  f"{result.get('description')}")
                    retryable = _retryable_status(code)
                else:
                    # 2xx 但回應不是預期 JSON：Telegram 可能已處理
                    # 該訊息，屬模糊失敗（預設仍重試，見 retry_ambiguous）。
                    last_error = f'unexpected response (HTTP {status})'
                    retryable = True
                    ambiguous = True
        last_ambiguous = ambiguous
        if ambiguous and not retry_ambiguous:
            LOG.warning(
                'Telegram delivery uncertain kind=%s attempts=%d '
                'error=%s (not retried: message may already be '
                'delivered)', kind, i + 1, last_error)
            raise TelegramDeliveryError(
                f'Telegram delivery uncertain ({kind}): {last_error}',
                uncertain=True)
        if retryable and i < attempts - 1:
            sleep(retry_delays[i])
            continue
        LOG.warning('Telegram delivery failed kind=%s attempts=%d error=%s',
                    kind, i + 1, last_error)
        raise TelegramDeliveryError(
            f'Telegram delivery failed ({kind}): {last_error}',
            uncertain=last_ambiguous)
    # 理論上不會走到這裡（迴圈內必 return 或 raise）。
    raise TelegramDeliveryError(f'Telegram delivery failed ({kind})')


def _check_token(token, chat, kind):
    if not token or not chat:
        LOG.warning('Telegram delivery failed kind=%s attempts=0 '
                    'error=missing TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID', kind)
        raise TelegramDeliveryError('Missing TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID')


def send_telegram_message(token, chat, message, kind='notice', post=None,
                          sleep=time.sleep, timeout=TG_TIMEOUT,
                          retry_delays=TG_RETRY_DELAYS,
                          retry_ambiguous=True):
    """送一則 Telegram 訊息；成功回 True，失敗拋 TelegramDeliveryError。

    kind 只用於 log 分類（strong／hourly／explosive／tracking／daily…），
    不影響訊息內容。retry_ambiguous=False 時模糊失敗不重試、
    拋 uncertain=True 的 TelegramDeliveryError（見 _deliver）。
    """
    _check_token(token, chat, kind)
    post = post or requests.post
    url = f'https://api.telegram.org/bot{token}/sendMessage'
    payload = {'chat_id': chat, 'text': message}
    return _deliver(kind, lambda: post(url, json=payload, timeout=timeout),
                    sleep, retry_delays, retry_ambiguous=retry_ambiguous)


CAPTION_LIMIT = 1024


def send_telegram_photo(token, chat, photo_bytes, caption, kind='notice',
                        post=None, sleep=time.sleep, timeout=TG_TIMEOUT,
                        retry_delays=TG_RETRY_DELAYS,
                        retry_ambiguous=True):
    """送一張 Telegram 圖片（sendPhoto，multipart 上傳）。

    重試政策與 sendMessage 相同。caption 超過 Telegram 上限
    1024 字時截斷至上限（完整文字由呼叫端另發一則訊息補齊，
    見 worker.send_signal_with_chart）。成功回 True，失敗拋
    TelegramDeliveryError；呼叫端據此 fallback 純文字。
    """
    _check_token(token, chat, kind)
    post = post or requests.post
    url = f'https://api.telegram.org/bot{token}/sendPhoto'
    caption = (caption or '')[:CAPTION_LIMIT]

    def attempt():
        return post(url, data={'chat_id': chat, 'caption': caption},
                    files={'photo': ('chart.png', photo_bytes,
                                     'image/png')},
                    timeout=timeout)

    return _deliver(kind, attempt, sleep, retry_delays,
                    retry_ambiguous=retry_ambiguous)
