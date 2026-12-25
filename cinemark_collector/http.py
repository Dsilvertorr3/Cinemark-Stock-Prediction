import json
import logging
import time
from collections import defaultdict
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

BR_HOST = "br-www-frontend-ext-prod.cinemark.com.br"
BR_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.cinemark.com.br",
    "Referer": "https://www.cinemark.com.br/",
}


class FetchError(Exception):
    pass


class HttpClient:
    def __init__(self, storage, per_host_per_minute=60, global_per_minute=80, timeout=20,
                 host_limits=None):
        self.storage = storage
        self.interval = 60 / per_host_per_minute
        self.host_intervals = {host: 60 / limit for host, limit in (host_limits or {}).items()}
        self.global_interval = 60 / global_per_minute
        self.timeout = timeout
        self.next_slot = defaultdict(float)
        self.global_next_slot = 0.0
        self.blocked_hosts = set()
        self.rate_limited_hosts = set()
        self.not_found_streak = defaultdict(int)
        self.requests = 0
        self.errors = 0

    def get(self, country, url, params=None, headers=None, *, json_body=True, allow_not_found=False):
        if params:
            url += ("&" if "?" in url else "?") + urlencode(params)
        host = urlsplit(url).netloc
        if host in self.blocked_hosts:
            raise FetchError(f"Fonte {host} pausada nesta execução")
        request_headers = {"User-Agent": "CinemarkResearchCollector/0.1",
                           "Accept": "application/json,text/html;q=0.9"}
        if host == BR_HOST:
            request_headers.update(BR_HEADERS)
        request_headers.update(headers or {})
        request = Request(url, headers=request_headers)
        for attempt in range(3):
            wait = max(self.next_slot[host], self.global_next_slot) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.next_slot[host] = time.monotonic() + self.host_intervals.get(host, self.interval)
            self.global_next_slot = time.monotonic() + self.global_interval
            body = None
            status = None
            ctype = None
            error = None
            retry_after = None
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    status = response.status
                    ctype = response.headers.get("Content-Type")
                    body = response.read()
            except HTTPError as exc:
                status = exc.code
                ctype = exc.headers.get("Content-Type")
                body = exc.read()
                retry_after = exc.headers.get("Retry-After")
                error = f"HTTP {status}"
            except (URLError, TimeoutError, OSError) as exc:
                error = str(exc)
            request_id = self.storage.request(country, url, status, error, ctype, body)
            self.requests += 1
            if status == 429:
                self.rate_limited_hosts.add(host)
                slower = self.host_intervals.get(host, self.interval) * 2
                self.host_intervals[host] = slower
                delay = int(retry_after) if retry_after and retry_after.isdigit() else 60
                self.next_slot[host] = max(self.next_slot[host], time.monotonic() + delay)
                logging.warning("%s: limite adaptado para %.1f requisições/min", host, 60 / slower)
                if attempt < 2:
                    logging.warning("%s %s: HTTP 429, nova tentativa após %ss", country, url, delay)
                    continue
                self.blocked_hosts.add(host)
            if status == 404 and allow_not_found:
                self.not_found_streak[host] += 1
                if host in self.rate_limited_hosts and self.not_found_streak[host] >= 3:
                    self.blocked_hosts.add(host)
                    self.errors += 1
                    raise FetchError(f"HTTP 404 repetido após 429 em {host}; fonte pausada")
                logging.info("%s %s: mapa indisponível (HTTP 404)", country, url)
                return None, request_id
            if error:
                self.errors += 1
                logging.warning("%s %s: %s", country, url, error)
                if status == 403:
                    self.blocked_hosts.add(host)
                raise FetchError(error)
            self.not_found_streak[host] = 0
            if json_body:
                try:
                    return json.loads(body), request_id
                except (ValueError, TypeError) as exc:
                    self.errors += 1
                    raise FetchError(f"JSON inválido em {url}: {exc}") from exc
            return body.decode("utf-8", errors="replace"), request_id
