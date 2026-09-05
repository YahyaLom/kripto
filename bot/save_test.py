"""Senaryo testini calistirip sonuclari dosyaya kaydeder: bot islemleri + al-tut, kiyaslama icin.

  python -m bot.save_test --from 2026-01-01 --capital 500 --alloc 100

Cikti: reports/<etiket>/ altina
  ozet.txt           bot vs al-tut ozeti + aylik getiri + islem listesi
  bot_islemler.csv   botun her islemi
  al_tut.csv         al-tut detayi (her coine kac $ ile girildi, kac adet, son deger)
  sermaye_gunluk.csv gun gun: bot sermayesi, al-tut degeri, BTC/ETH fiyati
  ozet.json          makine okunur ozet
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from bot.backtest import run_backtest
from bot.config import load_settings
from bot.data import load_history
from bot.exchange import Exchange
from bot.main import current_allocation


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start", required=True)
    ap.add_argument("--capital", type=float, required=True)
    ap.add_argument("--alloc", type=float, default=None, help="buyuk coin payi yuzde")
    ap.add_argument("--label", default=None, help="klasor adi (varsayilan tarih+sermaye+dagilim)")
    args = ap.parse_args()

    settings = load_settings()
    ex = Exchange(settings.exchange["id"], "public")
    start = datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc)
    days = max(settings.backtest["history_days"], (datetime.now(timezone.utc) - start).days + 60)
    data = {sym: load_history(ex, sym, settings.timeframe, days) for sym in settings.pairs}
    bt = settings.backtest
    alloc = current_allocation(settings, args.alloc)
    res = run_backtest(data, settings.strategy, settings.risk, args.capital, bt["fee"], bt["slippage"],
                       settings.timeframe, start=start, profiles=settings.profiles, allocation=alloc)

    major_pct = int(round(alloc.get("major", 0) * 100))
    label = args.label or f"{args.start}_{int(args.capital)}usd_buyuk{major_pct}"
    out = Path("reports") / label
    out.mkdir(parents=True, exist_ok=True)

    # --- bot islemleri ---
    rows = []
    for i, t in enumerate(res.trades, 1):
        rows.append({
            "no": i, "coin": t.symbol, "grup": t.profile,
            "giris_zamani": t.entry_time.strftime("%Y-%m-%d %H:%M"), "cikis_zamani": t.exit_time.strftime("%Y-%m-%d %H:%M"),
            "giris_fiyat": round(t.entry_price, 4), "cikis_fiyat": round(t.exit_price, 4), "miktar": round(t.qty, 6),
            "yatirilan_usd": round(t.entry_price * t.qty, 2), "pnl_usd": round(t.pnl, 2), "pnl_pct": round(t.pnl_pct * 100, 2),
            "sebep": t.reason, "gun": (t.exit_time - t.entry_time).days,
        })
    pd.DataFrame(rows).to_csv(out / "bot_islemler.csv", index=False)

    # --- al-tut: sermaye profil payina gore, profil icinde esit bolunur; ilk mumun kapanisindan alinir ---
    st = pd.Timestamp(start)
    bh_rows, bh_series = [], []
    for name, prof in settings.profiles.items():
        syms = [s for s in prof.pairs if s in data]
        share = alloc.get(name, 0.0)
        if not syms or share <= 0:
            continue
        for sym in syms:
            df = data[sym].set_index("timestamp")
            df = df[df.index >= st]
            first_px, last_px = float(df["close"].iloc[0]), float(df["close"].iloc[-1])
            usd = args.capital * share / len(syms)
            qty = usd * (1 - bt["fee"]) / first_px
            bh_rows.append({
                "coin": sym, "grup": name, "alim_zamani": df.index[0].strftime("%Y-%m-%d %H:%M"),
                "alim_fiyat": round(first_px, 4), "yatirilan_usd": round(usd, 2), "miktar": round(qty, 6),
                "son_fiyat": round(last_px, 4), "son_deger_usd": round(qty * last_px, 2),
                "getiri_pct": round((last_px / first_px - 1) * 100, 2),
            })
            bh_series.append((df["close"] * qty).rename(sym))
    pd.DataFrame(bh_rows).to_csv(out / "al_tut.csv", index=False)
    bh_value = pd.concat(bh_series, axis=1).ffill().sum(axis=1)

    # --- gunluk sermaye egrisi ---
    daily = pd.DataFrame({
        "bot_sermaye": res.equity.resample("1D").last(),
        "al_tut_deger": bh_value.resample("1D").last(),
        "pozisyonda_usd": res.invested.resample("1D").last() if res.invested is not None else None,
    })
    daily["pozisyonda_pct"] = (daily["pozisyonda_usd"] / daily["bot_sermaye"] * 100).round(1)
    for sym in ("BTC/USDT", "ETH/USDT"):
        if sym in data:
            px = data[sym].set_index("timestamp")["close"]
            daily[sym.split("/")[0] + "_fiyat"] = px[px.index >= st].resample("1D").last()
    daily = daily.dropna(subset=["bot_sermaye"]).round(2)
    daily.index = daily.index.strftime("%Y-%m-%d")
    daily.index.name = "tarih"
    daily.to_csv(out / "sermaye_gunluk.csv")

    # --- ozet ---
    bh_final = float(bh_value.iloc[-1])
    bh_dd = float((1 - bh_value / bh_value.cummax()).max())
    summary = {
        "baslangic_tarihi": args.start, "bitis_tarihi": res.equity.index[-1].strftime("%Y-%m-%d %H:%M"),
        "sermaye": args.capital, "dagilim": alloc, "coinler": [r["coin"] for r in bh_rows],
        "bot": {"bitis": round(res.final_equity, 2), "getiri_pct": round(res.total_return * 100, 2),
                "max_dusus_pct": round(res.max_drawdown * 100, 2), "islem": len(res.trades),
                "kazanma_pct": round(res.win_rate * 100, 1), "kar_faktoru": round(res.profit_factor, 2)},
        "al_tut": {"bitis": round(bh_final, 2), "getiri_pct": round((bh_final / args.capital - 1) * 100, 2),
                   "max_dusus_pct": round(bh_dd * 100, 2)},
        "fark_usd": round(res.final_equity - bh_final, 2),
        "strateji": settings.strategy, "risk": settings.risk,
        "olusturma": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    (out / "ozet.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str), encoding="utf-8")

    monthly_bot = res.equity.resample("ME").last()
    monthly_bh = bh_value.resample("ME").last()
    lines = [
        "=" * 64,
        f"SENARYO: {args.start} -> {summary['bitis_tarihi']}  |  {args.capital:.0f} USDT  |  buyuk %{major_pct}",
        "=" * 64,
        f"{'':18}{'BOT':>14}{'AL-TUT':>14}",
        f"{'Bitis (USDT)':18}{res.final_equity:>14.2f}{bh_final:>14.2f}",
        f"{'Getiri':18}{res.total_return:>14.2%}{bh_final / args.capital - 1:>14.2%}",
        f"{'Max dusus':18}{res.max_drawdown:>14.2%}{bh_dd:>14.2%}",
        f"{'Islem sayisi':18}{len(res.trades):>14d}{len(bh_rows):>14d}",
        f"{'Kazanma orani':18}{res.win_rate:>14.1%}{'-':>14}",
        f"Fark (bot - al-tut): {res.final_equity - bh_final:+.2f} USDT",
        "-" * 64,
        "Ay sonu sermaye (bot / al-tut):",
    ]
    prev_bot, prev_bh = args.capital, args.capital
    for ts in monthly_bot.index:
        b = float(monthly_bot[ts])
        h = float(monthly_bh[ts]) if ts in monthly_bh.index else prev_bh
        lines.append(f"  {ts.strftime('%Y-%m')}  bot {b:8.2f} ({b / prev_bot - 1:+7.2%})   al-tut {h:8.2f} ({h / prev_bh - 1:+7.2%})")
        prev_bot, prev_bh = b, h
    lines += ["-" * 64, "Al-tut detayi:"]
    for r in bh_rows:
        lines.append(f"  {r['coin']:9} {r['yatirilan_usd']:7.2f}$ ile {r['miktar']:.6f} adet @ {r['alim_fiyat']:.2f}"
                     f" -> simdi {r['son_deger_usd']:.2f}$ ({r['getiri_pct']:+.1f}%)")
    head = list(lines)
    lines += ["-" * 64, res.report(settings.timeframe), "", res.trades_table()]
    (out / "ozet.txt").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(head))
    print(f"\nKaydedildi: {out.resolve()}")
    for f in sorted(out.iterdir()):
        print(f"  {f.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
