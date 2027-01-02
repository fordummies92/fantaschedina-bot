"""Test del live, senza rete: python3 -m unittest test_live"""
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ["DATA_DIR"] = tempfile.mkdtemp()
# Vuote, non assenti: così un .env vicino non le riempie. TEST_DATABASE_URL prova anche Postgres.
for nome in ("RENDER", "RENDER_EXTERNAL_URL", "APP_PASSWORD", "TELEGRAM_TOKEN", "GROQ_API_KEY"):
    os.environ[nome] = ""
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", "")

import archivio
import live
import telegram_bot
import web
from deterministic_parser import parse_market_line


def gara(stato, gc=None, gt=None, casa="Inter", trasferta="Milan", inizio="2026-12-20T14:00:00Z"):
    return {"chiave": live.chiave(casa, trasferta), "casa": casa, "trasferta": trasferta, "inizio": inizio,
            "stato": stato, "minuto": "", "gol_casa": gc, "gol_trasferta": gt}


def evento_espn(casa, trasferta, gc, gt, nome, state, completed=False, clock="0'"):
    return {"competitions": [{"status": {"displayClock": clock, "type": {"name": nome, "state": state, "completed": completed}},
            "competitors": [{"homeAway": "home", "team": {"displayName": casa}, "score": gc},
                            {"homeAway": "away", "team": {"displayName": trasferta}, "score": gt}]}]}


class Pronostici(unittest.TestCase):
    def prova(self, pronostico, partita, atteso):
        self.assertEqual(live.stato_pronostico(pronostico, partita), atteso, (pronostico, partita))

    def test_finita(self):
        self.prova("1X", gara("finita", 1, 1), "presa")
        self.prova("2 + OVER (2.5)", gara("finita", 0, 2), "persa")
        self.prova("X2 + 2-5 GOALS", gara("finita", 1, 1), "presa")

    def test_in_corso_provvisoria(self):
        self.prova("1", gara("in_corso", 1, 0), "in_presa")
        self.prova("1", gara("in_corso", 5, 0), "in_presa")
        self.prova("GG", gara("in_corso", 1, 0), "in_persa")
        self.prova("UNDER (2.5)", gara("in_corso", 0, 0), "in_presa")

    def test_in_corso_gia_decisa(self):
        self.prova("OVER (2.5)", gara("in_corso", 2, 1), "presa")
        self.prova("UNDER (2.5)", gara("in_corso", 3, 0), "persa")
        self.prova("GG", gara("in_corso", 1, 1), "presa")
        self.prova("NG", gara("in_corso", 1, 1), "persa")
        self.prova("1X + UNDER (4.5)", gara("in_corso", 5, 0), "persa")

    def test_risultato_esatto(self):
        self.prova("1:1", gara("finita", 1, 1), "presa")
        self.prova("1:2", gara("finita", 2, 1), "persa")
        self.prova("1:1", gara("in_corso", 1, 1), "in_presa")
        self.prova("1:1", gara("in_corso", 1, 0), "in_persa")
        self.prova("1:1", gara("in_corso", 2, 0), "persa")

    def test_altri_stati(self):
        self.prova("1", gara("attesa"), "attesa")
        self.prova("1", gara("rinviata"), "rinviata")
        self.prova("1", None, "non_trovata")
        self.prova("BOH", gara("finita", 1, 0), "illeggibile")
        self.prova("", gara("finita", 1, 0), "illeggibile")


