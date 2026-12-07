# -*- coding: utf-8 -*-
"""Per-domain rate-limited HTTP client with retry and circuit-breaker cooldown."""
from __future__ import annotations

import random
import threading
import time
from urllib.parse import urlparse

import certifi
import requests
from requests.adapters import HTTPAdapter

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Default minimum interval (seconds) between requests per domain
DOMAIN_MIN_INTERVAL = {
    "www.cninfo.com.cn": 0.25,
    "static.cninfo.com.cn": 0.15,
    "kjs.mof.gov.cn": 0.35,
    "www.mof.gov.cn": 0.35,
    "www.cas.org.cn": 0.40,
    "www.csrc.gov.cn": 0.35,
    "query.sse.com.cn": 0.45,
    "www.sse.com.cn": 0.45,
    "www.szse.cn": 0.45,
    "disc.static.szse.cn": 0.20,
    "www.bse.cn": 0.45,
    "epub.cnipa.gov.cn": 1.20,
    "www.cnipa.gov.cn": 0.40,
}


class CaptchaOrBlockError(RuntimeError):
    """Raised when target site requires human verification or blocks automated access."""


class RateLimitedClient:
    """Thread-safe HTTP client enforcing per-domain pacing, retries, and cooldown."""

    def __init__(self, default_interval: float = 0.35, max_retries: int = 4):
        self.default_interval = default_interval
        self.max_retries = max_retries
        self._verify = certifi.where()
        self._local = threading.local()
        self._lock = threading.Lock()
        self._last_req: dict[str, float] = {}
        self._fail_streak: dict[str, int] = {}
        self._cooldown_until: dict[str, float] = {}

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            sess.headers.update({"User-Agent": DEFAULT_UA})
            self._local.session = sess
        return sess

    def _pace(self, host: str):
        min_gap = DOMAIN_MIN_INTERVAL.get(host, self.default_interval)
        while True:
            with self._lock:
                now = time.monotonic()
                cd = self._cooldown_until.get(host, 0.0)
                if cd > now:
                    wait_sec = cd - now
                else:
                    last = self._last_req.get(host, 0.0)
                    jitter = random.uniform(0.0, min_gap * 0.35)
                    target = last + min_gap + jitter
                    if target <= now:
                        self._last_req[host] = now
                        return
                    wait_sec = target - now
            time.sleep(min(wait_sec, 5.0))

    def _record_success(self, host: str):
        with self._lock:
            self._fail_streak[host] = 0

    def _record_throttle(self, host: str):
        with self._lock:
            streak = self._fail_streak.get(host, 0) + 1
            self._fail_streak[host] = streak
            if streak >= 5:
                # Cool down domain for 25s to avoid IP ban
                self._cooldown_until[host] = time.monotonic() + 25.0
                self._fail_streak[host] = 0

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict | None = None,
        params: dict | None = None,
        data=None,
        json_body=None,
        timeout: int = 30,
        stream: bool = False,
        retries: int | None = None,
    ) -> requests.Response:
        host = urlparse(url).netloc.lower()
        tries = self.max_retries if retries is None else retries
        last_exc: Exception | None = None

        for attempt in range(tries):
            self._pace(host)
            try:
                resp = self._session().request(
                    method=method.upper(),
                    url=url,
                    headers=headers,
                    params=params,
                    data=data,
                    json=json_body,
                    timeout=timeout,
                    verify=self._verify,
                    stream=stream,
                )
                if resp.status_code in (403, 429, 502, 503, 504):
                    self._record_throttle(host)
                    if attempt < tries - 1:
                        resp.close()
                        time.sleep(min(1.5 * (2**attempt) + random.uniform(0, 0.8), 15.0))
                        continue
                if resp.status_code >= 400:
                    last_exc = requests.HTTPError(
                        f"HTTP {resp.status_code} ({url})", response=resp
                    )
                    if attempt < tries - 1 and resp.status_code >= 500:
                        resp.close()
                        time.sleep(1.0 + attempt)
                        continue
                    return resp
                self._record_success(host)
                return resp
            except requests.RequestException as exc:
                last_exc = exc
                self._record_throttle(host)
                if attempt < tries - 1:
                    time.sleep(min(1.2 * (2**attempt), 10.0))
                    continue
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"Request failed for {url}")

    def get(self, url: str, **kwargs) -> requests.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs) -> requests.Response:
        return self.request("POST", url, **kwargs)


shared_client = RateLimitedClient()
