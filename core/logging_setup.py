"""Structured operational events with a bounded cache for recurring failures."""

import json
import logging
from datetime import UTC, datetime
from threading import Lock


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps({
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
            **getattr(record, "event_fields", {}),
        }, ensure_ascii=False, default=str)


class DeduplicatingErrorFilter(logging.Filter):
    def __init__(self):
        super().__init__()
        self._errors: dict[object, str] = {}
        self._states: dict[object, str] = {}
        self._lock = Lock()

    def clear(self, key=None) -> None:
        with self._lock:
            if key is None:
                self._errors.clear()
                self._states.clear()
            else:
                self._errors.pop(key, None)
                self._states.pop(key, None)

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.INFO:
            return False
        event = record.getMessage()
        if event == "action_failed":
            return True
        fields = getattr(record, "event_fields", {})
        if event == "state_transition":
            key = fields.get("component", record.name)
            value = fields.get("state")
            cache = self._states
        elif record.levelno >= logging.ERROR:
            key = getattr(record, "error_key", fields.get("error_key", (record.name, event)))
            value = json.dumps([event, fields], sort_keys=True, default=str)
            cache = self._errors
        else:
            return True
        with self._lock:
            if key in cache and cache[key] == value:
                return False
            if key not in cache and len(cache) >= 128:
                cache.pop(next(iter(cache)))
            cache[key] = value
        return True


class QuietPollingAccessFilter(logging.Filter):
    """Suppress high-frequency 200/204 polling access logs while keeping failures."""

    _PATHS = (
        "/health",
        "/api/v1/bridge/heartbeat",
        "/api/v1/outbox/pending",
        "/api/v1/console/events",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if any(p in msg for p in self._PATHS) and (" 200" in msg or " 204" in msg or '" 200' in msg or '" 204' in msg):
            return False
        return True


def setup_logging() -> None:
    logger = logging.getLogger("core")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    for handler in logger.handlers:
        if not any(isinstance(item, DeduplicatingErrorFilter) for item in handler.filters):
            handler.addFilter(DeduplicatingErrorFilter())
    logger.setLevel(logging.INFO)
    logger.propagate = False
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, QuietPollingAccessFilter) for item in access.filters):
        access.addFilter(QuietPollingAccessFilter())
    for h in access.handlers:
        if not any(isinstance(item, QuietPollingAccessFilter) for item in h.filters):
            h.addFilter(QuietPollingAccessFilter())


class EventLogger:
    def __init__(self, name: str):
        self.logger = logging.getLogger(name)
        self._errors: dict[str, str] = {}
        self._states: dict[str, str] = {}
        self._lock = Lock()

    def transition(self, key: str, state: str, **fields) -> None:
        with self._lock:
            if self._states.get(key) == state:
                return
            previous = self._states.get(key)
            self._states[key] = state
        self.logger.info("state_transition", extra={
            "event_fields": {**fields, "component": key, "previous": previous, "state": state}
        })

    def error_once(self, action: str, reason: str) -> None:
        with self._lock:
            if self._errors.get(action) == reason:
                return
            if action not in self._errors and len(self._errors) >= 128:
                self._errors.pop(next(iter(self._errors)))
            self._errors[action] = reason
        self.action_failure(action, reason)

    def recovered(self, action: str) -> None:
        with self._lock:
            previous = self._errors.pop(action, None)
        if previous is not None:
            self.logger.info("action_recovered", extra={"event_fields": {"action": action}})

    def action_failure(self, action: str, reason: str) -> None:
        self.logger.error("action_failed", extra={"event_fields": {"action": action, "reason": reason}})
