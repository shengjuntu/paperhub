from __future__ import annotations
import random
import threading
import time
from dataclasses import dataclass
from typing import Optional, Iterator

import requests
from tenacity import retry, stop_after_attempt, wait_exponential

print_lock = threading.Lock()

def safe_print(*args, **kwargs):
    with print_lock:
        print(*args, **kwargs)

@dataclass
class RateLimiter:
    """Global rate limiter (shared across threads). min_interval = 1/qps.""" 
    qps: float
    def __post_init__(self):
        self.min_interval = 1.0 / max(float(self.qps), 1e-6)
        self._lock = threading.Lock()
        self._next_time = 0.0
    def wait(self):
        with self._lock:
            now = time.time()
            if now < self._next_time:
                time.sleep(self._next_time - now)
            self._next_time = time.time() + self.min_interval

def make_session(user_agent: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": user_agent})
    return s

def _sleep_jitter(min_delay: float, max_delay: float):
    if max_delay <= 0:
        return
    lo = max(0.0, float(min_delay))
    hi = max(lo, float(max_delay))
    time.sleep(random.uniform(lo, hi))

@retry(stop=stop_after_attempt(6), wait=wait_exponential(multiplier=1, min=1, max=20))
def polite_get(session: requests.Session, url: str, *, limiter: RateLimiter, timeout: int,
              min_delay: float, max_delay: float, stream: bool = False) -> requests.Response:
    limiter.wait()
    _sleep_jitter(min_delay, max_delay)
    r = session.get(url, timeout=timeout, stream=stream, allow_redirects=True)
    r.raise_for_status()
    return r

class FetchClient:
    def __init__(self, *, qps: float = 2.0, min_delay: float = 0.2, max_delay: float = 1.0,
                 timeout: int = 60, user_agent: str = "confgrab/0.1 (polite downloader)"):
        self.session = make_session(user_agent)
        self.limiter = RateLimiter(qps=qps)
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.timeout = timeout

    def polite_get(self, url):
        return polite_get(self.session, url, limiter=self.limiter, timeout=self.timeout,
                          min_delay=self.min_delay, max_delay=self.max_delay)

    def api_get(self, url, **kwargs):
        self.limiter.wait()
        return self.session.get(url, timeout=self.timeout, **kwargs)

    def get_text(self, url: str) -> str:
        r = polite_get(self.session, url, limiter=self.limiter, timeout=self.timeout,
                       min_delay=self.min_delay, max_delay=self.max_delay, stream=False)
        return r.text

    def stream(self, url: str, headers: Optional[dict] = None) -> Iterator[bytes]:
        self.limiter.wait()
        _sleep_jitter(self.min_delay, self.max_delay)
        with self.session.get(url, timeout=self.timeout, stream=True, headers=headers, allow_redirects=True) as r:
            r.raise_for_status()
            for chunk in r.iter_content(chunk_size=1024 * 256):
                if chunk:
                    yield chunk