class Fonti(unittest.TestCase):
    def test_nomi(self):
        for nome, atteso in {"Inter Milan": "inter", "Internazionale": "inter", "AC Milan": "milan", "AS Roma": "roma",
                             "Hellas Verona": "verona", "Parma Calcio": "parma", "Como 1907": "como", "Bologna FC": "bologna"}.items():
            self.assertEqual(live.canonica(nome), atteso)

    def test_espn(self):
        k, p = live._da_espn(evento_espn("Internazionale", "AC Milan", "2", "1", "STATUS_SECOND_HALF", "in", clock="67'"))
        self.assertEqual((k, p["stato"], p["gol_casa"], p["gol_trasferta"], p["minuto"]), ("inter-milan", "in_corso", 2, 1, "67'"))
        _, p = live._da_espn(evento_espn("Genoa", "Udinese", "0", "0", "STATUS_SCHEDULED", "pre"))
        self.assertEqual((p["stato"], p["gol_casa"]), ("attesa", None))
        _, p = live._da_espn(evento_espn("Genoa", "Udinese", "0", "0", "STATUS_POSTPONED", "post"))
        self.assertEqual(p["stato"], "rinviata")

    def test_espn_non_cancella_un_risultato(self):
        finita = gara("finita", 2, 0)
        self.assertEqual(live.unisci([finita], {"inter-milan": {"stato": "attesa", "gol_casa": None, "gol_trasferta": None}}), [finita])

    def test_una_fonte_giu(self):
        fresca = {"inter-milan": {"stato": "in_corso", "minuto": "10'", "gol_casa": 1, "gol_trasferta": 0}}
        with patch.object(live, "scarica_calendario", side_effect=OSError), patch.object(live, "_scarica_espn", return_value=fresca):
            partite, _ = live.aggiorna_partite("2026-2027", 16, [gara("attesa", inizio="2020-01-01T14:00:00Z")])
        self.assertEqual(partite[0]["gol_casa"], 1)
        with patch.object(live, "scarica_calendario", side_effect=OSError), patch.object(live, "_scarica_espn", side_effect=OSError):
            with self.assertRaises(live.FonteNonDisponibile):
                live.aggiorna_partite("2026-2027", 16, [gara("attesa", inizio="2020-01-01T14:00:00Z")])

    def test_trova_giornata(self):
        slip = [{"casa": "Inter", "trasferta": "Milan", "data": "20/12/26"}]
        cal = lambda s, n: [gara("attesa")] if (s, n) == ("2026-2027", 16) else []
        self.assertEqual(live.trova_giornata(slip, cal), ("2026-2027", 16))
        self.assertIsNone(live.trova_giornata(slip, lambda s, n: []))


class Lettura(unittest.TestCase):
    def test_mercati_attaccati(self):
        self.assertEqual(parse_market_line("DC +OVER/UNDER 1X + OVER( 1.5 ) 1.40"), ("DC + Over/Under", "1X + OVER (1.5)", 1.40))
        self.assertEqual(parse_market_line("1X2 + OVER/UNDER 2+OVER(2.5) 2.10"), ("1X2 + Over/Under", "2 + OVER (2.5)", 2.10))
        self.assertEqual(parse_market_line("GGING GG 1.89"), ("GG/NG", "GG", 1.89))
        self.assertEqual(parse_market_line("Ris.Esatto 1:1 6.30"), ("Ris. Esatto", "1:1", 6.30))
        self.assertEqual(parse_market_line("NX2 1 1.25"), ("1X2", "1", 1.25))
        self.assertEqual(parse_market_line("1X2 XX 3.20"), ("1X2", "X", 3.20))
        self.assertEqual(parse_market_line("1X2 X 3.45"), ("1X2", "X", 3.45))


