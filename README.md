# Fantaschedina Live ⚽

A live matchday table for the **Fantaschedina** prediction game on Serie A. It saves every team's ticket and, when you press a button, compares all the picks with the scores at that moment.

## How it works

1. **Send the ticket photos**: forward them to the Telegram bot, or upload them on the page. Team name and matchday are read from the ticket. There is one ticket per team per matchday; a new one replaces the old one.
2. **Press "Aggiorna risultati"** whenever you want to fetch the current scores.
3. **Read the table**: solid colours are decided picks; dashed ones belong to matches in progress and can still change. Click a team to see its photo, fix a misread pick, rename it, or mark it as yours.

## Run locally

```bash
brew install tesseract tesseract-lang
```

```bash
pip3 install -r requirements.txt
```

```bash
python3 web.py
```

Then open http://localhost:5055. No keys are needed: tickets are saved in `data/`. The Telegram bot only works online.

## Put it online for free

1. **Database**: create a project on [neon.com](https://neon.com) in the Frankfurt region and copy the connection string.
2. **App**: on [render.com](https://render.com) choose *New → Blueprint*, pick this repository and fill in the values below. `render.yaml` does the rest.
3. **Telegram**: open the page, log in and tap *Collega Telegram*, then *Start*. From then on only your chat can send tickets.

| Variable | Description |
|---|---|
| `DATABASE_URL` | Neon connection string |
| `APP_PASSWORD` | Password for the page, chosen by you |
| `TELEGRAM_TOKEN` | Bot token from @BotFather |
| `GROQ_API_KEY` | Optional: backup reader when OCR fails (the photo is sent to Groq) |

Render's free plan sleeps after 15 minutes without visits: the first visit then takes about a minute. Tickets are safe, because they live in the database.

Never run an older copy of the bot with the same token: the two would fight over the messages.

## Tests

```bash
python3 -m unittest test_live
```

Set `TEST_DATABASE_URL` to run them on an empty Postgres database too.

## Tech stack

- **Web**: Flask, gunicorn
- **Ticket reading**: Tesseract OCR, with Groq vision as a backup
- **Match data**: TheSportsDB (calendar and final scores), ESPN (live scores)
- **Storage**: SQLite locally, Neon Postgres online
- **Hosting**: Render
