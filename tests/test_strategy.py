import numpy as np
import pandas as pd

from bot.backtest import run_backtest
from bot.strategy import evaluate_bar, prepare

PARAMS = dict(ema_fast=5, ema_slow=10, ema_trend=20, rsi_period=14, rsi_min=50, rsi_max=70,
              atr_period=14, atr_stop_mult=2.0, atr_tp_mult=3.0, trailing=True)
RISK = dict(risk_per_trade=0.01, max_open_positions=3, max_pair_allocation=0.4,
            daily_loss_limit=0.03, max_drawdown_limit=0.15, max_consecutive_errors=5)


def _synthetic(n=400, seed=1):
    rng = np.random.default_rng(seed)
    # asagi, sonra yukari trend: kesisim uretmesi icin
    drift = np.concatenate([np.full(n // 2, -0.3), np.full(n - n // 2, 0.4)])
    close = 100 + np.cumsum(drift + rng.normal(0, 1.0, n))
    close = np.maximum(close, 5)
    high = close + rng.uniform(0.2, 1.5, n)
    low = close - rng.uniform(0.2, 1.5, n)
    ts = pd.date_range("2025-01-01", periods=n, freq="1h", tz="UTC")
    return pd.DataFrame({"timestamp": ts, "open": close, "high": high, "low": low, "close": close, "volume": 1.0})


def test_prepare_produces_signals_and_no_warmup_signals():
    df = prepare(_synthetic(), PARAMS)
    assert {"buy_signal", "sell_signal", "atr", "rsi"} <= set(df.columns)
    assert not df["buy_signal"].iloc[:20].any()
    assert df["buy_signal"].sum() >= 1
    assert df["cross_down"].sum() >= 1


def test_evaluate_bar_respects_position_state():
    df = prepare(_synthetic(), PARAMS)
    buy_row = df[df["buy_signal"]].iloc[0]
    assert evaluate_bar(buy_row, in_position=False).action == "BUY"
    assert evaluate_bar(buy_row, in_position=True).action == "HOLD"
    sell_row = df[df["sell_signal"]].iloc[0]
    assert evaluate_bar(sell_row, in_position=True).action == "SELL"
    assert evaluate_bar(sell_row, in_position=False).action == "HOLD"


def test_backtest_runs_and_accounts_consistently():
    data = {"A/USDT": _synthetic(seed=1), "B/USDT": _synthetic(seed=2)}
    res = run_backtest(data, PARAMS, RISK, 1000.0, 0.001, 0.0005, "1h")
    assert len(res.equity) > 0
    assert len(res.trades) >= 1
    # islem PnL toplami = bitis - baslangic (tum pozisyonlar kapatildi)
    assert abs(sum(t.pnl for t in res.trades) - (res.final_equity - 1000.0)) < 1e-6
    assert 0 <= res.max_drawdown <= 1
    assert res.report("1h")