class Api(unittest.TestCase):
    def setUp(self):
        with archivio.db() as con:
            for tabella in ("schedine", "giornate", "punti_ufficiali"):
                con.execute(f"DELETE FROM {tabella}")
            con.execute("DELETE FROM impostazioni WHERE nome <> 'segreto'")
        archivio.salva_giornata("2026-2027", 16, [gara("in_corso", 1, 0)], "2026-12-20T14:30:00Z")
        self.c = web.app.test_client()

    def salva(self, nome, pronostico, quota):
        s = {"quota_totale": quota, "partite": [{"casa": "Inter", "trasferta": "Milan", "pronostico": pronostico, "quota": quota}]}
        return archivio.salva_schedina("2026-2027", 16, nome, s, b"x", "image/jpeg")

    def test_calendario_di_riserva(self):
        with patch.object(live, "scarica_calendario", side_effect=OSError):
            partite = web.calendario("2026-2027", 17)
            self.assertEqual(len(partite), 10)
            self.assertIn("cagliari-genoa", {p["chiave"] for p in partite})
            self.assertEqual(archivio.giornata("2026-2027", 17)["partite"], partite)
            with self.assertRaises(OSError):
                web.calendario("2099-2100", 17)

    def test_classifica_e_sostituzione(self):
        self.salva("alfa", "2", 5.0); self.salva("beta", "1", 2.0)
        _, sostituita = self.salva("Gamma", "1", 1.5)
        self.assertFalse(sostituita)
        id_, sostituita = self.salva("gamma", "1", 3.0)
        self.assertTrue(sostituita)
        d = self.c.get("/api/live").get_json()
        self.assertEqual([s["squadra"].lower() for s in d["squadre"]], ["gamma", "beta", "alfa"])
        self.assertEqual([(s["ora"], s["prese"], s["massimo"]) for s in d["squadre"]], [(1, 0, 1)] * 2 + [(0, 0, 1)])

    def test_quota_solo_presi_e_pari_merito(self):
        archivio.salva_giornata("2026-2027", 16, [gara("finita", 1, 0), {**gara("finita", 0, 0), "chiave": "roma-lazio"}], None)

        def salva(nome, primo, secondo):
            partite = [{"casa": c, "trasferta": t, "pronostico": p, "quota": q}
                       for (c, t), (p, q) in zip((("Inter", "Milan"), ("Roma", "Lazio")), (primo, secondo))]
            archivio.salva_schedina("2026-2027", 16, nome, {"quota_totale": 99, "partite": partite}, b"x", "image/jpeg")

        salva("alta", ("1", 1.5), ("2", 9.0))   # quota totale più alta, ma il 9 è sbagliato
        salva("bassa", ("1", 2.0), ("1", 1.2))
        salva("zero", ("2", 3.0), ("1", 2.0))
        salva("ignota", ("1", None), ("1", 2.0))
        d = self.c.get("/api/live").get_json()
        self.assertEqual([(s["posizione"], s["squadra"], s["quota"]) for s in d["squadre"]],
                         [(1, "bassa", 4.0), (1, "alta", 3.0), (1, "ignota", None), (4, "zero", 0)])

    def test_modifica(self):
        a, _ = self.salva("alfa", "2", 5.0); self.salva("beta", "1", 2.0)
        self.c.post("/api/mia-squadra", json={"squadra": "alfa"})
        self.assertEqual(self.c.put(f"/api/schedine/{a}", json={"squadra": "beta"}).status_code, 409)
        self.assertEqual(self.c.put(f"/api/schedine/{a}", json={"squadra": "alfa", "pronostici": {"0": "boh"}}).status_code, 400)
        d = self.c.put(f"/api/schedine/{a}", json={"squadra": "omega", "pronostici": {"0": "1x"}}).get_json()
        omega = next(s for s in d["squadre"] if s["squadra"] == "omega")
        self.assertTrue(omega["mia"])
        self.assertEqual(omega["ora"], 1)
        self.assertEqual(len(self.c.delete(f"/api/schedine/{a}").get_json()["squadre"]), 1)

    def test_file_non_immagine(self):
        import io
        r = self.c.post("/api/schedine", data={"foto": (io.BytesIO(b"ciao"), "a.txt")})
        self.assertEqual(r.status_code, 422)

    def test_risultato_esatto_vale_tre(self):
        self.salva("alfa", "1:0", 8.0); self.salva("beta", "1", 2.0)
        d = self.c.get("/api/live").get_json()
        self.assertEqual([(s["squadra"], s["ora"], s["massimo"]) for s in d["squadre"]], [("alfa", 3, 3), ("beta", 1, 1)])

    def test_ufficiali_e_generale(self):
        self.salva("alfa", "2", 5.0); self.salva("beta", "1", 2.0)
        archivio.salva_ufficiali("2026-2027", [(15, "Alfa", 6), (15, "beta", 6), (15, "Persa", 4), (16, "ALFA", 2), (16, "Persa", 1)])
        d = self.c.get("/api/live").get_json()
        self.assertEqual([(s["squadra"], s["ora"], s["contati"], bool(s["id"])) for s in d["squadre"]],
                         [("alfa", 2, 0, True), ("Persa", 1, None, False), ("beta", 1, 0, True)])
        g = self.c.get("/api/generale?stagione=2026-2027").get_json()
        self.assertEqual((g["giornate"], g["aperte"]), ([15, 16], [16]))
        self.assertEqual([(s["posizione"], s["squadra"], s["punti"], s["totale"]) for s in g["squadre"]],
                         [(1, "alfa", [6, 2], 8), (2, "beta", [6, 1], 7), (3, "Persa", [4, 1], 5)])
        self.assertEqual([(s["live"], s["movimento"]) for s in g["squadre"]], [(2, 0), (1, -1), (1, 0)])

    def test_nome_squadra(self):
        self.salva("fcdanny", "1", 2.0); self.salva("Scio92", "1", 2.0)
        self.assertEqual(web.nome_squadra("fedanny"), "fcdanny")
        self.assertEqual(web.nome_squadra("scio92"), "Scio92")
        self.assertEqual(web.nome_squadra("pulperia"), "pulperia")

    def test_nomi_simili_restano_due_squadre(self):
        self.salva("mario91", "1", 2.0); self.salva("Giulia", "1", 2.0)
        for nome in ("mario92", "mario9", "Giulio"):
            self.assertEqual(web.nome_squadra(nome), nome)
        self.assertEqual(web.nome_squadra("mari091"), "mario91")
        # Due squadre note ugualmente vicine: non si sceglie a caso
        self.salva("luca0", "1", 2.0); self.salva("lucao", "1", 2.0)
        self.assertEqual(web.nome_squadra("luea0"), "luea0")
        self.assertEqual(web.nome_squadra("LUCAO"), "lucao")

    def test_foto(self):
        id_, _ = self.salva("alfa", "1", 2.0)
        r = self.c.get(f"/api/schedine/{id_}/foto")
        self.assertEqual((r.data, r.mimetype), (b"x", "image/jpeg"))

    def test_password(self):
        with patch.object(web, "PASSWORD", "segretissima"):
            self.assertEqual(self.c.get("/").headers["Location"], "/accesso")
            self.assertEqual(self.c.get("/api/live").status_code, 401)
            self.assertEqual(self.c.get("/salute").status_code, 200)
            self.assertEqual(self.c.post("/accesso", data={"password": "no"}).status_code, 401)
            self.assertEqual(self.c.post("/accesso", data={"password": "segretissima"}).status_code, 302)
            self.assertEqual(self.c.get("/api/live").status_code, 200)
        with patch.object(web, "PASSWORD", "cambiata"):
            self.assertEqual(self.c.get("/api/live").status_code, 401)

    def test_online_incompleta(self):
        with patch.object(web, "MANCANTI", ["APP_PASSWORD"]):
            self.assertEqual(self.c.get("/api/live").status_code, 503)

    def test_telegram(self):
        inviati, letture = [], []

        def chiama(metodo, **dati):
            if metodo == "sendMessage":
                inviati.append(dati["text"])
            return {"username": "prova_bot", "file_path": "f", "pending_update_count": 3}

        def acquisisci(foto):
            letture.append(foto)
            return {"squadra": "alfa", "giornata": 16, "sostituita": False}

        def manda(n, segreto=None, **msg):
            corpo = {"update_id": n, "message": {"message_id": n, "chat": {"id": 7, "type": "private"}, **msg}}
            return self.c.post("/telegram", json=corpo, headers={
                "X-Telegram-Bot-Api-Secret-Token": segreto or telegram_bot.segreto_webhook()}).status_code

        foto = {"photo": [{"file_id": "piccola"}, {"file_id": "grande"}]}
        telegram_bot._fatti.clear()
        with patch.dict(os.environ, {"TELEGRAM_TOKEN": "x"}), patch.object(telegram_bot, "_chiama", chiama), \
                patch.object(telegram_bot, "_scarica", lambda f: f.encode()), patch.object(web, "acquisisci", acquisisci):
            self.assertEqual(manda(1, segreto="falso", **foto), 403)
            manda(2, **foto)
            self.assertIn("privato", inviati[-1])
            manda(3, text="/start sbagliato")
            self.assertFalse(telegram_bot.collegato())
            manda(4, text="/start " + telegram_bot.link_collegamento().split("=")[1])
            self.assertTrue(telegram_bot.collegato())
            self.assertEqual(letture, [])
            with patch.object(web, "INDIRIZZO", "https://x"):
                self.assertEqual(self.c.get("/api/telegram").get_json()["in_coda"], 3)
            manda(5, **foto)
            manda(5, **foto)  # Telegram rimanda lo stesso messaggio
            self.assertEqual(letture, [b"grande"])
            self.assertEqual(inviati[-1], "✅ alfa, giornata 16")


if __name__ == "__main__":
    unittest.main()
