"""Yerel web paneli: http://localhost:8080

Canli sekme : param nerede (nakit + coinler), dagilim ayari (buyuk/kucuk coin yuzdesi), profil ozeti,
              acik pozisyonlar, sinyal durumu, islem gecmisi, sermaye grafigi, log.
Senaryo sekme: "X tarihinde Y dolarla, su dagilimla baslasaydim" backtest'i, her islem listelenir.
Sadece standart kutuphane + mevcut bot modulleri; ek bagimlilik yok.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pandas as pd

from bot.backtest import run_backtest
from bot.config import DB_PATH, LOG_DIR, Credentials, load_settings, normalize_allocation
from bot.data import fetch_recent, load_history
from bot.exchange import Exchange
from bot.portfolio import Portfolio
from bot.strategy import prepare

log = logging.getLogger("bot.dashboard")
PORT = 8080

# --- Sunucuda calisirken: dinlenecek adres, port ve panel parolasi ---
# Yerelde hicbiri tanimli degil -> eskisi gibi 127.0.0.1:8080, parolasiz.
PANEL_HOST = os.getenv("PANEL_HOST", "127.0.0.1")
PANEL_PORT = int(os.getenv("PANEL_PORT", str(PORT)))
PANEL_USER = os.getenv("PANEL_USER", "")
PANEL_PASS = os.getenv("PANEL_PASS", "")


def auth_ok(header: str | None) -> bool:
    """PANEL_USER/PANEL_PASS tanimli degilse parola sorulmaz (yerel kullanim)."""
    if not (PANEL_USER and PANEL_PASS):
        return True
    if not header or not header.startswith("Basic "):
        return False
    try:
        raw = base64.b64decode(header[6:]).decode("utf-8")
    except Exception:
        return False
    user, _, pw = raw.partition(":")
    return secrets.compare_digest(user, PANEL_USER) and secrets.compare_digest(pw, PANEL_PASS)

_settings = load_settings()
_ex = Exchange(_settings.exchange["id"], "public")
_cache: dict = {}
_keyed: dict = {}
_lock = threading.Lock()


# ---------------------------------------------------------------- yardimci
def _db():
    if not DB_PATH.exists():
        return None
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, check_same_thread=False, timeout=30.0)
    conn.execute("PRAGMA busy_timeout=30000")
    conn.row_factory = sqlite3.Row
    return conn


def _cached(key: str, ttl: int, fn):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _lock:
        _cache[key] = (time.time(), val)
    return val


def _keyed_ex(mode: str) -> Exchange | None:
    """testnet/live bakiyesi icin anahtarli borsa baglantisi (yalnizca okuma icin kullanilir)."""
    if mode == "paper":
        return None
    with _lock:
        if mode in _keyed:
            return _keyed[mode]
    creds = Credentials()
    key, secret = creds.for_mode(mode)
    ex = None
    if key and secret:
        try:
            ex = Exchange(_settings.exchange["id"], mode, key, secret)
            ex.load_markets()
        except Exception as e:
            log.warning("%s bakiye baglantisi kurulamadi: %s", mode, e)
            ex = None
    with _lock:
        _keyed[mode] = ex
    return ex


def _prices() -> dict[str, float]:
    return _cached("prices", 30, lambda: {p: _ex.fetch_price(p) for p in _settings.pairs})


def _signals() -> list[dict]:
    def build():
        out = []
        for sym in _settings.pairs:
            sp = _settings.strategy_for(sym)
            df = prepare(fetch_recent(_ex, sym, _settings.timeframe, _settings.loop["candles_needed"]), sp)
            r = df.iloc[-1]
            ups = df[df["buy_signal"]]["timestamp"]
            out.append({
                "symbol": sym, "profile": _settings.profile_of(sym).name,
                "bar": r["timestamp"].isoformat(),
                "close": float(r["close"]), "ema_fast": float(r["ema_fast"]), "ema_slow": float(r["ema_slow"]),
                "ema_trend": float(r["ema_trend"]), "rsi": float(r["rsi"]), "atr": float(r["atr"]),
                "trend_up": bool(r["close"] > r["ema_trend"]),
                "fast_above_slow": bool(r["ema_fast"] > r["ema_slow"]),
                "rsi_ok": bool(sp["rsi_min"] <= r["rsi"] <= sp["rsi_max"]),
                "last_buy_signal": ups.iloc[-1].isoformat() if len(ups) else None,
                "stop_if_buy_now": float(r["close"] - sp["atr_stop_mult"] * r["atr"]),
            })
        return out
    return _cached("signals", 120, build)


def _balances(mode: str) -> dict[str, float] | None:
    ex = _keyed_ex(mode)
    if ex is None:
        return None

    def build():
        bal = ex.fetch_balance()
        total = bal.get("total", {}) or {}
        return {k: float(v) for k, v in total.items() if v and float(v) > 0}
    try:
        return _cached(f"bal:{mode}", 60, build)
    except Exception as e:
        log.warning("bakiye alinamadi: %s", e)
        return None


def _log_tail(mode: str, n: int = 40) -> list[str]:
    files = sorted(LOG_DIR.glob(f"{mode}_*.log"))
    if not files:
        return []
    with open(files[-1], encoding="utf-8", errors="replace") as f:
        return [ln.rstrip() for ln in f.readlines()[-n:]]


def _allocation() -> dict[str, float]:
    conn = _db()
    names = list(_settings.profiles)
    if conn:
        r = conn.execute("SELECT value FROM state WHERE mode='global' AND key='allocation'").fetchone()
        conn.close()
        if r:
            try:
                return normalize_allocation(json.loads(r["value"]), names)
            except Exception:
                pass
    return dict(_settings.allocation)


def set_allocation(pcts: dict[str, float]) -> dict[str, float]:
    alloc = normalize_allocation(pcts, list(_settings.profiles))
    Portfolio(DB_PATH, "global").set_global("allocation", json.dumps(alloc))
    return alloc


def set_halted(mode: str, halted: bool) -> None:
    """Durdurulmus botu panelden devam ettirir (veya elle durdurur).

    Bot bu bayragi dakikada bir okur; True ise islem yapmaz, False olunca
    kaldigi yerden devam eder.
    """
    pf = Portfolio(DB_PATH, mode)
    pf.set_state("halted", "1" if halted else "0")
    if not halted:
        pf.set_state("halt_reason", "")


# ---------------------------------------------------------------- al-tut karsilastirmasi
def _al_tut_serisi(equity: list) -> list:
    """Bot yerine ilk gun ayni parayla coinleri alip bekleseydik ne olurdu.

    Baslangic parasi botun ilk sermaye kaydidir. Para panelde secili dagilima
    gore profillere, her profil icinde esit sekilde coinlere bolunur; hic
    yatirilmayan kisim nakit olarak sabit kalir.
    """
    if len(equity) < 2:
        return []
    try:
        bas_ts = pd.Timestamp(equity[0][0])
        bas_ts = bas_ts.tz_localize("UTC") if bas_ts.tzinfo is None else bas_ts.tz_convert("UTC")
        bas_para = float(equity[0][1])
        if bas_para <= 0:
            return []

        alloc = _allocation()
        agirlik: dict[str, float] = {}
        for ad, prof in _settings.profiles.items():
            pay = alloc.get(ad, 0.0)
            if pay <= 0 or not prof.pairs:
                continue
            for sym in prof.pairs:
                agirlik[sym] = agirlik.get(sym, 0.0) + pay / len(prof.pairs)
        if not agirlik:
            return []

        idx = pd.DatetimeIndex([pd.Timestamp(t) for t, _ in equity])
        idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
        son_ts = idx[-1]

        gun = max(3, (pd.Timestamp.now(tz="UTC") - bas_ts).days + 3)
        ex = Exchange(_settings.exchange["id"], "public")
        anlik = _prices()
        toplam = None
        yatirilan = 0.0
        for sym, w in agirlik.items():
            try:
                df = load_history(ex, sym, _settings.timeframe, gun)
            except Exception as e:
                log.warning("al-tut icin %s verisi alinamadi: %s", sym, e)
                continue
            s = df.set_index("timestamp")["close"]
            if s.index.tz is None:
                s.index = s.index.tz_localize("UTC")
            # Giris fiyati: baslangic anindan onceki son kapanmis mum
            oncekiler = s.index[s.index <= bas_ts]
            ilk_ts = oncekiler[-1] if len(oncekiler) else (s.index[0] if len(s) else None)
            if ilk_ts is None:
                continue
            s = s[s.index >= ilk_ts]
            # Gun ici hareket gorunsun diye son fiyat da eklenir
            su_anki = anlik.get(sym)
            if su_anki:
                s = pd.concat([s, pd.Series({son_ts: float(su_anki)})])
            s = s[~s.index.duplicated(keep="last")].sort_index()
            if s.empty:
                continue
            deger = bas_para * w * (s / float(s.iloc[0]))
            toplam = deger if toplam is None else toplam.add(deger, fill_value=0.0)
            yatirilan += w
        if toplam is None or toplam.empty:
            return []
        toplam = toplam + bas_para * max(0.0, 1.0 - yatirilan)

        birlesik = toplam.reindex(toplam.index.union(idx)).ffill().reindex(idx).ffill().bfill()
        return [[t.isoformat(), float(v)] for t, v in birlesik.items()]
    except Exception as e:
        log.warning("al-tut serisi hesaplanamadi: %s", e)
        return []


# ---------------------------------------------------------------- canli durum
def live_state(mode: str) -> dict:
    conn = _db()
    prices = _prices()
    quote = _settings.exchange["quote"]
    positions, trades, equity, state, orders, al_tut = [], [], [], {}, [], []
    if conn:
        for r in conn.execute("SELECT * FROM positions WHERE mode=? AND status='OPEN'", (mode,)):
            px = prices.get(r["symbol"], r["entry_price"])
            positions.append({
                "symbol": r["symbol"], "profile": _profile_name(r["symbol"]), "qty": r["qty"], "entry_price": r["entry_price"],
                "stop": r["stop"], "take_profit": r["take_profit"] if r["take_profit"] < 1e12 else None, "highest": r["highest"],
                "opened_at": r["opened_at"], "price": px, "cost": r["entry_price"] * r["qty"], "value": px * r["qty"],
                "units": (r["units"] if "units" in r.keys() else 1),
                "unrealized": (px - r["entry_price"]) * r["qty"], "unrealized_pct": px / r["entry_price"] - 1,
            })
        for r in conn.execute("SELECT * FROM positions WHERE mode=? AND status='CLOSED' ORDER BY closed_at DESC", (mode,)):
            trades.append({
                "symbol": r["symbol"], "profile": _profile_name(r["symbol"]), "qty": r["qty"], "entry_price": r["entry_price"],
                "exit_price": r["exit_price"], "cost": r["entry_price"] * r["qty"], "proceeds": (r["exit_price"] or 0) * r["qty"],
                "opened_at": r["opened_at"], "closed_at": r["closed_at"], "pnl": r["pnl"],
                "pnl_pct": r["pnl"] / (r["entry_price"] * r["qty"]) if r["qty"] else 0, "reason": r["reason"],
            })
        rows = conn.execute("SELECT ts, equity FROM equity WHERE mode=? ORDER BY ts", (mode,)).fetchall()
        step = max(1, len(rows) // 600)
        equity = [[r["ts"], r["equity"]] for r in rows[::step]]
        if equity:
            al_tut = _cached(f"altut:{mode}:{len(rows) // 50}", 900, lambda: _al_tut_serisi(equity))
        state = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM state WHERE mode=?", (mode,))}
        orders = [dict(r) for r in conn.execute("SELECT * FROM orders WHERE mode=? ORDER BY ts DESC LIMIT 50", (mode,))]
        conn.close()

    # --- param nerede ---
    holdings = []
    if mode == "paper":
        cash = float(state.get("cash", _settings.paper["initial_capital"]))
        holdings.append({"asset": quote, "amount": cash, "value": cash, "note": "nakit (sanal)"})
        for p in positions:
            holdings.append({"asset": p["symbol"].split("/")[0], "amount": p["qty"], "value": p["value"], "note": "bot pozisyonu"})
        balance_source = "paper"
    elif "cash" in state and (_settings.testnet if mode == "testnet" else _settings.live).get("capital"):
        # bot kasasi modu: sadece botun defteri
        cash = float(state["cash"])
        balance_source = "kasa"
        holdings.append({"asset": quote, "amount": cash, "value": cash, "note": "bot kasasi nakit"})
        for p in positions:
            holdings.append({"asset": p["symbol"].split("/")[0], "amount": p["qty"], "value": p["value"], "note": "bot pozisyonu"})
    else:
        bal = _balances(mode)
        if bal is None:
            cash = None
            balance_source = "yok"
        else:
            balance_source = "borsa"
            cash = bal.get(quote, 0.0)
            holdings.append({"asset": quote, "amount": cash, "value": cash, "note": "nakit"})
            bot_coins = {p["symbol"].split("/")[0]: p for p in positions}
            for sym in _settings.pairs:
                base = sym.split("/")[0]
                amt = bal.get(base, 0.0)
                if amt <= 0:
                    continue
                val = amt * prices.get(sym, 0.0)
                note = "bot pozisyonu" if base in bot_coins else "hesapta zaten vardi (bot almadi)"
                holdings.append({"asset": base, "amount": amt, "value": val, "note": note})
    total_equity = (equity[-1][1] if equity else None)
    if cash is not None:
        total_equity = cash + sum(p["value"] for p in positions)

    # --- profil ozeti ---
    alloc = _allocation()
    profiles = []
    for name, prof in _settings.profiles.items():
        pos_p = [p for p in positions if p["profile"] == name]
        trd_p = [t for t in trades if t["profile"] == name]
        share = alloc.get(name, 0.0)
        budget = (total_equity or 0.0) * share
        invested = sum(p["cost"] for p in pos_p)
        profiles.append({
            "name": name, "label": prof.label, "pairs": prof.pairs, "share": share, "budget": budget,
            "invested": invested, "free": max(0.0, budget - invested), "open": len(pos_p),
            "max_open": prof.risk["max_open_positions"], "risk_per_trade": prof.risk["risk_per_trade"],
            "atr_stop_mult": prof.strategy["atr_stop_mult"], "realized": sum(t["pnl"] for t in trd_p),
            "unrealized": sum(p["unrealized"] for p in pos_p), "n_trades": len(trd_p),
        })

    return {
        "mode": mode, "now": datetime.now(timezone.utc).isoformat(), "timeframe": _settings.timeframe, "quote": quote,
        "al_tut": al_tut,
        "pairs": _settings.pairs, "prices": prices, "positions": positions, "trades": trades,
        "equity": equity, "state": state, "orders": orders, "cash": cash, "total_equity": total_equity,
        "holdings": holdings, "balance_source": balance_source, "allocation": alloc, "profiles": profiles,
        "signals": _signals(), "log": _log_tail(mode), "risk": _settings.risk,
    }


def _profile_name(symbol: str) -> str:
    try:
        return _settings.profile_of(symbol).name
    except KeyError:
        return "-"


# ---------------------------------------------------------------- senaryo
def scenario(start: str, capital: float, pairs: list[str], major_pct: float | None) -> dict:
    s = _settings
    start_dt = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
    days = (datetime.now(timezone.utc) - start_dt).days + 60
    pairs = [p for p in pairs if p in s.pairs] or s.pairs
    data = {p: load_history(_ex, p, s.timeframe, days) for p in pairs}
    bt = s.backtest
    if major_pct is None:
        alloc = _allocation()
    else:
        others = [n for n in s.profiles if n != "major"]
        alloc = {"major": major_pct / 100.0}
        for n in others:
            alloc[n] = (1 - major_pct / 100.0) / len(others)
        alloc = normalize_allocation(alloc, list(s.profiles))
    res = run_backtest(data, s.strategy, s.risk, capital, bt["fee"], bt["slippage"], s.timeframe,
                       start=start_dt, profiles=s.profiles, allocation=alloc)

    # al-tut egrisi: sermaye ciftlere esit bolunur
    first = {p: float(df[df["timestamp"] >= pd.Timestamp(start_dt)]["close"].iloc[0]) for p, df in data.items()}
    bh = pd.Series(0.0, index=res.equity.index)
    for p, df in data.items():
        c = df.set_index("timestamp")["close"].reindex(res.equity.index, method="ffill")
        bh += capital / len(data) * (c / first[p])
    step = max(1, len(res.equity) // 600)
    return {
        "start": start, "capital": capital, "pairs": pairs, "allocation": alloc,
        "final": res.final_equity, "total_return": res.total_return, "buy_hold_return": res.buy_hold_return,
        "max_drawdown": res.max_drawdown, "sharpe": res.sharpe(s.timeframe), "n_trades": len(res.trades),
        "win_rate": res.win_rate, "profit_factor": res.profit_factor if res.profit_factor != float("inf") else None,
        "profiles": res.profile_summary(),
        "equity": [[ts.isoformat(), float(v)] for ts, v in res.equity.iloc[::step].items()],
        "buy_hold": [[ts.isoformat(), float(v)] for ts, v in bh.iloc[::step].items()],
        "monthly": [[ts.strftime("%Y-%m"), float(v)] for ts, v in res.monthly_returns().items()],
        "trades": [{
            "symbol": t.symbol, "profile": t.profile, "entry_time": t.entry_time.isoformat(), "exit_time": t.exit_time.isoformat(),
            "entry_price": t.entry_price, "exit_price": t.exit_price, "qty": t.qty, "cost": t.qty * t.entry_price,
            "proceeds": t.qty * t.exit_price, "pnl": t.pnl, "pnl_pct": t.pnl_pct, "reason": t.reason,
        } for t in res.trades],
    }


# ---------------------------------------------------------------- sunucu
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # sessiz
        pass

    def _require_auth(self) -> bool:
        if auth_ok(self.headers.get("Authorization")):
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="kriptoBot paneli"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def _json(self, obj, code=200):
        body = json.dumps(obj, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._require_auth():
            return
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/":
                body = HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/api/live":
                self._json(live_state(q.get("mode", ["testnet"])[0]))
            elif u.path == "/api/config":
                self._json({
                    "profiles": [{"name": n, "label": p.label, "pairs": p.pairs, "risk": p.risk,
                                  "atr_stop_mult": p.strategy["atr_stop_mult"]} for n, p in _settings.profiles.items()],
                    "allocation": _allocation(), "timeframe": _settings.timeframe, "risk": _settings.risk,
                })
            elif u.path == "/api/scenario":
                pairs = [p for p in q.get("pairs", [""])[0].split(",") if p]
                alloc = q.get("alloc", [None])[0]
                self._json(scenario(q.get("from", ["2025-06-01"])[0], float(q.get("capital", ["1000"])[0]), pairs,
                                    float(alloc) if alloc not in (None, "") else None))
            else:
                self._json({"error": "bulunamadi"}, 404)
        except Exception as e:
            log.exception("panel hatasi")
            self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    def do_POST(self):
        if not self._require_auth():
            return
        u = urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
            if u.path == "/api/allocation":
                alloc = set_allocation({k: float(v) for k, v in body.items()})
                log.info("dagilim guncellendi: %s", alloc)
                self._json({"ok": True, "allocation": alloc})
            elif u.path == "/api/halt":
                mode = str(body.get("mode") or "testnet")
                halted = bool(body.get("halted"))
                set_halted(mode, halted)
                log.info("%s modu %s", mode, "durduruldu" if halted else "devam ettirildi")
                self._json({"ok": True, "halted": halted})
            else:
                self._json({"error": "bulunamadi"}, 404)
        except Exception as e:
            log.exception("panel POST hatasi")
            self._json({"error": f"{type(e).__name__}: {e}"}, 500)


HTML = r"""<!doctype html>
<html lang="tr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>kriptoBot Paneli</title>
<style>
:root{color-scheme:light;--page:#f9f9f7;--surface:#fcfcfb;--ink:#0b0b0b;--ink2:#52514e;--muted:#898781;--grid:#e1e0d9;--axis:#c3c2b7;--border:rgba(11,11,11,.10);
--s1:#2a78d6;--s2:#eb6834;--good:#006300;--bad:#d03b3b}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--page:#0d0d0d;--surface:#1a1a19;--ink:#fff;--ink2:#c3c2b7;--muted:#898781;--grid:#2c2c2a;--axis:#383835;--border:rgba(255,255,255,.10);--s1:#3987e5;--s2:#d95926;--good:#0ca30c;--bad:#e66767}}
*{box-sizing:border-box}body{margin:0;background:var(--page);color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
header{display:flex;align-items:center;gap:16px;padding:12px 20px;border-bottom:1px solid var(--border);background:var(--surface);flex-wrap:wrap}
header h1{font-size:16px;margin:0}header .sp{flex:1}header small{color:var(--muted)}
.tabs button,select,input,button{font:inherit;padding:6px 12px;border:1px solid var(--border);background:var(--surface);color:var(--ink);border-radius:6px;cursor:pointer}
.tabs button.on{background:var(--s1);color:#fff;border-color:var(--s1)}button.primary{background:var(--s1);color:#fff;border-color:var(--s1)}
main{padding:16px 20px;max-width:1300px;margin:0 auto}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:16px}
.tile{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:12px 14px}
.tile .k{color:var(--muted);font-size:12px}.tile .v{font-size:22px;font-weight:600;margin-top:2px}.tile .d{font-size:12px;color:var(--ink2)}
.card{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:14px;margin-bottom:16px}
.card h2{font-size:14px;margin:0 0 10px;color:var(--ink2);font-weight:600}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}th,td{text-align:right;padding:6px 8px;border-bottom:1px solid var(--grid);white-space:nowrap}
th{color:var(--muted);font-weight:500;font-size:12px}td:first-child,th:first-child{text-align:left}.wrap{overflow-x:auto}
.pos{color:var(--good)}.neg{color:var(--bad)}.ok{color:var(--good)}.no{color:var(--muted)}
.chart{position:relative}.chart svg{width:100%;height:260px;display:block}
.tip{position:absolute;pointer-events:none;background:var(--surface);border:1px solid var(--border);border-radius:6px;padding:6px 8px;font-size:12px;box-shadow:0 2px 8px rgba(0,0,0,.15);display:none}
.legend{display:flex;gap:16px;font-size:12px;color:var(--ink2);margin-bottom:6px}.legend i{display:inline-block;width:14px;height:3px;vertical-align:middle;margin-right:6px;border-radius:2px}
pre{background:var(--page);border:1px solid var(--border);border-radius:6px;padding:10px;font-size:12px;overflow:auto;max-height:280px;margin:0}
.form{display:flex;gap:10px;flex-wrap:wrap;align-items:end;margin-bottom:14px}.form label{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted)}
.note{color:var(--muted);font-size:12px}.err{color:var(--bad)}
.alloc{display:flex;gap:14px;align-items:center;flex-wrap:wrap}.alloc input[type=range]{width:260px;padding:0}
.alloc .big{font-size:20px;font-weight:600;min-width:180px}
.bar{display:flex;height:10px;border-radius:5px;overflow:hidden;background:var(--grid);margin:8px 0}.bar i{display:block;height:100%}
.presets button{margin-right:6px}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:12px}
.prof{border:1px solid var(--border);border-radius:8px;padding:12px}.prof h3{margin:0 0 6px;font-size:14px}.prof .row{display:flex;justify-content:space-between;font-size:13px;padding:2px 0}.prof .row span:first-child{color:var(--muted)}
</style></head><body>
<header><h1>kriptoBot</h1>
<div class="tabs"><button id="tabLive" class="on">Canlı</button><button id="tabScn">Senaryo</button></div>
<select id="mode"><option value="testnet">testnet</option><option value="paper">paper</option><option value="live">live</option></select>
<span class="sp"></span><small id="upd"></small></header>
<main>
<section id="live">
 <div id="haltBox" class="card" style="display:none;border-color:var(--bad)">
  <h2 style="color:var(--bad)">Bot durduruldu</h2>
  <div id="haltReason" class="note" style="margin-bottom:10px"></div>
  <button class="primary" id="resumeBtn">Botu devam ettir</button>
  <span id="haltMsg" class="note"></span>
 </div>
 <div id="runBox" style="display:none;margin-bottom:12px">
  <button id="stopBtn">Botu durdur</button>
  <span id="stopMsg" class="note">Yeni işlem açmayı durdurur. Açık pozisyonlar korunur.</span>
 </div>
 <div class="tiles" id="liveTiles"></div>

 <div class="card"><h2>Sermaye dağılımı: büyük coinler / küçük coinler</h2>
  <div class="alloc">
   <input type="range" id="allocRange" min="0" max="100" step="5" value="80">
   <span class="big" id="allocText"></span>
   <span class="presets"><button data-v="100">%100 büyük</button><button data-v="80">80 / 20</button><button data-v="50">50 / 50</button><button data-v="0">%100 küçük</button></span>
   <button class="primary" id="allocSave">Kaydet</button><span id="allocMsg" class="note"></span>
  </div>
  <div class="bar"><i id="allocBarMajor" style="background:var(--s1)"></i><i id="allocBarAlt" style="background:var(--s2)"></i></div>
  <p class="note">Bot her turda (30 sn) bu ayarı okur. Yeni alımlar bu bütçeye göre yapılır; açık pozisyonlar hemen satılmaz, kendi kuralıyla kapanır. %0 verilen grup yeni alım yapmaz.</p>
 </div>

 <div class="card"><h2>Gruplar</h2><div class="grid2" id="profCards"></div></div>

 <div class="card"><h2>Param nerede?</h2><div class="wrap" id="holdTbl"></div><p class="note" id="holdNote"></p></div>

 <div class="card"><h2>Sermaye: bot ve al-tut karşılaştırması</h2>
  <div class="legend"><span><i style="background:var(--s1)"></i>Bot</span><span><i style="background:var(--s2)"></i>Al-tut (ilk gün aynı parayla alıp bekleseydin)</span></div>
  <div class="chart" id="liveChart"></div></div>
 <div class="card"><h2>Açık pozisyonlar</h2><div class="wrap" id="posTbl"></div></div>
 <div class="card"><h2>Sinyal durumu (son kapanan mum)</h2><div class="wrap" id="sigTbl"></div><p class="note">Alım için üç şart aynı mumda sağlanmalı ve hızlı EMA yavaş EMA'yı <b>o mumda</b> yukarı kesmeli. Şartlar sağlanıp kesişim geçmişte kaldıysa bot yeni kesişimi bekler.</p></div>
 <div class="card"><h2>Kapanan işlemler</h2><div class="wrap" id="trdTbl"></div></div>
 <div class="card"><h2>Son emirler (borsaya gidenler)</h2><div class="wrap" id="ordTbl"></div></div>
 <div class="card"><h2>Log</h2><pre id="log"></pre></div>
