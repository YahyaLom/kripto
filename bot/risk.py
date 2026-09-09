"""Risk yonetimi: pozisyon buyuklugu, stop/TP, iz suren stop, zarar limitleri."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class Position:
    symbol: str
    qty: float
    entry_price: float
    stop: float
    take_profit: float
    highest: float
    opened_at: datetime
    entry_fee: float = 0.0
    id: int | None = None
    units: int = 1                 # piramit: kac kademe alindi
    last_add_price: float = 0.0    # son kademe fiyati (0 = giris fiyati)
    entry_atr: float = 0.0         # giris anindaki ATR (kar esikleri buna gore olculur; 0 = guncel ATR kullan)
    partial_done: int = 0          # kismi kar alindi mi (1 = alindi)
    realized: float = 0.0          # kismi satislardan cebe giren net kar
    size_factor: float = 1.0       # bu pozisyonun risk carpani (zarardan sonra yeniden giriste kucuk boyut)
    kind: str = "trend"           # trend: iz suren stop + piramit | mr: testerede ortalamaya donus (sabit stop + hedef)

    def add(self, qty: float, price: float, fee: float) -> None:
        """Pozisyona kademe ekler; ortalama giris fiyatini gunceller."""
        total = self.qty + qty
        self.entry_price = (self.entry_price * self.qty + price * qty) / total
        self.qty = total
        self.entry_fee += fee
        self.units += 1
        self.last_add_price = price

    def reduce(self, qty: float) -> None:
        """Kismi satis: miktar ve komisyon payini dusurur, ortalama giris degismez."""
        frac = qty / self.qty
        self.entry_fee *= 1 - frac
        self.qty -= qty
        self.partial_done = 1

    def profit_atr(self, price: float, atr: float) -> float:
        """Ortalama girise gore kar, ATR cinsinden."""
        ref = self.entry_atr or atr
        return (price - self.entry_price) / ref if ref > 0 else 0.0

    def unrealized(self, price: float) -> float:
        return (price - self.entry_price) * self.qty

    def value(self, price: float) -> float:
        return price * self.qty


def initial_stops(entry: float, atr: float, stop_mult: float, tp_mult: float | None) -> tuple[float, float]:
    """Girise gore stop-loss ve take-profit. tp_mult None ise kar-al yok (sonsuz)."""
    if atr <= 0:
        raise ValueError("ATR pozitif olmali")
    tp = math.inf if tp_mult is None else entry + tp_mult * atr
    return entry - stop_mult * atr, tp


def position_size(
    equity: float,
    free_cash: float,
    entry: float,
    stop: float,
    risk_per_trade: float,
    max_pair_allocation: float,
) -> float:
    """
    Riske gore miktar: (sermaye x risk%) / (giris - stop).
    Ust sinirlar: tek cift icin max pay ve eldeki nakit.
    """
    per_unit_risk = entry - stop
    if per_unit_risk <= 0:
        return 0.0
    qty_by_risk = (equity * risk_per_trade) / per_unit_risk
    qty_by_alloc = (equity * max_pair_allocation) / entry
    qty_by_cash = (free_cash * 0.995) / entry  # komisyon payi
    return max(0.0, min(qty_by_risk, qty_by_alloc, qty_by_cash))


def update_trailing_stop(pos: Position, bar_high: float, atr: float, stop_mult: float) -> None:
    """Fiyat yeni zirve yaptikca stop'u yukari ceker; asla asagi cekmez."""
    if bar_high > pos.highest:
        pos.highest = bar_high
        candidate = bar_high - stop_mult * atr
        if candidate > pos.stop:
            pos.stop = candidate


def update_stop(pos: Position, bar_high: float, atr: float, params: dict) -> None:
    """
    exit_mode'a gore stop'u yukari ceker; asla asagi cekmez.
      atr_trail : stop = zirve - atr_stop_mult x ATR
      pct_trail : kar trail_activate_pct'yi gecince stop = zirve x (1 - trail_pct)
      ema       : iz suren stop yok (cikis sinyalle), sadece zirve takibi
    Ustune eklenebilen kar koruma mekanizmalari (hepsi opsiyonel, birlikte kullanilabilir):
      trail_tiers    : [[kar_atr, carpan], ...] kar (zirve - giris) su kadar ATR'yi gecince iz suren
                       carpan daralir. orn [[3, 3.0], [6, 2.0]]  (sadece atr_trail)
      breakeven_atr  : kar bu kadar ATR'yi gecince stop en az giris x (1 + breakeven_buffer) olur
      lock_activate_pct / lock_trail_pct : kar %activate'i gecince stop en az zirve x (1 - trail)
                       ("%15 kazaninca zirveden %5 dususte sat" kilidi, ATR stop'un ustune)
      trail_min_pct  : iz suren ATR stop'u zirvenin bu yuzdesinden daha yakina koyma (orn 0.10: en az %10 nefes payi)
    """
    if bar_high > pos.highest:
        pos.highest = bar_high
    mode = params.get("exit_mode", "atr_trail")
    gain_atr = pos.profit_atr(pos.highest, atr)
    candidates: list[float] = []
    if mode == "atr_trail":
        if atr <= 0:
            return
        mult = float(params["atr_stop_mult"])
        for threshold, tier_mult in params.get("trail_tiers") or []:
            if gain_atr >= float(threshold):
                mult = min(mult, float(tier_mult))
        cand = pos.highest - mult * atr
        floor = params.get("trail_min_pct")      # iz suren stop zirveye bu yuzdeden fazla yaklasamaz (dalgali donemde nefes payi)
        if floor is not None:
            cand = min(cand, pos.highest * (1 - float(floor)))
        candidates.append(cand)
    elif mode == "pct_trail":
        activate = float(params.get("trail_activate_pct", 0.15))
        trail = float(params.get("trail_pct", 0.05))
        if pos.highest >= pos.entry_price * (1 + activate):
            candidates.append(pos.highest * (1 - trail))
    elif mode == "ema":
        pass
    else:
        raise ValueError(f"bilinmeyen exit_mode: {mode}")

    be = params.get("breakeven_atr")
    if be is not None and gain_atr >= float(be):
        candidates.append(pos.entry_price * (1 + float(params.get("breakeven_buffer", 0.003))))
    lock_act = params.get("lock_activate_pct")
    if lock_act is not None and pos.highest >= pos.entry_price * (1 + float(lock_act)):
        candidates.append(pos.highest * (1 - float(params.get("lock_trail_pct", 0.05))))

    if candidates:
        candidate = max(candidates)
        if candidate > pos.stop:
            pos.stop = candidate


