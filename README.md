# Fortuna Personal AI Assistant — MVP

A small browser-chat MVP built with FastAPI and Gemini. WhatsApp is not connected yet.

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
- There is no persistent lead storage, manager handoff, authentication, or WhatsApp integration yet.
- Do not use this MVP as a production customer channel until those features and company data are reviewed.
