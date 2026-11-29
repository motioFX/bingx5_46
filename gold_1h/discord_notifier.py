# -*- coding: utf-8 -*-
"""Discord webhook notifier for bingx_gold_1h (UTF-8 safe, non-blocking fallback)."""
from __future__ import annotations

import requests
from config_loader import get_webhook_url


class GoldDiscordNotifier:
    """Prefixed Discord logger separating Bot #2 messages from Bot #1."""

    def __init__(self, prefix: str = "🥇 [BingX GOLD 2号機]", enabled: bool = True) -> None:
        self.prefix = prefix
        self.enabled = enabled
        self.webhook_url = get_webhook_url()

    def send(self, text: str, force_send: bool = False) -> bool:
        """Print to stdout and optionally forward important events to Discord."""
        msg = str(text or "").strip()
        if not msg:
            return False
        full_msg = f"{self.prefix}\n{msg}" if "\n" in msg else f"{self.prefix} {msg}"
        print(full_msg)
        if not self.enabled or not force_send or not self.webhook_url:
            return False
        try:
            content = full_msg if len(full_msg) <= 1950 else (full_msg[:1940] + "\n...(truncated)")
            resp = requests.post(self.webhook_url, json={"content": content}, timeout=10)
            return 200 <= resp.status_code < 300
        except Exception as exc:
            print(f"[Discord Warning] {exc}")
            return False
