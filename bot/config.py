"""Ayar yukleme: config/settings.yaml + .env"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "settings.yaml"
DATA_DIR = ROOT / "data"
LOG_DIR = ROOT / "logs"
DB_PATH = ROOT / "data" / "bot.db"

VALID_MODES = ("backtest", "paper", "testnet", "live")
PROFILE_RISK_KEYS = ("risk_per_trade", "max_open_positions", "max_pair_allocation", "sizing_mode", "fraction_of_budget")


@dataclass
class Profile:
    """Bir coin grubu: kendi ciftleri, (birlestirilmis) strateji ve risk parametreleri."""

    name: str
    label: str
    pairs: list[str]
    strategy: dict = field(default_factory=dict)
    risk: dict = field(default_factory=dict)


def normalize_allocation(alloc: dict[str, float], names: list[str]) -> dict[str, float]:
    """Eksik profilleri 0 yapar, toplami 1'e getirir. Hepsi 0 ise esit boler."""
    out = {n: max(0.0, float(alloc.get(n, 0.0) or 0.0)) for n in names}
    total = sum(out.values())
    if total <= 0:
        return {n: 1.0 / len(names) for n in names}
    return {n: v / total for n, v in out.items()}


class Settings:
    """settings.yaml icerigini sunar. Profil bazli parametrelere strategy_for / risk_for ile ulasilir."""

    def __init__(self, raw: dict[str, Any]):
        self._raw = raw
        self.exchange: dict = raw["exchange"]
        self.timeframe: str = raw["timeframe"]
        self.strategy: dict = raw["strategy"]
        self.risk: dict = raw["risk"]
        self.backtest: dict = raw["backtest"]
        self.paper: dict = raw["paper"]
        self.testnet: dict = raw.get("testnet") or {}
        self.live: dict = raw.get("live") or {}
        self.loop: dict = raw["loop"]
        self.optimize: dict = raw.get("optimize", {})

        self.profiles: dict[str, Profile] = {}
        raw_profiles = raw.get("profiles") or {"all": {"label": "Tum coinler", "pairs": raw.get("pairs", [])}}
        for name, p in raw_profiles.items():
            strat = dict(self.strategy)
            strat.update(p.get("strategy") or {})
            risk = {k: self.risk[k] for k in PROFILE_RISK_KEYS if k in self.risk}
            risk.update({k: v for k, v in (p.get("risk") or {}).items() if k in PROFILE_RISK_KEYS})
            self.profiles[name] = Profile(name, p.get("label", name), list(p.get("pairs") or []), strat, risk)
        self.allocation: dict[str, float] = normalize_allocation(raw.get("allocation") or {}, list(self.profiles))
        self._validate()

    # ---------- profil erisimi ----------
    @property
    def pairs(self) -> list[str]:
        out: list[str] = []
        for p in self.profiles.values():
            out.extend(s for s in p.pairs if s not in out)
        return out

    def restrict_pairs(self, pairs: list[str]) -> None:
        """--pair ile verilen alt kumeye indirger."""
        for p in self.profiles.values():
            p.pairs = [s for s in p.pairs if s in pairs]

    def profile_of(self, symbol: str) -> Profile:
        for p in self.profiles.values():
            if symbol in p.pairs:
                return p
        raise KeyError(f"{symbol} hicbir profilde yok")

    def strategy_for(self, symbol: str) -> dict:
        return self.profile_of(symbol).strategy

    def risk_for(self, symbol: str) -> dict:
        return self.profile_of(symbol).risk

    def _validate(self) -> None:
        for p in self.profiles.values():
            s = p.strategy
            if s["ema_fast"] >= s["ema_slow"]:
                raise ValueError(f"{p.name}: ema_fast, ema_slow'dan kucuk olmali")
            if s["ema_slow"] >= s["ema_trend"]:
                raise ValueError(f"{p.name}: ema_slow, ema_trend'den kucuk olmali")
            if not (0 < p.risk["risk_per_trade"] <= 0.05):
                raise ValueError(f"{p.name}: risk_per_trade 0 ile 0.05 arasinda olmali")
            if self.loop["candles_needed"] <= s["ema_trend"]:
                raise ValueError("loop.candles_needed, ema_trend'den buyuk olmali")

    def raw(self) -> dict[str, Any]:
        return self._raw


def load_settings(path: Path | None = None) -> Settings:
    path = path or CONFIG_PATH
    with open(path, "r", encoding="utf-8") as f:
        return Settings(yaml.safe_load(f))


class Credentials:
    """Ortam degiskenlerinden anahtarlar. Eksikse None."""

    def __init__(self) -> None:
        load_dotenv(ROOT / ".env")
        self.testnet_key = os.getenv("BINANCE_TESTNET_API_KEY") or None
        self.testnet_secret = os.getenv("BINANCE_TESTNET_SECRET") or None
        self.live_key = os.getenv("BINANCE_API_KEY") or None
        self.live_secret = os.getenv("BINANCE_SECRET") or None
        self.telegram_token = os.getenv("TELEGRAM_BOT_TOKEN") or None
        self.telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID") or None
        self.live_confirm = (os.getenv("LIVE_CONFIRM") or "no").strip().lower() == "yes"

    def for_mode(self, mode: str) -> tuple[str | None, str | None]:
        if mode == "testnet":
            return self.testnet_key, self.testnet_secret
        if mode == "live":
            return self.live_key, self.live_secret
        return None, None


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
