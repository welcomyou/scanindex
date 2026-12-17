"""Giới hạn tốc độ các thao tác chuẩn bị quét chạm vào nhiều file.

Một số bước chuẩn bị của lượt "quét tiếp" chạm vào MỌI file của kho trong
thời gian ngắn: đối chiếu trạng thái đĩa của từng file đã quét, nâng cấp
lịch sử quét. Chạy hết tốc lực làm đĩa vào việc dồn dập và dễ khiến phần
mềm bị chặn đột ngột trên một số máy, nên người dùng có thể bật giới hạn
nhịp (số file mỗi giây). Mặc định TẮT — giữ nguyên tốc độ hiện tại.

Cấu hình: mục ``[RateLimit]`` trong settings.ini (tab Cài đặt), hoặc biến
môi trường ``SCANINDEX_RATE_LIMIT`` / ``SCANINDEX_SCAN_STAT_RATE`` /
``SCANINDEX_HISTORY_BUMP_RATE`` khi đo đạc/xử sự cố.
"""
from __future__ import annotations

import configparser
import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

ENV_ENABLED = "SCANINDEX_RATE_LIMIT"
ENV_SCAN_STAT_RATE = "SCANINDEX_SCAN_STAT_RATE"
ENV_HISTORY_BUMP_RATE = "SCANINDEX_HISTORY_BUMP_RATE"

SECTION = "RateLimit"
KEY_ENABLED = "Enabled"
KEY_SCAN_STAT_RATE = "ScanStatRate"
KEY_HISTORY_BUMP_RATE = "HistoryBumpRate"

DEFAULT_SCAN_STAT_RATE = 2000
DEFAULT_HISTORY_BUMP_RATE = 1000
MIN_RATE = 1
MAX_RATE = 50000

_lock = threading.Lock()
_configured: tuple[bool, int, int] | None = None
_env_seen: tuple[str | None, str | None, str | None] | None = None
_resolved: tuple[bool, int, int] | None = None


def clamp_rate(value, default: int) -> int:
    """Ép về số nguyên trong khoảng ``MIN_RATE..MAX_RATE``; lỗi → ``default``."""
    try:
        rate = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(MIN_RATE, min(MAX_RATE, rate))


def _env() -> tuple[str | None, str | None, str | None]:
    return (
        os.environ.get(ENV_ENABLED),
        os.environ.get(ENV_SCAN_STAT_RATE),
        os.environ.get(ENV_HISTORY_BUMP_RATE),
    )


def _read_ini() -> tuple[bool | None, int | None, int | None]:
    """Đọc ``[RateLimit]``; ``(None, None, None)`` nghĩa là không có mục này."""
    try:
        from scanindex.infra.data_versioning import get_active_settings_path
        path = get_active_settings_path()
        if not os.path.isfile(path):
            return None, None, None
        parser = configparser.ConfigParser()
        if not parser.read(path, encoding="utf-8") or SECTION not in parser:
            return None, None, None
        enabled = parser.getboolean(SECTION, KEY_ENABLED, fallback=None)
        raw_stat = parser.get(SECTION, KEY_SCAN_STAT_RATE, fallback=None)
        raw_bump = parser.get(SECTION, KEY_HISTORY_BUMP_RATE, fallback=None)
        stat_rate = (
            None if raw_stat is None or not raw_stat.strip()
            else clamp_rate(raw_stat, DEFAULT_SCAN_STAT_RATE)
        )
        bump_rate = (
            None if raw_bump is None or not raw_bump.strip()
            else clamp_rate(raw_bump, DEFAULT_HISTORY_BUMP_RATE)
        )
        return enabled, stat_rate, bump_rate
    except Exception:
        return None, None, None