</section>

<section id="scn" hidden>
 <div class="card"><h2>"Şu tarihte şu parayla, şu dağılımla başlasaydım ne olurdu?"</h2>
  <div class="form">
   <label>Başlangıç tarihi<input type="date" id="from" value="2025-06-01"></label>
   <label>Sermaye (USDT)<input type="number" id="cap" value="1000" min="50" step="50"></label>
   <label>Büyük coin payı %<input type="number" id="scnAlloc" value="80" min="0" max="100" step="5"></label>
   <label>Coinler (boş = hepsi)<input type="text" id="pairs" value="" placeholder="BTC/USDT,ETH/USDT"></label>
   <button class="primary" id="run">Çalıştır</button><span id="scnMsg" class="note"></span>
  </div>
  <p class="note">Geçmiş veriyle simülasyon: %0,1 komisyon ve %0,05 kayma dahil. Aynı strateji, gruplar ve risk kuralları. Geçmiş performans geleceği garanti etmez.</p>
 </div>
 <div class="tiles" id="scnTiles"></div>
 <div class="card"><h2>Grup bazında</h2><div class="wrap" id="scnProf"></div></div>
 <div class="card"><h2>Sermaye: bot ve al-tut karşılaştırması</h2><div class="legend"><span><i style="background:var(--s1)"></i>Bot</span><span><i style="background:var(--s2)"></i>Al-tut (aynı parayla alıp bekleseydiniz)</span></div><div class="chart" id="scnChart"></div></div>
 <div class="card"><h2>Aylık getiri</h2><div class="wrap" id="monTbl"></div></div>
 <div class="card"><h2>Tüm işlemler</h2><div class="wrap" id="scnTrd"></div></div>
