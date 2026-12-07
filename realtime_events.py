import asyncio
import threading
import time
from typing import Dict, Optional, Set, Tuple

_lock = threading.Lock()
_state_version: int = 1
_last_event: Dict[str, object] = {
    "version": 1,
    "event": "init",
    "exam_id": None,
    "timestamp": time.time(),
}
_subscribers: Set[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()


def _enqueue_latest(queue: asyncio.Queue, payload: Dict[str, object]) -> None:
    try:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        queue.put_nowait(payload)
    except Exception:
        pass


def notify_exam_state_changed(event_type: str, exam_id: Optional[int] = None) -> Dict[str, object]:
    """
    Siarkan perubahan status sesi ujian (mulai/hentikan sesi, ubah status, buka kunci, token)
    secara real-time ke seluruh klien mobile & web yang terhubung ke SSE tanpa menyentuh DB.
    Aman dipanggil dari endpoint FastAPI sync (threadpool) maupun async.
    """
    global _state_version, _last_event
    with _lock:
        _state_version += 1
        payload: Dict[str, object] = {
            "version": _state_version,
            "event": event_type,
            "exam_id": exam_id,
            "timestamp": round(time.time(), 3),
        }
        _last_event = payload
        targets = list(_subscribers)

    for loop, queue in targets:
        try:
            if not loop.is_closed():
                loop.call_soon_threadsafe(_enqueue_latest, queue, payload)
        except Exception:
            pass

    return payload


def get_state_version() -> Dict[str, object]:
    """Baca versi state terbaru langsung dari RAM (0 query database)."""
    with _lock:
        return {
            "version": _state_version,
            "last_event": dict(_last_event),
        }


def subscribe() -> Tuple[asyncio.AbstractEventLoop, asyncio.Queue]:
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue(maxsize=16)
    with _lock:
        _subscribers.add((loop, queue))
    return loop, queue


def unsubscribe(loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
    with _lock:
        _subscribers.discard((loop, queue))