def check_partial(pos: Position, bar_high: float, atr: float, params: dict) -> tuple[float, float] | None:
    """
    Kismi kar alma: kar partial_tp_atr x ATR'ye ulasinca pozisyonun partial_tp_frac kadari satilir (bir kez).
    Doner: (satilacak miktar, hedef fiyat) veya None. Kalan kisim iz suren stop ile kosar.
    """
    n = params.get("partial_tp_atr")
    if n is None or pos.partial_done:
        return None
    ref = pos.entry_atr or atr
    if ref <= 0:
        return None
    target = pos.entry_price + float(n) * ref
    if bar_high < target:
        return None
    frac = float(params.get("partial_tp_frac", 0.5))
    qty = pos.qty * frac
    return (qty, target) if qty > 0 else None


def size_position(budget: float, free_cash: float, entry: float, stop: float, risk_params: dict) -> float:
    """
    sizing_mode = risk     : (butce x risk%) / stop mesafesi   [klasik]
    sizing_mode = fraction : butcenin fraction_of_budget kadari (stop yine korur)
    Her durumda tek cift payi ve eldeki nakit ust sinir.
    """
    mode = risk_params.get("sizing_mode", "risk")
    if mode == "fraction":
        frac = float(risk_params.get("fraction_of_budget", 0.5))
        qty_by_alloc = (budget * min(frac, risk_params["max_pair_allocation"])) / entry
        qty_by_cash = (free_cash * 0.995) / entry
        return max(0.0, min(qty_by_alloc, qty_by_cash))
    return position_size(budget, free_cash, entry, stop, risk_params["risk_per_trade"], risk_params["max_pair_allocation"])


def check_exit(pos: Position, bar_low: float, bar_high: float) -> tuple[str, float] | None:
    """
    Mum icinde stop veya TP vuruldu mu?
    Ikisi de vurulduysa tutucu varsayim: once stop.
    Doner: (sebep, cikis_fiyati) veya None
    """
    if bar_low <= pos.stop:
        return "STOP", pos.stop
    if bar_high >= pos.take_profit:
        return "TAKE_PROFIT", pos.take_profit
    return None


@dataclass
class RiskGuard:
    """Gunluk zarar limiti, toplam dusus limiti ve ardisik hata sayaci."""

    daily_loss_limit: float
    max_drawdown_limit: float
    max_consecutive_errors: int
    peak_equity: float
    day_start_equity: float
    day: str = field(default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    consecutive_errors: int = 0
    halted: bool = False
    halt_reason: str = ""
    halt_strikes: int = 0
    required_halt_strikes: int = 3

    def roll_day(self, equity: float, today: str | None = None) -> bool:
        """Gun degistiyse gunluk sayaci sifirlar. Degistiyse True doner."""
        today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today != self.day:
            self.day = today
            self.day_start_equity = equity
            return True
        return False

    def update_peak(self, equity: float) -> None:
        if equity > self.peak_equity:
            self.peak_equity = equity

    def daily_pnl_pct(self, equity: float) -> float:
        if self.day_start_equity <= 0:
            return 0.0
        return equity / self.day_start_equity - 1.0

    def drawdown_pct(self, equity: float) -> float:
        if self.peak_equity <= 0:
            return 0.0
        return 1.0 - equity / self.peak_equity

    def can_open_new(self, equity: float) -> tuple[bool, str]:
        if self.halted:
            return False, self.halt_reason
        if self.daily_pnl_pct(equity) <= -self.daily_loss_limit:
            return False, f"gunluk zarar limiti ({self.daily_loss_limit:.0%}) asildi"
        return True, ""

    def check_halt(self, equity: float) -> bool:
        """Toplam dusus limiti asildiysa botu durdurur.

        Tek bir olcum yetmez. Borsa bakiyeyi eksik dondurdugunde sermaye bir
        anligina dusuk gorunup botu bosuna durduruyordu; artik limitin ust uste
        required_halt_strikes kez asilmasi gerekiyor.
        """
        self.update_peak(equity)
        if self.drawdown_pct(equity) >= self.max_drawdown_limit:
            self.halt_strikes += 1
            if self.halt_strikes >= self.required_halt_strikes:
                self.halted = True
                self.halt_reason = f"toplam dusus limiti ({self.max_drawdown_limit:.0%}) asildi"
        else:
            self.halt_strikes = 0
        return self.halted

    def record_error(self) -> bool:
        self.consecutive_errors += 1
        if self.consecutive_errors >= self.max_consecutive_errors:
            self.halted = True
            self.halt_reason = f"{self.consecutive_errors} ardisik hata"
        return self.halted

    def record_success(self) -> None:
        self.consecutive_errors = 0