</section>
</main>
<script>
const $=s=>document.querySelector(s);
const fmt=(n,d=2)=>n==null?'-':Number(n).toLocaleString('tr-TR',{minimumFractionDigits:d,maximumFractionDigits:d});
const pct=n=>n==null?'-':(n>=0?'+':'')+(n*100).toFixed(2)+'%';
const cls=n=>n>0?'pos':n<0?'neg':'';
const dt=s=>s?new Date(s).toLocaleString('tr-TR',{dateStyle:'short',timeStyle:'short'}):'-';
const sgn=n=>(n>=0?'+':'')+fmt(n);
let LABELS={major:'Büyük',alt:'Küçük'};
const lab=p=>LABELS[p]||p;
function tile(k,v,d,c){return `<div class="tile"><div class="k">${k}</div><div class="v ${c||''}">${v}</div><div class="d">${d||''}</div></div>`}
function table(cols,rows){if(!rows.length)return '<p class="note">Kayıt yok.</p>';return `<table><thead><tr>${cols.map(c=>`<th>${c[0]}</th>`).join('')}</tr></thead><tbody>${rows.map((r,i)=>`<tr>${cols.map(c=>`<td class="${c[2]?c[2](r):''}">${c[1](r,i)}</td>`).join('')}</tr>`).join('')}</tbody></table>`}

