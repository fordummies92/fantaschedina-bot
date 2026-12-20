"""
Bot Telegram: inoltri le foto delle schedine e finiscono nel live.

Usa un webhook: è Telegram a chiamare l'app, e così la risveglia se dorme.
Se l'app non risponde subito, Telegram tiene le foto in coda e riprova.
"""
import hashlib
import hmac
import logging
import os
import threading

import requests

import archivio
from live import ErroreSchedina

logger = logging.getLogger(__name__)

API = "https://api.telegram.org"
_turno = threading.Lock()      # una foto alla volta
_fatti: dict[int, None] = {}   # update già gestiti: Telegram può rimandarli
_nome_bot: str | None = None


def attivo() -> bool:
    return bool(os.getenv("TELEGRAM_TOKEN"))


def _firma(scopo: str) -> str:
    return hmac.new(archivio.segreto().encode(), scopo.encode(), hashlib.sha256).hexdigest()[:48]


def segreto_webhook() -> str:
    return _firma("webhook")


def _chiama(metodo: str, **dati):
    """Gli errori di requests contengono l'URL, quindi il token: non vanno mai nei log."""
    try:
        r = requests.post(f"{API}/bot{os.environ['TELEGRAM_TOKEN']}/{metodo}", json=dati, timeout=20).json()
    except Exception as e:
        raise RuntimeError(f"Telegram {metodo}: {type(e).__name__}") from None
    if not r.get("ok"):
        raise RuntimeError(f"Telegram {metodo}: {r.get('description')}")
    return r["result"]


def _scarica(file_id: str) -> bytes:
    percorso = _chiama("getFile", file_id=file_id)["file_path"]
    try:
        r = requests.get(f"{API}/file/bot{os.environ['TELEGRAM_TOKEN']}/{percorso}", timeout=30)
        r.raise_for_status()
        return r.content
    except Exception as e:
        raise RuntimeError(f"Telegram download: {type(e).__name__}") from None


def configura(url_pubblico: str) -> None:
    try:
        _chiama("setWebhook", url=f"{url_pubblico}/telegram", secret_token=segreto_webhook(),
                max_connections=1, allowed_updates=["message"])
        logger.info("[telegram] webhook attivo")
    except RuntimeError as e:
        logger.error("[telegram] webhook non configurato: %s", e)


def link_collegamento() -> str:
    """Link che apre il bot e lo autorizza: lo vede solo chi è entrato nella pagina."""
    global _nome_bot
    if not _nome_bot:
        _nome_bot = _chiama("getMe")["username"]
    return f"https://t.me/{_nome_bot}?start={_firma('collega')}"


def collegato() -> bool:
    return bool(archivio.impostazione("telegram_chat"))


def in_coda() -> int:
    """Messaggi che Telegram deve ancora consegnare (o che l'app sta leggendo)."""
    return _chiama("getWebhookInfo").get("pending_update_count", 0)


def gestisci(update: dict, acquisisci, pagina: str) -> None:
    """`acquisisci(bytes)` salva la schedina e ne restituisce i dati, o solleva ErroreSchedina."""
    with _turno:
        if update.get("update_id") in _fatti:
            return
        msg = update.get("message") or {}
        chat = msg.get("chat") or {}
        if chat.get("type") == "private":
            try:
                testo = _rispondi(msg, str(chat["id"]), acquisisci, pagina)
            except Exception:
                logger.exception("[telegram] errore")
                testo = "❌ Qualcosa è andato storto. Rimandami la foto."
            try:
                _chiama("sendMessage", chat_id=chat["id"], text=testo,
                        reply_parameters={"message_id": msg["message_id"], "allow_sending_without_reply": True})
            except RuntimeError as e:
                logger.error("[telegram] %s", e)
        _fatti[update.get("update_id")] = None
        while len(_fatti) > 500:
            del _fatti[next(iter(_fatti))]


def _rispondi(msg: dict, chat: str, acquisisci, pagina: str) -> str:
    testo = msg.get("text") or ""
    autorizzate = (archivio.impostazione("telegram_chat") or "").split()
    if testo.startswith("/start "):
        if not hmac.compare_digest(testo[7:].strip().encode(), _firma("collega").encode()):
            return "Link non valido. Apri la pagina del live e premi «Collega Telegram»."
        if chat not in autorizzate:
            archivio.imposta("telegram_chat", " ".join([*autorizzate, chat]))
        return f"✅ Collegato! Inoltrami qui le foto delle schedine, anche tutte insieme.\n\nLive: {pagina}"
    if chat not in autorizzate:
        return "Questo bot è privato. Apri la pagina del live e premi «Collega Telegram»."

    documento = msg.get("document") or {}
    if msg.get("photo"):
        file_id = msg["photo"][-1]["file_id"]
    elif (documento.get("mime_type") or "").startswith("image/"):
        file_id = documento["file_id"]
    else:
        return f"Mandami le foto delle schedine.\n\nLive: {pagina}"

    try:
        s = acquisisci(_scarica(file_id))
    except ErroreSchedina as e:
        return f"❌ {e}"
    return f"✅ {s['squadra']}, giornata {s['giornata']}" + (" (ha sostituito la precedente)" if s["sostituita"] else "")
