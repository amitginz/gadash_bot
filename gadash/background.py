"""Run work after a webhook has been answered, keeping each sender's messages
in the order they arrived.

In memory on purpose: the app runs as one process (see Dockerfile), and a
second process would need a real queue. A message being processed when the
process is killed is lost.
"""
import logging
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor

_logger = logging.getLogger(__name__)


class OrderedByKey:
    """A small thread pool in which jobs sharing a key run one at a time, in
    submission order, while different keys run side by side."""

    def __init__(self, workers: int = 4):
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="background")
        self._lock = threading.Lock()
        self._waiting = {}  # key -> jobs not yet finished, the running one first

    def submit(self, key, job) -> None:
        with self._lock:
            if key in self._waiting:
                self._waiting[key].append(job)
                return
            self._waiting[key] = deque([job])
        self._pool.submit(self._drain, key)

    def _drain(self, key) -> None:
        while True:
            with self._lock:
                job = self._waiting[key][0]
            try:
                job()
            except Exception:
                _logger.exception("background job failed")
            with self._lock:
                self._waiting[key].popleft()
                if not self._waiting[key]:
                    del self._waiting[key]
                    return