// ---- cizgi grafigi (inline SVG, crosshair + tooltip) ----
function lineChart(el,series){
 el.innerHTML='';if(!series.length||!series[0].pts.length){el.innerHTML='<p class="note">Henüz veri yok.</p>';return}
 const W=el.clientWidth||900,H=260,m={l:64,r:16,t:12,b:28};
 const all=series.flatMap(s=>s.pts);const xs=all.map(p=>+new Date(p[0])),ys=all.map(p=>p[1]);
 const x0=Math.min(...xs),x1=Math.max(...xs);let y0=Math.min(...ys),y1=Math.max(...ys);if(y0===y1){y0-=1;y1+=1}const pad=(y1-y0)*.08;y0-=pad;y1+=pad;
 const X=t=>m.l+(t-x0)/(x1-x0||1)*(W-m.l-m.r),Y=v=>m.t+(1-(v-y0)/(y1-y0))*(H-m.t-m.b);
 const ns='http://www.w3.org/2000/svg',svg=document.createElementNS(ns,'svg');svg.setAttribute('viewBox',`0 0 ${W} ${H}`);
 const mk=(t,a)=>{const e=document.createElementNS(ns,t);for(const k in a)e.setAttribute(k,a[k]);svg.appendChild(e);return e};
 for(let i=0;i<=4;i++){const v=y0+(y1-y0)*i/4,y=Y(v);mk('line',{x1:m.l,x2:W-m.r,y1:y,y2:y,stroke:'var(--grid)','stroke-width':1});const t=mk('text',{x:m.l-8,y:y+4,'text-anchor':'end',fill:'var(--muted)','font-size':11});t.textContent=fmt(v,0)}
 const nt=Math.min(6,Math.max(2,Math.floor(W/160)));for(let i=0;i<=nt;i++){const t=x0+(x1-x0)*i/nt,x=X(t);const e=mk('text',{x,y:H-8,'text-anchor':i==0?'start':i==nt?'end':'middle',fill:'var(--muted)','font-size':11});e.textContent=new Date(t).toLocaleDateString('tr-TR',{day:'2-digit',month:'short',year:(x1-x0)>2e10?'2-digit':undefined})}
 mk('line',{x1:m.l,x2:W-m.r,y1:H-m.b,y2:H-m.b,stroke:'var(--axis)'});
 series.forEach(s=>{const d=s.pts.map((p,i)=>(i?'L':'M')+X(+new Date(p[0])).toFixed(1)+' '+Y(p[1]).toFixed(1)).join(' ');mk('path',{d,fill:'none',stroke:s.color,'stroke-width':2,'stroke-linejoin':'round'})});
 const cross=mk('line',{x1:0,x2:0,y1:m.t,y2:H-m.b,stroke:'var(--axis)','stroke-dasharray':'3 3',visibility:'hidden'});
 const dots=series.map(s=>mk('circle',{r:4,fill:s.color,stroke:'var(--surface)','stroke-width':2,visibility:'hidden'}));
 el.appendChild(svg);const tip=document.createElement('div');tip.className='tip';el.appendChild(tip);
 svg.addEventListener('mousemove',ev=>{const r=svg.getBoundingClientRect();const t=x0+((ev.clientX-r.left)*W/r.width-m.l)/(W-m.l-m.r)*(x1-x0);
  let html=`<b>${new Date(t).toLocaleString('tr-TR',{dateStyle:'medium',timeStyle:'short'})}</b>`;let px=0;
  series.forEach((s,i)=>{let k=0;for(let j=0;j<s.pts.length;j++){if(+new Date(s.pts[j][0])<=t)k=j;else break}const p=s.pts[k];px=X(+new Date(p[0]));dots[i].setAttribute('cx',px);dots[i].setAttribute('cy',Y(p[1]));dots[i].setAttribute('visibility','visible');html+=`<br><span style="color:${s.color}">●</span> ${s.name}: ${fmt(p[1])} USDT`});
  cross.setAttribute('x1',px);cross.setAttribute('x2',px);cross.setAttribute('visibility','visible');
  tip.innerHTML=html;tip.style.display='block';const lx=px*r.width/W;tip.style.left=(lx>r.width*.6?lx-tip.offsetWidth-12:lx+12)+'px';tip.style.top='10px'});
 svg.addEventListener('mouseleave',()=>{tip.style.display='none';cross.setAttribute('visibility','hidden');dots.forEach(d=>d.setAttribute('visibility','hidden'))});
}

