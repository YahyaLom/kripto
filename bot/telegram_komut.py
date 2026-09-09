"""Telegram uzerinden komut dinleyici ve mesaj bicimleyiciler.

Kullanici sohbete @cuzdan, @kripto, @gecmis gibi bir mesaj yazar, bot cevap
verir. Dinleyici ayri bir is parcaciginda calisir ve kendi veritabani
baglantisini kullanir; islem dongusunu yavaslatmaz. Cevaplar veritabanindan
ve halka acik fiyatlardan uretilir, alim satim yapan borsa baglantisina
dokunulmaz.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

import requests

log = logging.getLogger("bot.komut")

TELEGRAM = "https://api.telegram.org/bot"

_HARFLER = {
    "ı": "i", "İ": "i", "ş": "s", "Ş": "s", "ğ": "g",
    "Ğ": "g", "ü": "u", "Ü": "u", "ö": "o", "Ö": "o",
    "ç": "c", "Ç": "c",
}

AYLAR = ["Oca", "Şub", "Mar", "Nis", "May", "Haz", "Tem", "Ağu", "Eyl", "Eki", "Kas", "Ara"]

CIKIS_SEBEBI = {
    "STOP": "stop seviyesine düştü",
    "TAKE_PROFIT": "hedef fiyata ulaştı",
    "SIGNAL": "strateji çıkış sinyali verdi",
    "TRAIL": "iz süren stop çalıştı",
    "RESET": "kayıtlar sıfırlandı",
}


# ---------------------------------------------------------------- bicimleyiciler
def sadelestir(s: str) -> str:
    """Turkce harfleri sadelestirip komut anahtarina cevirir."""
    s = s.strip().lstrip("@/").strip()
    return "".join(_HARFLER.get(ch, ch) for ch in s).lower()


def para(n: float, basamak: int = 2) -> str:
    """1234.5 -> 1.234,50 (Turkce sayi bicimi)."""
    s = f"{n:,.{basamak}f}"
    return s.replace(",", "\x00").replace(".", ",").replace("\x00", ".")


def isaret(n: float, basamak: int = 2) -> str:
    return ("+" if n >= 0 else "-") + para(abs(n), basamak)


def yuzde(oran: float) -> str:
    return ("+" if oran >= 0 else "-") + para(abs(oran) * 100, 2) + "%"


def sebep_metni(kod: str | None) -> str:
    if not kod:
        return "bilinmiyor"
    return CIKIS_SEBEBI.get(kod.upper(), kod)


def tarih(ts: str | None) -> str:
    if not ts:
        return "-"
    try:
        d = datetime.fromisoformat(ts)
        return f"{d.day:02d} {AYLAR[d.month - 1]} {d.hour:02d}:{d.minute:02d}"
    except Exception:
        return str(ts)[:16]


# ---------------------------------------------------------------- cevaplar
class Cevaplar:
    """Komut cevaplarini veritabanindan uretir."""

    def __init__(self, db_path: Path, mode: str, quote: str, fiyat_al):
        self.db_path = db_path
        self.mode = mode
        self.quote = quote
        self.fiyat_al = fiyat_al

    def _oku(self):
        c = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=15.0)
        c.execute("PRAGMA busy_timeout=15000")
        c.row_factory = sqlite3.Row
        return c

    def _yaz(self, anahtar: str, deger: str) -> None:
        c = sqlite3.connect(self.db_path, timeout=15.0)
        c.execute("PRAGMA busy_timeout=15000")
        c.execute(
            "INSERT INTO state(mode,key,value) VALUES(?,?,?) "
            "ON CONFLICT(mode,key) DO UPDATE SET value=excluded.value",
            (self.mode, anahtar, deger),
        )
        c.commit()
        c.close()

    def _durdu_mu(self, c) -> bool:
        r = c.execute("SELECT value FROM state WHERE mode=? AND key='halted'", (self.mode,)).fetchone()
        return bool(r and r["value"] == "1")

    # ---------- komutlar ----------
    def cuzdan(self) -> str:
        with self._oku() as c:
            son = c.execute(
                "SELECT ts, equity, cash FROM equity WHERE mode=? ORDER BY ts DESC LIMIT 1", (self.mode,)
            ).fetchone()
            ilk = c.execute(
                "SELECT equity FROM equity WHERE mode=? ORDER BY ts LIMIT 1", (self.mode,)
            ).fetchone()
            acik = c.execute(
                "SELECT COUNT(*) n FROM positions WHERE mode=? AND status='OPEN'", (self.mode,)
            ).fetchone()["n"]
            durdu = self._durdu_mu(c)
        if not son:
            return "Henüz sermaye kaydı yok, bot ilk turunu tamamlamadı."
        toplam, nakit = float(son["equity"]), float(son["cash"])
        satir = [
            "\U0001f4b0 CÜZDAN",
            f"Toplam: {para(toplam)} {self.quote}",
            f"Nakit: {para(nakit)} {self.quote}",
            f"Pozisyonlarda: {para(max(0.0, toplam - nakit))} {self.quote}",
        ]
        if ilk and float(ilk["equity"]) > 0:
            bas = float(ilk["equity"])
            satir.append(f"Başlangıç {para(bas)} → {isaret(toplam - bas)} ({yuzde(toplam / bas - 1)})")
        satir.append(f"Açık pozisyon: {acik}")
        if durdu:
            satir.append("⚠️ Bot şu an DURDURULMUŞ. @devam yazıp sürdürebilirsin.")
        satir.append(f"Son güncelleme: {tarih(son['ts'])}")
        return "\n".join(satir)

    def kripto(self) -> str:
        with self._oku() as c:
            poz = c.execute(
                "SELECT * FROM positions WHERE mode=? AND status='OPEN' ORDER BY opened_at", (self.mode,)
            ).fetchall()
            son = c.execute(
                "SELECT cash FROM equity WHERE mode=? ORDER BY ts DESC LIMIT 1", (self.mode,)
            ).fetchone()
        nakit = float(son["cash"]) if son else 0.0
        if not poz:
            return f"\U0001fa99 Elde coin yok, her şey nakitte: {para(nakit)} {self.quote}"
        satir = ["\U0001fa99 ELDEKİ COİNLER"]
        toplam = 0.0
        for r in poz:
            sym = r["symbol"]
            coin = sym.split("/")[0]
            miktar, giris = float(r["qty"]), float(r["entry_price"])
            px = self.fiyat_al(sym) or giris
            deger = miktar * px
            kz = (px - giris) * miktar
            toplam += deger
            satir.append(f"\n{coin} · {para(miktar, 6)} adet")
            satir.append(f"   giriş {para(giris, 4)} → şimdi {para(px, 4)}")
            satir.append(f"   değer {para(deger)} {self.quote} · {isaret(kz)} ({yuzde(px / giris - 1)})")
            satir.append(f"   stop {para(float(r['stop']), 4)}")
        satir.append(f"\nCoin toplamı: {para(toplam)} {self.quote}")
        satir.append(f"Nakit: {para(nakit)} {self.quote}")
        return "\n".join(satir)

    def gecmis(self, adet: int = 6) -> str:
        with self._oku() as c:
            rows = c.execute(
                "SELECT * FROM positions WHERE mode=? AND status='CLOSED' ORDER BY closed_at DESC LIMIT ?",
                (self.mode, adet),
            ).fetchall()
            top = c.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(pnl),0) s FROM positions WHERE mode=? AND status='CLOSED'",
                (self.mode,),
            ).fetchone()
        if not rows:
            return "Henüz kapanmış işlem yok."
        satir = [f"\U0001f4dc SON {len(rows)} İŞLEM"]
        for r in rows:
            coin = r["symbol"].split("/")[0]
            miktar = float(r["qty"])
            maliyet = float(r["entry_price"]) * miktar
            hasilat = float(r["exit_price"] or 0.0) * miktar
            pnl = float(r["pnl"] or 0.0)
            oran = pnl / maliyet if maliyet else 0.0
            etiket = "kâr" if pnl >= 0 else "zarar"
            satir.append(f"\n{tarih(r['closed_at'])} · {coin}")
            satir.append(f"   {para(miktar, 6)} adet satıldı, {para(hasilat)} {self.quote}")
            satir.append(f"   {etiket} {isaret(pnl)} {self.quote} ({yuzde(oran)})")
            satir.append(f"   sebep: {sebep_metni(r['reason'])}")
        net = float(top["s"])
        satir.append(f"\nToplam {top['n']} kapanmış işlem, net {isaret(net)} {self.quote}")
        return "\n".join(satir)

    def durum(self) -> str:
        with self._oku() as c:
            son = c.execute(
                "SELECT ts, equity FROM equity WHERE mode=? ORDER BY ts DESC LIMIT 1", (self.mode,)
            ).fetchone()
            durdu = self._durdu_mu(c)
            sebep = c.execute(
                "SELECT value FROM state WHERE mode=? AND key='halt_reason'", (self.mode,)
            ).fetchone()
            zirve = c.execute(
                "SELECT value FROM state WHERE mode=? AND key='peak_equity'", (self.mode,)
            ).fetchone()
        satir = [f"⚙️ DURUM ({self.mode})"]
        satir.append("Bot durduruldu ⛔" if durdu else "Bot çalışıyor ✅")
        if durdu and sebep and sebep["value"]:
            satir.append(f"Sebep: {sebep['value']}")
        if son:
            satir.append(f"Sermaye: {para(float(son['equity']))} {self.quote}")
            satir.append(f"Son tur: {tarih(son['ts'])}")
        if zirve:
            satir.append(f"Zirve sermaye: {para(float(zirve['value']))} {self.quote}")
        return "\n".join(satir)

    def durdur(self) -> str:
        self._yaz("halted", "1")
        self._yaz("halt_reason", "Telegram’dan durduruldu")
        return ("⛔ Bot durduruluyor. Yeni işlem açılmayacak, açık pozisyonlar korunuyor.\n"
                "En geç 30 saniye içinde durur. Tekrar başlatmak için @devam yaz.")

    def devam(self) -> str:
        self._yaz("halted", "0")
        self._yaz("halt_reason", "")
        return "▶️ Bot devam ettiriliyor. En geç bir dakika içinde işlem döngüsüne döner."

    def info(self) -> str:
        return (
            "\U0001f4d6 KOMUTLAR\n\n"
            "@cüzdan — toplam para, nakit ve pozisyondaki değer\n"
            "@kripto — elindeki coinler, miktarları ve kâr/zararları\n"
            "@geçmiş — son işlemler ve sonuçları\n"
            "@durum — bot çalışıyor mu, son tur ne zamandı\n"
            "@durdur — yeni işlem açmayı durdurur (pozisyonlara dokunmaz)\n"
            "@devam — durdurulmuş botu tekrar başlatır\n"
            "@info — bu liste\n\n"
            "Türkçe karakter şart değil: @cuzdan, @gecmis de çalışır. "
            "İşaret olarak @ yerine / de kullanabilirsin."
        )


# ---------------------------------------------------------------- dinleyici
class KomutDinleyici(threading.Thread):
    def __init__(self, token: str, chat_id: str, komutlar: dict):
        super().__init__(daemon=True, name="telegram-komut")
        self.token = token
        self.chat_id = str(chat_id)
        self.komutlar = komutlar
        self.offset = 0

    def run(self) -> None:
        try:
            self._eskileri_atla()
        except Exception as e:
            log.warning("eski mesajlar atlanamadi: %s", e)
        log.info("Telegram komut dinleyici basladi")
        while True:
            try:
                self._tur()
            except Exception as e:
                log.warning("komut dinleyici hatasi: %s", e)
                time.sleep(15)

    def _eskileri_atla(self) -> None:
        d = requests.get(f"{TELEGRAM}{self.token}/getUpdates", params={"timeout": 0}, timeout=20).json()
        if d.get("ok") and d.get("result"):
            self.offset = d["result"][-1]["update_id"] + 1

    def _tur(self) -> None:
        d = requests.get(
            f"{TELEGRAM}{self.token}/getUpdates",
            params={"timeout": 30, "offset": self.offset},
            timeout=45,
        ).json()
        if not d.get("ok"):
            time.sleep(10)
            return
        for upd in d.get("result", []):
            self.offset = upd["update_id"] + 1
            msg = upd.get("message") or upd.get("channel_post") or {}
            if str((msg.get("chat") or {}).get("id", "")) != self.chat_id:
                continue
            metin = (msg.get("text") or "").strip()
            if metin:
                self._isle(metin)

    def _isle(self, metin: str) -> None:
        anahtar = sadelestir(metin.split()[0])
        fn = self.komutlar.get(anahtar)
        if not fn:
            self.gonder("Bu komutu bilmiyorum. Komut listesi için @info yaz.")
            return
        log.info("komut alindi: %s", anahtar)
        try:
            self.gonder(fn())
        except Exception as e:
            log.exception("komut calistirilamadi")
            self.gonder(f"Komut çalışırken hata oluştu: {type(e).__name__}")

    def gonder(self, text: str) -> None:
        try:
            requests.post(
                f"{TELEGRAM}{self.token}/sendMessage",
                json={"chat_id": self.chat_id, "text": text},
                timeout=15,
            )
        except Exception as e:
            log.warning("cevap gonderilemedi: %s", e)


def _fiyat_fabrikasi(exchange_id: str):
    """Dinleyici kendi halka acik borsa baglantisini kurar (anahtar gerekmez)."""
    kutu: dict = {}

    def al(sym: str):
        try:
            if "ex" not in kutu:
                from bot.exchange import Exchange
                kutu["ex"] = Exchange(exchange_id, "public")
            return kutu["ex"].fetch_price(sym)
        except Exception as e:
            log.warning("fiyat alinamadi %s: %s", sym, e)
            return None

    return al


def baslat(token: str, chat_id: str, db_path: Path, mode: str, quote: str, exchange_id: str) -> KomutDinleyici:
    cev = Cevaplar(db_path, mode, quote, _fiyat_fabrikasi(exchange_id))
    komutlar = {
        "cuzdan": cev.cuzdan, "bakiye": cev.cuzdan, "para": cev.cuzdan,
        "kripto": cev.kripto, "coin": cev.kripto, "coinler": cev.kripto,
        "gecmis": cev.gecmis, "islemler": cev.gecmis,
        "durum": cev.durum, "durdur": cev.durdur, "devam": cev.devam,
        "info": cev.info, "yardim": cev.info, "komut": cev.info,
        "komutlar": cev.info, "start": cev.info, "help": cev.info,
    }
    d = KomutDinleyici(token, chat_id, komutlar)
    d.start()
    return d
