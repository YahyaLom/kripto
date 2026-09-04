"""Gecmis mum verisi: cekme, CSV onbellek, artimli guncelleme."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from bot.config import DATA_DIR, ensure_dirs
from bot.exchange import Exchange

log = logging.getLogger("bot.data")
COLS = ["timestamp", "open", "high", "low", "close", "volume"]


def cache_path(symbol: str, timeframe: str) -> Path:
    return DATA_DIR / f"{symbol.replace('/', '-')}_{timeframe}.csv"


def _to_df(rows: list) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=COLS)
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    return df


def _to_ms(ts: pd.Series) -> pd.Series:
    """UTC zaman sutununu epoch milisaniyeye cevirir."""
    ts = pd.to_datetime(ts, utc=True)
    return (ts - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(milliseconds=1)


def _drop_open_candle(df: pd.DataFrame, tf_ms: int) -> pd.DataFrame:
    """Henuz kapanmamis son mumu atar."""
    now_ms = int(time.time() * 1000)
    return df[_to_ms(df["timestamp"]) + tf_ms <= now_ms].reset_index(drop=True)


def fetch_range(ex: Exchange, symbol: str, timeframe: str, since_ms: int, until_ms: int | None = None) -> pd.DataFrame:
    """since_ms'den bugune kadar tum mumlari sayfa sayfa ceker."""
    until_ms = until_ms or int(time.time() * 1000)
    tf_ms = ex.timeframe_ms(timeframe)
    all_rows: list = []
    cursor = since_ms
    while cursor < until_ms:
        rows = ex.fetch_ohlcv(symbol, timeframe, since=cursor, limit=1000)
        if not rows:
            break
        all_rows.extend(rows)
        last = rows[-1][0]
        if last <= cursor:
            break
        cursor = last + tf_ms
        if len(rows) < 1000:
            break
    if not all_rows:
        return pd.DataFrame(columns=COLS)
    df = _to_df(all_rows).drop_duplicates("timestamp").sort_values("timestamp")
    return df.reset_index(drop=True)


def load_history(ex: Exchange, symbol: str, timeframe: str, days: int, use_cache: bool = True) -> pd.DataFrame:
    """
    Onbellekten okur, eksik kismi borsadan tamamlar, onbellegi gunceller.
    Son (henuz kapanmamis) mum atilir.
    """
    ensure_dirs()
    path = cache_path(symbol, timeframe)
    start_ms = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp() * 1000)

    cached = pd.DataFrame(columns=COLS)
    if use_cache and path.exists():
        cached = pd.read_csv(path, parse_dates=["timestamp"])
        cached["timestamp"] = pd.to_datetime(cached["timestamp"], utc=True)

    tf_ms = ex.timeframe_ms(timeframe)
    if len(cached):
        first = int(cached["timestamp"].iloc[0].timestamp() * 1000)
        since = int(cached["timestamp"].iloc[-1].timestamp() * 1000)
        if first > start_ms + 2 * tf_ms:
            # onbellek istenen tarihten sonra basliyor -> eski kismi da lazim, bastan indir
            log.info("%s %s: onbellek %s'den basliyor, daha eski veri gerekiyor, yeniden indiriliyor", symbol, timeframe, cached["timestamp"].iloc[0].date())
            since = start_ms
            cached = cached.iloc[0:0]
        elif since > start_ms:
            log.info("%s %s: onbellekte %d mum, %s sonrasi guncelleniyor", symbol, timeframe, len(cached), cached["timestamp"].iloc[-1])
        else:
            since = start_ms
            cached = cached.iloc[0:0]
    else:
        since = start_ms
        log.info("%s %s: %d gunluk veri indiriliyor...", symbol, timeframe, days)

    fresh = fetch_range(ex, symbol, timeframe, since)
    parts = [p for p in (cached, fresh) if len(p)]
    if not parts:
        raise RuntimeError(f"{symbol} {timeframe}: hic veri alinamadi")
    df = pd.concat(parts, ignore_index=True)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = df[c].astype(float)
    df = df.drop_duplicates("timestamp", keep="last").sort_values("timestamp").reset_index(drop=True)

    # Son mum kapanmamis olabilir -> at
    df = _drop_open_candle(df, ex.timeframe_ms(timeframe))

    df.to_csv(path, index=False)  # onbellek: elimizdeki tum gecmis (kisa sorgular onu kucultmesin)
    df = df[df["timestamp"] >= pd.Timestamp(start_ms, unit="ms", tz="UTC")].reset_index(drop=True)
    log.info("%s %s: toplam %d mum (%s -> %s)", symbol, timeframe, len(df), df["timestamp"].iloc[0], df["timestamp"].iloc[-1])
    return df


def fetch_recent(ex: Exchange, symbol: str, timeframe: str, limit: int) -> pd.DataFrame:
    """Canli dongu icin son N mum. Son (acik) mum dahil DEGIL."""
    rows = ex.fetch_ohlcv(symbol, timeframe, limit=limit + 1)
    return _drop_open_candle(_to_df(rows), ex.timeframe_ms(timeframe))
