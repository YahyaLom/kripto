"""Giris noktasi.

  python -m bot.main --mode backtest [--pair BTC/USDT] [--days 730] [--from 2025-06-01] [--capital 1000] [--alloc 80] [--trades]
  python -m bot.main --mode optimize
  python -m bot.main --mode paper
  python -m bot.main --mode testnet [--check]
  python -m bot.main --mode live            (LIVE_CONFIRM=yes gerekli)
  python -m bot.main --mode paper --report
"""

from __future__ import annotations

import argparse
import json
import sys

from bot.config import DB_PATH, Credentials, ensure_dirs, load_settings, normalize_allocation
from bot.logger import setup_logging


def main() -> int:
    ap = argparse.ArgumentParser(description="kriptoBot")
    ap.add_argument("--mode", required=True, choices=["backtest", "optimize", "paper", "testnet", "live"])
    ap.add_argument("--pair", action="append", help="cift (tekrarlanabilir). Varsayilan: settings.yaml profilleri")
    ap.add_argument("--days", type=int, help="backtest icin gun sayisi")
    ap.add_argument("--timeframe", help="mum periyodu (15m, 1h, 4h). Varsayilan: settings.yaml")
    ap.add_argument("--from", dest="start", help="senaryo baslangic tarihi, orn. 2025-06-01")
    ap.add_argument("--capital", type=float, help="senaryo baslangic sermayesi (USDT)")
    ap.add_argument("--alloc", type=float, help="buyuk coin payi yuzde (0-100). Kalan kucuk coinlere. Varsayilan: panel/ayar")
    ap.add_argument("--trades", action="store_true", help="backtest'te her islemi listele")
    ap.add_argument("--check", action="store_true", help="sadece baglanti ve bakiye kontrolu")
    ap.add_argument("--report", action="store_true", help="veritabanindan performans raporu")
    ap.add_argument("--no-cache", action="store_true", help="veriyi yeniden indir")
    args = ap.parse_args()

    ensure_dirs()
    log = setup_logging(args.mode)
    settings = load_settings()
    creds = Credentials()
    if args.pair:
        settings.restrict_pairs(args.pair)
    if args.timeframe:
        settings.timeframe = args.timeframe

    if args.mode in ("backtest", "optimize"):
        return _run_backtest_or_optimize(args, settings, log)

    if args.report:
        from bot.portfolio import Portfolio
        print(Portfolio(DB_PATH, args.mode).report())
        return 0

    return _run_live(args, settings, creds, log)


def current_allocation(settings, override_major_pct: float | None = None) -> dict[str, float]:
    """Oncelik: komut satiri > panel (veritabani) > settings.yaml"""
    names = list(settings.profiles)
    if override_major_pct is not None and "major" in settings.profiles:
        share = max(0.0, min(100.0, override_major_pct)) / 100.0
        others = [n for n in names if n != "major"]
        alloc = {"major": share}
        for n in others:
            alloc[n] = (1 - share) / len(others) if others else 0.0
        return normalize_allocation(alloc, names)
    try:
        from bot.portfolio import Portfolio
        raw = Portfolio(DB_PATH, "global").get_global("allocation")
        if raw:
            return normalize_allocation(json.loads(raw), names)
    except Exception:
        pass
    return dict(settings.allocation)


def _run_backtest_or_optimize(args, settings, log) -> int:
    from datetime import datetime, timezone

    from bot.backtest import run_backtest
    from bot.data import load_history
    from bot.exchange import Exchange

    ex = Exchange(settings.exchange["id"], "public")
    days = args.days or settings.backtest["history_days"]
    start = None
    if args.start:
        start = datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc)
        days = max(days, (datetime.now(timezone.utc) - start).days + 60)  # gosterge isinmasi icin pay
    pairs = settings.pairs
    data = {sym: load_history(ex, sym, settings.timeframe, days, use_cache=not args.no_cache) for sym in pairs}
    bt = settings.backtest
    capital = args.capital or bt["initial_capital"]

    if args.mode == "backtest":
        alloc = current_allocation(settings, args.alloc)
        print("Dagilim: " + ", ".join(f"{settings.profiles[n].label} %{v * 100:.0f}" for n, v in alloc.items()))
        res = run_backtest(data, settings.strategy, settings.risk, capital, bt["fee"], bt["slippage"], settings.timeframe,
                           start=start, profiles=settings.profiles, allocation=alloc)
        print(res.report(settings.timeframe))
        if args.trades:
            print()
            print(res.trades_table())
        return 0

    from bot.optimize import grid_search, walk_forward

    opt = settings.optimize
    print("\n--- Tum veri uzerinde parametre taramasi (ilk 10) ---")
    ranked = grid_search(data, settings.strategy, opt["grid"], settings.risk, bt, settings.timeframe)
    for params, res in ranked[:10]:
        chosen = {k: params[k] for k in opt["grid"]}
        print(f"getiri {res.total_return:+7.2%} | dusus {res.max_drawdown:5.1%} | islem {len(res.trades):3d} | skor {res.score():+.3f} | {chosen}")
    print()
    print(walk_forward(data, settings.strategy, opt["grid"], settings.risk, bt, settings.timeframe, opt["train_days"], opt["test_days"]))
    return 0


def _run_live(args, settings, creds, log) -> int:
    from bot.exchange import Exchange
    from bot.notifier import Notifier
    from bot.portfolio import Portfolio
    from bot.trader import Trader

    mode = args.mode
    if mode == "live" and not creds.live_confirm:
        log.error("LIVE modu kilitli. .env icinde LIVE_CONFIRM=yes olmadan calismaz.")
        return 2

    ex_mode = "public" if mode == "paper" else mode
    key, secret = creds.for_mode(mode)
    try:
        ex = Exchange(settings.exchange["id"], ex_mode, key, secret)
        ex.load_markets()
    except Exception as e:
        log.error("borsa baglantisi kurulamadi: %s", e)
        return 1

    if args.check:
        if mode == "paper":
            for sym in settings.pairs:
                print(f"{sym}: {ex.fetch_price(sym):.4f}")
            print("paper modu icin borsa baglantisi OK")
            return 0
        bal = ex.fetch_balance()
        print(f"{mode.upper()} baglantisi OK. Bakiyeler (sifir olmayanlar):")
        for asset, amt in sorted(bal.get("total", {}).items()):
            if amt and float(amt) > 0:
                print(f"  {asset:8} {float(amt):,.6f}")
        return 0

    notifier = Notifier(creds.telegram_token, creds.telegram_chat_id, prefix=f"[{mode}] ")
    portfolio = Portfolio(DB_PATH, mode)
    data_ex = ex if mode == "paper" else Exchange(settings.exchange["id"], "public")
    trader = Trader(settings, mode, ex, portfolio, notifier, data_ex=data_ex)
    trader.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
