import numpy as np
import pandas as pd

from bot.backtest import run_backtest
from bot.config import Profile, Settings, normalize_allocation

BASE = {
    "exchange": {"id": "binance", "quote": "USDT"},
    "timeframe": "1h",
    "strategy": dict(ema_fast=5, ema_slow=10, ema_trend=20, rsi_period=14, rsi_min=50, rsi_max=70,
                     atr_period=14, atr_stop_mult=2.0, atr_tp_mult=None, trailing=True),
    "risk": dict(risk_per_trade=0.01, max_open_positions=5, max_pair_allocation=0.4,
                 daily_loss_limit=0.03, max_drawdown_limit=0.15, max_consecutive_errors=5),
    "profiles": {
        "major": {"label": "Buyuk", "pairs": ["A/USDT"], "risk": {"max_open_positions": 1}},
        "alt": {"label": "Kucuk", "pairs": ["B/USDT", "C/USDT"], "strategy": {"atr_stop_mult": 5.0}, "risk": {"risk_per_trade": 0.005}},
    },
    "allocation": {"major": 80, "alt": 20},
    "backtest": {"initial_capital": 1000, "fee": 0.001, "slippage": 0.0005, "history_days": 10},
    "paper": {"initial_capital": 1000, "fee": 0.001, "slippage": 0.0005},
    "loop": {"poll_seconds": 1, "candles_needed": 30},
}


def _synthetic(n=400, seed=1):
    rng = np.random.default_rng(seed)
    drift = np.concatenate([np.full(n // 2, -0.3), np.full(n - n // 2, 0.4)])
    close = np.maximum(100 + np.cumsum(drift + rng.normal(0, 1.0, n)), 5)
    ts = pd.date_range("2025-01-01", periods=n, freq="1h", tz="UTC")
    return pd.DataFrame({"timestamp": ts, "open": close, "high": close + rng.uniform(0.2, 1.5, n),
                         "low": close - rng.uniform(0.2, 1.5, n), "close": close, "volume": 1.0})


def test_settings_resolve_profiles_and_allocation():
    s = Settings(BASE)
    assert s.pairs == ["A/USDT", "B/USDT", "C/USDT"]
    assert s.allocation == {"major": 0.8, "alt": 0.2}
    assert s.strategy_for("B/USDT")["atr_stop_mult"] == 5.0
    assert s.strategy_for("A/USDT")["atr_stop_mult"] == 2.0
    assert s.risk_for("B/USDT")["risk_per_trade"] == 0.005
    assert s.risk_for("A/USDT")["max_open_positions"] == 1
    s.restrict_pairs(["B/USDT"])
    assert s.pairs == ["B/USDT"]


def test_normalize_allocation():
    assert normalize_allocation({"major": 100, "alt": 0}, ["major", "alt"]) == {"major": 1.0, "alt": 0.0}
    assert normalize_allocation({}, ["major", "alt"]) == {"major": 0.5, "alt": 0.5}
    assert normalize_allocation({"major": 3, "alt": 1}, ["major", "alt"]) == {"major": 0.75, "alt": 0.25}


def test_backtest_respects_zero_allocation_and_budget():
    s = Settings(BASE)
    data = {"A/USDT": _synthetic(seed=1), "B/USDT": _synthetic(seed=2), "C/USDT": _synthetic(seed=3)}
    bt = s.backtest
    # kucuk coinlere %0 -> onlardan hic islem olmamali
    r = run_backtest(data, s.strategy, s.risk, 1000, bt["fee"], bt["slippage"], "1h",
                     profiles=s.profiles, allocation={"major": 1.0, "alt": 0.0})
    assert r.trades and all(t.profile == "major" for t in r.trades)
    # %0 buyuk -> sadece kucukler
    r2 = run_backtest(data, s.strategy, s.risk, 1000, bt["fee"], bt["slippage"], "1h",
                      profiles=s.profiles, allocation={"major": 0.0, "alt": 1.0})
    assert r2.trades and all(t.profile == "alt" for t in r2.trades)
    # 80/20: kucuk coin islemlerinin tutari butceyi (200) asmamali
    r3 = run_backtest(data, s.strategy, s.risk, 1000, bt["fee"], bt["slippage"], "1h",
                      profiles=s.profiles, allocation={"major": 0.8, "alt": 0.2})
    for t in r3.trades:
        if t.profile == "alt":
            assert t.qty * t.entry_price <= 0.2 * max(1000, r3.equity.max()) * 1.01
    assert {p["profile"] for p in r3.profile_summary()} == {"major", "alt"}
    assert abs(sum(t.pnl for t in r3.trades) - (r3.final_equity - 1000.0)) < 1e-6
