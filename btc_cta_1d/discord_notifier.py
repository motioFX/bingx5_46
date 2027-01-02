# -*- coding: utf-8 -*-
"""UTF-8 payload_json Discord notifier for BingX Bot #5 (btc_cta_1d)."""
from __future__ import annotations

import json
import requests

from config_loader import get_webhook_url


def send_discord(content: str, *, silent_fail: bool = True) -> bool:
    url = get_webhook_url()
    if not url:
        return False
    try:
        resp = requests.post(
            url,
            data={"payload_json": json.dumps({"content": str(content)[:1950]}, ensure_ascii=False)},
            timeout=15,
        )
        return 200 <= resp.status_code < 300
    except Exception as exc:
        if not silent_fail:
            raise
        print(f"[btc_cta discord] send failed: {exc}")
        return False
