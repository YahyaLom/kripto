"""Olay tabanli, portfoy seviyesinde backtester (coklu cift, coklu profil, ortak sermaye)."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
import pandas as pd

from bot.config import PROFILE_RISK_KEYS, Profile, normalize_allocation
from bot.risk import Position, check_exit, check_partial, initial_stops, size_position, update_stop
from bot.strategy import prepare

log = logging.getLogger("bot.backtest")

BARS_PER_YEAR = {"15m": 35040, "1h": 8760, "4h": 2190, "1d": 365}
MIN_ORDER_USDT = 10.0


@dataclass
class Trade:
    symbol: str
    entry_time: datetime
    exit_time: datetime
    entry_price: float
    exit_price: float
    qty: float
    pnl: float          # komisyonlar dusulmus net
    pnl_pct: float
    reason: str
    profile: str = "all"


@dataclass
class BacktestResult:
    trades: list[Trade]
    equity: pd.Series                     # zaman -> sermaye
    initial_capital: float
    buy_hold_return: float
    params: dict = field(default_factory=dict)
    profile_labels: dict = field(default_factory=dict)
    allocation: dict = field(default_factory=dict)
    invested: pd.Series | None = None         # zaman -> pozisyonlardaki para (nakit haric)

    # ---- metrikler ----
    @property
    def final_equity(self) -> float:
        return float(self.equity.iloc[-1]) if len(self.equity) else self.initial_capital

    @property
    def total_return(self) -> float:
        return self.final_equity / self.initial_capital - 1.0

    @property
    def max_drawdown(self) -> float:
        if not len(self.equity):
            return 0.0
        peak = self.equity.cummax()
        return float((1.0 - self.equity / peak).max())

    @property
    def win_rate(self) -> float:
        if not self.trades:
            return 0.0
        return sum(1 for t in self.trades if t.pnl > 0) / len(self.trades)

    @property
    def profit_factor(self) -> float:
        gains = sum(t.pnl for t in self.trades if t.pnl > 0)
        losses = -sum(t.pnl for t in self.trades if t.pnl < 0)
        if losses == 0:
            return math.inf if gains > 0 else 0.0
        return gains / losses

    def sharpe(self, timeframe: str) -> float:
        if len(self.equity) < 2:
            return 0.0
        r = self.equity.pct_change().dropna()
        if r.std() == 0:
            return 0.0
        return float(r.mean() / r.std() * math.sqrt(BARS_PER_YEAR.get(timeframe, 8760)))

    def monthly_returns(self) -> pd.Series:
        if not len(self.equity):
            return pd.Series(dtype=float)
        m = self.equity.resample("ME").last()
        first = self.equity.iloc[0]
        return (m / m.shift(1).fillna(first) - 1.0)

    def profile_summary(self) -> list[dict]:
        out = []
        names = list(self.profile_labels) or sorted({t.profile for t in self.trades})
        for name in names:
            ts = [t for t in self.trades if t.profile == name]
            wins = [t for t in ts if t.pnl > 0]
            out.append({
                "profile": name, "label": self.profile_labels.get(name, name),
                "share": self.allocation.get(name), "n_trades": len(ts),
                "pnl": sum(t.pnl for t in ts), "win_rate": len(wins) / len(ts) if ts else 0.0,
            })
        return out

    def score(self) -> float:
        """Optimizasyon icin tek sayi: getiri / (1 + max dusus). Az islemde ceza."""
        if len(self.trades) < 10:
            return -1.0
        return self.total_return / (1.0 + self.max_drawdown)

    def trades_table(self) -> str:
        """Her islemi satir satir listeler."""
        if not self.trades:
            return "(islem yok)"
        lines = [f"{'#':>3} {'Coin':9} {'Grup':7} {'Giris':16} {'Cikis':16} {'Giris $':>10} {'Cikis $':>10} {'Miktar':>10} {'PnL $':>9} {'PnL %':>7}  Sebep"]
        for i, t in enumerate(self.trades, 1):
            lines.append(
                f"{i:>3} {t.symbol:9} {t.profile:7} {t.entry_time.strftime('%Y-%m-%d %H:%M'):16} {t.exit_time.strftime('%Y-%m-%d %H:%M'):16} "
                f"{t.entry_price:>10.2f} {t.exit_price:>10.2f} {t.qty:>10.5f} {t.pnl:>+9.2f} {t.pnl_pct:>+7.1%}  {t.reason}"
            )
        return "\n".join(lines)

    def report(self, timeframe: str) -> str:
        avg_win = np.mean([t.pnl for t in self.trades if t.pnl > 0]) if any(t.pnl > 0 for t in self.trades) else 0.0
        avg_loss = np.mean([t.pnl for t in self.trades if t.pnl < 0]) if any(t.pnl < 0 for t in self.trades) else 0.0
        reasons = pd.Series([t.reason for t in self.trades]).value_counts().to_dict() if self.trades else {}
        lines = [
            "=" * 60,
            "BACKTEST RAPORU",
            "=" * 60,
            f"Donem            : {self.equity.index[0].date()} -> {self.equity.index[-1].date()}" if len(self.equity) else "Donem: -",
            f"Baslangic        : {self.initial_capital:,.2f} USDT",
            f"Bitis            : {self.final_equity:,.2f} USDT",
            f"Toplam getiri    : {self.total_return:+.2%}",
            f"Al-tut getirisi  : {self.buy_hold_return:+.2%}   (karsilastirma olcutu)",
            f"Max dusus        : {self.max_drawdown:.2%}",
            f"Sharpe (yillik)  : {self.sharpe(timeframe):.2f}",
            f"Islem sayisi     : {len(self.trades)}",
            f"Kazanma orani    : {self.win_rate:.1%}",
            f"Kar faktoru      : {self.profit_factor:.2f}",
            f"Ort. kazanc      : {avg_win:+.2f} USDT",
            f"Ort. kayip       : {avg_loss:+.2f} USDT",
            f"Cikis sebepleri  : {reasons}",
        ]
        ps = self.profile_summary()
        if len(ps) > 1:
            lines.append("-" * 60)
            lines.append("Profil bazinda:")
            for p in ps:
                share = f"%{p['share'] * 100:.0f} pay" if p["share"] is not None else ""
                lines.append(f"  {p['label']:16} {share:8} islem {p['n_trades']:3d}  kazanma {p['win_rate']:4.0%}  net PnL {p['pnl']:+.2f} USDT")
        lines += ["-" * 60, "Aylik getiri:"]
        for ts, r in self.monthly_returns().items():
            lines.append(f"  {ts.strftime('%Y-%m')}  {r:+.2%}")
        lines.append("=" * 60)
        return "\n".join(lines)


def run_backtest(
    data: dict[str, pd.DataFrame],
    strategy_params: dict,
    risk_params: dict,
    initial_capital: float,
    fee: float,
    slippage: float,
    timeframe: str = "1h",
    start=None,
    profiles: dict[str, Profile] | None = None,
    allocation: dict[str, float] | None = None,
) -> BacktestResult:
    """
    data: {symbol: OHLCV df (timestamp kolonlu)}
    Tum ciftler ortak sermayeyi kullanir; hesap geneli limitler (risk_params) ve profil limitleri uygulanir.
    profiles: verilmezse tek profil, strategy_params/risk_params ile.
    allocation: {profil: pay} - her profilin butcesi = sermaye x pay.
    start: gostergeler tum veriyle hesaplanir, islem bu tarihten itibaren baslar.
    """
    if profiles is None:
        profiles = {"all": Profile("all", "Tum coinler", list(data), dict(strategy_params), {k: risk_params[k] for k in PROFILE_RISK_KEYS if k in risk_params})}
        allocation = {"all": 1.0}
    alloc = normalize_allocation(allocation or {}, list(profiles))
    sym_profile: dict[str, Profile] = {}
    for p in profiles.values():
        for sym in p.pairs:
            if sym in data:
                sym_profile[sym] = p
    if not sym_profile:
        raise ValueError("profillerdeki ciftler icin veri yok")

    prepared: dict[str, pd.DataFrame] = {}
    for sym, prof in sym_profile.items():
        p = prepare(data[sym], prof.strategy).set_index("timestamp")
        if start is not None:
            st = pd.Timestamp(start)
            st = st.tz_localize("UTC") if st.tzinfo is None else st.tz_convert("UTC")
            p = p[p.index >= st]
        if len(p):
            prepared[sym] = p
    if not prepared:
        raise ValueError("secilen tarih araliginda veri yok")

    index = sorted(set().union(*[set(p.index) for p in prepared.values()]))
    cash = initial_capital
    positions: dict[str, Position] = {}
    trades: list[Trade] = []
    equity_curve: list[tuple] = []
    peak = initial_capital
    halted = False
    day = None
    day_start_equity = initial_capital
    daily_locked = False

    bar_no: dict[str, int] = {s: 0 for s in prepared}
    last_exit_bar: dict[str, int] = {}
    last_exit_peak: dict[str, float] = {}     # son cikista pozisyonun zirvesi
    last_exit_loss: dict[str, bool] = {}      # son islem zararla mi kapandi
    opened_bar: dict[str, int] = {}

    for ts in index:
        for s in prepared:
            if ts in prepared[s].index:
                bar_no[s] += 1
        # --- gun basi ---
        d = ts.date()
        if d != day:
            day = d
            day_start_equity = _mark(cash, positions, prepared, ts)
            daily_locked = False

        # --- acik pozisyonlar: cikis kontrolu ---
        for sym in list(positions):
            p = prepared[sym]
            if ts not in p.index:
                continue
            row = p.loc[ts]
            pos = positions[sym]
            sp = sym_profile[sym].strategy
            exit_ = check_exit(pos, float(row["low"]), float(row["high"]))
            exit_reason, exit_price = (None, 0.0)
            if exit_:
                exit_reason, exit_price = exit_
            elif pos.kind == "mr":
                if bar_no[sym] - opened_bar.get(sym, bar_no[sym]) >= int(sp.get("mr_max_bars", 30)):
                    exit_reason, exit_price = "MR_TIME", float(row["close"])
            elif bool(row["sell_signal"]):
                exit_reason, exit_price = "SIGNAL", float(row["close"])
            if exit_reason:
                last_exit_bar[sym] = bar_no[sym]
                last_exit_peak[sym] = pos.highest
                fill = exit_price * (1 - slippage)
                gross = fill * pos.qty
                fee_amt = gross * fee
                cash += gross - fee_amt
                pnl = gross - fee_amt - pos.entry_price * pos.qty - pos.entry_fee
                reason_txt = exit_reason if pos.kind == "trend" or exit_reason.startswith("MR") else "MR_" + exit_reason
                trades.append(Trade(sym, pos.opened_at, ts, pos.entry_price, fill, pos.qty, pnl, pnl / (pos.entry_price * pos.qty), reason_txt, sym_profile[sym].name))
                last_exit_loss[sym] = (pnl + pos.realized) < 0
                del positions[sym]
            elif pos.kind == "trend" and sp.get("trailing", True) and pd.notna(row["atr"]):
                atr_now = float(row["atr"])
                # --- kismi kar alma: hedefe gelince bir kismini sat, kalan kosar ---
                part = check_partial(pos, float(row["high"]), atr_now, sp)
                if part:
                    p_qty, p_px = part
                    fill = p_px * (1 - slippage)
                    gross = fill * p_qty
                    fee_amt = gross * fee
                    fee_share = pos.entry_fee * (p_qty / pos.qty)
                    pnl = gross - fee_amt - pos.entry_price * p_qty - fee_share
                    cash += gross - fee_amt
                    pos.realized += pnl
                    pos.reduce(p_qty)
                    trades.append(Trade(sym, pos.opened_at, ts, pos.entry_price, fill, p_qty, pnl, pnl / (pos.entry_price * p_qty), "PARTIAL", sym_profile[sym].name))
                    if sp.get("partial_move_be", True):
                        pos.stop = max(pos.stop, pos.entry_price * (1 + float(sp.get("breakeven_buffer", 0.003))))
                update_stop(pos, float(row["high"]), atr_now, sp)
                # --- piramit: trend lehimize gittikce kademe ekle (kismi satistan sonra eklenmez) ---
                max_units = int(sp.get("pyramid_max_units", 1))
                if pos.units < max_units and not pos.partial_done and not halted and not daily_locked \
                        and not (sp.get("range_no_pyramid", True) and bool(row.get("is_range", False))):
                    step = float(sp.get("pyramid_step_atr", 1.0)) * float(row["atr"])
                    ref = pos.last_add_price or pos.entry_price
                    if float(row["close"]) >= ref + step:
                        prof = sym_profile[sym]
                        budget = _mark(cash, positions, prepared, ts) * alloc[prof.name]
                        invested = sum(positions[s].qty * positions[s].entry_price for s in positions if sym_profile[s] is prof)
                        remaining = budget - invested
                        add_px = float(row["close"]) * (1 + slippage)
                        add_qty = size_position(budget, min(cash, remaining), add_px, pos.stop, _scaled_risk(prof.risk, pos.size_factor))
                        if add_qty > 0 and add_qty * add_px >= MIN_ORDER_USDT and remaining >= MIN_ORDER_USDT:
                            add_fee = add_qty * add_px * fee
                            cash -= add_qty * add_px + add_fee
                            pos.add(add_qty, add_px, add_fee)

        # --- sermaye ve hesap geneli limitler ---
        equity = _mark(cash, positions, prepared, ts)
        peak = max(peak, equity)
        if not halted and 1 - equity / peak >= risk_params["max_drawdown_limit"]:
            halted = True
            log.warning("%s: toplam dusus limiti asildi, yeni islem yok", ts)
        if equity / day_start_equity - 1 <= -risk_params["daily_loss_limit"]:
            daily_locked = True

        # --- yeni giris ---
        if not halted and not daily_locked:
            for sym, p in prepared.items():
                if sym in positions or ts not in p.index or len(positions) >= risk_params["max_open_positions"]:
                    continue
                row = p.loc[ts]
                if pd.isna(row["atr"]) or row["atr"] <= 0:
                    continue
                kind = "trend" if bool(row["buy_signal"]) else ("mr" if bool(row.get("mr_buy", False)) else None)
                if kind is None:
                    continue
                prof = sym_profile[sym]
                pr, sp = prof.risk, prof.strategy
                cooldown = int(sp.get("reentry_cooldown_bars", 0))
                since_exit = bar_no[sym] - last_exit_bar[sym] if sym in last_exit_bar else None
                if since_exit is not None and since_exit < cooldown:
                    continue
                # zirve kirilimi sarti: son cikistan sonra N mum boyunca, fiyat eski zirveyi asmadan yeniden girme
                above_bars = int(sp.get("reentry_above_peak_bars", 0))
                if above_bars and since_exit is not None and since_exit < above_bars and float(row["close"]) <= last_exit_peak.get(sym, 0.0):
                    continue
                # zarardan sonra kucuk boyut: son islem zararli ve N mum gecmediyse risk x carpan
                size_factor = 1.0
                factor_bars = int(sp.get("reentry_small_bars", 0))
                if factor_bars and since_exit is not None and since_exit < factor_bars and last_exit_loss.get(sym):
                    size_factor = float(sp.get("reentry_size_factor", 0.5))
                open_in_profile = [s for s in positions if sym_profile[s] is prof]
                if len(open_in_profile) >= pr["max_open_positions"]:
                    continue
                budget = equity * alloc[prof.name]
                invested = sum(positions[s].qty * positions[s].entry_price for s in open_in_profile)
                remaining = budget - invested
                if remaining < MIN_ORDER_USDT:
                    continue
                entry = float(row["close"]) * (1 + slippage)
                if kind == "mr":
                    stop, _ = initial_stops(entry, float(row["atr"]), float(sp.get("mr_stop_atr", 2.0)), None)
                    tp = float(row["bb_mid"])
                    if tp <= entry:
                        continue
                    size_factor *= float(sp.get("mr_risk_factor", 1.0))
                else:
                    stop, tp = initial_stops(entry, float(row["atr"]), sp["atr_stop_mult"], sp.get("atr_tp_mult"))
                qty = size_position(budget, min(cash, remaining), entry, stop, _scaled_risk(pr, size_factor))
                cost = qty * entry
                if qty <= 0 or cost < MIN_ORDER_USDT:
                    continue
                fee_amt = cost * fee
                cash -= cost + fee_amt
                positions[sym] = Position(sym, qty, entry, stop, tp, entry, ts, fee_amt, entry_atr=float(row["atr"]), size_factor=size_factor, kind=kind)
                opened_bar[sym] = bar_no[sym]

        eq_now = _mark(cash, positions, prepared, ts)
        equity_curve.append((ts, eq_now, eq_now - cash))

    # --- acik kalanlari son fiyattan kapat ---
    for sym, pos in list(positions.items()):
        last_ts = prepared[sym].index[-1]
        px = float(prepared[sym]["close"].iloc[-1]) * (1 - slippage)
        gross = px * pos.qty
        fee_amt = gross * fee
        cash += gross - fee_amt
        pnl = gross - fee_amt - pos.entry_price * pos.qty - pos.entry_fee
        trades.append(Trade(sym, pos.opened_at, last_ts, pos.entry_price, px, pos.qty, pnl, pnl / (pos.entry_price * pos.qty), "END", sym_profile[sym].name))
    positions.clear()

    eq = pd.Series({ts: v for ts, v, _ in equity_curve}, dtype=float)
    eq.index = pd.DatetimeIndex(eq.index)
    inv = pd.Series({ts: v for ts, _, v in equity_curve}, dtype=float)
    inv.index = pd.DatetimeIndex(inv.index)

    # al-tut: sermayeyi profil paylarina gore, profil icinde ciftlere esit bolup ilk mumda al, sonda sat
    bh = 0.0
    for name, prof in profiles.items():
        syms = [s for s in prof.pairs if s in prepared]
        if not syms:
            continue
        for sym in syms:
            p = prepared[sym]
            bh += alloc[name] / len(syms) * (float(p["close"].iloc[-1]) / float(p["close"].iloc[0]) - 1.0)

    labels = {name: prof.label for name, prof in profiles.items() if any(s in prepared for s in prof.pairs)}
    return BacktestResult(trades, eq, initial_capital, bh, dict(strategy_params), labels, alloc, inv)


def _scaled_risk(risk: dict, factor: float) -> dict:
    if factor == 1.0:
        return risk
    return dict(risk, risk_per_trade=risk["risk_per_trade"] * factor)


def _mark(cash: float, positions: dict[str, Position], prepared: dict[str, pd.DataFrame], ts) -> float:
    total = cash
    for sym, pos in positions.items():
        p = prepared[sym]
        if ts in p.index:
            px = float(p.loc[ts, "close"])
        else:
            px = float(p["close"][p.index <= ts].iloc[-1])
        total += pos.value(px)
    return total
