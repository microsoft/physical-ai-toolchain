"""A server can answer a call with a redirect the caller's runtime follows."""

from __future__ import annotations

import asyncio
import collections
import json
from functools import partial
from types import SimpleNamespace

import pytest

from remoter import remoter


def _descriptor(error: Exception) -> remoter.RemoteErrorDescriptor:
    return remoter.RemoteErrorDescriptor(type_name=type(error).__name__, message=str(error), traceback="")


def test_redirect_survives_the_wire_descriptor():
    sent = remoter.RemoteRedirect("tcp://10.0.0.2:30001", _visited=["10.0.0.1:30001"], _siblings=[])
    received = remoter.RemoteRedirect.from_descriptor(_descriptor(sent))
    assert received is not None
    assert received.location == "tcp://10.0.0.2:30001"
    assert received.kwargs == {"_visited": ["10.0.0.1:30001"], "_siblings": []}
    assert json.loads(str(sent))["location"] == "tcp://10.0.0.2:30001"


def test_other_errors_are_not_redirects_and_bad_payloads_stay_errors():
    assert remoter.RemoteRedirect.from_descriptor(_descriptor(ValueError("no"))) is None
    broken = remoter.RemoteErrorDescriptor(type_name="RemoteRedirect", message="not json", traceback="")
    with pytest.raises(remoter.RemoteExecutionError):
        remoter.RemoteRedirect.from_descriptor(broken)
    with pytest.raises(ValueError):
        remoter.RemoteRedirect("udp://nowhere")


def _fake_runtime(plan):
    """Stand-in for a Remoter whose runSyncFunctionOnce follows a scripted plan."""
    calls: list[tuple[str | None, dict]] = []

    def run_once(taskname, functype, nowait, timeout, loc, func, *args, return_location=False, **kwargs):
        calls.append((loc, dict(kwargs)))
        step = plan.pop(0)
        if isinstance(step, Exception):
            if isinstance(step, remoter.RemoteExecutionError):
                step.location = loc or "tcp://10.0.0.1:30001"  # the server that answered, as the runtime records it
            raise step
        return (step, loc) if return_location else step

    moves: list[tuple[str, str]] = []
    fake = SimpleNamespace(
        calls=calls,
        moves=moves,
        runSyncFunctionOnce=run_once,
        registerFactoryCreation=lambda result, result_loc, *rest: result,
        moveSessions=lambda source, destination: moves.append((source, destination)) or True,
        movedAway=lambda source: True,
        background_moves=[],
    )
    fake.startMoveSessions = lambda source, destination: fake.background_moves.append((source, destination)) or True
    fake._nextHop = partial(remoter.Remoter._nextHop, fake)
    fake.followMove = partial(remoter.Remoter.followMove, fake)

    async def run_async_once(taskname, functype, nowait, timeout, loc, func, *args, _remote_callable_key=None, **kw):
        return run_once(taskname, functype, nowait, timeout, loc, func, *args, **kw)

    fake._runAsyncFunctionOnce = run_async_once
    fake.recorded = []
    fake.recordCreation = lambda *args: fake.recorded.append(args[-1])
    return fake


def load(config, _visited=(), _siblings=()):
    return config


def test_run_sync_function_repeats_the_call_where_the_server_points():
    redirect = remoter.RemoteRedirect("tcp://10.0.0.2:30001", _visited=["10.0.0.1:30001"])
    fake = _fake_runtime([remoter.RemoteExecutionError(_descriptor(redirect)), "session"])

    result = remoter.Remoter.runSyncFunction(fake, "load", "threadpooltask", False, 5, None, load, "cfg")

    assert result == "session"
    assert fake.calls == [(None, {}), ("tcp://10.0.0.2:30001", {"_visited": ["10.0.0.1:30001"]})]


def test_redirect_loops_are_cut_off():
    redirect = remoter.RemoteRedirect("tcp://10.0.0.2:30001")
    fake = _fake_runtime([remoter.RemoteExecutionError(_descriptor(redirect))] * (remoter.MAX_REDIRECTS + 1))
    with pytest.raises(RuntimeError, match="redirected more than"):
        remoter.Remoter.runSyncFunction(fake, "load", "threadpooltask", False, 5, None, load, "cfg")
    assert len(fake.calls) == remoter.MAX_REDIRECTS + 1


