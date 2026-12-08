"""Removing a class from the server must release the object, not park it in a local."""

from __future__ import annotations

import gc
import queue
import threading
import uuid
import weakref
from types import SimpleNamespace

from remoter import remoter


class Session:
    pass


def test_cleanup_thread_does_not_keep_the_last_removed_object_alive():
    obj = Session()
    classuid = uuid.uuid4()
    fake = SimpleNamespace(
        cleanupQueue=queue.Queue(),
        fnlock=threading.Lock(),
        remotedClasses={classuid: obj},
        runningTasks={},
    )
    fake._cleanupOne = lambda *job: remoter.Remoter._cleanupOne(fake, *job)
    remoter.remotedclassmetadata[obj] = {"k": "v"}
    ref = weakref.ref(obj)
    threading.Thread(target=remoter.Remoter.cleanupFunctions, args=(fake,), daemon=True).start()

    fake.cleanupQueue.put(("class", (classuid,)))
    del obj
    deadline = threading.Event()
    for _ in range(100):
        if not fake.remotedClasses and ref() is None:
            break
        deadline.wait(0.05)
        gc.collect()
    assert fake.remotedClasses == {}
    assert ref() is None, "the cleanup thread still references the removed object"
    assert not any(isinstance(key, Session) for key in remoter.remotedclassmetadata)


def test_unknown_class_ids_are_ignored():
    fake = SimpleNamespace(cleanupQueue=queue.Queue(), fnlock=threading.Lock(), remotedClasses={}, runningTasks={})
    remoter.Remoter._cleanupOne(fake, "class", (uuid.uuid4(),))
    assert fake.remotedClasses == {}


def test_function_cleanup_runs_the_callback_and_forgets_the_task():
    fnid = uuid.uuid4()
    seen = []
    fake = SimpleNamespace(
        cleanupQueue=queue.Queue(), fnlock=threading.Lock(), remotedClasses={}, runningTasks={fnid: 1}
    )
    remoter.Remoter._cleanupOne(fake, "fn", (fnid, lambda *a: seen.append(a), "result", None, {"key": "k"}))
    assert fake.runningTasks == {}
    assert seen == [(fnid, "result", None, {"key": "k"})]
