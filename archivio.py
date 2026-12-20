"""
Archivio di schedine e partite.
Sul Mac è un file SQLite in data/ (fuori dal repo); online, con DATABASE_URL, è Postgres.
"""
import json
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR") or Path(__file__).resolve().parent / "data")
DATABASE_URL = os.environ.get("DATABASE_URL")

# {id} e {blob} sono le uniche differenze fra i due database
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS schedine (
        id {id},
        stagione TEXT NOT NULL,
        giornata INTEGER NOT NULL,
        squadra TEXT NOT NULL,
        squadra_chiave TEXT NOT NULL,
        id_coupon TEXT,
        quota_totale DOUBLE PRECISION,
        partite TEXT NOT NULL,
        foto {blob},
        foto_tipo TEXT,
        caricata TEXT NOT NULL,
        UNIQUE (stagione, giornata, squadra_chiave)
    )""",
    """CREATE TABLE IF NOT EXISTS giornate (
        stagione TEXT NOT NULL,
        giornata INTEGER NOT NULL,
        partite TEXT NOT NULL,
        aggiornata TEXT,
        PRIMARY KEY (stagione, giornata)
    )""",
    # Punti presi dalle classifiche del gruppo: dove ci sono, valgono più del conteggio dell'app
    """CREATE TABLE IF NOT EXISTS punti_ufficiali (
        stagione TEXT NOT NULL,
        giornata INTEGER NOT NULL,
        squadra_chiave TEXT NOT NULL,
        squadra TEXT NOT NULL,
        punti INTEGER NOT NULL,
        PRIMARY KEY (stagione, giornata, squadra_chiave)
    )""",
    "CREATE TABLE IF NOT EXISTS impostazioni (nome TEXT PRIMARY KEY, valore TEXT)",
]

_avvio = threading.Lock()
_pronto = False
_pool = None


class SquadraDoppia(Exception):
    """Nella giornata c'è già una schedina con quel nome."""


def adesso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _Postgres:
    """Stessa interfaccia di sqlite3: segnaposto "?" ed execute()."""

    def __init__(self, con):
        self.con = con

    def execute(self, sql, parametri=()):
        return self.con.execute(sql.replace("?", "%s"), parametri)


@contextmanager
def _connessione():
    global _pool
    if DATABASE_URL:
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool
        with _avvio:
            if _pool is None:
                # Il database gratuito si addormenta: la connessione va controllata prima dell'uso.
                # prepare_threshold=None: il pooler di Neon non regge i prepared statement.
                _pool = ConnectionPool(DATABASE_URL, min_size=0, max_size=4, open=True, timeout=30,
                                       check=ConnectionPool.check_connection,
                                       kwargs={"row_factory": dict_row, "prepare_threshold": None})
        with _pool.connection() as con:
            yield _Postgres(con)
    else:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(DATA_DIR / "fantaschedina.db", timeout=10)
        con.row_factory = sqlite3.Row
        try:
            with con:
                yield con
        finally:
            con.close()


@contextmanager
def db():
    global _pronto
    if not _pronto:
        tipi = {"id": "SERIAL PRIMARY KEY", "blob": "BYTEA"} if DATABASE_URL else {"id": "INTEGER PRIMARY KEY", "blob": "BLOB"}
        with _connessione() as con:
            for tabella in SCHEMA:
                con.execute(tabella.format(**tipi))
        _pronto = True
    with _connessione() as con:
        yield con


def _schedina(r: sqlite3.Row) -> dict:
    return {**dict(r), "partite": json.loads(r["partite"])}


CAMPI = "id, stagione, giornata, squadra, id_coupon, quota_totale, partite, caricata"


def salva_schedina(stagione, giornata, squadra, schedina, foto, foto_tipo) -> tuple[int, bool]:
    """Una schedina per squadra e giornata: se c'è già, viene sostituita."""
    with db() as con:
        dove = (stagione, giornata, squadra.lower())
        c_era = con.execute(
            "SELECT 1 FROM schedine WHERE stagione=? AND giornata=? AND squadra_chiave=?", dove).fetchone()
        r = con.execute(
            """INSERT INTO schedine (stagione, giornata, squadra_chiave, squadra, id_coupon, quota_totale, partite, foto, foto_tipo, caricata)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT (stagione, giornata, squadra_chiave) DO UPDATE SET
                 squadra=excluded.squadra,
                 id_coupon=excluded.id_coupon, quota_totale=excluded.quota_totale, partite=excluded.partite,
                 foto=excluded.foto, foto_tipo=excluded.foto_tipo, caricata=excluded.caricata
               RETURNING id""",
            (*dove, squadra, schedina.get("id_coupon"), schedina.get("quota_totale"),
             json.dumps(schedina["partite"], ensure_ascii=False), foto, foto_tipo, adesso()),
        ).fetchone()
        return r["id"], bool(c_era)


def schedine(stagione, giornata) -> list[dict]:
    with db() as con:
        return [_schedina(r) for r in con.execute(
            f"SELECT {CAMPI} FROM schedine WHERE stagione=? AND giornata=?", (stagione, giornata))]