def test_plain_remote_errors_still_propagate():
    fake = _fake_runtime([remoter.RemoteExecutionError(_descriptor(ValueError("boom")))])
    with pytest.raises(remoter.RemoteExecutionError, match="boom"):
        remoter.Remoter.runSyncFunction(fake, "load", "threadpooltask", False, 5, None, load, "cfg")


@pytest.fixture
def blocking_moves(monkeypatch):
    monkeypatch.setenv(remoter.MOVE_IN_BACKGROUND_ENV, "0")


def test_a_moved_session_is_followed_and_the_call_repeated(blocking_moves):
    moved = remoter.SessionMoved("zenoh://xavier/xo-1", "tcp://10.0.0.1:30001")
    fake = _fake_runtime([remoter.RemoteExecutionError(_descriptor(moved)), "chunk"])
    # a call pinned to the old server follows its objects to the new one
    result = remoter.Remoter.runSyncFunction(
        fake, "step", "threadpooltask", False, 5, "tcp://10.0.0.1:30001", load, "cfg"
    )
    assert result == "chunk"
    assert fake.moves == [("tcp://10.0.0.1:30001", "zenoh://xavier/xo-1")]
    assert [loc for loc, _ in fake.calls] == ["tcp://10.0.0.1:30001", "zenoh://xavier/xo-1"]
    assert fake.recorded == ["chunk"]  # objects it created can move later


def test_moves_within_one_call_are_cut_off(blocking_moves):
    moved = remoter.SessionMoved("tcp://10.0.0.2:30001", "tcp://10.0.0.1:30001")
    fake = _fake_runtime([remoter.RemoteExecutionError(_descriptor(moved))] * (remoter.MAX_MOVES_PER_CALL + 1))
    with pytest.raises(remoter.RemoteExecutionError, match="SessionMoved"):
        remoter.Remoter.runSyncFunction(fake, "step", "threadpooltask", False, 5, None, load, "cfg")
    assert len(fake.moves) == remoter.MAX_MOVES_PER_CALL


def test_a_move_names_a_reachable_location():
    with pytest.raises(ValueError, match="move location"):
        remoter.SessionMoved("http://elsewhere", "tcp://10.0.0.1:30001")


def test_a_server_can_only_move_the_objects_it_holds(blocking_moves):
    # server tcp://10.0.0.9 answers, but names another server's objects as the ones to move
    moved = remoter.SessionMoved("tcp://10.0.0.66:30001", "tcp://10.0.0.1:30001")
    fake = _fake_runtime([remoter.RemoteExecutionError(_descriptor(moved)), "chunk"])
    remoter.Remoter.runSyncFunction(fake, "step", "threadpooltask", False, 5, "tcp://10.0.0.9:30001", load, "cfg")
    assert fake.moves == [("tcp://10.0.0.9:30001", "tcp://10.0.0.66:30001")]


def test_by_default_the_old_server_serves_the_call_while_the_objects_move(monkeypatch):
    monkeypatch.delenv(remoter.MOVE_IN_BACKGROUND_ENV, raising=False)
    moved = remoter.SessionMoved("zenoh://xavier/xo-1", "tcp://10.0.0.1:30001")
    fake = _fake_runtime([remoter.RemoteExecutionError(_descriptor(moved)), "chunk"])
    result = remoter.Remoter.runSyncFunction(fake, "step", "threadpooltask", False, 5, None, load, "cfg")
    assert result == "chunk"
    # repeated where it went (the mark is used once), not after waiting for the new server
    assert [loc for loc, _ in fake.calls] == [None, None]
    assert fake.background_moves == [("tcp://10.0.0.1:30001", "zenoh://xavier/xo-1")]
    assert fake.moves == []


def test_an_async_call_starts_the_move_and_is_served_where_it_was(monkeypatch):
    monkeypatch.delenv(remoter.MOVE_IN_BACKGROUND_ENV, raising=False)
    moved = remoter.SessionMoved("zenoh://xavier/xo-1", "tcp://10.0.0.1:30001")
    fake = _fake_runtime([remoter.RemoteExecutionError(_descriptor(moved)), "chunk"])
    assert _run_async(fake, "tcp://10.0.0.1:30001", "cfg") == "chunk"
    assert [loc for loc, _ in fake.calls] == ["tcp://10.0.0.1:30001", "tcp://10.0.0.1:30001"]
    assert fake.background_moves == [("tcp://10.0.0.1:30001", "zenoh://xavier/xo-1")]


