"""Structured lifecycle logs and bounded DEBUG capture."""
import contextvars
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import time
from contextlib import contextmanager

from .settings import DATA

context = contextvars.ContextVar("telemetry_context", default={})
service = os.getenv("XIAOBAI_SERVICE", "xiaobai")
log = logging.getLogger("xiaobai.events")
diagnostic = logging.getLogger("xiaobai.diagnostic")
LIMIT = 65536
SECRET_FIELDS = re.compile(r"authorization|cookie|password|secret|credential|signature|api.?key|token|access.?key",
                           re.I)
SENSITIVE_TEXT = re.compile(
    r"(?i)((?:bearer\s+)[\w.+/~=-]+|(?:sk|ghp|github_pat|xox[baprs])[-_][A-Za-z0-9._-]{8,}"
    r"|(?:mysql|postgres(?:ql)?|redis)://\S+|https?://[^\s\"'<>?]+\?[^\s\"'<>]+"
    r'''|(?:password|secret|api[_-]?key|authorization|cookie|token|credential|access[_-]?key|(?:x-amz-)?signature)["']?\s*[:=]\s*(?:"(?:\\[\s\S]|[^"\\])*(?:"|$)|'(?:\\[\s\S]|[^'\\])*(?:'|$)|[^\s,;]+))'''
)


def scrub(value):
    if isinstance(value, dict):
        return {str(k): "[REDACTED]" if SECRET_FIELDS.search(str(k)) else scrub(v)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return ["[REDACTED]" if i and isinstance(value[i-1], str) and re.fullmatch(
            r"--(?:api-key|password|token|authorization|secret)", value[i-1], re.I) else scrub(item)
                for i, item in enumerate(value)]
    if isinstance(value, str):
        return SENSITIVE_TEXT.sub("[REDACTED]", value)
    return value


def packed(value):
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def configure():
    if log.handlers:
        return
    level = getattr(logging, os.getenv("XIAOBAI_LOG_LEVEL", "INFO").upper(), logging.INFO)
    writer = logging.StreamHandler()
    writer.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(writer)
    log.propagate = False
    log.setLevel(level)
    diagnostic.setLevel(logging.DEBUG)
    diagnostic.propagate = False
    if level != logging.DEBUG:
        return
    if os.getenv("XIAOBAI_DIAGNOSTIC_STDERR") == "1":
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        diagnostic.addHandler(handler)
        return
    root = DATA / "diagnostics"
    try:
        root.mkdir(mode=0o700, exist_ok=True)
        if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
            raise OSError("Invalid diagnostic directory permissions")
        for path in root.glob("*.jsonl*"):
            if path.is_file() and not path.is_symlink() and time.time() - path.stat().st_mtime > 86400:
                path.unlink(missing_ok=True)
        handler = RotatingFileHandler(root / f"{service}-{os.getpid()}.jsonl",
                                      maxBytes=4 * 1024**2, backupCount=2, encoding="utf-8", delay=True)
        handler.setFormatter(logging.Formatter("%(message)s"))
        diagnostic.addHandler(handler)
    except OSError:
        event("diagnostic.setup_failed", level=logging.WARNING)


@contextmanager
def bind(**fields):
    token = context.set({**context.get(), **{k: v for k, v in fields.items() if v is not None}})
    try:
        yield
    finally:
        context.reset(token)


def trace_id():
    return context.get().get("trace_id")


def event(name, *, level=logging.INFO, **fields):
    configure()
    log.log(level, packed({"ts": time.time(), "service": service, "pid": os.getpid(),
                           "event": name, **context.get(), **fields}))


def capture(name, direction, value, *, fields=None):
    configure()
    if not diagnostic.handlers:
        return
    text = packed(scrub(value))
    raw = text.encode()
    data = text if len(raw) <= LIMIT else raw[:LIMIT].decode(errors="ignore")
    diagnostic.debug(packed({"ts": time.time(), "service": service, "event": name,
                             "direction": direction, **context.get(), **(fields or {}),
                             "body": data, "bytes": len(raw), "truncated": len(raw) > LIMIT}))


def debug_enabled():
    configure()
    return bool(diagnostic.handlers)


class Body:
    def __init__(self):
        self.raw = bytearray()
        self.sha = hashlib.sha256()
        self.size = 0

    def add(self, chunk):
        self.size += len(chunk)
        self.sha.update(chunk)
        self.raw.extend(chunk[:max(0, LIMIT - len(self.raw))])

    def sample(self, media_type):
        info = {"content_type": media_type, "bytes": self.size, "sha256": self.sha.hexdigest()}
        if media_type.split(";", 1)[0] in {"application/json", "application/problem+json"}:
            if self.size <= LIMIT and self.raw:
                try:
                    return {**info, "payload": json.loads(self.raw)}
                except (ValueError, UnicodeError):
                    pass
            return {**info, "truncated_or_invalid_json": True}
        if media_type.split(";", 1)[0] in {"text/event-stream", "text/plain"} and self.raw:
            fragment = self.raw.decode(errors="replace")
            if media_type.startswith("text/event-stream"):
                events = []
                for line in fragment.splitlines():
                    if line.startswith("data:"):
                        try:
                            events.append(json.loads(line[5:]))
                        except ValueError:
                            continue
                return {**info, "events": events, "truncated": self.size > LIMIT}
            return {**info, "text": fragment, "truncated": self.size > LIMIT}
        return info
