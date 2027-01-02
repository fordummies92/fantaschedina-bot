"""
Live della giornata: calendario, punteggi in tempo reale e stato dei pronostici.

- TheSportsDB dà le 10 partite della giornata (e i risultati finali)
- ESPN dà punteggio e minuto delle partite in corso
Nessuna delle due richiede una chiave.
"""
import json
import logging
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from difflib import get_close_matches
from pathlib import Path

import requests

from results import (
    _check_token,
    _estimate_round,
    _fetch_round,
    _season_label,
    determine_outcome,
)

logger = logging.getLogger(__name__)

ESPN_URL = "https://site.api.espn.com/apis/site/v2/sports/soccer/ita.1/scoreboard"

SQUADRE = [
    "atalanta", "bari", "benevento", "bologna", "brescia", "cagliari", "catanzaro",
    "cesena", "como", "cremonese", "empoli", "fiorentina", "frosinone", "genoa",
    "inter", "juventus", "lazio", "lecce", "milan", "modena", "monza", "napoli",
    "padova", "palermo", "parma", "pisa", "roma", "salernitana", "sampdoria",
    "sassuolo", "spezia", "torino", "udinese", "venezia", "verona",
]

RINVIATE = {"PST", "POSTPONED", "CANC", "ABD", "SUSP", "STATUS_POSTPONED",
            "STATUS_CANCELED", "STATUS_ABANDONED", "STATUS_SUSPENDED"}
FINITE = {"FT", "AET", "PEN", "AP", "MATCH FINISHED"}
IN_CORSO = {"1H", "HT", "2H", "ET", "LIVE"}


class FonteNonDisponibile(Exception):
    """Nessuna fonte di risultati ha risposto."""


class ErroreSchedina(Exception):
    """Schedina non salvata, con un messaggio da mostrare a chi l'ha mandata."""

    def __init__(self, messaggio: str, codice: int = 422):
        super().__init__(messaggio)
        self.codice = codice


def canonica(nome: str) -> str:
    """'Parma Calcio', 'AC Milan', 'Internazionale' → 'parma', 'milan', 'inter'."""
    testo = unicodedata.normalize("NFKD", nome or "").encode("ascii", "ignore").decode().lower()
    parole = re.findall(r"[a-z]+", testo)
    # "Inter Milan" contiene due squadre: l'Inter ha la precedenza
    if any(p in ("inter", "internazionale") for p in parole):
        return "inter"
    for p in parole:
        if p in SQUADRE:
            return p
    for p in parole:  # piccoli errori dell'OCR
        vicine = get_close_matches(p, SQUADRE, n=1, cutoff=0.8) if len(p) >= 4 else []
        if vicine:
            return vicine[0]
    return " ".join(parole)


def chiave(casa: str, trasferta: str) -> str:
    return f"{canonica(casa)}-{canonica(trasferta)}"


# ---------------------------------------------------------------- pronostici

def _valuta(tokens: list[str], gc: int, gt: int) -> bool | None:
    esiti = [_check_token(t, determine_outcome(gc, gt), gc + gt, gc > 0 and gt > 0, (gc, gt)) for t in tokens]
    return None if None in esiti else all(esiti)


def _tokens(pronostico: str) -> list[str]:
    return [t.strip() for t in (pronostico or "").split("+") if t.strip()]


def pronostico_valido(pronostico: str) -> bool:
    t = _tokens(pronostico)
    return bool(t) and _valuta(t, 0, 0) is not None


PUNTI_ESATTO = 3  # un risultato esatto preso; tutti gli altri pronostici valgono 1


def punti(pronostico: str) -> int:
    return PUNTI_ESATTO if re.fullmatch(r"\s*\d+\s*:\s*\d+\s*", pronostico or "") else 1


def stato_pronostico(pronostico: str, partita: dict | None) -> str:
    """
    presa / persa      → deciso: partita finita, o esito che altri gol non possono cambiare
    in_presa / in_persa → partita in corso, con il punteggio di adesso
    attesa / rinviata / non_trovata / illeggibile
    """
    if not pronostico_valido(pronostico):
        return "illeggibile"
    if not partita:
        return "non_trovata"
    stato = partita["stato"]
    if stato == "rinviata":
        return "rinviata"
    gc, gt = partita["gol_casa"], partita["gol_trasferta"]
    if stato == "attesa" or gc is None or gt is None:
        return "attesa"
    tokens = _tokens(pronostico)
    ora = _valuta(tokens, gc, gt)
    if stato == "finita":
        return "presa" if ora else "persa"
    # I gol possono solo aumentare: se ogni punteggio futuro dà lo stesso esito, è deciso
    # (es. Over 2.5 sul 2-1 è già presa, Under 2.5 sul 3-0 è già persa).
    if all(_valuta(tokens, gc + i, gt + j) == ora for i in range(9) for j in range(9)):
        return "presa" if ora else "persa"
    return "in_presa" if ora else "in_persa"


# ---------------------------------------------------------------- fonti

