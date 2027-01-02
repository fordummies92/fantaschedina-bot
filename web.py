"""
Live della Fantaschedina: carichi le schedine del weekend, l'app le salva per
squadra e, quando premi il bottone, le confronta con i risultati di quel momento.

Sul Mac:
    python3 web.py
    poi apri http://localhost:5055

Online (Render) servono DATABASE_URL e APP_PASSWORD; con TELEGRAM_TOKEN si attiva anche il bot.
"""
import hashlib
import hmac
import io
import logging
import math
import os
import threading
import time
from datetime import timedelta

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, redirect, request, send_from_directory, session
from PIL import Image

load_dotenv()

import archivio
import live
import telegram_bot
from live import ErroreSchedina
from parser import parse_schedina

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

app = Flask(__name__)
ONLINE = bool(os.environ.get("RENDER"))
INDIRIZZO = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
PASSWORD = os.environ.get("APP_PASSWORD", "")

app.config.update(
    MAX_CONTENT_LENGTH=20 * 1024 * 1024,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=ONLINE,
    PERMANENT_SESSION_LIFETIME=timedelta(days=180),
)

# Online senza password la pagina sarebbe di tutti, senza database le schedine sparirebbero
MANCANTI = [n for n in ("DATABASE_URL", "APP_PASSWORD") if ONLINE and not os.environ.get(n)]
if not MANCANTI:
    app.secret_key = archivio.segreto()
    if ONLINE and INDIRIZZO and telegram_bot.attivo():
        threading.Thread(target=telegram_bot.configura, args=(INDIRIZZO,), daemon=True).start()

_rete = threading.Lock()  # più schedine insieme: il calendario si scarica una volta sola


def errore(messaggio: str, codice: int):
    return jsonify({"errore": messaggio}), codice


# ---------------------------------------------------------------- accesso

_tentativi: list[float] = []  # password sbagliate recenti


def _lasciapassare() -> str:
    """Cambia con la password: se la cambi, tutti devono rientrare."""
    return hmac.new(archivio.segreto().encode(), PASSWORD.encode(), hashlib.sha256).hexdigest()


@app.before_request
def controlla_accesso():
    if request.path == "/salute":
        return None
    if MANCANTI:
        return Response("Configurazione incompleta: manca " + " e ".join(MANCANTI), 503, mimetype="text/plain")
    if not PASSWORD or request.path in ("/accesso", "/telegram"):
        return None
    if hmac.compare_digest(session.get("ok", ""), _lasciapassare()):
        return None
    if request.path.startswith("/api/"):
        return errore("Devi rientrare con la password", 401)
    return redirect("/accesso")


@app.get("/salute")
def salute():
    return "OK"


@app.route("/accesso", methods=["GET", "POST"])
def accesso():
    with open(os.path.join(STATIC_DIR, "accesso.html"), encoding="utf-8") as f:
        pagina = f.read()
    if request.method == "GET":
        return pagina
    ora = time.time()
    _tentativi[:] = [t for t in _tentativi if ora - t < 600]
    if len(_tentativi) >= 20:
        return pagina.replace("<!--errore-->", "Troppi tentativi. Riprova tra dieci minuti."), 429
    if not hmac.compare_digest(request.form.get("password", "").encode(), PASSWORD.encode()):
        _tentativi.append(ora)
        return pagina.replace("<!--errore-->", "Password sbagliata."), 401
    session.permanent = True
    session["ok"] = _lasciapassare()
    return redirect("/")


# ---------------------------------------------------------------- telegram

@app.post("/telegram")
def telegram():
    ricevuto = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not telegram_bot.attivo() or not hmac.compare_digest(ricevuto.encode(), telegram_bot.segreto_webhook().encode()):
        return "", 403
    telegram_bot.gestisci(request.get_json(), acquisisci, INDIRIZZO)
    return ""


@app.get("/api/telegram")
def stato_telegram():
    if not (INDIRIZZO and telegram_bot.attivo()):
        return jsonify({"link": None})
    try:
        return jsonify({"link": telegram_bot.link_collegamento(), "collegato": telegram_bot.collegato(),
                        "in_coda": telegram_bot.in_coda()})
    except RuntimeError as e:
        logger.error("%s", e)
        return jsonify({"link": None})


