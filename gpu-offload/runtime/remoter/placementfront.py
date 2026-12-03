"""Dispatch hook of the orchestrator's placement front.

The controller runs a front instead of a server for a stage with ``placement:
orchestrated``. Clients reach the front exactly as they would reach the stage's
server, and the front serves nothing itself: the runtime hands every call to
this hook (on a pool of its own, ``REMOTER_DISPATCH_WORKERS`` threads, default
64, never resolving or importing the function), the hook asks the orchestrator
where the calling workload's sessions belong, and answers with
``RemoteRedirect``, which the client's runtime follows by repeating the call
there. Clients need no change.

Configuration (set by the controller on the front's Deployment):

    REMOTER_DISPATCH_HOOK=remoter.placementfront:dispatch
    XAVIER_ORCHESTRATOR_URL      http://xavier-orchestrator.<namespace>.svc:8080
    XAVIER_PLACEMENT_WORKLOAD    <namespace>/<kind>/<name> of the client workload
    XAVIER_PLACEMENT_STAGE       the stage the front stands in for
    XAVIER_ORCHESTRATOR_TOKEN_FILE
                                 the front's service account token for the orchestrator
                                 (a projected volume), sent as a bearer token so the
                                 orchestrator can tell which pod asks
    XAVIER_PLACEMENT_SESSION_FUNCS
                                 optional comma-separated callable keys that open a session;
                                 by default any function whose name starts with "load"
    XAVIER_PLACEMENT_TIMEOUT_S   how long a placement may take, including a new server's
                                 start and the retries below (default 900)

The front holds a call the orchestrator has no room for, or cannot be reached
for, and asks again (every 5 s, backing off to 30 s) until the timeout: the
client sees a slow load instead of an error, and is placed once a slot frees
or a target comes back. Other refusals, such as a server that failed to start,
reach the client at once.

A call that opens a session takes a slot on the chosen server. Any other call
(for example ``action_feature_names``) takes no slot and goes to the server that
connection's last session went to while that server lives (the orchestrator
retires idle servers), else to any server the orchestrator picks.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from remoter.remoter import RemoteRedirect

logger = logging.getLogger(__name__)

ORCHESTRATOR_URL_ENV = "XAVIER_ORCHESTRATOR_URL"
WORKLOAD_ENV = "XAVIER_PLACEMENT_WORKLOAD"
STAGE_ENV = "XAVIER_PLACEMENT_STAGE"
SESSION_FUNCS_ENV = "XAVIER_PLACEMENT_SESSION_FUNCS"
TOKEN_FILE_ENV = "XAVIER_ORCHESTRATOR_TOKEN_FILE"
TIMEOUT_ENV = "XAVIER_PLACEMENT_TIMEOUT_S"
DEFAULT_TIMEOUT_S = 900.0
RETRY_FIRST_S = 5.0
RETRY_MAX_S = 30.0


class PlacementError(RuntimeError):
    """The orchestrator could not place the call; the client sees it as the call's error."""

    def __init__(self, message: str, *, retry: bool = False) -> None:
        super().__init__(message)
        self.retry = retry  # worth asking again: no room yet, or the orchestrator unreachable


_lock = threading.Lock()
# client connection -> location its latest session was sent to, oldest first
_connection_locations: dict[str, str] = {}
MAX_REMEMBERED_CONNECTIONS = 4096


def is_session_call(key: str) -> bool:
    configured = os.environ.get(SESSION_FUNCS_ENV, "").strip()
    if configured:
        return key in {item.strip() for item in configured.split(",") if item.strip()}
    function = key.rsplit("/", 1)[-1]
    return function.startswith("load")


def _request_placement(payload: dict[str, Any]) -> str:
    """Ask until placed, retrying refusals marked ``retry`` until the timeout."""
    url = os.environ.get(ORCHESTRATOR_URL_ENV, "").rstrip("/")
    if not url:
        raise PlacementError(f"{ORCHESTRATOR_URL_ENV} is not set; the front cannot place calls")
    deadline = time.monotonic() + float(os.environ.get(TIMEOUT_ENV, DEFAULT_TIMEOUT_S))
    pause = RETRY_FIRST_S
    while True:
        try:
            return _ask(url, payload, max(deadline - time.monotonic(), 1.0))
        except PlacementError as error:
            remaining = deadline - time.monotonic()
            if not error.retry or remaining <= 0:
                raise
            wait = min(pause, remaining)
            logger.warning("%s; asking again in %.0f s (%.0f s left)", error, wait, remaining)
            time.sleep(wait)
            pause = min(pause * 2, RETRY_MAX_S)


def _token() -> str:
    """The front's current token; read on every call, since the kubelet rotates the file."""
    path = os.environ.get(TOKEN_FILE_ENV, "")
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as file:
            return file.read().strip()
    except OSError as error:
        raise PlacementError(f"cannot read the orchestrator token {path}: {error}", retry=True) from error


def _ask(url: str, payload: dict[str, Any], timeout: float) -> str:
    headers = {"Content-Type": "application/json"}
    token = _token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(f"{url}/place", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            answer = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail, retry = error.read().decode("utf-8", "replace"), False
        with contextlib.suppress(ValueError, AttributeError):
            body = json.loads(detail)
            detail, retry = body.get("error", detail), body.get("retry") is True
        raise PlacementError(f"orchestrator refused the placement: {detail}", retry=retry) from error
    except TimeoutError as error:  # the whole budget went to one answer
        raise PlacementError(f"orchestrator at {url} did not answer in {timeout:.0f} s") from error
    except OSError as error:  # refused or unreachable: an orchestrator restart, say
        raise PlacementError(f"orchestrator at {url} did not answer: {error}", retry=True) from error
    except ValueError as error:
        raise PlacementError(f"orchestrator at {url} answered badly: {error}") from error
    location = answer.get("location") if isinstance(answer, dict) else None
    if not isinstance(location, str) or not location:
        raise PlacementError(f"orchestrator answered without a location: {answer!r}")
    return location


def dispatch(key: str, conn: dict | None) -> None:
    """Redirect every call; never returns normally for a call it can place."""
    client = str((conn or {}).get("key", "")) or "local"
    session = is_session_call(key)
    with _lock:
        known = _connection_locations.get(client, "")
    location = _request_placement(
        {
            "workload": os.environ.get(WORKLOAD_ENV, ""),
            "stage": os.environ.get(STAGE_ENV, ""),
            "client": client,
            "function": key,
            "session": session,
            "prefer": "" if session else known,
        }
    )
    if session:
        with _lock:
            _connection_locations.pop(client, None)
            _connection_locations[client] = location
            while len(_connection_locations) > MAX_REMEMBERED_CONNECTIONS:
                del _connection_locations[next(iter(_connection_locations))]
    logger.info("Placement front sends %s from %s to %s", key, client, location)
    raise RemoteRedirect(location)
