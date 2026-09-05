"""Cikis mekanizmasi laboratuvari: kar koruma varyantlarini birden cok tarih penceresinde kiyaslar.

  python -m bot.exit_lab [--capital 500] [--alloc 100]

Sonuc: reports/cikis_mekanizmalari/ altina sonuclar.csv ve ozet.txt
"""

from __future__ import annotations

import argparse
import copy
import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from bot.backtest import run_backtest
from bot.config import load_settings
from bot.data import load_history
from bot.exchange import Exchange
from bot.main import current_allocation

WINDOWS = ["2024-01-01", "2025-01-01", "2025-07-01", "2026-01-01"]

# Her varyant: strateji uzerine yazilacak parametreler
VARIANTS: dict[str, dict] = {
    "A mevcut (5xATR iz)": {},
    "B basabas 1 ATR": {"breakeven_atr": 1.0},
    "C basabas 1.5 ATR": {"breakeven_atr": 1.5},
    "D basabas 2 ATR": {"breakeven_atr": 2.0},
    "E kademe [3->3, 6->2]": {"trail_tiers": [[3, 3.0], [6, 2.0]]},
    "F kademe [2->3, 4->2]": {"trail_tiers": [[2, 3.0], [4, 2.0]]},
    "G kademe [4->3, 8->2]": {"trail_tiers": [[4, 3.0], [8, 2.0]]},
    "H basabas 1 + kademe E": {"breakeven_atr": 1.0, "trail_tiers": [[3, 3.0], [6, 2.0]]},
    "I basabas 1.5 + kademe G": {"breakeven_atr": 1.5, "trail_tiers": [[4, 3.0], [8, 2.0]]},
    "J kismi %50 @3 ATR + BE": {"partial_tp_atr": 3.0, "partial_tp_frac": 0.5},
    "K kismi %50 @2 ATR + BE": {"partial_tp_atr": 2.0, "partial_tp_frac": 0.5},
    "L kismi %33 @4 ATR + BE": {"partial_tp_atr": 4.0, "partial_tp_frac": 0.33},
    "M kismi J + kademe E": {"partial_tp_atr": 3.0, "partial_tp_frac": 0.5, "trail_tiers": [[3, 3.0], [6, 2.0]]},
    "N kilit %15/%5 (ATR ustune)": {"lock_activate_pct": 0.15, "lock_trail_pct": 0.05},
    "O kilit %10/%4 (ATR ustune)": {"lock_activate_pct": 0.10, "lock_trail_pct": 0.04},
    "P kilit %8/%3 + basabas 1": {"lock_activate_pct": 0.08, "lock_trail_pct": 0.03, "breakeven_atr": 1.0},
    "Q basabas 1 + kilit %15/%5": {"breakeven_atr": 1.0, "lock_activate_pct": 0.15, "lock_trail_pct": 0.05},
    "R sadece pct_trail 15/5 (eski)": {"exit_mode": "pct_trail", "trail_activate_pct": 0.15, "trail_pct": 0.05},
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--capital", type=float, default=500)
    ap.add_argument("--alloc", type=float, default=100)
    ap.add_argument("--variants", help="JSON dosyasi: {ad: {param: deger}} (varsayilan: VARIANTS)")
    ap.add_argument("--out", default="cikis_mekanizmalari", help="reports/ altinda klasor adi")
    args = ap.parse_args()
    variants = json.loads(Path(args.variants).read_text(encoding="utf-8")) if args.variants else VARIANTS

    settings = load_settings()
    ex = Exchange(settings.exchange["id"], "public")
    earliest = datetime.fromisoformat(WINDOWS[0]).replace(tzinfo=timezone.utc)
    days = (datetime.now(timezone.utc) - earliest).days + 60
    data = {sym: load_history(ex, sym, settings.timeframe, days) for sym in settings.pairs}
    bt = settings.backtest
    alloc = current_allocation(settings, args.alloc)

    rows = []
    for vname, override in variants.items():
        for w in WINDOWS:
            start = datetime.fromisoformat(w).replace(tzinfo=timezone.utc)
            override = dict(override)
            risk_over = override.pop("_risk", {})        # "_risk": {...} -> risk ayarlarini ezer (hesap + profiller)
            profiles = copy.deepcopy(settings.profiles)
            for prof in profiles.values():
                prof.strategy.update(copy.deepcopy(override))
                prof.risk.update({k: v for k, v in risk_over.items() if k in prof.risk or k in ("risk_per_trade", "max_pair_allocation", "sizing_mode", "fraction_of_budget")})
            strat = dict(settings.strategy, **override)
            risk = dict(settings.risk, **risk_over)
            res = run_backtest(data, strat, risk, args.capital, bt["fee"], bt["slippage"],
                               settings.timeframe, start=start, profiles=profiles, allocation=alloc)
            rows.append({
                "varyant": vname, "pencere": w, "getiri": res.total_return * 100, "al_tut": res.buy_hold_return * 100,
                "dusus": res.max_drawdown * 100, "islem": len(res.trades), "kazanma": res.win_rate * 100,
                "kar_faktoru": res.profit_factor if res.profit_factor != float("inf") else 99.0,
                "bitis": res.final_equity,
            })
            print(f"{vname:32} {w}  getiri {res.total_return:+8.2%}  dusus {res.max_drawdown:6.2%}  islem {len(res.trades):3d}  kazanma {res.win_rate:4.0%}")

    df = pd.DataFrame(rows)
    out = Path("reports") / args.out
    out.mkdir(parents=True, exist_ok=True)
    df.round(2).to_csv(out / "sonuclar.csv", index=False)

    # Pencereler arasi ozet: her pencerede getiri/(1+dusus) skoru, ortalama + en kotu
    df["skor"] = df["getiri"] / (100 + df["dusus"]) * 100
    piv_r = df.pivot(index="varyant", columns="pencere", values="getiri")
    piv_d = df.pivot(index="varyant", columns="pencere", values="dusus")
    summary = pd.DataFrame({
        "ort_getiri": piv_r.mean(axis=1), "min_getiri": piv_r.min(axis=1),
        "ort_dusus": piv_d.mean(axis=1), "max_dusus": piv_d.max(axis=1),
        "ort_skor": df.groupby("varyant")["skor"].mean(), "pozitif_pencere": (piv_r > 0).sum(axis=1),
    }).sort_values("ort_skor", ascending=False)
    lines = ["=" * 100, f"CIKIS MEKANIZMASI KIYASI  |  {args.capital:.0f} USDT  |  buyuk %{alloc.get('major', 0) * 100:.0f}  |  pencereler: {', '.join(WINDOWS)}", "=" * 100]
    lines.append(f"{'Varyant':32}" + "".join(f"{w[:7]:>18}" for w in WINDOWS) + f"{'ort_skor':>10}")
    lines.append(f"{'(getiri% / dusus%)':32}")
    for v in summary.index:
        cells = "".join(f"{piv_r.loc[v, w]:+7.1f} / {piv_d.loc[v, w]:5.1f}".rjust(18) for w in WINDOWS)
        lines.append(f"{v:32}{cells}{summary.loc[v, 'ort_skor']:>10.2f}")
    bh = df[df["varyant"] == list(variants)[0]].set_index("pencere")["al_tut"]
    lines.append(f"{'al-tut':32}" + "".join(f"{bh[w]:+7.1f}".rjust(18) for w in WINDOWS))
    lines.append("-" * 100)
    lines.append(summary.round(2).to_string())
    lines.append("-" * 100)
    lines.append("Varyant parametreleri:")
    for v, o in variants.items():
        lines.append(f"  {v:32} {json.dumps(o)}")
    text = "\n".join(lines)
    (out / "ozet.txt").write_text(text, encoding="utf-8")
    print()
    print(text)
    print(f"\nKaydedildi: {out.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
