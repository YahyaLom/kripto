"""Trend takip stratejisi. Giris ve cikis mekanizmasi parametre ile secilir.

entry_mode:
  cross    - EMA hizli, EMA yavas'i o mumda yukari keser (+ RSI ve EMA trend filtresi)   [klasik]
  state    - kesisim sart degil: hizli > yavas, fiyat > trend, RSI uygun oldugu surece girilebilir
             (stop yedikten sonra trend suruyorsa yeniden girer; reentry_cooldown_bars kadar bekler)
  donchian - fiyat son N mumun en yuksegini asarsa gir (Turtle / kanal kirilimi), trend filtresi ile
exit_mode (pozisyon stop'unu nasil yonetir, risk.update_stop icinde):
  atr_trail - stop = zirve - k x ATR                                  [klasik]
  pct_trail - kar %activate'i gecince stop = zirve x (1 - trail_pct) ("%15 kazaninca kar koru")
  ema       - iz suren stop yok; ilk ATR stop + sinyal cikisi (fiyat EMA yavas altina kapanirsa)
Sinyal cikisi: donchian modunda son M mumun en dusugu altina kapanis; diger modlarda EMA asagi kesisim
(exit_mode=ema ise EMA yavas altina kapanis).
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from bot.indicators import add_indicators


@dataclass
class Signal:
    action: str          # "BUY" | "SELL" | "HOLD"
    reason: str = ""
    price: float = 0.0
    atr: float = 0.0


def prepare(df: pd.DataFrame, params: dict) -> pd.DataFrame:
    """Gostergeleri ve giris/cikis bayraklarini hesaplar."""
    out = add_indicators(df, params)
    fast, slow, close = out["ema_fast"], out["ema_slow"], out["close"]
    prev_fast, prev_slow = fast.shift(1), slow.shift(1)

    out["cross_up"] = (fast > slow) & (prev_fast <= prev_slow)
    out["cross_down"] = (fast < slow) & (prev_fast >= prev_slow)

    rsi_ok = (out["rsi"] >= params["rsi_min"]) & (out["rsi"] <= params["rsi_max"])
    trend_ok = close > out["ema_trend"]
    entry_mode = params.get("entry_mode", "cross")
    exit_mode = params.get("exit_mode", "atr_trail")

    if entry_mode == "cross":
        out["buy_signal"] = out["cross_up"] & rsi_ok & trend_ok
    elif entry_mode == "state":
        out["buy_signal"] = (fast > slow) & rsi_ok & trend_ok
    elif entry_mode == "donchian":
        n = int(params.get("donchian_entry", 55))
        out["don_high"] = out["high"].rolling(n).max().shift(1)
        out["buy_signal"] = (close > out["don_high"]) & trend_ok
    else:
        raise ValueError(f"bilinmeyen entry_mode: {entry_mode}")

    if entry_mode == "donchian":
        m = int(params.get("donchian_exit", 20))
        out["don_low"] = out["low"].rolling(m).min().shift(1)
        out["sell_signal"] = close < out["don_low"]
    elif exit_mode == "ema":
        out["sell_signal"] = close < slow
    else:
        out["sell_signal"] = out["cross_down"]

    if not params.get("signal_exit", True):
        out["sell_signal"] = False   # sadece stop ile cikis

    # --- rejim tespiti: testere (yon yok) mu, trend mi? ---
    mode = params.get("regime_mode")            # null | adx | chop | both (ikisi de testere diyorsa) | any (biri dese yeter)
    if mode:
        adx_range = out["adx"] < float(params.get("adx_min", 20))
        chop_range = out["chop"] > float(params.get("chop_max", 61.8))
        if mode == "adx":
            is_range = adx_range
        elif mode == "chop":
            is_range = chop_range
        elif mode == "both":
            is_range = adx_range & chop_range
        elif mode == "any":
            is_range = adx_range | chop_range
        else:
            raise ValueError(f"bilinmeyen regime_mode: {mode}")
        out["is_range"] = is_range.fillna(False)
        if params.get("range_no_entry", True):
            out["buy_signal"] = out["buy_signal"] & ~out["is_range"]
    else:
        out["is_range"] = False

    # --- testerede ortalamaya donus (mean reversion): alt banttan al, orta banda sat ---
    if params.get("range_mr"):
        mr_zone = out["is_range"] if mode else pd.Series(True, index=out.index)
        below = close <= out["bb_low"] * (1 + float(params.get("mr_band_tol", 0.0)))
        rsi_low = out["rsi"] <= float(params.get("mr_rsi_max", 35))
        out["mr_buy"] = mr_zone & trend_ok & (below | rsi_low)
    else:
        out["mr_buy"] = False

    # Gostergeler isinmadan sinyal uretme
    warm_cols = ["ema_trend", "rsi", "atr"] + [c for c in ("don_high", "don_low", "adx", "chop", "bb_mid") if c in out.columns]
    warmup = out[warm_cols].isna().any(axis=1)
    out.loc[warmup, ["buy_signal", "sell_signal", "mr_buy"]] = False
    return out


def evaluate_bar(row: pd.Series, in_position: bool) -> Signal:
    """Tek bir (kapanmis) mum icin karar uretir."""
    price = float(row["close"])
    atr_val = float(row["atr"]) if pd.notna(row["atr"]) else 0.0

    if in_position:
        if bool(row["sell_signal"]):
            return Signal("SELL", "cikis sinyali", price, atr_val)
        return Signal("HOLD", "", price, atr_val)

    if bool(row["buy_signal"]):
        return Signal("BUY", f"giris sinyali, RSI={row['rsi']:.1f}, fiyat>EMA trend", price, atr_val)
    return Signal("HOLD", "", price, atr_val)
