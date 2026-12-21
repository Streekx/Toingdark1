# Toing Dark

Telegram mini app + bot for Toing orders. QR kisi bhi UPI app se scan hota hai.

## Env
BOT_TOKEN, FERNET_KEY, WEBAPP_URL, ADMIN_IDS — Render dashboard mein daalo.

## Deploy
Render Blueprint se `render.yaml` import karo. Deploy ke baad WEBAPP_URL set karo.

## Health
GET /health -> {"ok":true}