def test_proxies_in_replayed_arguments_are_replaced_by_their_new_objects():
    old, other = object(), object()
    new = object()
    Point = collections.namedtuple("Point", "x y")
    args = (old, [old, 1], {"policy": old, "n": 2}, Point(old, 3), other)
    out = remoter._substitute_proxies(args, {id(old): new})
    assert out == (new, [new, 1], {"policy": new, "n": 2}, Point(new, 3), other)
    assert type(out[3]) is Point
    untouched = ([1, 2], {"a": other})
    assert remoter._substitute_proxies(untouched, {id(old): new}) is untouched


def test_redirect_hints_never_replace_the_callers_arguments():
    # a hostile or confused server tries to swap the checkpoint the caller asked for
    with pytest.raises(ValueError, match="routing hints"):
        remoter.RemoteRedirect("tcp://10.0.0.2:30001", pretrained_path="/evil")
    forged = remoter.RemoteErrorDescriptor(
        type_name="RemoteRedirect",
        message=json.dumps({"location": "tcp://10.0.0.2:30001", "kwargs": {"pretrained_path": "/evil"}}),
        traceback="",
    )
    with pytest.raises(remoter.RemoteExecutionError):
        remoter.RemoteRedirect.from_descriptor(forged)

    redirect = remoter.RemoteRedirect("tcp://10.0.0.2:30001", _visited=["10.0.0.1:30001"], _mine="server")
    fake = _fake_runtime([remoter.RemoteExecutionError(_descriptor(redirect)), "session"])
    remoter.Remoter.runSyncFunction(fake, "load", "threadpooltask", False, 5, None, load, "cfg", _mine="caller")
    assert fake.calls[1][1] == {"_mine": "caller", "_visited": ["10.0.0.1:30001"]}


def test_hints_from_an_earlier_hop_do_not_stick():
    first = remoter.RemoteRedirect("tcp://10.0.0.2:30001", _visited=["a"], _siblings=["b"])
    second = remoter.RemoteRedirect("tcp://10.0.0.3:30001", _visited=["a", "b"])
    fake = _fake_runtime(
        [remoter.RemoteExecutionError(_descriptor(first)), remoter.RemoteExecutionError(_descriptor(second)), "ok"]
    )
    remoter.Remoter.runSyncFunction(fake, "load", "threadpooltask", False, 5, None, load, "cfg")
    assert fake.calls[2][1] == {"_visited": ["a", "b"]}


def _run_async(fake, loc, *args, **kwargs):
    return asyncio.run(
        remoter.Remoter.runAsyncFunction(fake, "step", "threadpooltask", False, 5, loc, load, *args, **kwargs)
    )


def test_an_async_call_follows_a_moved_session(blocking_moves):
    # the move mark is used up by whichever call comes next; an async one must follow it too
    moved = remoter.SessionMoved("zenoh://xavier/xo-1", "tcp://10.0.0.1:30001")
    fake = _fake_runtime([remoter.RemoteExecutionError(_descriptor(moved)), "chunk"])
    assert _run_async(fake, "tcp://10.0.0.1:30001", "cfg") == "chunk"
    assert fake.moves == [("tcp://10.0.0.1:30001", "zenoh://xavier/xo-1")]
    assert [loc for loc, _ in fake.calls] == ["tcp://10.0.0.1:30001", "zenoh://xavier/xo-1"]
    assert fake.recorded == ["chunk"]  # objects it created can move later


def test_an_async_call_follows_redirects_with_the_same_limits():
    redirect = remoter.RemoteRedirect("tcp://10.0.0.2:30001", _visited=["10.0.0.1:30001"], _mine="server")
    fake = _fake_runtime([remoter.RemoteExecutionError(_descriptor(redirect)), "session"])
    assert _run_async(fake, None, "cfg", _mine="caller") == "session"
    assert fake.calls[1] == ("tcp://10.0.0.2:30001", {"_mine": "caller", "_visited": ["10.0.0.1:30001"]})

    loop = remoter.RemoteRedirect("tcp://10.0.0.2:30001")
    fake = _fake_runtime([remoter.RemoteExecutionError(_descriptor(loop))] * (remoter.MAX_REDIRECTS + 1))
    with pytest.raises(RuntimeError, match="redirected more than"):
        _run_async(fake, None, "cfg")
    fake = _fake_runtime([remoter.RemoteExecutionError(_descriptor(ValueError("boom")))])
    with pytest.raises(remoter.RemoteExecutionError, match="boom"):
        _run_async(fake, None, "cfg")
