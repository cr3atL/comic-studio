"""Local diagnostics for source runs and windowed portable builds."""

import atexit
import faulthandler
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
import threading


LOGGER = logging.getLogger("comicstudio")
_CRASH_FILE = None
_LOG_DIR = None

_SECRET = re.compile(
    r"""(?i)(\b(?:authorization|api[ _-]?key|access[ _-]?token|token|cookie|password)\b["']?\s*[:=]\s*)"""
    r"""(?:Bearer\s+)?(?:"[^"]*"|'[^']*'|[^\s,;&}]+)"""
)
_URL = re.compile(r"https?://[^\s<>\"']+")


class _SafeFormatter(logging.Formatter):
    def format(self, record):
        text = super().format(record)
        text = _URL.sub(lambda match: re.sub(
            r"(://)[^/?#]*@", r"\1[redacted]@",
            re.split(r"[?#]", match.group(), maxsplit=1)[0]
        ), text)
        return _SECRET.sub(r"\1[redacted]", text)


def initialize(app_dir, debug=False):
    global _LOG_DIR, _CRASH_FILE
    if _LOG_DIR is not None:
        return _LOG_DIR
    _LOG_DIR = Path(app_dir) / "data" / "logs"
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        _LOG_DIR / "comicstudio.log", maxBytes=2 * 1024 * 1024,
        backupCount=3, encoding="utf-8",
    )
    handler.setFormatter(_SafeFormatter(
        "%(asctime)s %(levelname)s [%(process)d/%(threadName)s] %(name)s %(message)s"
    ))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.DEBUG if debug else logging.INFO)
    LOGGER.propagate = False

    def handle_exception(exc_type, exc_value, traceback):
        LOGGER.critical("Unhandled exception", exc_info=(exc_type, exc_value, traceback))
        if sys.stderr is not None:
            sys.__excepthook__(exc_type, exc_value, traceback)

    def handle_thread_exception(args):
        handle_exception(args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = handle_exception
    threading.excepthook = handle_thread_exception
    _CRASH_FILE = (_LOG_DIR / "crash.log").open("ab", buffering=0)
    faulthandler.enable(_CRASH_FILE, all_threads=True)
    atexit.register(_close_crash_file)
    LOGGER.info("Application starting; mode=%s debug=%s Python=%s",
                "portable" if getattr(sys, "frozen", False) else "source",
                debug, sys.version.split()[0])
    return _LOG_DIR


def _close_crash_file():
    if _CRASH_FILE is not None:
        faulthandler.disable()
        _CRASH_FILE.close()


def open_log_folder():
    os.startfile(str(_LOG_DIR))


def qt_message(kind, context, message):
    severity = {
        "QtDebugMsg": logging.DEBUG, "QtInfoMsg": logging.DEBUG,
        "QtWarningMsg": logging.WARNING, "QtCriticalMsg": logging.ERROR,
        "QtFatalMsg": logging.CRITICAL,
    }
    # Chromium's JavaScript console can contain private page contents.
    if context.category != "js":
        LOGGER.log(severity.get(kind.name, logging.WARNING),
                   "Qt [%s] %s", context.category, message)
