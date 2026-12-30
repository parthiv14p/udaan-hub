from __future__ import annotations

import json
import queue
import threading
from typing import Any

from .db import format_ist_display, get_setting, now_ist, now_ist_iso, register_audit_listener


def format_admin_alert(entry: dict[str, Any]) -> dict[str, Any]:
    """Convert an audit_logs entry into a structured Admin-only notification."""
    actor = str(entry.get("actor") or "system").strip()
    action = str(entry.get("action") or "Activity").strip()
    target = str(entry.get("target") or "").strip()
    details = str(entry.get("details") or "").strip()
    al = action.lower()

    is_warn = False
    category = "Registrations"
    url = "/activity"
    title = f"Admin Alert · {action}"

    if "new visitor" in al:
        category = "Team"
        title = f"New Visitor Joined: @{actor}"
        url = "/account"
    elif "signed in" in al:
        category = "Team"
        title = f"BoD Sign-In: @{actor}"
        url = "/activity"
    elif any(k in al for k in ("wrong password", "unauthorized", "disabled", "rate-limited")):
        category = "Team"
        is_warn = True
        title = f"Security Alert: {action}"
        url = "/activity"
    elif "new form registration" in al or "added registration" in al:
        category = "Registrations"
        title = "New Registration!"
        url = "/registrations"
    elif "sponsorship" in al:
        category = "Sponsorships"
        title = f"Sponsorship: {action}"
        url = "/sponsorships"
    elif "expense" in al or "budget" in al:
        category = "Expenses"
        title = f"Expense: {action}"
        url = "/expenses"
    elif any(k in al for k in ("payment", "ocr", "unclaimed", "confirmation", "approved")):
        category = "Payments"
        title = f"Payment: {action}"
        url = "/payments"
    elif any(k in al for k in ("bod", "team", "phone", "password", "backup", "url", "upi", "slab", "profile")):
        category = "Team"
        title = action
        url = "/activity"
    elif "sync" in al:
        category = "Sync"
        title = action
        url = "/google-sync"

    body_parts = [f"By {actor}" if "signed in" not in al and actor.lower() not in title.lower() else ""]
    if target:
        body_parts.append(target)
    if details:
        body_parts.append(details)
    body = " · ".join(p for p in body_parts if p)[:220] or action

    return {
        "id": int(entry.get("id") or 0),
        "title": title[:80],
        "body": body,
        "message": f"{title}: {body}" if body and body != title else title,
        "actor": actor,
        "action": action,
        "target": target,
        "details": details,
        "category": category,
        "url": url,
        "is_warn": is_warn,
        "created_at": str(entry.get("created_at") or now_ist_iso()),
        "created_at_display": format_ist_display(entry.get("created_at") or now_ist_iso()),
    }


class EventBroker:
    """Thread-safe in-process SSE event broadcaster for real-time Desktop & iOS sync."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[queue.Queue[str], str] = {}
        self._version = 0
        self._desktop_notifier: Any = None

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def set_desktop_notifier(self, fn: Any) -> None:
        with self._lock:
            self._desktop_notifier = fn

    def notify_desktop(self, title: str, body: str, is_warn: bool = False) -> None:
        with self._lock:
            fn = self._desktop_notifier
        if fn is None:
            return
        try:
            fn(title, body, is_warn=is_warn)
        except Exception:
            pass

    def subscribe(self, role: str = "viewer") -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=64)
        clean_role = str(role or "viewer").strip().lower()
        with self._lock:
            self._subscribers[q] = clean_role
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._subscribers.pop(q, None)

    def publish(self, event_type: str, message: str = "", scope: str = "all", extra: dict[str, Any] | None = None) -> int:
        with self._lock:
            self._version += 1
            version = self._version
            subscribers = list(self._subscribers.items())

        payload: dict[str, Any] = {
            "type": event_type,
            "scope": scope,
            "message": message,
            "version": version,
            "at": now_ist().strftime("%H:%M:%S"),
        }
        if extra:
            payload.update(extra)

        encoded = f"event: update\ndata: {json.dumps(payload)}\n\n"
        stale: list[queue.Queue[str]] = []
        for q, sub_role in subscribers:
            if scope == "admin" and sub_role != "admin":
                continue
            try:
                q.put_nowait(encoded)
            except queue.Full:
                stale.append(q)
        if stale:
            with self._lock:
                for q in stale:
                    self._subscribers.pop(q, None)
        return version


broker = EventBroker()


def send_external_push_alert(title: str, body: str, click_url: str = "", is_warn: bool = False) -> bool:
    """Deliver background push notification to Admin's iPhone/Desktop via configured ntfy topic."""
    import os

    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("UDAAN_DISABLE_EXTERNAL_PUSH") == "1":
        return False
    topic = get_setting("admin_notify_topic", "").strip()
    if not topic:
        return False
    base = (get_setting("admin_notify_server", "").strip() or "https://ntfy.sh").rstrip("/")
    endpoint = topic if re_is_http(topic) else f"{base}/{topic.lstrip('/')}"
    headers = {
        "Title": title[:120],
        "Priority": "high" if is_warn or "registration" in title.lower() or "sign-in" in title.lower() else "default",
        "Tags": "rotating_light" if is_warn else "bell",
    }
    if click_url and click_url.startswith("http"):
        headers["Click"] = click_url
    try:
        import requests

        resp = requests.post(endpoint, data=body.encode("utf-8"), headers=headers, timeout=4)
        return resp.ok
    except Exception:
        return False


def re_is_http(val: str) -> bool:
    low = val.lower()
    return low.startswith("https://") or low.startswith("http://")


def _on_audit_recorded(entry: dict[str, Any]) -> None:
    import sys

    alert = format_admin_alert(entry)
    broker.publish(
        "admin_alert",
        alert["message"],
        scope="admin",
        extra={
            "alert": alert,
            "audit_id": alert["id"],
            "title": alert["title"],
            "body": alert["body"],
            "url": alert["url"],
            "is_warn": alert["is_warn"],
        },
    )
    broker.notify_desktop(alert["title"], alert["body"], is_warn=alert["is_warn"])
    if "unittest" not in sys.modules and get_setting("admin_notify_topic", "").strip():
        pub_base = get_setting("public_base_url", "").strip().rstrip("/")
        full_click = f"{pub_base}{alert['url']}" if pub_base else ""
        threading.Thread(
            target=send_external_push_alert,
            args=(alert["title"], alert["body"], full_click, alert["is_warn"]),
            daemon=True,
        ).start()


register_audit_listener(_on_audit_recorded)


def publish_event(event_type: str, message: str = "", scope: str = "all", extra: dict[str, Any] | None = None) -> int:
    return broker.publish(event_type=event_type, message=message, scope=scope, extra=extra)
