"""Trigger values from Prometheus: one PromQL query per trigger, one value per server.

A query trigger's expression must return an instant vector whose samples carry
the server's name in a label (``server`` by default, as on the orchestrator's
own ``xavier_server_*`` metrics). Servers without a sample have no value, which
neither moves a robot nor admits one. For example, the busiest GPU of each
server's node from dcgm-exporter (scraped with a ``node`` label):

    max by (server) (xavier_server_info * on (node) group_left max by (node) (DCGM_FI_DEV_GPU_UTIL)) / 100
"""

from __future__ import annotations

import json
import math
import urllib.parse
import urllib.request
from typing import Any

QUERY_TIMEOUT_S = 2.0


class QueryError(RuntimeError):
    pass


class PrometheusSource:
    def __init__(self, url: str, server_label: str = "server", timeout_s: float = QUERY_TIMEOUT_S, opener=None) -> None:
        self.url = url.rstrip("/")
        self.server_label = server_label
        self.timeout_s = timeout_s
        self.opener = opener or urllib.request.urlopen

    def query(self, expression: str) -> dict[str, float]:
        """Each server's value of ``expression`` now; raises :class:`QueryError`."""
        url = f"{self.url}/api/v1/query?{urllib.parse.urlencode({'query': expression})}"
        try:
            with self.opener(url, timeout=self.timeout_s) as response:
                answer: dict[str, Any] = json.loads(response.read())
        except (OSError, ValueError) as error:
            raise QueryError(f"{expression!r}: {error}") from error
        if answer.get("status") != "success":
            raise QueryError(f"{expression!r}: {answer.get('errorType', '')} {answer.get('error', answer)}")
        data = answer.get("data") or {}
        if data.get("resultType") != "vector":
            raise QueryError(f"{expression!r} returns a {data.get('resultType')}, not a vector")
        values: dict[str, float] = {}
        for sample in data.get("result") or []:
            server = (sample.get("metric") or {}).get(self.server_label)
            try:
                value = float(sample["value"][1])
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            if server and math.isfinite(value):
                values[server] = value
        return values
