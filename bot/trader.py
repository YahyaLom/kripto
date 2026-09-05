"""Canli dongu: paper / testnet / live modlarinin ortak motoru (profil ve butce dagilimi destekli)."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone

import pandas as pd

from bot.config import Settings, normalize_allocation
from bot.data import fetch_recent
from bot.exchange import Exchange
from bot.executor import LiveExecutor, PaperExecutor
from bot.notifier import Notifier
from bot.portfolio import Portfolio
from bot.risk import Position, RiskGuard, check_exit, check_partial, initial_stops, size_position, update_stop
from bot.strategy import evaluate_bar, prepare

log = logging.getLogger("bot.trader")
MIN_ORDER_USDT = 10.0


class Trader:
    def __init__(self, settings: Settings, mode: str, ex: Exchange, portfolio: Portfolio, notifier: Notifier, data_ex: Exchange | None = None):
        """
        ex: emirlerin gittigi borsa (paper'da public, testnet'te sandbox, live'da gercek).
        data_ex: mum verisinin alindigi borsa. Testnet mumlari sig oldugu icin sinyaller
                 her zaman gercek piyasa verisinden (public) uretilir.
        """
        self.s = settings
        self.mode = mode
        self.ex = ex
        self.data_ex = data_ex or ex
        self.pf = portfolio
        self.notify = notifier
        self.quote = settings.exchange["quote"]
        self.tf = settings.timeframe
        self.tf_ms = ex.timeframe_ms(self.tf)

        if mode == "paper":
            p = settings.paper
            cash = portfolio.get_float("cash", p["initial_capital"])
            self.executor = PaperExecutor(ex, cash, p["fee"], p["slippage"])
        else:
            cap = (settings.testnet if mode == "testnet" else settings.live).get("capital")
            cash = portfolio.get_float("cash", float(cap)) if cap else None
            self.executor = LiveExecutor(ex, self.quote, cash)
            if cap:
                log.info("bot kasasi aktif: %.2f %s (hesabin geri kalani sayilmaz)", cash, self.quote)

        self.positions: dict[str, Position] = {p.symbol: p for p in portfolio.open_positions()}
        self.last_bar: dict[str, pd.Timestamp] = {}
        self.next_check: dict[str, float] = {}      # sym -> bir sonraki mum kontrol zamani (epoch sn)
        self.last_exit: dict[str, datetime] = portfolio.last_exit_times()
        self.allocation = self._load_allocation()

        equity = self.equity()
        r = settings.risk
        self.guard = RiskGuard(
            daily_loss_limit=r["daily_loss_limit"],
            max_drawdown_limit=r["max_drawdown_limit"],
            max_consecutive_errors=r["max_consecutive_errors"],
            peak_equity=portfolio.get_float("peak_equity", equity),
            day_start_equity=portfolio.get_float("day_start_equity", equity),
            day=portfolio.get_state("day", datetime.now(timezone.utc).strftime("%Y-%m-%d")),
        )
        self._persist_guard()
        alloc_txt = ", ".join(f"{settings.profiles[n].label} %{v * 100:.0f}" for n, v in self.allocation.items())
        log.info("%s baslatildi | sermaye=%.2f %s | acik pozisyon=%d | %d cift | dagilim: %s", mode.upper(), equity, self.quote, len(self.positions), len(settings.pairs), alloc_txt)
        self.notify.send(f"Bot basladi ({mode}). Sermaye: {equity:.2f} {self.quote}, acik pozisyon: {len(self.positions)}. Dagilim: {alloc_txt}")

    # ---------- durum ----------
    def _load_allocation(self) -> dict[str, float]:
        raw = self.pf.get_global("allocation")
        if raw:
            try:
                return normalize_allocation(json.loads(raw), list(self.s.profiles))
            except Exception:
                log.warning("veritabanindaki dagilim okunamadi, ayar dosyasi kullaniliyor")
        return dict(self.s.allocation)

    def _persist_guard(self) -> None:
        self.pf.set_state("peak_equity", str(self.guard.peak_equity))
        self.pf.set_state("day_start_equity", str(self.guard.day_start_equity))
        self.pf.set_state("day", self.guard.day)
        if getattr(self.executor, "cash", None) is not None:
            self.pf.set_state("cash", str(self.executor.cash))

    def equity(self, prices: dict[str, float] | None = None) -> float:
        total = self.executor.free_cash()
        for sym, pos in self.positions.items():
            px = prices[sym] if prices and sym in prices else self.ex.fetch_price(sym)
            total += pos.value(px)
        return total

    def _profile_positions(self, profile_name: str) -> list[Position]:
        return [p for s, p in self.positions.items() if self.s.profile_of(s).name == profile_name]

    # ---------- islemler ----------
    def _open(self, sym: str, price: float, atr: float, reason: str, equity: float) -> None:
        prof = self.s.profile_of(sym)
        sp, pr = prof.strategy, prof.risk
        share = self.allocation.get(prof.name, 0.0)
        if share <= 0:
            log.info("%s sinyal var ama %s payi %%0, giris yok", sym, prof.label)
            return
        open_in_profile = self._profile_positions(prof.name)
        if len(open_in_profile) >= pr["max_open_positions"]:
            log.info("%s sinyal var ama %s icin max pozisyon dolu", sym, prof.label)
            return
        budget = equity * share
        invested = sum(p.qty * p.entry_price for p in open_in_profile)
        remaining = budget - invested
        if remaining < MIN_ORDER_USDT:
            log.info("%s sinyal var ama %s butcesi dolu (butce %.2f, yatirilmis %.2f)", sym, prof.label, budget, invested)
            return
        stop, tp = initial_stops(price, atr, sp["atr_stop_mult"], sp.get("atr_tp_mult"))
        cooldown = int(sp.get("reentry_cooldown_bars", 0))
        last_exit = self.last_exit.get(sym)
        if cooldown and last_exit and (datetime.now(timezone.utc) - last_exit).total_seconds() < cooldown * self.tf_ms / 1000:
            log.info("%s sinyal var ama son cikistan sonra bekleme suresi dolmadi", sym)
            return
        qty = size_position(budget, min(self.executor.free_cash(), remaining), price, stop, pr)
        if qty <= 0 or qty * price < MIN_ORDER_USDT:
            log.info("%s: miktar cok kucuk (%.6f), giris atlandi", sym, qty)
            return
        fill = self.executor.buy(sym, qty, price)
        pos = Position(sym, fill.qty, fill.price, stop, tp, fill.price, datetime.now(timezone.utc), fill.fee, entry_atr=atr)
        self.pf.add_position(pos)
        self.pf.log_order(sym, "BUY", fill.qty, fill.price, fill.fee, fill.order_id, reason)
        self.positions[sym] = pos
        tp_txt = f"{tp:.2f}" if tp != float("inf") else "yok (iz suren stop)"
        msg = f"ALIM {sym} [{prof.label}] | {fill.qty:.6f} @ {fill.price:.4f} | tutar {fill.qty * fill.price:.2f} | stop {stop:.4f} | hedef {tp_txt} | {reason}"
        log.info(msg)
        self.notify.send(msg)

    def _add_unit(self, sym: str, price: float, equity: float) -> None:
        """Piramit: trend lehimize gittiyse pozisyona kademe ekler."""
        pos = self.positions[sym]
        prof = self.s.profile_of(sym)
        pr = prof.risk
        share = self.allocation.get(prof.name, 0.0)
        if share <= 0:
            return
        budget = equity * share
        invested = sum(p.qty * p.entry_price for p in self._profile_positions(prof.name))
        remaining = budget - invested
        if remaining < MIN_ORDER_USDT:
            return
        qty = size_position(budget, min(self.executor.free_cash(), remaining), price, pos.stop, pr)
        if qty <= 0 or qty * price < MIN_ORDER_USDT:
            return
        fill = self.executor.buy(sym, qty, price)
        pos.add(fill.qty, fill.price, fill.fee)
        self.pf.update_position(pos)
        self.pf.log_order(sym, "BUY", fill.qty, fill.price, fill.fee, fill.order_id, f"PIRAMIT kademe {pos.units}")
        msg = f"KADEME {sym} [{prof.label}] | +{fill.qty:.6f} @ {fill.price:.4f} | kademe {pos.units} | toplam {pos.qty:.6f} ort {pos.entry_price:.4f} | stop {pos.stop:.4f}"
        log.info(msg)
        self.notify.send(msg)

    def _partial(self, sym: str, qty: float, price: float, sp: dict) -> None:
        """Kismi kar alma: pozisyonun bir kismini satar, kalan iz suren stop ile kosar."""
        pos = self.positions[sym]
        fill = self.executor.sell(sym, qty, price)
        fee_share = pos.entry_fee * (fill.qty / pos.qty)
        pnl = fill.price * fill.qty - fill.fee - pos.entry_price * fill.qty - fee_share
        pos.realized += pnl
        pos.reduce(fill.qty)
        if sp.get("partial_move_be", True):
            pos.stop = max(pos.stop, pos.entry_price * (1 + float(sp.get("breakeven_buffer", 0.003))))
        self.pf.update_position(pos)
        self.pf.log_order(sym, "SELL", fill.qty, fill.price, fill.fee, fill.order_id, "PARTIAL kismi kar")
        msg = f"KISMI SATIS {sym} | {fill.qty:.6f} @ {fill.price:.4f} | PnL {pnl:+.2f} {self.quote} | kalan {pos.qty:.6f} | stop {pos.stop:.4f}"
        log.info(msg)
        self.notify.send(msg)

    def _close(self, sym: str, price: float, reason: str) -> None:
        pos = self.positions[sym]
        fill = self.executor.sell(sym, pos.qty, price)
        pnl = fill.price * fill.qty - fill.fee - pos.entry_price * pos.qty - pos.entry_fee + pos.realized
        self.pf.close_position(pos, fill.price, pnl, reason)
        self.last_exit[sym] = datetime.now(timezone.utc)
        self.pf.log_order(sym, "SELL", fill.qty, fill.price, fill.fee, fill.order_id, reason)
        del self.positions[sym]
        pct = pnl / (pos.entry_price * pos.qty)
        msg = f"SATIS {sym} | {fill.qty:.6f} @ {fill.price:.4f} | {reason} | PnL {pnl:+.2f} {self.quote} ({pct:+.2%})"
        log.info(msg)
        self.notify.send(msg)

    # ---------- tek tur ----------
    def step(self) -> None:
        pairs = self.s.pairs
        prices: dict[str, float] = {sym: self.ex.fetch_price(sym) for sym in pairs}

        # 0) panelden dagilim degismis mi
        new_alloc = self._load_allocation()
        if new_alloc != self.allocation:
            self.allocation = new_alloc
            txt = ", ".join(f"{self.s.profiles[n].label} %{v * 100:.0f}" for n, v in new_alloc.items())
            log.info("dagilim guncellendi: %s", txt)
            self.notify.send(f"Dagilim guncellendi: {txt}")

        # 1) acik pozisyonlarda anlik stop/TP kontrolu (mum kapanisini beklemeden)
        for sym in list(self.positions):
            px = prices.get(sym)
            if px is None:
                px = self.ex.fetch_price(sym)
            hit = check_exit(self.positions[sym], px, px)
            if hit:
                self._close(sym, px, hit[0])

        # 2) yeni kapanmis mum var mi -> sinyal
        equity = self.equity(prices)
        if self.guard.roll_day(equity):
            self.notify.send(f"Yeni gun. Sermaye: {equity:.2f} {self.quote}")
        if self.guard.check_halt(equity):
            self._halt()
            return

        now = time.time()
        for sym in pairs:
            if now < self.next_check.get(sym, 0.0):
                continue
            df = fetch_recent(self.data_ex, sym, self.tf, self.s.loop["candles_needed"])
            if df.empty:
                continue
            last_ts = df["timestamp"].iloc[-1]
            # bir sonraki mum kapanisina kadar bu cifti tekrar sorgulama
            self.next_check[sym] = last_ts.timestamp() + 2 * self.tf_ms / 1000 + 5
            if self.last_bar.get(sym) == last_ts:
                continue
            self.last_bar[sym] = last_ts
            sp = self.s.strategy_for(sym)
            prepared = prepare(df, sp)
            row = prepared.iloc[-1]
            in_pos = sym in self.positions
            sig = evaluate_bar(row, in_pos)
            log.info("%s mum %s kapandi | close=%.4f rsi=%.1f atr=%.4f | %s", sym, last_ts, row["close"], row["rsi"], row["atr"], sig.action)

            if in_pos:
                pos = self.positions[sym]
                if sig.action == "SELL":
                    self._close(sym, prices[sym], "SIGNAL")
                elif sp.get("trailing", True) and sig.atr > 0:
                    part = check_partial(pos, float(row["high"]), sig.atr, sp)
                    if part:
                        self._partial(sym, part[0], prices[sym], sp)
                    old = pos.stop
                    update_stop(pos, float(row["high"]), sig.atr, sp)
                    if pos.stop != old:
                        self.pf.update_stops(pos)
                        log.info("%s iz suren stop %.4f -> %.4f", sym, old, pos.stop)
                    max_units = int(sp.get("pyramid_max_units", 1))
                    if pos.units < max_units and not pos.partial_done and self.guard.can_open_new(equity)[0]:
                        ref = pos.last_add_price or pos.entry_price
                        if float(row["close"]) >= ref + float(sp.get("pyramid_step_atr", 1.0)) * sig.atr:
                            self._add_unit(sym, prices[sym], equity)
            elif sig.action == "BUY":
                ok, why = self.guard.can_open_new(equity)
                if not ok:
                    log.warning("%s sinyal var ama giris engellendi: %s", sym, why)
                    continue
                if len(self.positions) >= self.s.risk["max_open_positions"]:
                    log.info("%s sinyal var ama hesap geneli max acik pozisyon dolu", sym)
                    continue
                if sig.atr <= 0:
                    continue
                self._open(sym, prices[sym], sig.atr, sig.reason, equity)

        equity = self.equity(prices)
        self.pf.snapshot_equity(equity, self.executor.free_cash())
        self._persist_guard()

    def _halt(self) -> None:
        msg = f"BOT DURDU: {self.guard.halt_reason}. Acik pozisyonlar korunuyor, manuel kontrol gerekli."
        log.error(msg)
        self.notify.send(msg)

    # ---------- ana dongu ----------
    def run(self) -> None:
        poll = self.s.loop["poll_seconds"]
        while True:
            try:
                self.step()
                self.guard.record_success()
            except KeyboardInterrupt:
                log.info("kullanici durdurdu")
                self.notify.send("Bot kullanici tarafindan durduruldu.")
                break
            except Exception as e:
                log.exception("dongu hatasi: %s", e)
                self.notify.send(f"HATA: {type(e).__name__}: {e}")
                if self.guard.record_error():
                    self._halt()
            if self.guard.halted:
                log.error("bot durduruldu, cikiliyor")
                break
            time.sleep(poll)
