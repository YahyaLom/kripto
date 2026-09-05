# kriptoBot

Binance spot piyasasinda trend takibi yapan alim-satim botu. Bilgisayar acikken calisir.

**Uyari:** Hicbir bot kar garantisi vermez. Gercek paraya gecmeden once backtest, paper ve testnet asamalari tamamlanmali.

## Kurulum (bir kez)

```
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
```

Sonra `.env` dosyasini bir metin editoru ile acip anahtarlari doldurun.

## Modlar

| Komut | Ne yapar | Anahtar gerekir mi |
|---|---|---|
| `python -m bot.main --mode backtest` | Gecmis veride strateji testi, rapor basar | Hayir |
| `python -m bot.main --mode optimize` | Parametre taramasi + walk-forward | Hayir |
| `python -m bot.main --mode paper` | Canli fiyat, sanal emir (sifir risk) | Hayir |
| `python -m bot.main --mode testnet --check` | Testnet baglanti + bakiye | Testnet |
| `python -m bot.main --mode testnet` | Binance testnet'e gercek emir (sahte para) | Testnet |
| `python -m bot.main --mode live` | Gercek hesap. `.env` icinde `LIVE_CONFIRM=yes` sart | Gercek |
| `python -m bot.main --mode paper --report` | Veritabanindan performans raporu | Hayir |

Senaryo: "2025 Haziran'da 1000 USDT ile baslasaydim ne olurdu, hangi islemleri yapardi?"

```
python -m bot.main --mode backtest --from 2025-06-01 --capital 1000 --trades
```

Sonuclari dosyaya kaydetmek (bot islemleri + al-tut, kiyaslama icin) -> `reports/<tarih>_<sermaye>usd_buyuk<pay>/`:

```
python -m bot.save_test --from 2026-01-01 --capital 500 --alloc 100
```

Cikan dosyalar: `ozet.txt` (bot vs al-tut, aylik, islem listesi), `bot_islemler.csv`, `al_tut.csv`, `sermaye_gunluk.csv` (gun gun bot / al-tut / BTC / ETH), `ozet.json`.

## Karar mekanizmasi (2026-09-04 guncellemesi)

- **Giris (entry_mode: state):** EMA10 > EMA50, fiyat > EMA200 ve RSI 40-80 oldugu surece girilir. Kesisim beklenmez;
  stop yedikten sonra trend suruyorsa 6 mum (1 gun) sonra yeniden girer.
- **Piramit (Turtle):** fiyat son kademeden 0.2 ATR yukari gidince yeni kademe eklenir, en fazla 6 kademe (buyuk coinler).
  2026-09-04: 4x0.5'ten 6x0.2'ye gecildi; Kasim 2024 gibi ralilerde para daha hizli pozisyona giriyor (bkz. `reports/piramit_ince_ayar`).
  Her kademe butcenin %1'i risk ile boyutlanir. Kucuk coinlerde piramit kapali.
- **Cikis:** SADECE iz suren stop: stop = zirve - 5 x ATR, asla asagi inmez. Kar-al yok, EMA kesisim cikisi yok
  (buyuk coinlerde). Boylece dik yukselislerde geri cekilmelerde satip pahaliya geri almaz.
- **Hesap freni:** zirveden %30 dususte bot durur. 2024-26 testinde en fazla %24 dustu.

Ocak 2024 - Eylul 2026, 1000 USDT, %100 buyuk coin: +188% (al-tut +48%), dusus %26, 101 islem (6x0.2 piramit; eski 4x0.5: +139%).
Daha az risk: `pyramid_max_units: 2`, `atr_stop_mult: 4.0` -> +78%, dusus %20. Daha cok: `risk_per_trade: 0.015` -> +183%, dusus %29.
Test edilen ama secilmeyen: kar kilitleme (pct_trail), Donchian kirilimi, EMA cikisi, gunluk mum.

**Kar koruma eklentileri (2026-09-04):** iz suren stop'un ustune calisan 4 mekanizma eklendi ve 4 tarih penceresinde
(2024, 2025, 2025-07, 2026) kiyaslandi (`python -m bot.exit_lab`, sonuclar `reports/cikis_mekanizmalari*/`):
basabas kilidi (`breakeven_atr`), kar buyudukce daralan stop (`trail_tiers`), kismi kar alma (`partial_tp_atr`),
yuzde kilidi (`lock_activate_pct`/`lock_trail_pct`). Sonuc: erken kilitler kazanan buyuk islemleri erken kapatip getiriyi
dusurdu (basabas 1 ATR +80%, kilit 15/5 +90%, kademe +56%, kismi +35%; mevcut +137%). Sadece genis yuzde kilidi (%30 sonra %10)
her pencerede esit veya biraz iyi -> acik. Digerleri `settings.yaml` icinde null (kapali) ama hazir.