# ---------------------------------------------------------------- live

def calendario(stagione: str, n: int) -> list[dict]:
    """Partite della giornata: dall'archivio, altrimenti dalla rete, altrimenti dalla copia di riserva."""
    with _rete:
        partite = archivio.giornata(stagione, n)["partite"]
        if not partite:
            try:
                partite = live.scarica_calendario(stagione, n)
            except Exception as e:  # TheSportsDB blocca per 2 minuti dopo circa 30 richieste (429)
                partite = live.calendario_di_riserva(stagione, n)
                if not partite:
                    raise
                logger.warning("TheSportsDB non risponde, uso il calendario di riserva: %s", e)
            if partite:
                archivio.salva_giornata(stagione, n, partite, None)
        return partite


def quota_torna(schedina: dict) -> bool:
    """Le quote moltiplicate danno la quota totale: se no, l'OCR ha letto male qualcosa."""
    try:
        prodotto = math.prod(float(p["quota"]) for p in schedina["partite"])
        return abs(prodotto - schedina["quota_totale"]) <= 0.02 * schedina["quota_totale"]
    except (KeyError, TypeError, ValueError):
        return False


PUNTATA = 2  # euro giocati su ogni schedina


def quota_presi(pronostici: list[dict]) -> float | None:
    """Come nella classifica del gruppo: quote dei soli pronostici presi (finora) moltiplicate, per la puntata."""
    presi = [p for p in pronostici if p["esito"] in ("presa", "in_presa")]
    if not presi:
        return 0
    try:
        return round(math.prod(float(p["quota"]) for p in presi) * PUNTATA, 2)
    except (KeyError, TypeError, ValueError):
        return None  # una quota non è stata letta


def componi_live(stagione: str, n: int, avvisi: list[str] | None = None) -> dict:
    g = archivio.giornata(stagione, n)
    partite = sorted(g["partite"], key=lambda p: (p["inizio"], p["casa"]))
    per_chiave = {p["chiave"]: p for p in partite}
    mia = archivio.mia_squadra()

    ufficiali = archivio.ufficiali(stagione).get(n, {})
    squadre = []
    for s in archivio.schedine(stagione, n):
        pronostici = []
        for i, p in enumerate(s["partite"]):
            k = live.chiave(p["casa"], p["trasferta"])
            pronostici.append({**p, "indice": i, "chiave": k,
                               "esito": live.stato_pronostico(p["pronostico"], per_chiave.get(k))})
        conta = lambda *stati: sum(p["esito"] in stati for p in pronostici)
        valore = lambda *stati: sum(live.punti(p["pronostico"]) for p in pronostici if p["esito"] in stati)
        prese = valore("presa")
        ufficiale = ufficiali.pop(s["squadra"].lower(), None)
        squadre.append({
            "id": s["id"],
            "squadra": s["squadra"],
            "id_coupon": s["id_coupon"],
            "quota": quota_presi(pronostici),
            "caricata": s["caricata"],
            "pronostici": pronostici,
            "prese": prese,
            "ora": prese + valore("in_presa"),
            "massimo": prese + valore("in_presa", "in_persa", "attesa", "rinviata"),
            "contati": prese,
            "mia": bool(mia) and s["squadra"].lower() == mia.lower(),
            "da_controllare": len(pronostici) != 10 or not quota_torna(s)
                              or conta("illeggibile", "non_trovata") > 0,
        })
        if ufficiale:
            squadre[-1].update(prese=ufficiale["punti"], ora=ufficiale["punti"], massimo=ufficiale["punti"], ufficiale=True)
    # Chi ha solo il punteggio ufficiale: la schedina è andata persa
    for u in ufficiali.values():
        squadre.append({"id": None, "squadra": u["squadra"], "quota": None, "pronostici": [],
                        "prese": u["punti"], "ora": u["punti"], "massimo": u["punti"], "contati": None, "ufficiale": True,
                        "mia": bool(mia) and u["squadra"].lower() == mia.lower(), "da_controllare": False})
    # Più punti, poi quota dei presi più alta. A pari punti la posizione è la stessa
    squadre.sort(key=lambda s: (-s["ora"], -s["prese"], -(s["quota"] or 0)))
    for s in squadre:
        s["posizione"] = 1 + sum(a["ora"] > s["ora"] for a in squadre)
    return {"stagione": stagione, "giornata": n, "aggiornata": g["aggiornata"],
            "partite": partite, "squadre": squadre, "avvisi": avvisi or [],
            "giornate": archivio.giornate_con_schedine()}


