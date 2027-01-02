# -*- coding: utf-8 -*-
"""Independent credential and Discord webhook loader for BingX Bot #5 (btc_cta_1d)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "bingx_credentials.json"
PARENT_CONFIG_PATH = BASE_DIR.parent / "bingx_credentials.json"


def load_config(path: Optional[Path] = None) -> Dict[str, Any]:
    target = path or (CONFIG_PATH if CONFIG_PATH.exists() else PARENT_CONFIG_PATH)
    if not target.exists():
        return {"apis": {"bingx": {}, "bingx_demo": {}}, "webhooks": {}}
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[btc_cta config_loader] Failed to read credentials: {exc}")
        return {"apis": {}, "webhooks": {}}


def load_api_keys(mode: str = "demo", config: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    cfg = config if config is not None else load_config()
    apis_raw = cfg.get("apis", {})
    if isinstance(apis_raw, dict) and any(k in ("win32", "linux", "darwin", "default") for k in apis_raw):
        apis_raw = apis_raw.get(sys.platform) or apis_raw.get("default") or {}
    main_c = apis_raw.get("bingx") or {}
    demo_c = apis_raw.get("bingx_demo") or {}
    if mode == "live":
        return {
            "api_key": str(main_c.get("api_key") or cfg.get("api_key") or ""),
            "secret_key": str(main_c.get("secret_key") or cfg.get("secret_key") or ""),
        }
    return {
        "api_key": str(demo_c.get("api_key") or main_c.get("api_key") or cfg.get("api_key") or ""),
        "secret_key": str(demo_c.get("secret_key") or main_c.get("secret_key") or cfg.get("secret_key") or ""),
    }


def get_webhook_url(config: Optional[Dict[str, Any]] = None) -> str:
    cfg = config if config is not None else load_config()
    webhooks = cfg.get("webhooks", {})
    if isinstance(webhooks, str):
        return webhooks
    if not isinstance(webhooks, dict):
        return ""
    for key in ("btc_cta_bingx", "test4_backtest", "real3_bngx", "default"):
        val = webhooks.get(key)
        if isinstance(val, str) and val.startswith("http"):
            return val
    return ""
