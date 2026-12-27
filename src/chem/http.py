import time
from urllib.parse import urlsplit

import requests


class Session(requests.Session):
    """Serial read-only queries, including PubChem search POSTs."""

    def __init__(self):
        super().__init__()
        self.next_request = {}

    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", (6, 25))
        host = urlsplit(url).hostname
        interval = {"pubchem.ncbi.nlm.nih.gov": .26}.get(host, 1)
        for attempt in range(3):
            delay = self.next_request.get(host, 0) - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self.next_request[host] = time.monotonic() + interval
            try:
                response = super().request(method, url, **kwargs)
            except (requests.Timeout, requests.ConnectionError):
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)
                continue
            if response.status_code not in (429, 500, 502, 503, 504) or attempt == 2:
                return response
            retry = response.headers.get("Retry-After", "")
            if retry and (not retry.isdigit() or int(retry) > 60):
                return response
            time.sleep(max(2 ** attempt, int(retry or 0)))
