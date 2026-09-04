"""Parametre taramasi ve walk-forward analizi."""

from __future__ import annotations

import itertools
import logging
from datetime import timedelta

import pandas as pd

from bot.backtest import BacktestResult, run_backtest

log = logging.getLogger("bot.optimize")


def _slice(data: dict[str, pd.DataFrame], start, end) -> dict[str, pd.DataFrame]:
    out = {}
    for sym, df in data.items():
        m = (df["timestamp"] >= start) & (df["timestamp"] < end)
        if m.sum() > 250:
            out[sym] = df[m].reset_index(drop=True)
    return out


def grid_search(data, base_params: dict, grid: dict, risk: dict, bt: dict, timeframe: str) -> list[tuple[dict, BacktestResult]]:
    keys = list(grid)
    results = []
    combos = list(itertools.product(*[grid[k] for k in keys]))
    log.info("%d kombinasyon taraniyor...", len(combos))
    for combo in combos:
        params = dict(base_params)
        params.update(dict(zip(keys, combo)))
        if params["ema_fast"] >= params["ema_slow"]:
            continue
        res = run_backtest(data, params, risk, bt["initial_capital"], bt["fee"], bt["slippage"], timeframe)
        results.append((params, res))
    results.sort(key=lambda x: x[1].score(), reverse=True)
    return results


def walk_forward(data, base_params: dict, grid: dict, risk: dict, bt: dict, timeframe: str, train_days: int, test_days: int) -> str:
    """Egitim penceresinde en iyi parametreyi bul, sonraki test penceresinde dene; kaydir."""
    all_ts = pd.concat([df["timestamp"] for df in data.values()])
    start, end = all_ts.min(), all_ts.max()
    cursor = start
    rows = []
    while cursor + timedelta(days=train_days + test_days) <= end:
        tr_s, tr_e = cursor, cursor + timedelta(days=train_days)
        te_s, te_e = tr_e, tr_e + timedelta(days=test_days)
        train = _slice(data, tr_s, tr_e)
        test = _slice(data, te_s, te_e)
        if not train or not test:
            cursor = cursor + timedelta(days=test_days)
            continue
        best_params, best_res = grid_search(train, base_params, grid, risk, bt, timeframe)[0]
        test_res = run_backtest(test, best_params, risk, bt["initial_capital"], bt["fee"], bt["slippage"], timeframe)
        chosen = {k: best_params[k] for k in grid}
        rows.append({
            "test_donemi": f"{te_s.date()} -> {te_e.date()}",
            "secilen": chosen,
            "egitim_getiri": best_res.total_return,
            "test_getiri": test_res.total_return,
            "test_altut": test_res.buy_hold_return,
            "test_dusus": test_res.max_drawdown,
            "test_islem": len(test_res.trades),
        })
        log.info("WF %s: egitim %+.1f%% | test %+.1f%% (al-tut %+.1f%%) | %s", rows[-1]["test_donemi"], best_res.total_return * 100, test_res.total_return * 100, test_res.buy_hold_return * 100, chosen)
        cursor = cursor + timedelta(days=test_days)   # test pencereleri ardisik olsun

    if not rows:
        return "Walk-forward icin yeterli veri yok."
    df = pd.DataFrame(rows)
    lines = ["=" * 60, "WALK-FORWARD RAPORU", "=" * 60]
    for _, r in df.iterrows():
        lines.append(f"{r['test_donemi']}  test {r['test_getiri']:+.2%} (al-tut {r['test_altut']:+.2%}, dusus {r['test_dusus']:.1%}, {r['test_islem']} islem)  {r['secilen']}")
    lines += [
        "-" * 60,
        f"Test donemlerinde ortalama getiri : {df['test_getiri'].mean():+.2%}",
        f"Pozitif test donemi orani         : {(df['test_getiri'] > 0).mean():.0%}",
        f"Al-tut'u gecen donem orani        : {(df['test_getiri'] > df['test_altut']).mean():.0%}",
        f"Toplam test islemi                : {int(df['test_islem'].sum())}",
        "=" * 60,
    ]
    return "\n".join(lines)
