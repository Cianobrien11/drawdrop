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