// ---- dagilim ayari ----
let allocDirty=false;
function showAlloc(v){v=+v;$('#allocText').textContent=`Büyük %${v}  ·  Küçük %${100-v}`;$('#allocBarMajor').style.width=v+'%';$('#allocBarAlt').style.width=(100-v)+'%'}
$('#allocRange').oninput=e=>{allocDirty=true;showAlloc(e.target.value)};
document.querySelectorAll('.presets button').forEach(b=>b.onclick=()=>{allocDirty=true;$('#allocRange').value=b.dataset.v;showAlloc(b.dataset.v)});
$('#allocSave').onclick=async()=>{const v=+$('#allocRange').value;$('#allocMsg').textContent='Kaydediliyor...';
 try{const r=await fetch('/api/allocation',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({major:v,alt:100-v})});const d=await r.json();if(d.error)throw new Error(d.error);
  allocDirty=false;$('#allocMsg').textContent='Kaydedildi. Bot bir sonraki turda (en geç 30 sn) uygular.';$('#scnAlloc').value=v;loadLive()}
 catch(e){$('#allocMsg').innerHTML='<span class="err">Hata: '+e.message+'</span>'}};

$('#resumeBtn').onclick=async()=>{
 $('#haltMsg').textContent=' devam ettiriliyor...';
 try{const r=await fetch('/api/halt',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:$('#mode').value,halted:false})});
  const d=await r.json();if(d.error)throw new Error(d.error);
  $('#haltMsg').textContent=' tamam, bot en geç bir dakika içinde devam eder.';loadLive()}
 catch(e){$('#haltMsg').innerHTML=' <span class="err">Hata: '+e.message+'</span>'}};

