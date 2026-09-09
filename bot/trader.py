"""Canli dongu: paper / testnet / live modlarinin ortak motoru (profil ve butce dagilimi destekli)."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from datetime import datetime, timezone

import pandas as pd

from bot.config import DB_PATH, Settings, normalize_allocation
from bot.data import fetch_recent
from bot.exchange import RETRYABLE, Exchange
from bot.executor import LiveExecutor, PaperExecutor
from bot.notifier import Notifier
from bot.portfolio import Portfolio
from bot.risk import Position, RiskGuard, check_exit, check_partial, initial_stops, size_position, update_stop
from bot.strategy import evaluate_bar, prepare
from bot.telegram_komut import isaret, para, sebep_metni, yuzde

log = logging.getLogger("bot.trader")
MIN_ORDER_USDT = 10.0

# Bir olcumde sermayenin bu orandan fazla dusmesi gercek zarar degil, bozuk
# bakiye okumasi sayilir; o turda risk korumasi calistirilmaz.
MAX_EQUITY_DROP_PER_STEP = 0.25
# Durdurulmus bot, panelden devam komutu geldi mi diye bu sikligla bakar.
HALT_RECHECK_SECONDS = 60
# Borsa kesintisi ve veritabani kilidi botun arizasi degildir: ardisik hata
# sayacina yazilmaz, sadece beklenir.
GECICI_HATALAR = RETRYABLE + (sqlite3.OperationalError,)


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
        self._son_fiyatlar: dict[str, float] = {}
        self.next_check: dict[str, float] = {}      # sym -> bir sonraki mum kontrol zamani (epoch sn)
        self.last_exit: dict[str, datetime] = portfolio.last_exit_times()
        self.allocation = self._load_allocation()

        self.last_good_equity = portfolio.get_float("last_equity", 0.0) or None
        equity, nakit, poz_deger = self.equity_detay()
        r = settings.risk
        self.guard = RiskGuard(
            daily_loss_limit=r["daily_loss_limit"],
            max_drawdown_limit=r["max_drawdown_limit"],
            max_consecutive_errors=r["max_consecutive_errors"],
            peak_equity=portfolio.get_float("peak_equity", equity),
            day_start_equity=portfolio.get_float("day_start_equity", equity),
            day=portfolio.get_state("day", datetime.now(timezone.utc).strftime("%Y-%m-%d")),
        )
        if portfolio.get_state("halted", "0") == "1":
            self.guard.halted = True
            self.guard.halt_reason = portfolio.get_state("halt_reason", "onceki durus") or "onceki durus"
        self._persist_guard()
        alloc_txt = ", ".join(f"{settings.profiles[n].label} %{v * 100:.0f}" for n, v in self.allocation.items())
        log.info("%s baslatildi | sermaye=%.2f %s (nakit %.2f + pozisyon %.2f) | acik pozisyon=%d | %d cift | dagilim: %s",
                 mode.upper(), equity, self.quote, nakit, poz_deger, len(self.positions), len(settings.pairs), alloc_txt)
        if self.guard.halted:
            log.error("bot onceki durustan beri duruyor (%s), islem yapmayacak", self.guard.halt_reason)
        else:
            self.notify.send(
                f"\U0001f680 Bot başladı ({mode})\n"
                f"Sermaye: {para(equity)} {self.quote} (nakit {para(nakit)} + coin {para(poz_deger)})\n"
                f"Açık pozisyon: {len(self.positions)} · dağılım: {alloc_txt}\n"
                f"Komut listesi için @info yaz."
            )

        # Telegram komut dinleyici: kullanici @cuzdan, @kripto gibi mesajlar yazip
        # cevap alabilsin. Ayri bir is parcaciginda, kendi baglantilariyla calisir.
        self.komut_dinleyici = None
        if self.notify.enabled:
            try:
                from bot.telegram_komut import baslat as _komut_baslat
                self.komut_dinleyici = _komut_baslat(
                    self.notify.token, self.notify.chat_id, DB_PATH, mode, self.quote, settings.exchange["id"]
                )
            except Exception as e:
                log.warning("Telegram komut dinleyici baslatilamadi: %s", e)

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

    def equity_detay(self, prices: dict[str, float] | None = None) -> tuple[float, float, float]:
        """(toplam sermaye, nakit, acik pozisyonlarin degeri) doner."""
        nakit = self.executor.free_cash()
        poz_deger = 0.0
        for sym, pos in self.positions.items():
            px = prices[sym] if prices and sym in prices else self.ex.fetch_price(sym)
            poz_deger += pos.value(px)
        return nakit + poz_deger, nakit, poz_deger

    def equity(self, prices: dict[str, float] | None = None) -> float:
        return self.equity_detay(prices)[0]

    def _equity_guvenilir(self, equity: float, nakit: float, poz_deger: float) -> bool:
        """Bir olcumde makul olmayan dusus varsa veri bozuktur, guard calismasin."""
        ref = self.last_good_equity
        if not ref or ref <= 0:
            return True
        if equity < ref * (1 - MAX_EQUITY_DROP_PER_STEP):
            log.error(
                "sermaye olcumu supheli: %.2f (onceki %.2f | nakit %.2f | pozisyon degeri %.2f | acik pozisyon %d). "
                "Bu tur atlandi, risk korumasi calistirilmadi.",
                equity, ref, nakit, poz_deger, len(self.positions),
            )
            self.notify.send("Sermaye olcumu supheli geldi, bot bu turu atladi. Borsa bakiye dondurmuyor olabilir.")
            return False
        return True

    def _cuzdan_satiri(self) -> str:
        """Bildirimlerin sonuna eklenen guncel cuzdan ozeti."""
        try:
            toplam, nakit, poz = self.equity_detay(self._son_fiyatlar)
            return f"Güncel cüzdan: {para(toplam)} {self.quote} (nakit {para(nakit)} + coin {para(poz)})"
        except Exception as e:
            log.warning("cuzdan ozeti hesaplanamadi: %s", e)
            return ""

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
        tp_txt = para(tp, 4) if tp != float("inf") else "yok (iz süren stop)"
        tutar = fill.qty * fill.price
        coin = sym.split("/")[0]
        log.info("ALIM %s [%s] | %.6f @ %.4f | tutar %.2f | stop %.4f | %s",
                 sym, prof.label, fill.qty, fill.price, tutar, stop, reason)
        self.notify.send(
            f"\U0001f7e2 ALIŞ · {sym}\n"
            f"{para(tutar)} {self.quote} karşılığında {para(fill.qty, 6)} {coin} alındı\n"
            f"Fiyat {para(fill.price, 4)} · stop {para(stop, 4)} · hedef {tp_txt}\n"
            f"Sebep: {reason}\n"
            f"{self._cuzdan_satiri()}"
        )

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
        coin = sym.split("/")[0]
        log.info("KADEME %s [%s] | +%.6f @ %.4f | kademe %d | toplam %.6f ort %.4f",
                 sym, prof.label, fill.qty, fill.price, pos.units, pos.qty, pos.entry_price)
        self.notify.send(
            f"\U0001f535 EK ALIŞ · {sym}\n"
            f"{para(fill.qty * fill.price)} {self.quote} karşılığında {para(fill.qty, 6)} {coin} daha alındı "
            f"({pos.units}. kademe)\n"
            f"Fiyat {para(fill.price, 4)} · toplam {para(pos.qty, 6)} {coin} · ortalama {para(pos.entry_price, 4)}\n"
            f"Stop {para(pos.stop, 4)}\n"
            f"{self._cuzdan_satiri()}"
        )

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
        coin = sym.split("/")[0]
        etiket = "Kâr" if pnl >= 0 else "Zarar"
        log.info("KISMI SATIS %s | %.6f @ %.4f | PnL %+.2f | kalan %.6f", sym, fill.qty, fill.price, pnl, pos.qty)
        self.notify.send(
            f"\U0001f7e1 KISMİ SATIŞ · {sym}\n"
            f"{para(fill.qty, 6)} {coin} satıldı, {para(fill.price * fill.qty)} {self.quote} karşılığında\n"
            f"{etiket}: {isaret(pnl)} {self.quote}\n"
            f"Kalan {para(pos.qty, 6)} {coin} · stop {para(pos.stop, 4)}\n"
            f"{self._cuzdan_satiri()}"
        )

    def _close(self, sym: str, price: float, reason: str) -> None:
        pos = self.positions[sym]
        fill = self.executor.sell(sym, pos.qty, price)
        pnl = fill.price * fill.qty - fill.fee - pos.entry_price * pos.qty - pos.entry_fee + pos.realized
        self.pf.close_position(pos, fill.price, pnl, reason)
        self.last_exit[sym] = datetime.now(timezone.utc)
        self.pf.log_order(sym, "SELL", fill.qty, fill.price, fill.fee, fill.order_id, reason)
        del self.positions[sym]
        pct = pnl / (pos.entry_price * pos.qty)
        coin = sym.split("/")[0]
        simge = "\U0001f534" if pnl < 0 else "\U0001f7e2"
        etiket = "Zarar" if pnl < 0 else "Kâr"
        log.info("SATIS %s | %.6f @ %.4f | %s | PnL %+.2f (%+.2f%%)",
                 sym, fill.qty, fill.price, reason, pnl, pct * 100)
        self.notify.send(
            f"{simge} SATIŞ · {sym}\n"
            f"{para(fill.qty, 6)} {coin} satıldı, {para(fill.price * fill.qty)} {self.quote} karşılığında\n"
            f"{etiket}: {isaret(pnl)} {self.quote} ({yuzde(pct)})\n"
            f"Sebep: {sebep_metni(reason)}\n"
            f"{self._cuzdan_satiri()}"
        )

    # ---------- tek tur ----------
    def step(self) -> None:
        pairs = self.s.pairs
        prices: dict[str, float] = {sym: self.ex.fetch_price(sym) for sym in pairs}
        self._son_fiyatlar = prices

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
        equity, nakit, poz_deger = self.equity_detay(prices)
        if not self._equity_guvenilir(equity, nakit, poz_deger):
            return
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

        equity, nakit, _ = self.equity_detay(prices)
        self.pf.snapshot_equity(equity, nakit)
        self.pf.set_state("last_equity", str(equity))
        self.last_good_equity = equity
        self._persist_guard()

    def _halt(self) -> None:
        msg = f"BOT DURDU: {self.guard.halt_reason}. Acik pozisyonlar korunuyor, manuel kontrol gerekli."
        log.error(msg)
        self.pf.set_state("halted", "1")
        self.pf.set_state("halt_reason", self.guard.halt_reason)
        self.notify.send(msg)

    # ---------- ana dongu ----------
    def run(self) -> None:
        poll = self.s.loop["poll_seconds"]
        while True:
            # Panelden elle durdurulmus olabilir; bayrak her turda okunur.
            try:
                if not self.guard.halted and self.pf.get_state("halted", "0") == "1":
                    self.guard.halted = True
                    self.guard.halt_reason = self.pf.get_state("halt_reason") or "panelden durduruldu"
            except Exception as e:
                log.warning("durus bayragi okunamadi: %s", e)
            if self.guard.halted:
                self._bekle()
                continue
            try:
                self.step()
                self.guard.record_success()
            except KeyboardInterrupt:
                log.info("kullanici durdurdu")
                self.notify.send("Bot kullanici tarafindan durduruldu.")
                return
            except Exception as e:
                if isinstance(e, GECICI_HATALAR):
                    log.warning("gecici sorun, dongu bekliyor: %s: %s", type(e).__name__, e)
                    self.notify.send(f"Gecici sorun ({type(e).__name__}). Bot bekliyor, kendi kendine toparlanacak.")
                    time.sleep(min(300, poll * 4))
                    continue
                log.exception("dongu hatasi: %s", e)
                self.notify.send(f"HATA: {type(e).__name__}: {e}")
                if self.guard.record_error():
                    self._halt()
                    continue
            time.sleep(poll)

    def _bekle(self) -> None:
        """Durdurulmus bot surecten CIKMAZ, bekler.

        Eskiden durunca surec kapaniyordu. Docker konteyneri hemen yeniden
        baslatiyor, bot ayni noktada tekrar duruyor ve her turda iki Telegram
        mesaji gidiyordu; sonsuz dongu buydu. Artik surec ayakta kalir ve
        panelden devam ettirilene kadar bekler.
        """
        log.error("bot bekleme kipinde (%s). Panelden devam ettirilebilir.", self.guard.halt_reason)
        while True:
            time.sleep(HALT_RECHECK_SECONDS)
            try:
                if self.pf.get_state("halted", "0") != "1":
                    self.guard.halted = False
                    self.guard.halt_reason = ""
                    self.guard.halt_strikes = 0
                    self.guard.consecutive_errors = 0
                    log.info("durus kaldirildi, islem dongusune donuluyor")
                    self.notify.send("Bot devam ettirildi.")
                    return
            except Exception as e:
                log.warning("durus durumu okunamadi: %s", e)
