"""A server's chunk latency and its load in the Prometheus text format."""

from __future__ import annotations

import json
import urllib.request

from remoter import serverstats


def test_chunk_latency_keeps_cumulative_buckets_and_recent_percentiles():
    latency = serverstats.ChunkLatency(buckets=(0.1, 0.5, 1.0), window_s=60)
    for seconds in (0.05, 0.2, 0.3, 0.7, 3.0):
        latency.observe(seconds, now=0.0)
    snap = latency.snapshot(now=30.0)
    assert snap["count"] == 5 and snap["buckets"] == [[0.1, 1], [0.5, 3], [1.0, 4]]
    assert snap["window_count"] == 5 and snap["p50_ms"] == 300.0 and snap["p95_ms"] == 3000.0
    # past the window only the totals remain
    later = latency.snapshot(now=61.0)
    assert later["window_count"] == 0 and "p95_ms" not in later and later["count"] == 5


def test_prometheus_text_has_gauges_and_a_valid_histogram():
    latency = serverstats.ChunkLatency(buckets=(0.1, 1.0))
    latency.observe(0.05)
    latency.observe(2.0)
    snap = {
        "sessions": 2,
        "reserved": 0,
        "uptime_s": 12.5,
        "gpus": [{"index": 0, "memory_used_mib": 1024, "memory_total_mib": 2048, "utilization_percent": 41}],
        "connections": [{}, {}],
        "pressure": 0.25,
        "chunks": latency.snapshot(),
    }
    text = serverstats.prometheus_text(snap)
    lines = set(text.splitlines())
    assert "remoter_sessions 2" in lines and "remoter_connections 2" in lines
    assert "remoter_pressure 0.25" in lines and "remoter_uptime_seconds 12.5" in lines
    assert 'remoter_gpu_utilization_ratio{gpu="0"} 0.41' in lines
    assert 'remoter_gpu_memory_used_bytes{gpu="0"} 1073741824' in lines
    assert 'remoter_chunk_seconds_bucket{le="0.1"} 1' in lines
    assert 'remoter_chunk_seconds_bucket{le="1"} 1' in lines
    assert 'remoter_chunk_seconds_bucket{le="+Inf"} 2' in lines
    assert "remoter_chunk_seconds_count 2" in lines and "# TYPE remoter_chunk_seconds histogram" in lines


def test_the_endpoint_serves_json_at_root_and_prometheus_at_metrics(monkeypatch):
    monkeypatch.setattr(serverstats, "gpus", lambda: [])
    server = serverstats.start(0, host="127.0.0.1")
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(f"{base}/") as response:
            assert "chunks" in json.loads(response.read())
        with urllib.request.urlopen(f"{base}/metrics") as response:
            assert response.headers["Content-Type"].startswith("text/plain")
            assert "remoter_sessions 0" in response.read().decode()
    finally:
        serverstats.stop()