def _intero(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _da_sportsdb(e: dict) -> dict:
    raw = (e.get("strStatus") or "").upper()
    stato = ("finita" if raw in FINITE else "rinviata" if raw in RINVIATE
             else "in_corso" if raw in IN_CORSO else "attesa")
    giocata = stato in ("finita", "in_corso")
    ora = (e.get("strTime") or "00:00:00")[:5]
    return {
        "chiave": chiave(e["strHomeTeam"], e["strAwayTeam"]),
        "casa": canonica(e["strHomeTeam"]).title(),
        "trasferta": canonica(e["strAwayTeam"]).title(),
        "inizio": f"{e['dateEvent']}T{ora}:00Z",
        "stato": stato,
        "minuto": "Int." if raw == "HT" else "",
        "gol_casa": _intero(e.get("intHomeScore")) if giocata else None,
        "gol_trasferta": _intero(e.get("intAwayScore")) if giocata else None,
    }


def scarica_calendario(stagione: str, giornata: int) -> list[dict]:
    return [_da_sportsdb(e) for e in _fetch_round(giornata, stagione)]


def calendario_di_riserva(stagione: str, giornata: int) -> list[dict]:
    """Copia salvata nel progetto, senza punteggi: orari e rinvii possono essere vecchi."""
    file = Path(__file__).with_name(f"calendario_{stagione}.json")
    return json.loads(file.read_text()).get(str(giornata), []) if file.exists() else []


def _da_espn(evento: dict) -> tuple[str, dict]:
    gara = evento["competitions"][0]
    lati = {c["homeAway"]: c for c in gara["competitors"]}
    tipo = gara["status"]["type"]
    if tipo["name"] in RINVIATE:
        stato = "rinviata"
    elif tipo["state"] == "in":
        stato = "in_corso"
    elif tipo.get("completed"):
        stato = "finita"
    else:
        stato = "attesa"
    giocata = stato in ("finita", "in_corso")
    minuto = ""
    if stato == "in_corso":
        minuto = "Int." if tipo["name"] == "STATUS_HALFTIME" else gara["status"].get("displayClock", "")
    k = chiave(lati["home"]["team"]["displayName"], lati["away"]["team"]["displayName"])
    return k, {
        "stato": stato,
        "minuto": minuto,
        "gol_casa": _intero(lati["home"].get("score")) if giocata else None,
        "gol_trasferta": _intero(lati["away"].get("score")) if giocata else None,
    }


def _scarica_espn(giorno: str) -> dict[str, dict]:
    r = requests.get(ESPN_URL, params={"dates": giorno}, timeout=10)
    r.raise_for_status()
    return dict(_da_espn(e) for e in r.json().get("events", []))


def unisci(partite: list[dict], espn: dict[str, dict]) -> list[dict]:
    """ESPN è più fresca: vince, tranne quando direbbe 'attesa' di una gara già iniziata."""
    unite = []
    for p in partite:
        e = espn.get(p["chiave"])
        unite.append({**p, **e} if e and (e["stato"] != "attesa" or p["stato"] == "attesa") else p)
    return unite


def aggiorna_partite(stagione: str, giornata: int, salvate: list[dict]) -> tuple[list[dict], list[str]]:
    """Scarica i punteggi di adesso. Restituisce (partite, avvisi)."""
    avvisi = []
    adesso = datetime.now(timezone.utc)

    def giorni(partite):
        inizi = (datetime.fromisoformat(p["inizio"].replace("Z", "+00:00")) for p in partite)
        return {d.strftime("%Y%m%d") for d in inizi if d <= adesso}

    def prova(fn, *args):
        try:
            return fn(*args)
        except Exception as e:
            logger.warning("[live] fonte non disponibile %s: %s", args, e)
            return None

    with ThreadPoolExecutor(6) as ex:
        f_cal = ex.submit(prova, scarica_calendario, stagione, giornata)
        f_espn = {g: ex.submit(prova, _scarica_espn, g) for g in giorni(salvate)}
        calendario = f_cal.result()
        partite = calendario or salvate
        for g in giorni(partite) - f_espn.keys():
            f_espn[g] = ex.submit(prova, _scarica_espn, g)
        risposte = [f.result() for f in f_espn.values()]

    if not partite:
        raise FonteNonDisponibile("Non riesco a scaricare il calendario. Riprova tra poco.")
    if not calendario and all(r is None for r in risposte):
        raise FonteNonDisponibile("Nessuna fonte di risultati risponde. Riprova tra poco.")
    if any(r is None for r in risposte):
        avvisi.append("I punteggi in diretta non rispondono del tutto: qualche risultato può essere in ritardo.")
    espn = {k: v for r in risposte if r for k, v in r.items()}
    return unisci(partite, espn), avvisi


# ---------------------------------------------------------------- giornata

def _data(p: dict) -> datetime | None:
    for fmt in ("%d/%m/%y", "%d/%m/%Y"):
        try:
            return datetime.strptime(p.get("data") or "", fmt)
        except ValueError:
            pass
    return None


def trova_giornata(partite: list[dict], calendario) -> tuple[str, int] | None:
    """
    Giornata con più partite in comune con la schedina (almeno metà).
    `calendario(stagione, n)` restituisce le partite di una giornata.
    """
    date = sorted(d for d in map(_data, partite) if d)
    if not date:
        return None
    centro = date[len(date) // 2]
    stagione, stima = _season_label(centro), _estimate_round(centro)
    chiavi = {chiave(p["casa"], p["trasferta"]) for p in partite}
    # La stima corre avanti per le soste: prima si guarda indietro
    for delta in (0, -1, -2, 1, -3, -4, 2):
        n = stima + delta
        if 1 <= n <= 38:
            comuni = chiavi & {p["chiave"] for p in calendario(stagione, n)}
            if len(comuni) * 2 >= len(chiavi):
                return stagione, n
    return None
