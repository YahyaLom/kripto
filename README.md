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

## Karar mekanizmasi (2026-09-04 guncellemesi)

- **Giris (entry_mode: state):** EMA10 > EMA50, fiyat > EMA200 ve RSI 40-80 oldugu surece girilir. Kesisim beklenmez;
  stop yedikten sonra trend suruyorsa 6 mum (1 gun) sonra yeniden girer.
- **Piramit (Turtle):** fiyat son kademeden 0.5 ATR yukari gidince yeni kademe eklenir, en fazla 4 kademe (buyuk coinler).
  Her kademe butcenin %1'i risk ile boyutlanir. Kucuk coinlerde piramit kapali.
- **Cikis:** SADECE iz suren stop: stop = zirve - 5 x ATR, asla asagi inmez. Kar-al yok, EMA kesisim cikisi yok
  (buyuk coinlerde). Boylece dik yukselislerde geri cekilmelerde satip pahaliya geri almaz.
- **Hesap freni:** zirveden %30 dususte bot durur. 2024-26 testinde en fazla %24 dustu.

Ocak 2024 - Eylul 2026, 1000 USDT, %100 buyuk coin: +139% (al-tut +50%), dusus %24, 111 islem.
Daha az risk: `pyramid_max_units: 2`, `atr_stop_mult: 4.0` -> +78%, dusus %20. Daha cok: `risk_per_trade: 0.015` -> +183%, dusus %29.
Test edilen ama secilmeyen: kar kilitleme (pct_trail), Donchian kirilimi, EMA cikisi, gunluk mum.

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