def schedina(id_: int) -> dict | None:
    with db() as con:
        r = con.execute(f"SELECT {CAMPI} FROM schedine WHERE id=?", (id_,)).fetchone()
        return _schedina(r) if r else None


def foto(id_: int) -> tuple[bytes, str] | None:
    with db() as con:
        r = con.execute("SELECT foto, foto_tipo FROM schedine WHERE id=?", (id_,)).fetchone()
        return (r["foto"], r["foto_tipo"]) if r and r["foto"] else None


def modifica_schedina(id_: int, squadra: str, partite: list[dict]) -> None:
    with db() as con:
        doppia = con.execute(
            """SELECT 1 FROM schedine a JOIN schedine b ON a.stagione=b.stagione AND a.giornata=b.giornata
               WHERE a.id=? AND b.id<>a.id AND b.squadra_chiave=?""", (id_, squadra.lower())).fetchone()
        if doppia:
            raise SquadraDoppia(squadra)
        con.execute("UPDATE schedine SET squadra=?, squadra_chiave=?, partite=? WHERE id=?",
                    (squadra, squadra.lower(), json.dumps(partite, ensure_ascii=False), id_))


def elimina_schedina(id_: int) -> None:
    with db() as con:
        con.execute("DELETE FROM schedine WHERE id=?", (id_,))


def schedine_stagione(stagione) -> list[dict]:
    with db() as con:
        return [_schedina(r) for r in con.execute(f"SELECT {CAMPI} FROM schedine WHERE stagione=?", (stagione,))]


def partite_stagione(stagione) -> dict[int, list[dict]]:
    with db() as con:
        return {r["giornata"]: json.loads(r["partite"]) for r in con.execute(
            "SELECT giornata, partite FROM giornate WHERE stagione=?", (stagione,))}


def salva_ufficiali(stagione, righe: list[tuple[int, str, int]]) -> None:
    """righe: (giornata, squadra, punti)"""
    with db() as con:
        for n, squadra, punti in righe:
            con.execute("""INSERT INTO punti_ufficiali (stagione, giornata, squadra_chiave, squadra, punti) VALUES (?,?,?,?,?)
                           ON CONFLICT (stagione, giornata, squadra_chiave) DO UPDATE SET
                             squadra=excluded.squadra, punti=excluded.punti""",
                        (stagione, n, squadra.lower(), squadra, punti))


def ufficiali(stagione) -> dict[int, dict[str, dict]]:
    """{giornata: {squadra_chiave: {"squadra", "punti"}}}"""
    esito: dict[int, dict[str, dict]] = {}
    with db() as con:
        for r in con.execute("SELECT giornata, squadra_chiave, squadra, punti FROM punti_ufficiali WHERE stagione=?", (stagione,)):
            esito.setdefault(r["giornata"], {})[r["squadra_chiave"]] = {"squadra": r["squadra"], "punti": r["punti"]}
    return esito


def squadre() -> list[str]:
    with db() as con:
        return [r["squadra"] for r in con.execute("SELECT DISTINCT squadra FROM schedine ORDER BY squadra")]


def giornate_con_schedine() -> list[dict]:
    with db() as con:
        return [dict(r) for r in con.execute(
            """SELECT stagione, giornata, COUNT(*) AS schedine FROM schedine
               GROUP BY stagione, giornata ORDER BY stagione DESC, giornata DESC""")]


def giornata(stagione, n) -> dict:
    with db() as con:
        r = con.execute("SELECT partite, aggiornata FROM giornate WHERE stagione=? AND giornata=?",
                        (stagione, n)).fetchone()
        return {"partite": json.loads(r["partite"]), "aggiornata": r["aggiornata"]} if r else {
            "partite": [], "aggiornata": None}


def salva_giornata(stagione, n, partite, aggiornata) -> None:
    with db() as con:
        con.execute("""INSERT INTO giornate (stagione, giornata, partite, aggiornata) VALUES (?,?,?,?)
                       ON CONFLICT (stagione, giornata) DO UPDATE SET
                         partite=excluded.partite, aggiornata=excluded.aggiornata""",
                    (stagione, n, json.dumps(partite, ensure_ascii=False), aggiornata))


def impostazione(nome: str) -> str | None:
    with db() as con:
        r = con.execute("SELECT valore FROM impostazioni WHERE nome=?", (nome,)).fetchone()
        return (r["valore"] or None) if r else None


def imposta(nome: str, valore: str) -> None:
    with db() as con:
        con.execute("""INSERT INTO impostazioni (nome, valore) VALUES (?,?)
                       ON CONFLICT (nome) DO UPDATE SET valore=excluded.valore""", (nome, valore))


_segreto = None


def segreto() -> str:
    """Chiave casuale per firmare accessi e webhook: nasce da sola e resta nell'archivio."""
    global _segreto
    if not _segreto:
        with db() as con:
            con.execute("INSERT INTO impostazioni (nome, valore) VALUES ('segreto', ?) ON CONFLICT (nome) DO NOTHING",
                        (secrets.token_hex(32),))
        _segreto = impostazione("segreto")
    return _segreto


def mia_squadra(nuova: str | None = None) -> str | None:
    if nuova is not None:
        imposta("mia_squadra", nuova)
    return impostazione("mia_squadra")
