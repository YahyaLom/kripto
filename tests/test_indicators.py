import numpy as np
import pandas as pd

from bot.indicators import atr, ema, rsi


def test_ema_constant_series_equals_constant():
    s = pd.Series([5.0] * 50)
    assert np.allclose(ema(s, 10), 5.0)


def test_ema_tracks_trend_and_lags():
    s = pd.Series(np.arange(1, 101, dtype=float))
    e = ema(s, 10)
    assert e.iloc[-1] < s.iloc[-1]          # geride kalir
    assert e.iloc[-1] > e.iloc[-2]          # ama ayni yone gider


def test_rsi_bounds_and_extremes():
    up = pd.Series(np.arange(1, 40, dtype=float))
    down = pd.Series(np.arange(40, 1, -1, dtype=float))
    r_up, r_down = rsi(up, 14), rsi(down, 14)
    assert r_up.iloc[-1] == 100.0
    assert r_down.iloc[-1] < 1.0
    assert r_up.dropna().between(0, 100).all()


def test_rsi_known_value():
    # Klasik Wilder ornegi (14 periyot), ilk RSI ~70.53 civari
    closes = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08,
              45.89, 46.03, 45.61, 46.28, 46.28, 46.00, 46.03, 46.41, 46.22, 45.64]
    r = rsi(pd.Series(closes), 14)
    assert abs(r.iloc[14] - 70.46) < 1.0


def test_atr_positive_and_warmup_nan():
    n = 60
    close = pd.Series(100 + np.cumsum(np.random.default_rng(0).normal(0, 1, n)))
    high, low = close + 1.0, close - 1.0
    a = atr(high, low, close, 14)
    assert a.iloc[:13].isna().all()
    assert (a.dropna() > 0).all()
    assert a.iloc[-1] >= 2.0 - 1e-9        # TR en az high-low = 2
