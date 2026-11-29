# Dev chat UI

A WhatsApp-style page for talking to the agent through the backend's `POST /dev/chat`.
It shows the bot's replies and its buttons (consent, Confirm / Change); tapping a button
sends its payload.

```
# backend (repo root), ENV=dev in .env
docker compose up -d && uv run alembic upgrade head && uv run python scripts/seed.py
uv run uvicorn app.main:app --reload

# frontend
cd frontend
cp .env.example .env.local   # BACKEND_URL, default http://127.0.0.1:8000
npm install
npm run dev                  # http://localhost:3000
```

The browser calls `/api/chat` on the Next server, which forwards to `BACKEND_URL/dev/chat`.
`/dev/chat` only exists with `ENV=dev` and only accepts loopback clients, so run both on the
same machine. Changing the phone or hospital number starts a fresh thread view.