def componi_generale(stagione: str) -> dict:
    """Punti di ogni squadra giornata per giornata: ufficiali dove ci sono, altrimenti contati dall'app."""
    partite = {n: {p["chiave"]: p for p in ps} for n, ps in archivio.partite_stagione(stagione).items()}
    nomi, tabella = {}, {}
    for s in archivio.schedine_stagione(stagione):
        k, n = s["squadra"].lower(), s["giornata"]
        nomi[k] = s["squadra"]
        tabella.setdefault(k, {})[n] = sum(
            live.punti(p["pronostico"]) for p in s["partite"]
            if live.stato_pronostico(p["pronostico"], partite.get(n, {}).get(live.chiave(p["casa"], p["trasferta"])))
            in ("presa", "in_presa"))
    for n, righe in archivio.ufficiali(stagione).items():
        for k, u in righe.items():
            nomi.setdefault(k, u["squadra"])
            tabella.setdefault(k, {})[n] = u["punti"]
    giornate = sorted({n for per in tabella.values() for n in per})
    aperte = [n for n in giornate if any(p["stato"] in ("attesa", "in_corso", "rinviata") for p in partite.get(n, {}).values())]
    mia = (archivio.mia_squadra() or "").lower()
    squadre = []
    for k, per in tabella.items():
        totale, adesso = sum(per.values()), sum(per.get(n, 0) for n in aperte)
        squadre.append({"squadra": nomi[k], "punti": [per.get(n) for n in giornate], "totale": totale,
                        "live": adesso, "prima": totale - adesso, "mia": k == mia})
    # A pari punti, stessa posizione. "movimento": posti guadagnati (o persi) con la giornata in corso
    posto = lambda s, campo: 1 + sum(a[campo] > s[campo] for a in squadre)
    for s in squadre:
        s["posizione"] = posto(s, "totale")
        s["movimento"] = posto(s, "prima") - s["posizione"]
    squadre.sort(key=lambda s: (-s["totale"], -s["live"], s["squadra"].lower()))
    return {"stagione": stagione, "giornate": giornate, "aperte": aperte, "squadre": squadre}


@app.route("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/api/live")
def leggi_live():
    stagione, n = request.args.get("stagione"), request.args.get("giornata", type=int)
    if not stagione or not n:
        ultime = archivio.giornate_con_schedine()
        if not ultime:
            return jsonify({"giornate": [], "squadre": [], "partite": []})
        stagione, n = ultime[0]["stagione"], ultime[0]["giornata"]
    return jsonify(componi_live(stagione, n))


@app.get("/api/generale")
def leggi_generale():
    return jsonify(componi_generale(request.args["stagione"]))


@app.post("/api/aggiorna")
def aggiorna():
    corpo = request.get_json()
    stagione, n = corpo["stagione"], int(corpo["giornata"])
    with _rete:
        try:
            partite, avvisi = live.aggiorna_partite(stagione, n, archivio.giornata(stagione, n)["partite"])
        except live.FonteNonDisponibile as e:
            return errore(str(e), 502)
        archivio.salva_giornata(stagione, n, partite, archivio.adesso())
    return jsonify(componi_live(stagione, n, avvisi))


# Caratteri che l'OCR confonde. Due cifre diverse non coincidono mai: "mario91" e "mario92" sono due squadre.
_SOSIA = str.maketrans("ei01259v", "clolzsgu") | {ord("8"): "b", ord("q"): "g"}


def _sagoma(nome: str) -> str:
    return nome.lower().replace("rn", "m").translate(_SOSIA)