$('#stopBtn').onclick=async()=>{
 $('#stopMsg').textContent=' durduruluyor...';
 try{const r=await fetch('/api/halt',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:$('#mode').value,halted:true})});
  const d=await r.json();if(d.error)throw new Error(d.error);
  $('#stopMsg').textContent=' tamam, bot en geç 30 sn içinde duracak.';loadLive()}
 catch(e){$('#stopMsg').innerHTML=' <span class="err">Hata: '+e.message+'</span>'}};

// ---- canli ----
let liveData=null;
async function loadLive(){
 const mode=$('#mode').value;
 try{const r=await fetch('/api/live?mode='+mode);const d=await r.json();if(d.error)throw new Error(d.error);liveData=d;renderLive(d);$('#upd').textContent='Güncellendi '+new Date().toLocaleTimeString('tr-TR')}
 catch(e){$('#upd').innerHTML='<span class="err">Hata: '+e.message+'</span>'}
}
function renderLive(d){
 d.profiles.forEach(p=>LABELS[p.name]=p.label);
 const durdu=d.state&&d.state.halted==='1';
 $('#haltBox').style.display=durdu?'':'none';
 $('#runBox').style.display=durdu?'none':'';
 if(durdu)$('#haltReason').textContent='Sebep: '+(d.state.halt_reason||'bilinmiyor')+'. Açık pozisyonlar korunuyor, yeni işlem açılmıyor. Devam ettirmeden önce sebebi kontrol edin.';
 const eq=d.total_equity,eq0=d.equity.length?d.equity[0][1]:null;
 const altut=d.al_tut&&d.al_tut.length?d.al_tut[d.al_tut.length-1][1]:null;
 const unreal=d.positions.reduce((a,p)=>a+p.unrealized,0),real=d.trades.reduce((a,t)=>a+t.pnl,0);
 const wins=d.trades.filter(t=>t.pnl>0).length;
 $('#liveTiles').innerHTML=
  tile('Toplam sermaye',eq==null?'-':fmt(eq)+' '+d.quote,eq0!=null&&eq!=null?'Başlangıç '+fmt(eq0)+' · '+pct(eq/eq0-1):'',eq0!=null&&eq!=null?cls(eq-eq0):'')+
  tile('Nakit',d.cash==null?'-':fmt(d.cash)+' '+d.quote,'Alım için hazır para')+
  tile('Açık pozisyon',d.positions.length,d.positions.length?'Anlık K/Z '+sgn(unreal)+' '+d.quote:'Bekliyor',cls(unreal))+
  tile('Kapanan işlem',d.trades.length,d.trades.length?'Kazanma %'+Math.round(wins/d.trades.length*100):'')+
  tile('Gerçekleşen K/Z',sgn(real)+' '+d.quote,'Komisyonlar düşülmüş',cls(real))+
  tile('Zirve sermaye',d.state.peak_equity?fmt(+d.state.peak_equity):'-','Bot %'+Math.round(d.risk.max_drawdown_limit*100)+' düşüşte durur')+
  tile('Al-tut olsaydı',altut==null?'-':fmt(altut)+' '+d.quote,
       altut!=null&&eq!=null?(eq>=altut?'Bot önde ':'Al-tut önde ')+fmt(Math.abs(eq-altut))+' '+d.quote:'İlk gün alıp bekleseydin',
       altut!=null&&eq!=null?cls(eq-altut):'');
 if(!allocDirty){const v=Math.round((d.allocation.major||0)*100);$('#allocRange').value=v;showAlloc(v);$('#scnAlloc').value=v}
 $('#profCards').innerHTML=d.profiles.map(p=>`<div class="prof"><h3>${p.label} <span class="note">· %${Math.round(p.share*100)} pay</span></h3>
   <div class="row"><span>Coinler</span><span>${p.pairs.map(x=>x.split('/')[0]).join(', ')}</span></div>
   <div class="row"><span>Bütçe</span><span>${fmt(p.budget)} ${d.quote}</span></div>
   <div class="row"><span>Yatırılmış / boş</span><span>${fmt(p.invested)} / ${fmt(p.free)}</span></div>
   <div class="row"><span>Açık pozisyon</span><span>${p.open} / en fazla ${p.max_open}</span></div>
   <div class="row"><span>İşlem başına risk</span><span>bütçenin %${(p.risk_per_trade*100).toFixed(1)}'i · stop ${p.atr_stop_mult}×ATR</span></div>
   <div class="row"><span>Gerçekleşen / anlık K/Z</span><span class="${cls(p.realized+p.unrealized)}">${sgn(p.realized)} / ${sgn(p.unrealized)}</span></div>
   <div class="row"><span>Kapanan işlem</span><span>${p.n_trades}</span></div></div>`).join('');
 const tot=d.holdings.reduce((a,h)=>a+h.value,0);
 $('#holdTbl').innerHTML=table([['Varlık',h=>h.asset],['Miktar',h=>fmt(h.amount,6)],['Değer ('+d.quote+')',h=>fmt(h.value)],['Pay',h=>tot?('%'+(h.value/tot*100).toFixed(1)):'-'],['Not',h=>h.note]],d.holdings);
 $('#holdNote').textContent=d.balance_source==='borsa'?'Kaynak: borsa hesabı (60 sn önbellek). Testnet hesabında bot almadan önce de bazı coinler vardı, onlar ayrıca işaretli.':d.balance_source==='paper'?'Kaynak: sanal cüzdan.':d.balance_source==='kasa'?'Kaynak: bot kasası. Bot hesabın tamamını değil, ayarlardaki sermayeyi kullanır; hesaptaki diğer coinler ve bakiye sayılmaz.':'Bakiye okunamadı: bu mod için .env anahtarı yok veya bağlantı hatası.';
 lineChart($('#liveChart'),[{name:'Bot',color:'var(--s1)',pts:d.equity},{name:'Al-tut',color:'var(--s2)',pts:d.al_tut||[]}]);
 $('#posTbl').innerHTML=table([['Coin',p=>p.symbol],['Grup',p=>lab(p.profile)],['Kademe',p=>p.units||1],['Miktar',p=>fmt(p.qty,5)],['Ort. alış',p=>fmt(p.entry_price,4)],['Ödenen',p=>fmt(p.cost)],['Şimdi',p=>fmt(p.price,4)],['Değer',p=>fmt(p.value)],['Stop',p=>fmt(p.stop,4)],['En yüksek',p=>fmt(p.highest,4)],['K/Z',p=>sgn(p.unrealized)+' ('+pct(p.unrealized_pct)+')',p=>cls(p.unrealized)],['Açılış',p=>dt(p.opened_at)]],d.positions);
 $('#sigTbl').innerHTML=table([['Coin',s=>s.symbol],['Grup',s=>lab(s.profile)],['Mum',s=>dt(s.bar)],['Kapanış',s=>fmt(s.close,4)],['EMA hızlı',s=>fmt(s.ema_fast,4)],['EMA yavaş',s=>fmt(s.ema_slow,4)],['EMA trend',s=>fmt(s.ema_trend,4)],['RSI',s=>s.rsi.toFixed(1)],
  ['Trend ↑',s=>s.trend_up?'✓':'✗',s=>s.trend_up?'ok':'no'],['Hızlı>Yavaş',s=>s.fast_above_slow?'✓':'✗',s=>s.fast_above_slow?'ok':'no'],['RSI uygun',s=>s.rsi_ok?'✓':'✗',s=>s.rsi_ok?'ok':'no'],['Son AL sinyali',s=>dt(s.last_buy_signal)],['Şimdi alsa stop',s=>fmt(s.stop_if_buy_now,4)]],d.signals);
 $('#trdTbl').innerHTML=table([['Coin',t=>t.symbol],['Grup',t=>lab(t.profile)],['Alış',t=>dt(t.opened_at)],['Satış',t=>dt(t.closed_at)],['Miktar',t=>fmt(t.qty,5)],['Alış fiyatı',t=>fmt(t.entry_price,4)],['Ödenen',t=>fmt(t.cost)],['Satış fiyatı',t=>fmt(t.exit_price,4)],['Alınan',t=>fmt(t.proceeds)],['K/Z',t=>sgn(t.pnl)+' ('+pct(t.pnl_pct)+')',t=>cls(t.pnl)],['Sebep',t=>t.reason]],d.trades);
 $('#ordTbl').innerHTML=table([['Zaman',o=>dt(o.ts)],['Coin',o=>o.symbol],['Yön',o=>o.side==='BUY'?'ALIM':'SATIŞ'],['Miktar',o=>fmt(o.qty,5)],['Fiyat',o=>fmt(o.price,4)],['Tutar',o=>fmt(o.qty*o.price)],['Komisyon',o=>fmt(o.fee,4)],['Borsa emir no',o=>o.exchange_id||'-'],['Not',o=>o.note||'']],d.orders);
 $('#log').textContent=d.log.join('\n')||'(log yok)';
}

