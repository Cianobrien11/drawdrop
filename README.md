# DrawDrop demo

## Run locally (Windows)
```
cd drawdrop_app
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python app.py
```
Open http://127.0.0.1:5000

Admin login: admin@drawdrop.test / admin123 (set ADMIN_EMAIL / ADMIN_PASSWORD env vars to change).

## Deploy to Render
Build: `pip install -r requirements.txt`  Start: `gunicorn app:app`
Set SECRET_KEY and ADMIN_PASSWORD env vars. Note: SQLite on Render's free tier resets on redeploy; use a persistent disk or Postgres for anything real.


## Payments (Stripe test mode)
Without STRIPE_SECRET_KEY the app runs in demo mode (no charge).
1. Stripe dashboard (Test mode) > Developers > API keys: copy the Secret key (sk_test_...).
2. Set STRIPE_SECRET_KEY on Render (and locally: `$env:STRIPE_SECRET_KEY="sk_test_..."`).
3. Webhooks > Add endpoint: https://<your-app>.onrender.com/stripe/webhook
   Events: checkout.session.completed, checkout.session.async_payment_succeeded, checkout.session.expired
   Copy the signing secret (whsec_...) into STRIPE_WEBHOOK_SECRET.
Test card: 4242 4242 4242 4242, any future date, any CVC. Declined: 4000 0000 0000 0002.
