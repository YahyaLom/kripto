"""Emir yurutme. PaperExecutor sanal, LiveExecutor borsaya gercek emir gonderir (testnet veya live)."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from bot.exchange import Exchange

log = logging.getLogger("bot.executor")


@dataclass
class Fill:
    price: float
    qty: float
    fee: float          # quote cinsinden (USDT)
    order_id: str | None = None


class PaperExecutor:
    """Emirleri bot icinde simule eder, nakit bakiyeyi kendi tutar."""

    def __init__(self, ex: Exchange, cash: float, fee: float, slippage: float):
        self.ex = ex
        self.cash = cash
        self.fee_rate = fee
        self.slippage = slippage

    def free_cash(self) -> float:
        return self.cash

    def buy(self, symbol: str, qty: float, ref_price: float) -> Fill:
        price = ref_price * (1 + self.slippage)
        cost = price * qty
        fee = cost * self.fee_rate
        if cost + fee > self.cash:
            raise RuntimeError(f"paper: yetersiz nakit ({self.cash:.2f} < {cost + fee:.2f})")
        self.cash -= cost + fee
        return Fill(price, qty, fee)

    def sell(self, symbol: str, qty: float, ref_price: float) -> Fill:
        price = ref_price * (1 - self.slippage)
        gross = price * qty
        fee = gross * self.fee_rate
        self.cash += gross - fee
        return Fill(price, qty, fee)


class LiveExecutor:
    """
    Borsaya piyasa emri gonderir; gerceklesen fiyat/miktar/komisyonu doner.
    cash verilirse "bot kasasi" modu: bot hesabin tamamini degil, sadece kendi defterindeki nakdi kullanir
    (alimda duser, satista artar). Hesaptaki diger coinler/bakiye bot icin yok sayilir.
    """

    def __init__(self, ex: Exchange, quote: str, cash: float | None = None):
        self.ex = ex
        self.quote = quote
        self.cash = cash            # None = hesabin tum serbest bakiyesi

    @property
    def has_ledger(self) -> bool:
        return self.cash is not None

    def free_cash(self) -> float:
        real = self.ex.free_balance(self.quote)
        if self.cash is None:
            return real
        return max(0.0, min(self.cash, real))

    def _parse(self, order: dict, symbol: str, fallback_price: float) -> Fill:
        # Piyasa emri hemen dolar ama bazi borsalar detaylari fetch_order ile verir
        if order.get("filled") in (None, 0, 0.0) or order.get("average") in (None, 0):
            try:
                order = self.ex.fetch_order(order["id"], symbol)
            except Exception as e:
                log.warning("emir detayi alinamadi: %s", e)
        filled = float(order.get("filled") or order.get("amount") or 0.0)
        avg = float(order.get("average") or order.get("price") or fallback_price)
        fee = 0.0
        for f in order.get("fees") or ([order["fee"]] if order.get("fee") else []):
            if not f:
                continue
            cost = float(f.get("cost") or 0.0)
            cur = f.get("currency")
            if cur == self.quote:
                fee += cost
            elif cur and cur == symbol.split("/")[0]:
                fee += cost * avg          # base cinsinden komisyonu quote'a cevir
            else:
                fee += cost                 # BNB vb. -> yaklasik, kucuk hata kabul
        if fee == 0.0:
            fee = filled * avg * 0.001     # borsa bildirmediyse %0.1 varsay
        return Fill(avg, filled, fee, str(order.get("id")))

    def buy(self, symbol: str, qty: float, ref_price: float) -> Fill:
        qty = self.ex.round_amount(symbol, qty)
        ok, why = self.ex.min_order_check(symbol, qty, ref_price)
        if not ok:
            raise RuntimeError(f"emir kurali: {why}")
        order = self.ex.market_buy(symbol, qty)
        fill = self._parse(order, symbol, ref_price)
        if self.cash is not None:
            self.cash -= fill.qty * fill.price + fill.fee
        log.info("ALIM gerceklesti %s qty=%s fiyat=%.4f fee=%.4f id=%s", symbol, fill.qty, fill.price, fill.fee, fill.order_id)
        return fill

    def sell(self, symbol: str, qty: float, ref_price: float) -> Fill:
        qty = self.ex.round_amount(symbol, qty)
        # Elde komisyon kesintisi sonrasi biraz daha az olabilir -> bakiyeye gore kirp
        base = symbol.split("/")[0]
        have = self.ex.free_balance(base)
        if have < qty:
            qty = self.ex.round_amount(symbol, have)
        ok, why = self.ex.min_order_check(symbol, qty, ref_price)
        if not ok:
            raise RuntimeError(f"emir kurali: {why}")
        order = self.ex.market_sell(symbol, qty)
        fill = self._parse(order, symbol, ref_price)
        if self.cash is not None:
            self.cash += fill.qty * fill.price - fill.fee
        log.info("SATIS gerceklesti %s qty=%s fiyat=%.4f fee=%.4f id=%s", symbol, fill.qty, fill.price, fill.fee, fill.order_id)
        return fill