def nome_squadra(letto: str) -> str:
    """
    L'OCR scambia lettere simili ("fedanny" per "fcdanny"): se cambiano solo quelle, è la squadra nota.
    Nel dubbio il nome resta com'è: una squadra doppia si rinomina, una schedina sostituita è persa.
    """
    note = {s.lower(): s for s in archivio.squadre()}
    if letto.lower() in note:
        return note[letto.lower()]
    uguali = [s for s in note.values() if _sagoma(s) == _sagoma(letto)]
    return uguali[0] if len(uguali) == 1 else letto


def acquisisci(foto: bytes) -> dict:
    """Legge la foto, trova la giornata e salva la schedina."""
    try:
        tipo = Image.MIME[Image.open(io.BytesIO(foto)).format]
    except Exception:
        raise ErroreSchedina("Il file non è un'immagine leggibile") from None

    schedina = parse_schedina(foto)
    if not schedina.get("is_schedina", True):
        raise ErroreSchedina("L'immagine non sembra una schedina")
    if not schedina.get("partite"):
        raise ErroreSchedina("Non sono riuscito a leggere le partite. Prova con una foto più nitida.")
    try:
        trovata = live.trova_giornata(schedina["partite"], calendario)
    except Exception:
        logger.exception("Calendario non disponibile")
        raise ErroreSchedina("Non riesco a scaricare il calendario. Riprova tra poco.", 502) from None
    if not trovata:
        raise ErroreSchedina("Le partite lette non corrispondono a nessuna giornata di Serie A")

    squadra = (schedina.get("utente") or "").strip() or f"Coupon {schedina.get('id_coupon') or 'senza nome'}"
    squadra = nome_squadra(squadra)
    id_, sostituita = archivio.salva_schedina(*trovata, squadra, schedina, foto, tipo)
    return {"id": id_, "squadra": squadra, "stagione": trovata[0], "giornata": trovata[1], "sostituita": sostituita}


@app.post("/api/schedine")
def carica():
    file = request.files.get("foto")
    if not file:
        return errore("Nessuna immagine ricevuta", 400)
    try:
        return jsonify(acquisisci(file.read()))
    except ErroreSchedina as e:
        return errore(str(e), e.codice)


@app.get("/api/schedine/<int:id_>/foto")
def foto_schedina(id_):
    f = archivio.foto(id_)
    return Response(f[0], mimetype=f[1]) if f else errore("Foto non trovata", 404)


@app.put("/api/schedine/<int:id_>")
def modifica(id_):
    s = archivio.schedina(id_)
    if not s:
        return errore("Schedina non trovata", 404)
    corpo = request.get_json()
    nome = (corpo.get("squadra") or "").strip()
    if not nome:
        return errore("Il nome della squadra non può essere vuoto", 400)
    for indice, pronostico in (corpo.get("pronostici") or {}).items():
        if not live.pronostico_valido(pronostico):
            return errore(f"Pronostico non valido: «{pronostico}». Esempi: 1, X2, GG, OVER 2.5, 1X + UNDER 4.5", 400)
        s["partite"][int(indice)]["pronostico"] = pronostico.strip().upper()
    try:
        archivio.modifica_schedina(id_, nome, s["partite"])
    except archivio.SquadraDoppia:
        return errore(f"In questa giornata c'è già una schedina di «{nome}»", 409)
    if (archivio.mia_squadra() or "").lower() == s["squadra"].lower():
        archivio.mia_squadra(nome)
    return jsonify(componi_live(s["stagione"], s["giornata"]))


@app.delete("/api/schedine/<int:id_>")
def elimina(id_):
    s = archivio.schedina(id_)
    if not s:
        return errore("Schedina non trovata", 404)
    archivio.elimina_schedina(id_)
    return jsonify(componi_live(s["stagione"], s["giornata"]))


@app.post("/api/mia-squadra")
def mia_squadra():
    archivio.mia_squadra(request.get_json().get("squadra") or "")
    return jsonify({"ok": True})


if __name__ == "__main__":
    port = int(os.environ.get("WEB_PORT", 5055))
    app.run(host="127.0.0.1", port=port, threaded=True)