// ---- senaryo ----
async function runScenario(){
 const from=$('#from').value,cap=$('#cap').value,pairs=$('#pairs').value.trim(),alloc=$('#scnAlloc').value;
 $('#scnMsg').textContent='Hesaplanıyor, ilk seferde veri indirilir (10-60 sn)...';$('#run').disabled=true;
 try{const r=await fetch(`/api/scenario?from=${from}&capital=${cap}&alloc=${alloc}&pairs=${encodeURIComponent(pairs)}`);const d=await r.json();if(d.error)throw new Error(d.error);renderScn(d);$('#scnMsg').textContent=''}
 catch(e){$('#scnMsg').innerHTML='<span class="err">Hata: '+e.message+'</span>'}
 $('#run').disabled=false;
}
function renderScn(d){
 d.profiles.forEach(p=>LABELS[p.profile]=p.label);
 $('#scnTiles').innerHTML=
  tile('Bitiş sermayesi',fmt(d.final)+' USDT',fmt(d.capital)+' ile başlandı',cls(d.final-d.capital))+
  tile('Bot getirisi',pct(d.total_return),'Al-tut: '+pct(d.buy_hold_return),cls(d.total_return))+
  tile('En büyük düşüş','%'+(d.max_drawdown*100).toFixed(1),'Zirveden en kötü geri çekilme',d.max_drawdown>0.15?'neg':'')+
  tile('İşlem sayısı',d.n_trades,'Kazanma %'+Math.round(d.win_rate*100)+' · Kâr faktörü '+(d.profit_factor==null?'∞':d.profit_factor.toFixed(2)))+
  tile('Sharpe',d.sharpe.toFixed(2),'1 üstü iyi, 2 üstü çok iyi')+
  tile('Dağılım',Object.entries(d.allocation).map(([k,v])=>lab(k)+' %'+Math.round(v*100)).join(' · '),'');
 $('#scnProf').innerHTML=table([['Grup',p=>p.label],['Pay',p=>'%'+Math.round(p.share*100)],['İşlem',p=>p.n_trades],['Kazanma',p=>'%'+Math.round(p.win_rate*100)],['Net K/Z',p=>sgn(p.pnl)+' USDT',p=>cls(p.pnl)]],d.profiles);
 lineChart($('#scnChart'),[{name:'Bot',color:'var(--s1)',pts:d.equity},{name:'Al-tut',color:'var(--s2)',pts:d.buy_hold}]);
 $('#monTbl').innerHTML=table([['Ay',m=>m[0]],['Getiri',m=>pct(m[1]),m=>cls(m[1])]],d.monthly);
 $('#scnTrd').innerHTML=table([['#',(t,i)=>i+1],['Coin',t=>t.symbol],['Grup',t=>lab(t.profile)],['Alış zamanı',t=>dt(t.entry_time)],['Satış zamanı',t=>dt(t.exit_time)],['Miktar',t=>fmt(t.qty,5)],['Alış fiyatı',t=>fmt(t.entry_price,4)],['Ödenen',t=>fmt(t.cost)],['Satış fiyatı',t=>fmt(t.exit_price,4)],['Alınan',t=>fmt(t.proceeds)],['K/Z',t=>sgn(t.pnl)+' ('+pct(t.pnl_pct)+')',t=>cls(t.pnl)],['Sebep',t=>t.reason]],d.trades);
}

