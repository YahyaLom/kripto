"""Telegram bildirimleri. Token yoksa sessizce devre disi."""

from __future__ import annotations

import logging
import sys
import time

import requests

log = logging.getLogger("bot.notifier")

# Ayni metin bu sure icinde tekrar gonderilmez.
TEKRAR_SUSTURMA_SN = 900
# Bir saatte gonderilecek en fazla mesaj.
SAATLIK_LIMIT = 30


class Notifier:
    """Telegram bildirimleri, tekrar ve sel korumasiyla.

    Bot bir hataya takilip surekli yeniden basladiginda ayni mesaj yuzlerce
    kez gidiyordu. Artik ayni metin TEKRAR_SUSTURMA_SN icinde bir kez, saatte
    de en fazla SAATLIK_LIMIT mesaj gonderilir.
    """

    def __init__(self, token: str | None, chat_id: str | None, prefix: str = ""):
        self.token = token
        self.chat_id = chat_id
        self.prefix = prefix
        self.enabled = bool(token and chat_id)
        self._son_gonderim: dict[str, float] = {}
        self._pencere: list[float] = []
        self._susturuldu = False
        if not self.enabled:
            log.info("Telegram kapali (token/chat_id yok)")

    def send(self, text: str, tekrarlanabilir: bool = False) -> None:
        if not self.enabled:
            return
        simdi = time.time()

        if not tekrarlanabilir:
            son = self._son_gonderim.get(text)
            if son is not None and simdi - son < TEKRAR_SUSTURMA_SN:
                log.info("ayni bildirim yakin zamanda gonderilmisti, atlandi")
                return

        self._pencere = [t for t in self._pencere if simdi - t < 3600]
        if len(self._pencere) >= SAATLIK_LIMIT:
            if not self._susturuldu:
                self._susturuldu = True
                self._gonder("Cok fazla bildirim uretildi, bir sure susturuluyor. Ayrinti icin loglara bakin.")
            log.warning("saatlik bildirim limiti doldu, mesaj atlandi")
            return

        self._susturuldu = False
        self._pencere.append(simdi)
        self._son_gonderim[text] = simdi
        self._gonder(text)

    def _gonder(self, text: str) -> None:
        try:
            requests.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={"chat_id": self.chat_id, "text": f"{self.prefix}{text}"},
                timeout=10,
            )
        except Exception as e:  # bildirim hatasi botu durdurmasin
            log.warning("Telegram gonderilemedi: %s", e)


def get_chat_id(token: str) -> None:
    """Bota mesaj attiktan sonra chat_id'yi bulur."""
    r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=10).json()
    if not r.get("ok"):
        print("Hata:", r)
        return
    seen = set()
    for upd in r.get("result", []):
        msg = upd.get("message") or upd.get("channel_post") or {}
        chat = msg.get("chat", {})
        if chat.get("id") and chat["id"] not in seen:
            seen.add(chat["id"])
            print(f"chat_id = {chat['id']}   ({chat.get('first_name') or chat.get('title') or ''})")
    if not seen:
        print("Mesaj bulunamadi. Once Telegram'da botunuza bir mesaj gonderin (ornegin: merhaba), sonra tekrar calistirin.")


if __name__ == "__main__":
    from bot.config import Credentials

    if "--get-chat-id" in sys.argv:
        creds = Credentials()
        if not creds.telegram_token:
            print(".env icinde TELEGRAM_BOT_TOKEN yok")
            sys.exit(1)
        get_chat_id(creds.telegram_token)
    elif "--test" in sys.argv:
        creds = Credentials()
        n = Notifier(creds.telegram_token, creds.telegram_chat_id)
        n.send("Test mesaji: kriptoBot Telegram baglantisi calisiyor.")
        print("gonderildi" if n.enabled else "token/chat_id eksik")
    else:
        print("kullanim: python -m bot.notifier --get-chat-id | --test")
