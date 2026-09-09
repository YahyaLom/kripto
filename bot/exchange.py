"""ccxt sarmalayici. Modlar: public (anahtarsiz veri), testnet, live."""

from __future__ import annotations

import logging
import time
from typing import Any

import ccxt

log = logging.getLogger("bot.exchange")

RETRYABLE = (ccxt.NetworkError, ccxt.ExchangeNotAvailable, ccxt.RequestTimeout, ccxt.DDoSProtection)


class Exchange:
    def __init__(self, exchange_id: str, mode: str, api_key: str | None = None, secret: str | None = None):
        if mode not in ("public", "testnet", "live"):
            raise ValueError(f"gecersiz borsa modu: {mode}")
        self.mode = mode
        cls = getattr(ccxt, exchange_id)
        opts: dict[str, Any] = {
            "enableRateLimit": True,
            "options": {"defaultType": "spot", "adjustForTimeDifference": True},
        }
        if mode in ("testnet", "live"):
            if not api_key or not secret:
                raise RuntimeError(f"{mode} modu icin API anahtari ve secret gerekli (.env dosyasi)")
            opts["apiKey"] = api_key
            opts["secret"] = secret
        self.client = cls(opts)
        if mode == "testnet":
            self.client.set_sandbox_mode(True)
        self._markets: dict | None = None

    # ---------- yardimci ----------
    def _retry(self, fn, *args, attempts: int = 4, **kwargs):
        delay = 1.0
        for i in range(attempts):
            try:
                return fn(*args, **kwargs)
            except RETRYABLE as e:
                if i == attempts - 1:
                    raise
                log.warning("ag hatasi (%s), %.0fs sonra tekrar: %s", type(e).__name__, delay, e)
                time.sleep(delay)
                delay *= 2

    def load_markets(self) -> dict:
        if self._markets is None:
            self._markets = self._retry(self.client.load_markets)
        return self._markets

    def market(self, symbol: str) -> dict:
        return self.load_markets()[symbol]

    # ---------- veri ----------
    def fetch_ohlcv(self, symbol: str, timeframe: str, since: int | None = None, limit: int = 1000) -> list:
        return self._retry(self.client.fetch_ohlcv, symbol, timeframe, since, limit)

    def fetch_price(self, symbol: str) -> float:
        t = self._retry(self.client.fetch_ticker, symbol)
        return float(t["last"])

    def timeframe_ms(self, timeframe: str) -> int:
        return int(self.client.parse_timeframe(timeframe) * 1000)

    # ---------- hesap ----------
    def fetch_balance(self) -> dict:
        return self._retry(self.client.fetch_balance)

    def free_balance(self, asset: str) -> float:
        """Serbest bakiye.

        Borsa bakiye tablosunu vermezse SIFIR DONMEZ, hata firlatir. Eskiden
        sessizce 0.0 donuyordu; borsa kesintiye girdiginde sermaye oldugundan
        cok dusuk gorunup risk korumasini bosuna tetikliyordu.
        """
        bal = self.fetch_balance()
        free = bal.get("free")
        if not isinstance(free, dict) or not free:
            raise ccxt.ExchangeError("borsa serbest bakiye tablosunu dondurmedi, bakiye okunamadi")
        return float(free.get(asset) or 0.0)

    # ---------- emir ----------
    def round_amount(self, symbol: str, amount: float) -> float:
        return float(self.client.amount_to_precision(symbol, amount))

    def min_order_check(self, symbol: str, amount: float, price: float) -> tuple[bool, str]:
        m = self.market(symbol)
        lim = m.get("limits", {})
        min_amt = (lim.get("amount") or {}).get("min")
        min_cost = (lim.get("cost") or {}).get("min")
        if min_amt and amount < min_amt:
            return False, f"miktar {amount} < min {min_amt}"
        if min_cost and amount * price < min_cost:
            return False, f"tutar {amount * price:.2f} < min {min_cost}"
        return True, ""

    def market_buy(self, symbol: str, amount: float) -> dict:
        return self._retry(self.client.create_market_buy_order, symbol, amount)

    def market_sell(self, symbol: str, amount: float) -> dict:
        return self._retry(self.client.create_market_sell_order, symbol, amount)

    def fetch_order(self, order_id: str, symbol: str) -> dict:
        return self._retry(self.client.fetch_order, order_id, symbol)
