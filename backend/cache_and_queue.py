"""
Workstream 2: Thread-safe TTL Cache, Async Event Write Queue, and Reliability Helpers.

Keeps /v1/score read-light by:
1. Caching buyer history lookups (TTL=60s, invalidated on /v1/outcome)
2. Caching idempotent order scores (TTL=300s)
3. Offloading trust_scores + orders DB writes to a batched background writer
4. Providing a deterministic fallback score when the ML model is unavailable
"""

from collections import OrderedDict
import queue
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple


class TTLCache:
    """Thread-safe bounded LRU+TTL cache with hit/miss/invalidation telemetry."""

    def __init__(self, name: str, ttl_seconds: float = 60.0, maxsize: int = 10000):
        self.name = name
        self.ttl_seconds = float(ttl_seconds)
        self.maxsize = int(maxsize)
        self._lock = threading.RLock()
        self._data: OrderedDict[Any, Tuple[float, Any]] = OrderedDict()
        self.hits = 0
        self.misses = 0
        self.invalidations = 0

    def get(self, key: Any) -> Optional[Any]:
        now = time.monotonic()
        with self._lock:
            item = self._data.get(key)
            if item is None:
                self.misses += 1
                return None
            expires_at, val = item
            if now >= expires_at:
                del self._data[key]
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return val

    def set(self, key: Any, value: Any) -> None:
        expires_at = time.monotonic() + self.ttl_seconds
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            self._data[key] = (expires_at, value)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def invalidate(self, key: Any) -> bool:
        with self._lock:
            if key in self._data:
                del self._data[key]
                self.invalidations += 1
                return True
            return False

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            total = self.hits + self.misses
            return {
                "name": self.name,
                "size": len(self._data),
                "ttl_seconds": self.ttl_seconds,
                "hits": self.hits,
                "misses": self.misses,
                "hit_rate": round(self.hits / total, 4) if total > 0 else 0.0,
                "invalidations": self.invalidations,
            }


class AsyncScoreWriter:
    """Background batched writer that decouples DB persistence from /v1/score latency."""

    def __init__(self, write_batch_fn: Callable[[list], None], max_queue_size: int = 20000, batch_size: int = 100):
        self._write_batch_fn = write_batch_fn
        self._queue: queue.Queue = queue.Queue(maxsize=max_queue_size)
        self._batch_size = batch_size
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.enqueued = 0
        self.written = 0
        self.failed = 0
        self.dropped = 0

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._run, name="truvak-async-writer", daemon=True)
            self._thread.start()

    def enqueue(self, item: Dict[str, Any]) -> bool:
        self.start()
        try:
            self._queue.put_nowait(item)
            self.enqueued += 1
            return True
        except queue.Full:
            self.dropped += 1
            return False

    def _run(self) -> None:
        while not self._stop_event.is_set() or not self._queue.empty():
            batch = []
            try:
                first = self._queue.get(timeout=0.1)
                batch.append(first)
                while len(batch) < self._batch_size:
                    try:
                        batch.append(self._queue.get_nowait())
                    except queue.Empty:
                        break
            except queue.Empty:
                continue

            try:
                self._write_batch_fn(batch)
                self.written += len(batch)
            except Exception:
                self.failed += len(batch)
            finally:
                for _ in batch:
                    self._queue.task_done()

    def flush(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.01)
        return self._queue.empty()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def stats(self) -> Dict[str, Any]:
        return {
            "queue_depth": self._queue.qsize(),
            "enqueued": self.enqueued,
            "written": self.written,
            "failed": self.failed,
            "dropped": self.dropped,
        }


def fallback_heuristic_prob(*, is_cod: int, pin_tier: int, order_value: float, is_festive_season: int) -> float:
    """Safe deterministic fallback RTO probability when ML inference is unavailable."""
    prob = 0.05
    if is_cod:
        prob += 0.14
    if pin_tier == 3:
        prob += 0.08
    elif pin_tier == 2:
        prob += 0.03
    if order_value > 2500:
        prob += 0.05
    if is_festive_season:
        prob += 0.03
    return float(min(max(prob, 0.01), 0.95))


def retry_with_backoff(fn: Callable[[], Any], max_retries: int = 3, base_delay: float = 0.05) -> Any:
    """Execute `fn` with exponential backoff on transient failures."""
    last_exc = None
    for attempt in range(max_retries):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt < max_retries - 1:
                time.sleep(base_delay * (2 ** attempt))
    raise last_exc
