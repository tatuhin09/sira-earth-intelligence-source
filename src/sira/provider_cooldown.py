"""Shared bounded provider cooldown state.

This module owns the single cooldown artifact mechanism used by research
execution and provider health. It does not select providers or grant access.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

from .models import ProviderError
from .storage import write_json

PROVIDER_COOLDOWN_429_SECONDS = 900
PROVIDER_COOLDOWN_TRANSIENT_SECONDS = 120
MAX_PROVIDER_COOLDOWN_SECONDS = 3600
TRANSIENT_PROVIDER_CODES = frozenset({
    "http_429",
    "rate_limited",
    "http_502",
    "http_503",
    "http_504",
    "network_or_timeout",
})
MAX_COOLDOWN_BYTES = 16 * 1024


def is_transient_provider_code(code: str) -> bool:
    return isinstance(code, str) and code in TRANSIENT_PROVIDER_CODES


def cooldown_path(root: Path, provider_name: str) -> Path:
    digest = hashlib.sha256(provider_name.casefold().encode("utf-8")).hexdigest()
    return Path(root).resolve() / ".cache" / "opportunity_provider_cooldowns" / f"{digest}.json"


def provider_cooldown(
    root: Path,
    provider_name: str,
    now_epoch: float,
) -> dict[str, Any] | None:
    path = cooldown_path(root, provider_name)
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > MAX_COOLDOWN_BYTES:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None

    if not isinstance(value, dict) or value.get("provider") != provider_name:
        return None

    recorded = value.get("recorded_at_epoch")
    until = value.get("until_epoch")
    code = value.get("code")
    if not is_transient_provider_code(code):
        return None
    if (
        type(recorded) not in (int, float)
        or type(until) not in (int, float)
        or not math.isfinite(recorded)
        or not math.isfinite(until)
        or recorded > until
        or until - recorded > MAX_PROVIDER_COOLDOWN_SECONDS
        or not isinstance(now_epoch, (int, float))
        or isinstance(now_epoch, bool)
        or not math.isfinite(now_epoch)
    ):
        return None

    remaining = float(until) - float(now_epoch)
    if remaining <= 0:
        return None

    return {
        "provider": provider_name,
        "code": code,
        "remaining_seconds": round(remaining, 3),
    }


def record_provider_cooldown(
    root: Path,
    provider_name: str,
    exc: ProviderError,
    now_epoch: float,
) -> None:
    if not is_transient_provider_code(exc.code):
        return

    retry_after = exc.retry_after
    if (
        isinstance(retry_after, (int, float))
        and not isinstance(retry_after, bool)
        and math.isfinite(retry_after)
        and 0 < retry_after <= MAX_PROVIDER_COOLDOWN_SECONDS
    ):
        seconds = retry_after
    elif exc.code == "http_429":
        seconds = PROVIDER_COOLDOWN_429_SECONDS
    else:
        seconds = PROVIDER_COOLDOWN_TRANSIENT_SECONDS

    write_json(
        cooldown_path(root, provider_name),
        {
            "provider": provider_name,
            "code": exc.code,
            "recorded_at_epoch": float(now_epoch),
            "until_epoch": float(now_epoch) + seconds,
        },
    )


def clear_provider_cooldown(root: Path, provider_name: str) -> None:
    path = cooldown_path(root, provider_name)
    try:
        if path.is_file() and not path.is_symlink():
            path.unlink()
    except OSError:
        pass
