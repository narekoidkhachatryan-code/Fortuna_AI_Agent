# Fortuna Personal AI Assistant — MVP

A browser-chat CRM built with FastAPI and Gemini, with an optional WAHA WhatsApp webhook integration.

## Features
- Browser chat interface.
- Short consecutive messages are combined after a 1.3-second pause.
- Conversation context is kept in memory while the server is running.
- The assistant collects cleaning requirements such as property type, area, rooms, bathrooms, cleaning type, and extras.
- It does not invent prices or company policies when confirmed tariffs are missing.

## Run locally (Windows PowerShell)

1. Create and activate a virtual environment:
   ```powershell
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   ```
   If PowerShell blocks activation, run:
   ```powershell
   Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
   .venv\Scripts\Activate.ps1
   ```

2. Install dependencies:
   ```powershell
   pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env` and put your Gemini API key in `.env`.
   Never commit `.env` to GitHub.

4. Start the app:
   ```powershell
   uvicorn main:app --reload
   ```

5. Open http://127.0.0.1:8000

## Configuration
- `GEMINI_API_KEY`: required.
- `GEMINI_MODEL`: defaults to `gemini-3.5-flash-lite`.
- `pricing.example.json`: template only. Add verified tariffs only after management confirms them.

## Important MVP limitations
- Chat history is in server memory and resets when the server restarts.
- WAHA integration: `POST /api/webhooks/waha` receives incoming `message` events for the configured session, runs the existing Gemini chat flow, and sends the reply through WAHA `POST /api/sendText`.
- Configure `WAHA_SESSION` (default `test`), `WAHA_WEBHOOK_SECRET`, `WAHA_BASE_URL`, and `WAHA_API_KEY` in the CRM hosting environment. `WAHA_BASE_URL` must be an HTTPS address reachable from the hosted CRM (for a WAHA instance on a laptop, use a secure HTTPS tunnel; `localhost` will not work from Render).
- Configure the WAHA session webhook to call `https://YOUR-CRM-DOMAIN/api/webhooks/waha`, subscribe to `message`, and send the `X-Fortuna-Webhook-Secret` custom header with the same `WAHA_WEBHOOK_SECRET` value.
- Conversation history and webhook de-duplication are still in memory and reset on server restart/redeploy. Add persistent storage before production use.


## Persistent conversations and CRM state

- Set `DATABASE_URL` to a managed PostgreSQL connection string in the hosting environment. The app creates its state table automatically and restores conversation history, collected booking details, conversation metadata, and CRM resources on startup.
- For local development without PostgreSQL, the app uses SQLite at `STATE_DB_PATH` (default: `data/fortuna_state.sqlite3`). On a hosted service, this SQLite file is durable only if the directory is mounted to a persistent disk.
- Keep the same PostgreSQL database and `DATABASE_URL` across deployments. Do not point production at an ephemeral container filesystem.