def settings() -> tuple[bool, int, int]:
    """``(bật, rate dò file, rate nâng cấp lịch sử)`` đang hiệu lực.

    Thứ tự ưu tiên: biến môi trường > ``configure()`` > settings.ini > mặc
    định (mặc định tắt — chạy full tốc).
    """
    global _env_seen, _resolved
    env = _env()
    with _lock:
        if env != _env_seen:
            _env_seen = env
            _resolved = None
        if _resolved is not None:
            return _resolved
    ini_enabled, ini_stat, ini_bump = _read_ini()
    enabled = bool(ini_enabled)
    stat_rate = (
        DEFAULT_SCAN_STAT_RATE if ini_stat is None else ini_stat
    )
    bump_rate = (
        DEFAULT_HISTORY_BUMP_RATE if ini_bump is None else ini_bump
    )
    if _configured is not None:
        enabled, stat_rate, bump_rate = _configured
    if env[0] is not None and env[0].strip():
        enabled = env[0].strip().lower() not in {"0", "false", "off", "no"}
    if env[1] is not None and env[1].strip():
        stat_rate = clamp_rate(env[1], DEFAULT_SCAN_STAT_RATE)
    if env[2] is not None and env[2].strip():
        bump_rate = clamp_rate(env[2], DEFAULT_HISTORY_BUMP_RATE)
    resolved = (enabled, stat_rate, bump_rate)
    with _lock:
        _resolved = resolved
    return resolved


def configure(enabled: bool, scan_stat_rate: int, history_bump_rate: int) -> None:
    """Đặt cấu hình từ UI — MainWindow gọi sau khi load/lưu settings."""
    global _configured, _resolved
    with _lock:
        _configured = (
            bool(enabled),
            clamp_rate(scan_stat_rate, DEFAULT_SCAN_STAT_RATE),
            clamp_rate(history_bump_rate, DEFAULT_HISTORY_BUMP_RATE),
        )
        _resolved = None


# ── nhịp đọc trạng thái ───────────────────────────────────────────────

class _Bucket:
    """Token bucket dùng chung toàn tiến trình cho MỘT loại thao tác.

    Trần burst tỷ lệ rate (``rate // 10``, sàn 20, trần bằng rate): burst cố
    định 20 token cộng với độ phân giải timer Windows (~15,6 ms) hãm mọi
    rate ≥ ~1200 về ~1.150 file/s; burst theo rate giữ throughput sát mức
    đặt. Với rate nhỏ, burst không vượt chính rate (rate=1 → burst 1)."""

    def __init__(self):
        self._mutex = threading.Lock()
        self._cond = threading.Condition(self._mutex)
        self._tokens = 0.0
        self._refilled_at: float | None = None

    def acquire(self, rate: int) -> None:
        # Trần burst 20 (như slow_delete) chỉ đủ cho rate nhỏ: với rate lớn,
        # sau khi cạn burst mọi lượt đều ngủ ~15,6 ms (độ phân giải timer
        # Windows) → thực tế dừng ở ~1.150 file/s bất kể rate. Burst tỷ lệ
        # rate//10 (sàn 20, trần bằng rate) để throughput sát rate đặt:
        # đo thực tế 20/200/1000/2000 → 20/199/1015/1998 file/s.
        limit = float(min(rate, max(20, rate // 10)))
        with self._cond:
            while True:
                now = time.monotonic()
                if self._refilled_at is None:
                    self._tokens = limit
                else:
                    self._tokens = min(
                        limit, self._tokens + (now - self._refilled_at) * rate
                    )
                self._refilled_at = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                self._cond.wait((1.0 - self._tokens) / rate)


_scan_stat_bucket = _Bucket()
_history_bump_bucket = _Bucket()


def wait_scan_stat() -> None:
    """Chờ đến lượt đọc trạng thái MỘT file (đối chiếu khi quét tiếp)."""
    enabled, stat_rate, _ = settings()
    if enabled:
        _scan_stat_bucket.acquire(stat_rate)


def wait_history_bump() -> None:
    """Chờ đến lượt nâng cấp lịch sử của MỘT file."""
    enabled, _, bump_rate = settings()
    if enabled:
        _history_bump_bucket.acquire(bump_rate)
