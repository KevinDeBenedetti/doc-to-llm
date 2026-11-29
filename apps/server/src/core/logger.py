import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler

# An opt-in log file stays bounded: 10 MB per file, plus 3 rotated backups.
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024
LOG_FILE_BACKUPS = 3

# The id of the request being served, bound by RequestIdMiddleware.
request_id: ContextVar[str | None] = ContextVar("request_id", default=None)

# Attributes every LogRecord has: anything else came in through `extra`.
_RECORD_FIELDS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}


class RequestIdFilter(logging.Filter):
    """Stamp each record with the id of the request it was logged in."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id.get()
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts, level, logger, msg, request_id, extras.

    Extras are the `extra={...}` fields of the call (route, status, tokens…).
    Callers log sizes and counts, never document content or keys.
    """

    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": getattr(record, "request_id", None),
        }
        for key, value in vars(record).items():
            if key not in _RECORD_FIELDS and key not in line:
                line[key] = value
        if record.exc_info:
            line["exc"] = self.formatException(record.exc_info)
        return json.dumps(line, default=str, ensure_ascii=False)


def build_handlers(log_file: str | None = None) -> list[logging.Handler]:
    """Log JSON to stdout, and also to a rotating file when `log_file` is set."""
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        handlers.append(
            RotatingFileHandler(
                log_file,
                maxBytes=LOG_FILE_MAX_BYTES,
                backupCount=LOG_FILE_BACKUPS,
                encoding="utf-8",
            )
        )
    for handler in handlers:
        handler.setFormatter(JsonFormatter())
        handler.addFilter(RequestIdFilter())
    return handlers


def setup_logging(level: int = logging.INFO, log_file: str | None = None) -> None:
    logging.basicConfig(level=level, handlers=build_handlers(log_file))
    # Uvicorn configures its loggers before it imports the app: hand them to
    # the root's JSON handlers, so its lines are JSON too.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
