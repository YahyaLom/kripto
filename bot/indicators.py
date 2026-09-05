"""Teknik gostergeler (pandas ile, harici kutuphane yok)."""

from __future__ import annotations

import numpy as np
import pandas as pd


def ema(series: pd.Series, period: int) -> pd.Series:
    """Ustel hareketli ortalama."""
    return series.ewm(span=period, adjust=False).mean()


def wilder_smooth(series: pd.Series, period: int) -> pd.Series:
    """
    Wilder duzlestirmesi: ilk deger basit ortalama (SMA) ile tohumlanir,
    sonrasi avg = (prev * (n-1) + x) / n. Standart RSI/ATR tanimi budur.
    """
    vals = series.to_numpy(dtype=float)
    out = np.full(len(vals), np.nan)
    valid = np.flatnonzero(~np.isnan(vals))
    if len(valid) < period:
        return pd.Series(out, index=series.index)
    f = int(valid[0])
    seed_end = f + period                      # [f, seed_end) tohum penceresi
    seed = float(np.mean(vals[f:seed_end]))
    rest = vals[seed_end:]
    seq = pd.Series(np.concatenate([[seed], rest]))
    sm = seq.ewm(alpha=1.0 / period, adjust=False).mean().to_numpy()
    out[seed_end - 1:] = sm
    return pd.Series(out, index=series.index)


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder RSI (0-100)."""
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = wilder_smooth(gain, period)
    avg_loss = wilder_smooth(loss, period)
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    out = 100.0 - (100.0 / (1.0 + rs))
    # avg_loss == 0 ise piyasa sadece yukselmis -> RSI 100
    out = out.where(avg_loss != 0.0, 100.0)
    out[avg_gain.isna()] = np.nan
    return out


def atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Ortalama gercek aralik (Wilder)."""
    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    return wilder_smooth(tr, period)


def adx(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Ortalama yon endeksi (Wilder). Dusuk ADX (<20-25) = yon yok / testere, yuksek = trend."""
    up = high.diff()
    down = -low.diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    prev_close = close.shift(1)
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    atr_w = wilder_smooth(tr, period)
    plus_di = 100.0 * wilder_smooth(plus_dm, period) / atr_w
    minus_di = 100.0 * wilder_smooth(minus_dm, period) / atr_w
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    return wilder_smooth(dx, period)


def choppiness(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Choppiness Index (0-100). >61.8 testere, <38.2 guclu trend."""
    prev_close = close.shift(1)
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    tr_sum = tr.rolling(period).sum()
    rng = high.rolling(period).max() - low.rolling(period).min()
    return 100.0 * np.log10(tr_sum / rng.replace(0.0, np.nan)) / np.log10(period)


def bollinger(close: pd.Series, period: int = 20, k: float = 2.0) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Bollinger bantlari: (alt, orta, ust)."""
    mid = close.rolling(period).mean()
    sd = close.rolling(period).std(ddof=0)
    return mid - k * sd, mid, mid + k * sd


def add_indicators(df: pd.DataFrame, params: dict) -> pd.DataFrame:
    """OHLCV dataframe'ine strateji gostergelerini ekler (kopya doner)."""
    out = df.copy()
    out["ema_fast"] = ema(out["close"], params["ema_fast"])
    out["ema_slow"] = ema(out["close"], params["ema_slow"])
    out["ema_trend"] = ema(out["close"], params["ema_trend"])
    out["rsi"] = rsi(out["close"], params["rsi_period"])
    out["atr"] = atr(out["high"], out["low"], out["close"], params["atr_period"])
    if params.get("regime_mode"):
        n = int(params.get("regime_period", 14))
        out["adx"] = adx(out["high"], out["low"], out["close"], n)
        out["chop"] = choppiness(out["high"], out["low"], out["close"], n)
    if params.get("range_mr"):
        out["bb_low"], out["bb_mid"], out["bb_up"] = bollinger(out["close"], int(params.get("bb_period", 20)), float(params.get("bb_k", 2.0)))
    return out
