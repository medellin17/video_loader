"""Optional proxy pool for Instagram anonymous requests."""

import logging
import random
import urllib.parse
from pathlib import Path

from config import INSTAGRAM_PROXIES_FILE

# Errors that mean "this IP is throttled/blocked", not "this post is broken".
_BLOCK_MARKERS = (
    "http error 429",
    "too many requests",
    "rate-limit",
    "rate limit",
    "please wait a few minutes",
    "exceeded the rate-limit",
    "unable to download webpage",
)
MAX_PROXY_ATTEMPTS = 5


def load_proxies() -> list[str]:
    """Read one proxy per line (host:port:user:pass or a full proxy URL)."""
    if not INSTAGRAM_PROXIES_FILE:
        return []
    path = Path(INSTAGRAM_PROXIES_FILE)
    if not path.exists():
        return []
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError as e:
        logging.warning("Cannot read proxy file %s: %s", path, e)
        return []

    proxies: list[str] = []
    for line in lines:
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        parts = raw.split(":")
        if "://" in raw:
            proxies.append(raw)
        elif len(parts) == 4:
            host, port, user, password = parts
            proxies.append(f"http://{user}:{password}@{host}:{port}")
        else:
            proxies.append(f"http://{raw}")
    return proxies


def looks_rate_limited(error: str) -> bool:
    lowered = (error or "").lower()
    return any(marker in lowered for marker in _BLOCK_MARKERS)


def proxy_label(proxy: str | None) -> str:
    """Safe label for logs: host:port only, never credentials."""
    if not proxy:
        return "direct"
    try:
        parsed = urllib.parse.urlparse(proxy)
        host = parsed.hostname or "?"
        return f"{host}:{parsed.port}" if parsed.port else host
    except Exception:
        return "proxy"


def proxy_attempts(limit: int = MAX_PROXY_ATTEMPTS) -> list[str]:
    proxies = load_proxies()
    if len(proxies) > limit:
        proxies = random.sample(proxies, limit)
    return proxies
