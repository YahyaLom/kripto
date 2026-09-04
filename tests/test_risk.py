from datetime import datetime, timezone

import pytest

from bot.risk import Position, RiskGuard, check_exit, initial_stops, position_size, update_trailing_stop


def _pos(entry=100.0, stop=95.0, tp=110.0, qty=1.0):
    return Position("BTC/USDT", qty, entry, stop, tp, entry, datetime.now(timezone.utc))


def test_initial_stops():
    stop, tp = initial_stops(100.0, 2.0, 2.0, 3.0)
    assert stop == 96.0 and tp == 106.0
    _, no_tp = initial_stops(100.0, 2.0, 2.0, None)
    assert no_tp == float("inf")
    assert check_exit(Position("X", 1, 100, 94, no_tp, 100, datetime.now(timezone.utc)), 95, 10_000) is None
    with pytest.raises(ValueError):
        initial_stops(100.0, 0.0, 2.0, 3.0)


def test_position_size_risk_based():
    # 1000 sermaye, %1 risk = 10 USDT; stop mesafesi 5 -> 2 adet
    qty = position_size(1000, 1000, 100, 95, 0.01, 0.40)
    assert abs(qty - 2.0) < 1e-9


def test_position_size_capped_by_allocation_and_cash():
    # risk 1000*0.01/1 = 10 adet ama %40 pay -> 4 adet
    assert abs(position_size(1000, 1000, 100, 99, 0.01, 0.40) - 4.0) < 1e-9
    # nakit 100 -> en fazla ~0.995 adet
    assert position_size(1000, 100, 100, 99, 0.01, 0.40) < 1.0
    assert position_size(1000, 1000, 100, 100, 0.01, 0.40) == 0.0


def test_trailing_stop_only_moves_up():
    p = _pos()
    update_trailing_stop(p, 104.0, 2.0, 2.0)   # 104-4=100 > 95 -> yukari
    assert p.stop == 100.0
    update_trailing_stop(p, 101.0, 2.0, 2.0)   # yeni zirve degil
    assert p.stop == 100.0
    update_trailing_stop(p, 105.0, 5.0, 2.0)   # 105-10=95 < 100 -> degismez
    assert p.stop == 100.0 and p.highest == 105.0


def test_check_exit_stop_before_tp():
    p = _pos()
    assert check_exit(p, 96.0, 105.0) is None
    assert check_exit(p, 94.0, 105.0) == ("STOP", 95.0)
    assert check_exit(p, 96.0, 111.0) == ("TAKE_PROFIT", 110.0)
    assert check_exit(p, 90.0, 120.0)[0] == "STOP"


def test_riskguard_daily_and_drawdown():
    g = RiskGuard(0.03, 0.15, 5, peak_equity=1000, day_start_equity=1000)
    assert g.can_open_new(980)[0] is True
    assert g.can_open_new(969)[0] is False      # -3.1%
    assert g.check_halt(900) is False
    assert g.check_halt(840) is True             # -16%
    assert g.halted


def test_riskguard_errors_and_day_roll():
    g = RiskGuard(0.03, 0.15, 3, peak_equity=1000, day_start_equity=1000, day="2026-01-01")
    g.record_error(); g.record_error()
    g.record_success()
    assert g.consecutive_errors == 0 and not g.halted
    for _ in range(3):
        g.record_error()
    assert g.halted
    g2 = RiskGuard(0.03, 0.15, 3, peak_equity=1000, day_start_equity=1000, day="2026-01-01")
    assert g2.roll_day(950, "2026-01-02") is True
    assert g2.day_start_equity == 950
