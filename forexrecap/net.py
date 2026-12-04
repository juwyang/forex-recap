"""HTTP with a disk cache and polite backoff.

The ForexFactory mirror rate-limits aggressively (it answers 200 with a
"Rate Limited" HTML page rather than 429), so every fetch goes through the
cache and retries exponentially. Callers must validate the payload shape --
see `fetch_json`, which treats non-JSON as a soft failure and retries.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import time
import urllib.error
import urllib.request

# Identify as what this is. The old value was a Chrome string, and in December
# 2026 ForexFactory began refusing exactly that: a browser user-agent arriving
# without a browser's TLS fingerprint, and known scraper libraries by name
# (python-requests, the urllib default). An honest project identifier is
# accepted, and is the right thing to send in any case.
UA = "forex-recap/1.0 (+https://github.com/juwyang/forex-recap)"
CACHE_DIR = os.environ.get("FR_CACHE_DIR", os.path.join(os.getcwd(), "cache"))

# Both upstreams answer 429 under bursts, so every live request is spaced out
# per-host. Cache hits bypass this entirely.
MIN_INTERVAL = float(os.environ.get("FR_MIN_INTERVAL", "0.4"))
_last_hit = {}


def _host(url):
    return url.split("/")[2] if "//" in url else url


def _throttle(url):
    h = _host(url)
    wait = MIN_INTERVAL - (time.time() - _last_hit.get(h, 0.0))
    if wait > 0:
        time.sleep(wait)
    _last_hit[h] = time.time()


def _cache_path(url):
    h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    return os.path.join(CACHE_DIR, h + ".cache")


# A 4xx that is not 408 or 429 will say the same thing however many times it
# is asked. Retrying one is not resilience: it turns an error a human could
# read in two seconds into a silent hang. A 403 across 38 instruments at five
# attempts each, with backoff, is half an hour of nothing -- which is exactly
# how this failure presented when FF started refusing the old user-agent.
PERMANENT = {400, 401, 403, 404, 405, 410, 422}


def _is_permanent(exc):
    code = getattr(exc, "code", None)
    return isinstance(code, int) and code in PERMANENT


def _backoff(attempt, exc):
    """Exponential with jitter; a 429 gets a much longer cool-down."""
    base = 60.0 if "429" in str(exc) else 4.0
    return base * (1.7 ** attempt) * (0.75 + random.random() * 0.5)


def fetch(url, ttl=900, timeout=30, retries=5, headers=None):
    """GET `url` as text. Serves from disk cache when younger than `ttl` seconds."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = _cache_path(url)
    if ttl and os.path.exists(path) and time.time() - os.path.getmtime(path) < ttl:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()

    hdrs = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        hdrs.update(headers)

    last = None
    for attempt in range(retries):
        try:
            _throttle(url)
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(body)
            return body
        except Exception as exc:  # noqa: BLE001 - upstream failures are varied
            last = exc
            if _is_permanent(exc):
                break
            if attempt < retries - 1:
                time.sleep(_backoff(attempt, exc))
    # Stale cache beats nothing at all.
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    raise RuntimeError("fetch failed: %s (%s)" % (url, last))


def fetch_json(url, ttl=900, timeout=30, retries=5, headers=None):
    """Like `fetch`, but a body that will not parse as JSON counts as a failure.

    That is the only way to detect the rate-limit page, which arrives as a
    200 with an HTML body.
    """
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = _cache_path(url)
    if ttl and os.path.exists(path) and time.time() - os.path.getmtime(path) < ttl:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except ValueError:
            os.remove(path)

    hdrs = {"User-Agent": UA, "Accept": "application/json,*/*"}
    if headers:
        hdrs.update(headers)

    last = None
    for attempt in range(retries):
        try:
            _throttle(url)
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
            data = json.loads(body)  # raises on the rate-limit HTML page
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(body)
            return data
        except Exception as exc:  # noqa: BLE001
            last = exc
            if _is_permanent(exc):
                break
            if attempt < retries - 1:
                time.sleep(_backoff(attempt, exc))
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except ValueError:
            pass
    raise RuntimeError("fetch_json failed: %s (%s)" % (url, last))