**Senaryo kaydi:** `python -m bot.save_test --from 2026-01-01 --capital 500 --alloc 100` -> `reports/` altina bot islemleri,
al-tut, gunluk sermaye ve ozet dosyalari.

## Bot kasasi (sermaye siniri)

`settings.yaml` icinde `testnet.capital: 1000` -> bot hesaptaki tum bakiyeyi degil, sadece 1000 USDT'lik kendi kasasini
kullanir; hesaptaki diger coinler ve bakiye sayilmaz. Gercek parada `live.capital` ile ayni sinir konabilir (null = tum bakiye).
Kayitlari sifirlamak (acik pozisyonlari satar, gecmisi siler; once botu durdurun):

```
.venv\Scripts\python.exe -m bot.reset --mode testnet
```

## Coin gruplari ve sermaye dagilimi

`config/settings.yaml` icinde iki grup (profil) var:

- **major** (Buyuk coinler): BTC, ETH. Varsayilan strateji, islem basina %1 risk, en fazla 2 pozisyon.
- **alt** (Kucuk coinler): BNB, SOL, XRP, ADA, DOGE, AVAX, LINK, DOT, LTC, TRX. Daha genis stop (5xATR),
  islem basina %0.5 risk, en fazla 3 pozisyon.

Her grubun butcesi = toplam sermaye x pay. Pay panelden ayarlanir (kaydirici: %100 buyuk ... %100 kucuk);
bot her turda bu ayari okur. Komut satirinda: `--alloc 80` (buyuk coin payi %80).

## Panel (tarayici arayuzu)

`run_dashboard.bat` dosyasina cift tiklayin; http://localhost:8080 acilir.

- **Canli** sekmesi: toplam sermaye ve nakit, dagilim kaydiricisi, grup ozetleri (butce, yatirilmis, K/Z),
  "param nerede" tablosu (nakit + coin miktarlari ve degerleri), sermaye grafigi, acik pozisyonlar,
  sinyal durumu, kapanan islemler (alis/satis fiyati, odenen, alinan, K/Z), borsaya giden emirler, log.
- **Senaryo** sekmesi: tarih ve sermaye girin, "Calistir" deyin. Bot ile al-tut karsilastirma grafigi,
  aylik getiri ve her islemin listesi. Kisayol: http://localhost:8080/#senaryo

Panel botu degistirmez, sadece okur. Bot ve panel ayni anda calisabilir.

Komutlari her zaman `.venv\Scripts\python.exe` ile veya sanal ortami aktif ederek calistirin.
Kolay yol: `run_paper.bat` veya `run_testnet.bat` dosyasina cift tiklayin (hata olursa 30 sn sonra kendini yeniden baslatir).

## Telegram

1. Telegram'da `@BotFather` -> `/newbot` -> token'i `.env` icine `TELEGRAM_BOT_TOKEN=` olarak yazin.
2. Olusturdugunuz bota Telegram'dan bir mesaj gonderin (ornegin "merhaba").
3. `python -m bot.notifier --get-chat-id` -> cikan sayiyi `TELEGRAM_CHAT_ID=` olarak yazin.
4. `python -m bot.notifier --test` -> telefona test mesaji gelmeli.

## Testnet anahtari

1. https://testnet.binance.vision adresine gidin, GitHub hesabiyla giris yapin.
2. "Generate HMAC_SHA256 Key" -> API Key ve Secret'i `.env` icine yazin.
3. `python -m bot.main --mode testnet --check` bakiyeyi gostermeli.

## Ayarlar

`config/settings.yaml`: ciftler, zaman dilimi, strateji ve risk parametreleri. Anahtarlar burada degil, `.env` icinde.

## Testler

```
.venv\Scripts\python.exe -m pytest -q
```

## Dosyalar

- `bot/strategy.py` sinyal kurallari, `bot/risk.py` pozisyon boyutu ve limitler
- `bot/backtest.py` gecmis veri simulasyonu, `bot/optimize.py` parametre taramasi
- `bot/trader.py` canli dongu, `bot/executor.py` emir gonderme, `bot/portfolio.py` SQLite kayit
- `data/` mum onbellegi ve `bot.db`, `logs/` gunluk loglar
