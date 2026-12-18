"""
Структурированное логирование + context-vars для request_id и device_hash.

Почему contextvars: request_id нужен из любой точки (роутер, сервис, клиент,
error handler). Таскать параметром через все слои — ад; глобал нельзя, т.к.
asyncio-tasks работают конкурентно. ContextVar — stdlib-примитив, который
автоматически копируется в каждую asyncio-таску, значит запросы не шарят
состояние между собой.

Почему свой JsonFormatter, а не python-json-logger: stdlib logging.Formatter
даёт всё, что нужно, в 40 строках; дополнительная зависимость не стоит того,
а на собесе понятно, что ты владеешь API.
"""

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Literal

# ContextVar'ы живут на модуле — импортятся из middleware (set) и JsonFormatter
# (read). Default=None важен: если код запустился вне HTTP-контекста (миграции,
# worker, тест), мы не падаем — просто не пишем поле.
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
device_hash_var: ContextVar[str | None] = ContextVar("device_hash", default=None)

# Атрибуты, которые LogRecord добавляет сам. Нужны, чтобы при копировании
# extra={} в JSON-payload не вытащить служебку (имя функции, lineno и т.п.).
_RESERVED_LOG_RECORD_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "message",
        "module",
        "msecs",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)


class JsonFormatter(logging.Formatter):
    """
    Выдаёт одну JSON-строку на запись. Базовые поля: timestamp (UTC ISO-8601
    с суффиксом Z), level, logger, message, request_id (если задан в
    ContextVar). Всё, переданное через extra={...}, попадает в JSON как
    top-level поля — device_hash, method, path, status, duration_ms,
    upstream_request_id и т.д.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        request_id = request_id_var.get()
        if request_id:
            payload["request_id"] = request_id

        # Любые extra={...} попадают сюда как атрибуты record. Фильтруем
        # служебку LogRecord и всё, что начинается с _, чтобы не утекли
        # приватные поля чужих либ.
        for key, value in record.__dict__.items():
            if key not in _RESERVED_LOG_RECORD_ATTRS and not key.startswith("_"):
                payload[key] = value

        # Стектрейс от logger.error(..., exc_info=...) или logger.exception().
        # Без этого 5xx летят в лог без трейса — отлаживать невозможно.
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str, ensure_ascii=False)


class ConsoleFormatter(logging.Formatter):
    """
    Человекочитаемый формат для локальной разработки. Цвет по уровню, короткий
    префикс request_id (первые 8 символов — достаточно для глазного matching'а),
    extras — в конце строки.
    """

    _COLORS = {
        "DEBUG": "\033[36m",  # cyan
        "INFO": "\033[32m",  # green
        "WARNING": "\033[33m",  # yellow
        "ERROR": "\033[31m",  # red
        "CRITICAL": "\033[35m",  # magenta
    }
    _RESET = "\033[0m"

    def format(self, record: logging.LogRecord) -> str:
        color = self._COLORS.get(record.levelname, "")
        request_id = request_id_var.get()
        rid_tag = f" [{request_id[:8]}]" if request_id else ""

        base = (
            f"{color}{record.levelname:<8}{self._RESET}"
            f"{rid_tag} {record.name}: {record.getMessage()}"
        )

        extras = {
            k: v
            for k, v in record.__dict__.items()
            if k not in _RESERVED_LOG_RECORD_ATTRS and not k.startswith("_")
        }
        if extras:
            base += f" {extras}"

        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)

        return base


def configure_logging(log_format: Literal["json", "console"], log_level: str) -> None:
    """
    Настраивает root logger. Вызывается из lifespan (один раз при старте
    приложения), чтобы наши настройки лежали ПОВЕРХ uvicorn'овских — иначе
    uvicorn.run() перезатирает root logger своим dictConfig при старте.

    После вызова:
    - все логи (наши + uvicorn.error) идут через выбранный форматтер в stdout;
    - uvicorn.access отключён (чтобы не дублировать access-лог нашего
      middleware);
    - sqlalchemy.engine приглушён до WARNING (при DEBUG root — поднимаем до
      INFO, чтобы видно было SQL).
    """
    level = log_level.upper()

    formatter: logging.Formatter = JsonFormatter() if log_format == "json" else ConsoleFormatter()

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    # Сносим всё, что uvicorn или кто-то ещё навесил на root, и ставим один
    # свой handler — чтобы гарантированно одна строка на одно событие.
    root.handlers = [handler]
    root.setLevel(level)

    # uvicorn.access пишет свою строку "GET /... 200" в своём формате. Наш
    # RequestContextMiddleware делает то же самое, но с request_id и extras.
    # Оставить оба — каждый запрос в логах дважды.
    uvicorn_access = logging.getLogger("uvicorn.access")
    uvicorn_access.handlers = []
    uvicorn_access.propagate = False

    # uvicorn.error ловит lifecycle-события (startup, shutdown) и исключения,
    # которые долетели до uvicorn. Хотим их в своём формате — убираем свои
    # handlers и даём propagate до root.
    uvicorn_error = logging.getLogger("uvicorn.error")
    uvicorn_error.handlers = []
    uvicorn_error.propagate = True

    # SQLAlchemy при INFO логирует КАЖДЫЙ SQL — в проде это terabytes/day
    # мусора. При DEBUG оператор явно просит "покажи всё" — тогда поднимаем
    # engine до INFO, чтобы SQL было видно. На WARNING engine молчит.
    sa_engine_level = "INFO" if level == "DEBUG" else "WARNING"
    logging.getLogger("sqlalchemy.engine").setLevel(sa_engine_level)
