from __future__ import annotations

import json
import queue
import threading
from datetime import datetime
from typing import Any


class EventBroker:
    """Thread-safe in-process SSE event broadcaster for real-time Desktop & iOS sync."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[str]] = set()
        self._version = 0

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=64)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_type: str, message: str = "", scope: str = "all", extra: dict[str, Any] | None = None) -> int:
        with self._lock:
            self._version += 1
            version = self._version
            subscribers = list(self._subscribers)

        payload: dict[str, Any] = {
            "type": event_type,
            "scope": scope,
            "message": message,
            "version": version,
            "at": datetime.now().strftime("%H:%M:%S"),
        }
        if extra:
            payload.update(extra)

        encoded = f"event: update\ndata: {json.dumps(payload)}\n\n"
        stale: list[queue.Queue[str]] = []
        for q in subscribers:
            try:
                q.put_nowait(encoded)
            except queue.Full:
                # Drop oldest message or unsubscribe sluggish client.
                stale.append(q)
        if stale:
            with self._lock:
                for q in stale:
                    self._subscribers.discard(q)
        return version


broker = EventBroker()


def publish_event(event_type: str, message: str = "", scope: str = "all", extra: dict[str, Any] | None = None) -> int:
    return broker.publish(event_type=event_type, message=message, scope=scope, extra=extra)
