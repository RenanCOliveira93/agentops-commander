from __future__ import annotations

import os
import threading
import uuid

import pytest

from agentops_commander.persistence.locks import LockNotAcquired, RedisRunLock

URL = os.environ.get("AGENTOPS_TEST_REDIS_URL")
pytestmark = [pytest.mark.redis, pytest.mark.skipif(not URL, reason="AGENTOPS_TEST_REDIS_URL not set")]


def test_redis_lock_is_exclusive_and_released():
    lock = RedisRunLock(URL or "")
    thread_id = f"t-{uuid.uuid4().hex}"
    inside, done = threading.Event(), threading.Event()

    def hold():
        with lock.hold(thread_id):
            inside.set()
            done.wait(2)

    th = threading.Thread(target=hold)
    th.start()
    inside.wait(2)
    with pytest.raises(LockNotAcquired), lock.hold(thread_id, wait_s=0.1):
        pass
    done.set()
    th.join()
    with lock.hold(thread_id, wait_s=0.5):
        pass
