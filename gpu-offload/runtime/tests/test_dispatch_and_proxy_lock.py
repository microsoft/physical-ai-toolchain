"""Placements waiting in the dispatch hook, and calls racing a move's proxy rewrite."""

from __future__ import annotations

import threading
import time
from functools import partial
from types import SimpleNamespace

import pytest

from remoter import remoter


def _fake_server():
    fake = SimpleNamespace(pool=None, dispatchPool=None, poolLock=threading.Lock())
    fake.createDispatchPool = partial(remoter.Remoter.createDispatchPool, fake)
    return fake


def test_waiting_placements_do_not_take_the_shared_workers(monkeypatch):
    # every call on a placement front may wait minutes for a server; 20 of them at once
    # must all be waiting together, and the pool other calls use must stay free
    monkeypatch.delenv(remoter.DISPATCH_WORKERS_ENV, raising=False)
    waiting = threading.Semaphore(0)
    release = threading.Event()

    def hook(key, conn):
        waiting.release()
        release.wait(10)
        raise remoter.RemoteRedirect("tcp://10.0.0.2:30001")

    monkeypatch.setattr(remoter, "dispatch_hook", hook)
    fake = _fake_server()
    answers = []
    for index in range(20):
        remoter.Remoter.dispatch(
            fake, index, {"key": "m//load_policy"}, lambda fnid, result, error, args: answers.append(error), {}
        )
    for _ in range(20):
        assert waiting.acquire(timeout=5), "a placement waited for a worker"
    assert fake.pool is None  # the shared pool was never used
    release.set()
    deadline = time.monotonic() + 5
    while len(answers) < 20 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(answers) == 20 and all(isinstance(error, remoter.RemoteRedirect) for error in answers)
    fake.dispatchPool.shutdown()


def test_the_dispatch_pool_size_is_configurable(monkeypatch):
    monkeypatch.setenv(remoter.DISPATCH_WORKERS_ENV, "0")
    with pytest.raises(ValueError, match=remoter.DISPATCH_WORKERS_ENV):
        _fake_server().createDispatchPool()
    monkeypatch.setenv(remoter.DISPATCH_WORKERS_ENV, "3")
    pool = _fake_server().createDispatchPool()
    assert pool._max_workers == 3
    pool.shutdown()


def test_a_move_never_rewrites_a_proxy_a_call_is_reading():
    lock = remoter._ProxyLock()
    proxy = SimpleNamespace(uuid="old-id", loc="old-server")
    torn = []
    stop = threading.Event()

    def caller():
        while not stop.is_set():
            with lock.reading():
                pair = (proxy.uuid, proxy.loc)
                time.sleep(0)  # let a writer try to slip in between the reads
                if (proxy.uuid, proxy.loc) != pair or pair not in {("old-id", "old-server"), ("new-id", "new-server")}:
                    torn.append(pair)

    threads = [threading.Thread(target=caller) for _ in range(4)]
    for thread in threads:
        thread.start()
    for step in range(200):
        new = ("new-id", "new-server") if step % 2 == 0 else ("old-id", "old-server")
        with lock.writing():
            proxy.uuid = new[0]
            time.sleep(0)
            proxy.loc = new[1]
    stop.set()
    for thread in threads:
        thread.join(5)
    assert torn == []


def test_a_waiting_move_holds_off_new_calls_but_a_call_may_nest():
    lock = remoter._ProxyLock()
    order = []

    def move():
        with lock.writing():
            order.append("move")
            time.sleep(0.05)

    def late_call():
        with lock.reading():
            order.append("call")

    writer, reader = threading.Thread(target=move), threading.Thread(target=late_call)
    with lock.reading():
        with lock.reading():  # a direct call making a remote call of its own does not wait
            pass
        writer.start()
        time.sleep(0.1)  # the move now waits for this call
        reader.start()
        time.sleep(0.1)
        assert order == []  # the late call waits behind the move, not alongside this call
    writer.join(2)
    reader.join(2)
    assert order == ["move", "call"]


def test_a_thread_reading_proxies_cannot_rewrite_them():
    lock = remoter._ProxyLock()
    with pytest.raises(RuntimeError), lock.reading(), lock.writing():
        pass
    with lock.writing():  # and the failed attempt left nothing held
        pass
