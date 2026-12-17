"""Giới hạn nhịp kiểm tra file khi quét tiếp: bucket, cấu hình, env override."""
from __future__ import annotations

import os
import sys
import time

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from scanindex.infra import rate_limit as rl  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_state(tmp_path, monkeypatch):
    """Mỗi test bắt đầu sạch: xóa env, cấu hình, state bucket, và CÔ LẬP
    settings.ini thật của máy (không được để test phụ thuộc file người dùng —
    bật tính năng trong app là test mặc định gãy)."""
    for name in (rl.ENV_ENABLED, rl.ENV_SCAN_STAT_RATE, rl.ENV_HISTORY_BUMP_RATE):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        "scanindex.infra.data_versioning.get_active_settings_path",
        lambda: str(tmp_path / "settings.ini"),
    )
    rl._configured = None
    rl._resolved = None
    for bucket in (rl._scan_stat_bucket, rl._history_bump_bucket):
        with bucket._cond:
            bucket._tokens = 0.0
            bucket._refilled_at = None
    yield
    rl._configured = None
    rl._resolved = None


def _fresh_bucket(bucket) -> None:
    with bucket._cond:
        bucket._tokens = 0.0
        bucket._refilled_at = None


# ── cấu hình ──────────────────────────────────────────────────────────

def test_default_off_full_speed():
    enabled, stat_rate, bump_rate = rl.settings()
    assert enabled is False
    assert stat_rate == rl.DEFAULT_SCAN_STAT_RATE
    assert bump_rate == rl.DEFAULT_HISTORY_BUMP_RATE


def test_clamp_rate_bounds():
    assert rl.clamp_rate("abc", 7) == 7
    assert rl.clamp_rate("", 7) == 7
    assert rl.clamp_rate(None, 7) == 7
    assert rl.clamp_rate("0", 7) == rl.MIN_RATE
    assert rl.clamp_rate("-5", 7) == rl.MIN_RATE
    assert rl.clamp_rate("999999", 7) == rl.MAX_RATE
    assert rl.clamp_rate(" 123 ", 7) == 123


def test_configure_enables_and_clamps():
    rl.configure(True, 0, 10**9)
    enabled, stat_rate, bump_rate = rl.settings()
    assert enabled is True
    assert stat_rate == rl.MIN_RATE
    assert bump_rate == rl.MAX_RATE


def test_env_overrides_configure(monkeypatch):
    rl.configure(True, 100, 100)
    monkeypatch.setenv(rl.ENV_ENABLED, "0")
    monkeypatch.setenv(rl.ENV_SCAN_STAT_RATE, "5000")
    monkeypatch.setenv(rl.ENV_HISTORY_BUMP_RATE, "junk")
    enabled, stat_rate, bump_rate = rl.settings()
    assert enabled is False            # env tắt đè configure
    assert stat_rate == 5000           # env hợp lệ đè configure
    assert bump_rate == rl.DEFAULT_HISTORY_BUMP_RATE  # env lỗi → mặc định


def test_env_off_words(monkeypatch):
    for word in ("false", "off", "no", "0"):
        monkeypatch.setenv(rl.ENV_ENABLED, word)
        assert rl.settings()[0] is False
    monkeypatch.setenv(rl.ENV_ENABLED, "1")
    assert rl.settings()[0] is True


# ── nhịp ──────────────────────────────────────────────────────────────

def test_wait_noop_when_disabled(monkeypatch):
    monkeypatch.setenv(rl.ENV_ENABLED, "0")
    _fresh_bucket(rl._scan_stat_bucket)

    t0 = time.perf_counter()
    for _ in range(100):
        rl.wait_scan_stat()

    assert time.perf_counter() - t0 < 0.5
    with rl._scan_stat_bucket._cond:
        assert rl._scan_stat_bucket._tokens == 0.0  # không tiêu token nào


def test_bucket_allows_initial_burst_then_paces(monkeypatch):
    monkeypatch.setenv(rl.ENV_ENABLED, "1")
    monkeypatch.setenv(rl.ENV_SCAN_STAT_RATE, "20")
    _fresh_bucket(rl._scan_stat_bucket)

    # Trần burst 20 lượt đầu chạy liền không chờ.
    t0 = time.perf_counter()
    for _ in range(20):
        rl.wait_scan_stat()
    assert time.perf_counter() - t0 < 0.5

    # Lượt 21 phải chờ refill — rate 20/giây → chờ gần đủ 1 token (~50ms).
    t1 = time.perf_counter()
    rl.wait_scan_stat()
    assert 0.02 <= time.perf_counter() - t1 < 1.0


def test_history_bump_uses_own_bucket(monkeypatch):
    monkeypatch.setenv(rl.ENV_ENABLED, "1")
    monkeypatch.setenv(rl.ENV_SCAN_STAT_RATE, "1")   # rất chậm
    monkeypatch.setenv(rl.ENV_HISTORY_BUMP_RATE, "5000")
    _fresh_bucket(rl._scan_stat_bucket)
    _fresh_bucket(rl._history_bump_bucket)

    # Bucket dò file bị xả cạn rồi chờ; bucket nâng cấp vẫn full tốc.
    rl.wait_scan_stat()
    t0 = time.perf_counter()
    for _ in range(50):
        rl.wait_history_bump()
    assert time.perf_counter() - t0 < 0.5


def test_configure_reevaluated_after_change(monkeypatch):
    rl.configure(False, 2000, 1000)
    assert rl.settings()[0] is False
    rl.configure(True, 3000, 2000)
    enabled, stat_rate, bump_rate = rl.settings()
    assert (enabled, stat_rate, bump_rate) == (True, 3000, 2000)


def test_burst_scales_with_rate(monkeypatch):
    """Trần burst phải tỷ lệ rate: burst cố định 20 token + độ phân giải
    timer Windows (~15,6 ms) hãm mọi rate ≥ ~1200 về ~1.150 file/s. Với
    rate 50000, burst 5000 → 1000 lượt đầu chạy liền không ngủ."""
    monkeypatch.setenv(rl.ENV_ENABLED, "1")
    monkeypatch.setenv(rl.ENV_SCAN_STAT_RATE, "50000")
    _fresh_bucket(rl._scan_stat_bucket)

    t0 = time.perf_counter()
    for _ in range(1000):
        rl.wait_scan_stat()
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.4  # burst cố định 20 thì cần ~0,85s


def test_burst_small_rate_keeps_min(monkeypatch):
    """Rate nhỏ không được burst vượt chính nó: rate=1 → burst 1 (lượt 2
    phải chờ, không được đi 20 lượt liền)."""
    monkeypatch.setenv(rl.ENV_ENABLED, "1")
    monkeypatch.setenv(rl.ENV_SCAN_STAT_RATE, "1")
    _fresh_bucket(rl._scan_stat_bucket)

    rl.wait_scan_stat()  # burst 1: lượt đầu đi ngay
    t0 = time.perf_counter()
    rl.wait_scan_stat()
    assert time.perf_counter() - t0 >= 0.5  # phải chờ ~1 giây refill
