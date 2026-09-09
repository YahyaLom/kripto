"""SQLite ile kalici durum: pozisyonlar, islemler, sermaye gecmisi, anahtar-deger."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from bot.risk import Position

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    qty REAL NOT NULL,
    entry_price REAL NOT NULL,
    stop REAL NOT NULL,
    take_profit REAL NOT NULL,
    highest REAL NOT NULL,
    entry_fee REAL NOT NULL DEFAULT 0,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    exit_price REAL,
    pnl REAL,
    reason TEXT,
    status TEXT NOT NULL DEFAULT 'OPEN'
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    ts TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty REAL NOT NULL,
    price REAL NOT NULL,
    fee REAL NOT NULL,
    exchange_id TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS equity (
    ts TEXT NOT NULL,
    mode TEXT NOT NULL,
    equity REAL NOT NULL,
    cash REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS state (
    mode TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (mode, key)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Portfolio:
    def __init__(self, db_path: Path, mode: str):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.mode = mode
        # Bot ve panel ayni dosyayi paylasiyor. WAL kipi ve bekleme suresi
        # olmadan yazma catismasi "database is locked" ile donguyu kesiyordu.
        self.conn = sqlite3.connect(db_path, timeout=30.0)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        # eski veritabanlarina piramit kolonlarini ekle
        for col, typ in (("units", "INTEGER NOT NULL DEFAULT 1"), ("last_add_price", "REAL NOT NULL DEFAULT 0"),
                         ("entry_atr", "REAL NOT NULL DEFAULT 0"), ("partial_done", "INTEGER NOT NULL DEFAULT 0"), ("realized", "REAL NOT NULL DEFAULT 0")):
            try:
                self.conn.execute(f"ALTER TABLE positions ADD COLUMN {col} {typ}")
                self.conn.commit()
            except sqlite3.OperationalError:
                pass

    # ---------- state ----------
    def get_state(self, key: str, default: str | None = None) -> str | None:
        r = self.conn.execute("SELECT value FROM state WHERE mode=? AND key=?", (self.mode, key)).fetchone()
        return r["value"] if r else default

    def set_state(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO state(mode,key,value) VALUES(?,?,?) ON CONFLICT(mode,key) DO UPDATE SET value=excluded.value",
            (self.mode, key, str(value)),
        )
        self.conn.commit()

    def get_float(self, key: str, default: float) -> float:
        v = self.get_state(key)
        return float(v) if v is not None else default

    # ---------- hesap geneli (moddan bagimsiz) ayarlar, orn. panelden secilen dagilim ----------
    GLOBAL = "global"

    def get_global(self, key: str, default: str | None = None) -> str | None:
        r = self.conn.execute("SELECT value FROM state WHERE mode=? AND key=?", (self.GLOBAL, key)).fetchone()
        return r["value"] if r else default

    def set_global(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO state(mode,key,value) VALUES(?,?,?) ON CONFLICT(mode,key) DO UPDATE SET value=excluded.value",
            (self.GLOBAL, key, str(value)),
        )
        self.conn.commit()

    # ---------- pozisyon ----------
    def open_positions(self) -> list[Position]:
        rows = self.conn.execute("SELECT * FROM positions WHERE mode=? AND status='OPEN'", (self.mode,)).fetchall()
        return [
            Position(
                symbol=r["symbol"], qty=r["qty"], entry_price=r["entry_price"], stop=r["stop"],
                take_profit=r["take_profit"], highest=r["highest"], entry_fee=r["entry_fee"],
                opened_at=datetime.fromisoformat(r["opened_at"]), id=r["id"],
                units=int(r["units"] or 1), last_add_price=float(r["last_add_price"] or 0.0),
                entry_atr=float(r["entry_atr"] or 0.0), partial_done=int(r["partial_done"] or 0), realized=float(r["realized"] or 0.0),
            )
            for r in rows
        ]

    def add_position(self, pos: Position) -> int:
        cur = self.conn.execute(
            "INSERT INTO positions(mode,symbol,qty,entry_price,stop,take_profit,highest,entry_fee,opened_at,entry_atr) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (self.mode, pos.symbol, pos.qty, pos.entry_price, pos.stop, pos.take_profit, pos.highest, pos.entry_fee, pos.opened_at.isoformat(), pos.entry_atr),
        )
        self.conn.commit()
        pos.id = cur.lastrowid
        return pos.id

    def update_stops(self, pos: Position) -> None:
        self.conn.execute("UPDATE positions SET stop=?, highest=? WHERE id=?", (pos.stop, pos.highest, pos.id))
        self.conn.commit()

    def update_position(self, pos: Position) -> None:
        """Piramit kademesi veya kismi satis sonrasi miktar / ortalama giris / komisyon / kademe / kismi bilgisini yazar."""
        self.conn.execute(
            "UPDATE positions SET qty=?, entry_price=?, entry_fee=?, units=?, last_add_price=?, stop=?, highest=?, partial_done=?, realized=? WHERE id=?",
            (pos.qty, pos.entry_price, pos.entry_fee, pos.units, pos.last_add_price, pos.stop, pos.highest, pos.partial_done, pos.realized, pos.id),
        )
        self.conn.commit()

    def close_position(self, pos: Position, exit_price: float, pnl: float, reason: str) -> None:
        self.conn.execute(
            "UPDATE positions SET status='CLOSED', closed_at=?, exit_price=?, pnl=?, reason=? WHERE id=?",
            (_now(), exit_price, pnl, reason, pos.id),
        )
        self.conn.commit()

    def last_exit_times(self) -> dict[str, datetime]:
        rows = self.conn.execute(
            "SELECT symbol, MAX(closed_at) AS t FROM positions WHERE mode=? AND status='CLOSED' GROUP BY symbol", (self.mode,)
        ).fetchall()
        return {r["symbol"]: datetime.fromisoformat(r["t"]) for r in rows if r["t"]}

    # ---------- emir / sermaye ----------
    def log_order(self, symbol: str, side: str, qty: float, price: float, fee: float, exchange_id: str | None, note: str = "") -> None:
        self.conn.execute(
            "INSERT INTO orders(mode,ts,symbol,side,qty,price,fee,exchange_id,note) VALUES(?,?,?,?,?,?,?,?,?)",
            (self.mode, _now(), symbol, side, qty, price, fee, exchange_id, note),
        )
        self.conn.commit()

    def snapshot_equity(self, equity: float, cash: float) -> None:
        self.conn.execute("INSERT INTO equity(ts,mode,equity,cash) VALUES(?,?,?,?)", (_now(), self.mode, equity, cash))
        self.conn.commit()

    # ---------- rapor ----------
    def report(self) -> str:
        closed = self.conn.execute(
            "SELECT * FROM positions WHERE mode=? AND status='CLOSED' ORDER BY closed_at", (self.mode,)
        ).fetchall()
        opened = self.open_positions()
        eq = self.conn.execute("SELECT ts, equity FROM equity WHERE mode=? ORDER BY ts", (self.mode,)).fetchall()
        lines = [f"=== {self.mode.upper()} RAPORU ===", f"Kapanan islem: {len(closed)}"]
        if closed:
            pnls = [r["pnl"] for r in closed]
            wins = [p for p in pnls if p > 0]
            lines += [
                f"Toplam net PnL : {sum(pnls):+.2f} USDT",
                f"Kazanma orani  : {len(wins) / len(pnls):.1%}",
                f"En iyi / en kotu: {max(pnls):+.2f} / {min(pnls):+.2f}",
            ]
            for r in closed[-10:]:
                lines.append(f"  {r['closed_at'][:16]} {r['symbol']:9} {r['reason']:12} {r['pnl']:+.2f}")
        lines.append(f"Acik pozisyon : {len(opened)}")
        for p in opened:
            lines.append(f"  {p.symbol:9} qty={p.qty:.6f} giris={p.entry_price:.2f} stop={p.stop:.2f} tp={p.take_profit:.2f}")
        if eq:
            lines.append(f"Sermaye: ilk {eq[0]['equity']:.2f} -> son {eq[-1]['equity']:.2f} USDT ({eq[-1]['ts'][:16]})")
        return "\n".join(lines)