$('#tabLive').onclick=()=>{$('#live').hidden=false;$('#scn').hidden=true;$('#tabLive').classList.add('on');$('#tabScn').classList.remove('on')};
$('#tabScn').onclick=()=>{$('#live').hidden=true;$('#scn').hidden=false;$('#tabScn').classList.add('on');$('#tabLive').classList.remove('on')};
$('#mode').onchange=loadLive;$('#run').onclick=runScenario;
loadLive();setInterval(loadLive,60000);
window.addEventListener('resize',()=>{if(liveData)lineChart($('#liveChart'),[{name:'Bot',color:'var(--s1)',pts:liveData.equity},{name:'Al-tut',color:'var(--s2)',pts:liveData.al_tut||[]}])});
if(location.hash==='#senaryo'){$('#tabScn').click();runScenario()}
</script></body></html>
"""


def main(port: int = PORT) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("ccxt").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    host = PANEL_HOST
    if port == PORT:
        port = PANEL_PORT
    srv = ThreadingHTTPServer((host, port), Handler)
    if PANEL_USER and PANEL_PASS:
        log.info("Panel hazir: http://%s:%d  (kullanici: %s)", host, port, PANEL_USER)
    else:
        log.info("Panel hazir: http://%s:%d  (PAROLA KAPALI - sadece yerel kullanim)", host, port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else PORT)
