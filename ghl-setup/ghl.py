"""Minimal GHL (HighLevel) API v2 client for the AI Sales OS setup scripts.

Credentials (never printed):
  GHL_TOKEN_FILE  (default ~/.ghl/test.token)   Private Integration token of the TEST sub-account
  GHL_LOCATION_ID or ~/.ghl/location_id          sub-account (location) id
Rate limits (official docs): 100 req / 10 s burst, 200k / day per integration per location.
We pace at <= 8 req/s and back off on 429 using the X-RateLimit-* headers (no Retry-After is sent).
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "https://services.leadconnectorhq.com"
DEFAULT_VERSION = "2021-07-28"


def _read(path: str) -> str:
    return Path(os.path.expanduser(path)).read_text().strip()


def token() -> str:
    return _read(os.environ.get("GHL_TOKEN_FILE", "~/.ghl/test.token"))


def location_id() -> str:
    return os.environ.get("GHL_LOCATION_ID") or _read("~/.ghl/location_id")


class GHLError(Exception):
    def __init__(self, status: int, body: str, path: str):
        super().__init__(f"{status} {path}: {body[:400]}")
        self.status, self.body, self.path = status, body, path


class GHL:
    def __init__(self, tok: str | None = None, loc: str | None = None, min_interval: float = 0.125):
        self.tok = tok or token()
        self.loc = loc or location_id()
        self.min_interval = min_interval
        self._last = 0.0
        self.calls = 0

    def request(self, method: str, path: str, body: dict | None = None, params: dict | None = None,
                version: str = DEFAULT_VERSION, retries: int = 4) -> dict:
        url = BASE + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(retries + 1):
            wait = self.min_interval - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            req = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": f"Bearer {self.tok}", "Version": version,
                "Accept": "application/json", "Content-Type": "application/json",
                "User-Agent": "ai-sales-os-setup/1.0"})
            self._last = time.time(); self.calls += 1
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read().decode() or "{}"
                    return json.loads(raw) if raw.strip().startswith(("{", "[")) else {"raw": raw}
            except urllib.error.HTTPError as e:
                txt = e.read().decode(errors="replace")
                if e.code == 429 and attempt < retries:
                    h = e.headers
                    if h.get("X-RateLimit-Daily-Remaining") == "0":
                        raise GHLError(429, "daily limit reached; reset in %s ms" % h.get("X-RateLimit-Daily-Reset"), path)
                    time.sleep(10.5)
                    continue
                if e.code >= 500 and attempt < retries:
                    time.sleep(2 ** attempt)
                    continue
                raise GHLError(e.code, txt, path) from None
        raise GHLError(0, "retries exhausted", path)

    get = lambda self, p, **k: self.request("GET", p, **k)
    post = lambda self, p, b=None, **k: self.request("POST", p, body=b, **k)
    put = lambda self, p, b=None, **k: self.request("PUT", p, body=b, **k)
    delete = lambda self, p, **k: self.request("DELETE", p, **k)


import urllib.parse  # noqa: E402  (used above)
