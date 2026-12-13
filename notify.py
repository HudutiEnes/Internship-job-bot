"""Notification delivery. A job counts as delivered ONLY when `send` returns without raising."""
import os
import time

import requests


class NotificationError(Exception):
    pass


class ConsoleNotifier:
    """Prints instead of sending (use with --print). Printing counts as delivery."""

    def send(self, text):
        print(text + "\n")


class TelegramNotifier:
    def __init__(self, token=None, chat_id=None, session=None, sleep=time.sleep, retries=3):
        self.token = token or os.environ.get("TELEGRAM_TOKEN")
        self.chat_id = chat_id or os.environ.get("TELEGRAM_CHAT_ID")
        self.session = session or requests
        self.sleep = sleep
        self.retries = retries

    @property
    def configured(self):
        return bool(self.token and self.chat_id)

    def send(self, text):
        if not self.configured:
            # Never pretend a message was delivered: the job stays queued until Telegram is configured.
            raise NotificationError("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID are not set")
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        last_error = "unknown error"
        for attempt in range(1, self.retries + 1):
            try:
                response = self.session.post(
                    url, json={"chat_id": self.chat_id, "text": text[:4000], "disable_web_page_preview": True}, timeout=20)
            except requests.RequestException as exc:
                last_error = f"network error: {type(exc).__name__}"
                self.sleep(2 ** attempt)
                continue
            if response.status_code == 200:
                return
            if response.status_code == 429:
                try:
                    wait = int(response.json().get("parameters", {}).get("retry_after", 5))
                except Exception:
                    wait = 5
                last_error = f"rate limited, retry after {wait}s"
                self.sleep(min(wait, 30))
                continue
            if response.status_code >= 500:
                last_error = f"Telegram server error {response.status_code}"
                self.sleep(2 ** attempt)
                continue
            # 4xx other than 429: retrying will not help (bad token, bad chat id, ...). Never include the token.
            raise NotificationError(f"Telegram rejected the message (HTTP {response.status_code}): {response.text[:150]}")
        raise NotificationError(f"gave up after {self.retries} attempts: {last_error}")
