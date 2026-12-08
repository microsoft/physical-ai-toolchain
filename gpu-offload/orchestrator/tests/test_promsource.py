"""Query trigger values from Prometheus' instant query API."""

from __future__ import annotations

import io
import json
import urllib.parse

import promsource
import pytest


def opener_for(answer, seen=None):
    def opener(url, timeout):
        if seen is not None:
            seen.append(url)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(json.dumps(answer).encode())

    return opener


def vector(*samples):
    return {"status": "success", "data": {"resultType": "vector", "result": list(samples)}}


def test_each_sample_labeled_with_a_server_is_that_servers_value():
    seen: list[str] = []
    answer = vector(
        {"metric": {"server": "edge-1"}, "value": [1.0, "0.91"]},
        {"metric": {"server": "xo-2"}, "value": [1.0, "NaN"]},  # no data, not a value
        {"metric": {"node": "n1"}, "value": [1.0, "0.5"]},  # no server label
    )
    source = promsource.PrometheusSource("http://prom:9090/", opener=opener_for(answer, seen))
    assert source.query('max by (server) (x{a="b"})') == {"edge-1": 0.91}
    query = urllib.parse.parse_qs(urllib.parse.urlparse(seen[0]).query)["query"]
    assert seen[0].startswith("http://prom:9090/api/v1/query?") and query == ['max by (server) (x{a="b"})']


def test_the_server_label_is_configurable():
    answer = vector({"metric": {"pod": "edge-1"}, "value": [1.0, "2"]})
    source = promsource.PrometheusSource("http://prom", server_label="pod", opener=opener_for(answer))
    assert source.query("x") == {"edge-1": 2.0}


@pytest.mark.parametrize(
    "answer, message",
    [
        (OSError("connection refused"), "connection refused"),
        ({"status": "error", "errorType": "bad_data", "error": "parse error"}, "parse error"),
        ({"status": "success", "data": {"resultType": "scalar", "result": [1, "1"]}}, "not a vector"),
    ],
)
def test_failures_are_query_errors(answer, message):
    source = promsource.PrometheusSource("http://prom", opener=opener_for(answer))
    with pytest.raises(promsource.QueryError, match=message):
        source.query("x")
