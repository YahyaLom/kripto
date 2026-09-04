"""Bir modun bot kayitlarini sifirlar: acik pozisyonlari borsada satar, veritabanindaki kayitlari siler.

  python -m bot.reset --mode testnet          (onay ister)
  python -m bot.reset --mode testnet --yes

Dagilim ayari (panel) korunur. Bot calisirken KULLANMAYIN; once botu durdurun.
"""

from __future__ import annotations

import argparse
import sys

from bot.config import DB_PATH, Credentials, load_settings
from bot.exchange import Exchange
from bot.executor import LiveExecutor
from bot.logger import setup_logging
from bot.portfolio import Portfolio


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=["paper", "testnet", "live"])
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()
    log = setup_logging(f"reset_{args.mode}")
    s = load_settings()
    pf = Portfolio(DB_PATH, args.mode)
    positions = pf.open_positions()
    print(f"{args.mode}: {len(positions)} acik pozisyon, kayitlar silinecek.")
    if not args.yes:
        if input("Devam? (evet/hayir): ").strip().lower() != "evet":
            return 1

    if args.mode != "paper" and positions:
        creds = Credentials()
        key, secret = creds.for_mode(args.mode)
        ex = Exchange(s.exchange["id"], args.mode, key, secret)
        ex.load_markets()
        execu = LiveExecutor(ex, s.exchange["quote"])
        for pos in positions:
            try:
                px = ex.fetch_price(pos.symbol)
                fill = execu.sell(pos.symbol, pos.qty, px)
                pnl = fill.price * fill.qty - fill.fee - pos.entry_price * pos.qty - pos.entry_fee
                pf.close_position(pos, fill.price, pnl, "RESET")
                log.info("%s kapatildi: %.6f @ %.4f pnl %+.2f", pos.symbol, fill.qty, fill.price, pnl)
            except Exception as e:
                log.error("%s kapatilamadi: %s", pos.symbol, e)
                return 2

    for table in ("positions", "orders", "equity", "state"):
        pf.conn.execute(f"DELETE FROM {table} WHERE mode=?", (args.mode,))
    pf.conn.commit()
    log.info("%s kayitlari silindi", args.mode)
    return 0


if __name__ == "__main__":
    sys.exit(main())
