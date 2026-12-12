"""Persistent rotating file log for the whole app.

Why this exists
---------------
The UI LogPanel is in-memory only (capped, lost on exit) and the
infrastructure paths (schema conversion, index rebuild, startup
migration) used bare ``print()`` — which goes nowhere in a windowed
PyInstaller build. Support/diagnostics therefore had *no* durable trail.

Design
------
- One rotating file: ``<base_dir>/logs/app.log`` (5 MB × 10 backups,
  UTF-8) — cửa sổ ~55 MB đủ giữ lịch sử MỘT LƯỢT QUÉT NHIỀU NGÀY (sự cố
  12/2026: lượt 5 ngày × ~2 MB/ngày làm 3 backup × 2 MB quay mất gần hết
  dấu vết cần chẩn đoán). Falls back to ``%TEMP%/scanindex_logs`` when
  the portable folder is read-only.
- The handler is attached to the ``scanindex`` logger at INFO, so every
  ``logging.getLogger("scanindex.…")`` in the codebase lands in the file
  automatically (propagation is disabled there to avoid double-printing
  via third-party root handlers).
- :func:`write` is the escape hatch for code without a logger (the
  startup migration, UI signal mirrors). It echoes to stdout as well, so
  console launches keep their output.
- Session start ghi kèm VERSION — câu hỏi đầu tiên của mọi phiên chẩn
  đoán là "bản nào đang chạy".
- Faulthandler: crash native (access violation) in Python stack CỦA TẤT
  CẢ thread vào ``logs/faulthandler.log`` thay vì chết im lặng (riêng
  0xC0000409 fast-fail thì vẫn phải tra Windows Event Viewer / dump).
- Worker logs ``worker-<pid>.log`` được dọn tự động sau 14 ngày (máy quét
  thật tích lũy 3500+ file vì mỗi process OCR pool sinh một file).
- Lazy + failure-proof: setup never raises; when even the fallback dir
  fails, calls become no-ops.
"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

_LEVEL_MAP = {
    "info": logging.INFO,
    "success": logging.INFO,
    "warning": logging.WARNING,
    "warn": logging.WARNING,
    "err": logging.ERROR,
    "error": logging.ERROR,
    "debug": logging.DEBUG,
}

# Kích thước log chính: đủ cho lượt quét nhiều ngày (xem docstring).
_MAX_BYTES_MAIN = 5_000_000
_BACKUPS_MAIN = 10
# worker-*.log cũ hơn ngưỡng này bị dọn lúc app chính khởi động.
_WORKER_LOG_MAX_AGE_S = 14 * 86400

_logger: logging.Logger | None = None
_setup_tried = False
_faulthandler_done = False


def _target_dir() -> Path:
    """Logs next to the app (portable) — else the user's temp dir."""
    try:
        from scanindex.infra.paths import get_base_dir

        base = Path(get_base_dir()) / "logs"
        base.mkdir(parents=True, exist_ok=True)
        probe = base / ".write_probe"
        probe.touch(exist_ok=True)
        probe.unlink(missing_ok=True)
        return base
    except Exception:
        pass
    fallback = Path(tempfile.gettempdir()) / "scanindex_logs"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _prune_worker_logs(base: Path) -> None:
    """Dọn ``worker-<pid>.log`` quá cũ (chạy 1 lần trong setup() của app
    chính — mỗi process OCR pool sinh một file nên máy quét thật tích lũy
    hàng nghìn file chỉ sau vài ngày). Fail-safe: bỏ qua file đang khóa."""
    try:
        now = time.time()
        victims: list[Path] = []
        for p in base.glob("worker-*.log*"):
            try:
                if now - p.stat().st_mtime > _WORKER_LOG_MAX_AGE_S:
                    victims.append(p)
            except OSError:
                continue
        for p in victims:
            try:
                p.unlink()
            except OSError:
                pass
    except Exception:
        pass


def _enable_faulthandler(base: Path) -> None:
    """Bật faulthandler: crash native (access violation / SIGSEGV) in
    Python stack CỦA TẤT CẢ thread vào ``logs/faulthandler.log`` thay vì
    chết im lặng (sự cố 09/12 không để lại dấu vết Python nào). Giới hạn
    đã biết: 0xC0000409 là fast-fail (__fastfail) không qua handler tầng
    user — với crash đó vẫn phải tra Windows Event Viewer / WER dump."""
    global _faulthandler_done
    if _faulthandler_done:
        return
    _faulthandler_done = True
    try:
        import faulthandler

        fh = open(base / "faulthandler.log", "a", encoding="utf-8")
        faulthandler.enable(file=fh, all_threads=True)
    except Exception:
        pass


def setup(*, worker: bool = False) -> bool:
    """Attach the rotating file handler once. Idempotent; never raises."""
    global _logger, _setup_tried
    if _logger is not None:
        return True
    if _setup_tried:
        return False
    _setup_tried = True
    try:
        base = _target_dir()
        handler = RotatingFileHandler(
            base / (f"worker-{os.getpid()}.log" if worker else "app.log"),
            maxBytes=256_000 if worker else _MAX_BYTES_MAIN,
            backupCount=1 if worker else _BACKUPS_MAIN,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)-7s %(name)s | %(message)s"
        ))
        if worker:
            handler.setLevel(logging.WARNING)
        logger = logging.getLogger("scanindex")
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        # scanindex owns its handler; don't double-emit through the root
        # logger's console handlers (when a library configured them).
        logger.propagate = False
        _logger = logger
        if worker:
            logger.info("---- app log session start (pid=%s) ----", os.getpid())
        else:
            # Chỉ app chính: bật faulthandler + dọn worker log cũ; dòng
            # session start kèm VERSION (điều đầu cần biết khi chẩn đoán).
            try:
                from scanindex.infra.version import get_version
                version = get_version()
            except Exception:
                version = "?"
            logger.info(
                "---- app log session start (pid=%s, version=%s) ----",
                os.getpid(), version,
            )
            _enable_faulthandler(base)
            _prune_worker_logs(base)
        return True
    except Exception:
        _logger = None
        return False


def write(msg: str, level: str = "info") -> None:
    """File-log one message (also echoed to stdout when a console exists).

    Level accepts the UI LogPanel vocabulary ("err"/"success"/…). Safe to
    call before setup()/from any thread; failures degrade to no-ops.
    """
    lvl = _LEVEL_MAP.get(str(level).lower(), logging.INFO)
    if sys.stdout is not None:
        try:
            print(msg, flush=True)
        except Exception:
            pass
    if not setup():
        return
    try:
        assert _logger is not None
        _logger.log(lvl, str(msg))
    except Exception:
        pass


def log_path() -> Path | None:
    """Path of the active log file (for the Settings "open logs" affordance)."""
    if not setup():
        return None
    for handler in logging.getLogger("scanindex").handlers:
        if isinstance(handler, RotatingFileHandler):
            return Path(handler.baseFilename)
    return None
