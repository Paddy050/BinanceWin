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
"""
import logging
import time

import requests

LOG = logging.getLogger('binancewin')

TG_TIMEOUT = (5.0, 30.0)          # (connect, read) 秒
TG_RETRY_DELAYS = (2.0, 5.0, 10.0)


class TelegramDeliveryError(RuntimeError):
    """Telegram 最終發送失敗（已寫過單行 warning log）。"""


def _retryable_status(status):
    return status is not None and status >= 500


def _deliver(kind, attempt_fn, sleep, retry_delays):
    """共用重試迴圈：attempt_fn() 回傳 response 物件。

    重試政策與 sendMessage 相同：timeout／連線錯誤與 HTTP 5xx
    （含 Telegram error_code >= 500）重試，間隔 retry_delays；
    4xx 直接失敗。成功回 True，最終失敗寫單行 warning 後拋
    TelegramDeliveryError。
    """
    attempts = len(retry_delays) + 1
    last_error = 'unknown'
    for i in range(attempts):
        retryable = False
        try:
            r = attempt_fn()
        except (requests.Timeout, requests.ConnectionError) as e:
            last_error = f'{type(e).__name__}: {e}'
            retryable = True
        except requests.RequestException as e:
            last_error = f'{type(e).__name__}: {e}'
        else:
            status = getattr(r, 'status_code', None)
            if _retryable_status(status):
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
                    # 2xx 但回應不是預期 JSON：當暫時性異常重試。
                    last_error = f'unexpected response (HTTP {status})'
                    retryable = True
        if retryable and i < attempts - 1:
            sleep(retry_delays[i])
            continue
        LOG.warning('Telegram delivery failed kind=%s attempts=%d error=%s',
                    kind, i + 1, last_error)
        raise TelegramDeliveryError(
            f'Telegram delivery failed ({kind}): {last_error}')
    # 理論上不會走到這裡（迴圈內必 return 或 raise）。
    raise TelegramDeliveryError(f'Telegram delivery failed ({kind})')


def _check_token(token, chat, kind):
    if not token or not chat:
        LOG.warning('Telegram delivery failed kind=%s attempts=0 '
                    'error=missing TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID', kind)
        raise TelegramDeliveryError('Missing TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID')


def send_telegram_message(token, chat, message, kind='notice', post=None,
                          sleep=time.sleep, timeout=TG_TIMEOUT,
                          retry_delays=TG_RETRY_DELAYS):
    """送一則 Telegram 訊息；成功回 True，失敗拋 TelegramDeliveryError。

    kind 只用於 log 分類（strong／hourly／explosive／tracking／daily…），
    不影響訊息內容。
    """
    _check_token(token, chat, kind)
    post = post or requests.post
    url = f'https://api.telegram.org/bot{token}/sendMessage'
    payload = {'chat_id': chat, 'text': message}
    return _deliver(kind, lambda: post(url, json=payload, timeout=timeout),
                    sleep, retry_delays)


CAPTION_LIMIT = 1024


def send_telegram_photo(token, chat, photo_bytes, caption, kind='notice',
                        post=None, sleep=time.sleep, timeout=TG_TIMEOUT,
                        retry_delays=TG_RETRY_DELAYS):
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

    return _deliver(kind, attempt, sleep, retry_delays)
