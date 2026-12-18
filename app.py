import os, json, random, secrets, sqlite3, threading, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone, date
from zoneinfo import ZoneInfo
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, flash, g, abort, has_request_context
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024   # photo uploads   # correct https links behind Render's proxy
app.secret_key = os.environ.get("SECRET_KEY", "dev-change-me")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "drawdrop.db"))
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@drawdrop.test")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
STRIPE_ON = STRIPE_SECRET_KEY.startswith(("sk_test_", "sk_live_"))
if STRIPE_ON:
    import stripe
    stripe.api_key = STRIPE_SECRET_KEY
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
EMAIL_FROM = os.environ.get("EMAIL_FROM", "DrawDrop <onboarding@resend.dev>")
SITE_URL = os.environ.get("SITE_URL", "").rstrip("/")
EMAIL_ON = bool(RESEND_API_KEY)
# With no email service connected, verification/reset links are shown on screen (demo only).
DEMO_EMAIL = os.environ.get("DEMO_EMAIL", "1") == "1"
COUNTIES = ["Carlow","Cavan","Clare","Cork","Donegal","Dublin","Galway","Kerry","Kildare","Kilkenny","Laois","Leitrim",
            "Limerick","Longford","Louth","Mayo","Meath","Monaghan","Offaly","Roscommon","Sligo","Tipperary","Waterford",
            "Westmeath","Wexford","Wicklow","Antrim","Armagh","Derry","Down","Fermanagh","Tyrone"]
GRADS = [("#FF2E88","#7B2FF7"),("#FFB800","#FF4D00"),("#00C2FF","#6A1BFF"),("#00E5A0","#0077FF"),
         ("#FF5F6D","#FFC371"),("#B620E0","#FF2E88"),("#FFD60A","#FF2E88"),("#3A86FF","#00E0FF")]

if PG:
    import psycopg
    IntegrityErrors = (sqlite3.IntegrityError, psycopg.IntegrityError)
else:
    IntegrityErrors = (sqlite3.IntegrityError,)

def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)

# Times are stored in UTC and shown in Irish time (GMT in winter, IST in summer).
IRL = ZoneInfo("Europe/Dublin")
def to_local(v):
    if not v: return None
    d = datetime.fromisoformat(v) if isinstance(v, str) else v
    if d.tzinfo is None: d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(IRL)

def local_to_utc(text):
    """An admin-entered 'YYYY-MM-DDTHH:MM' in Irish time -> naive UTC datetime."""
    d = datetime.fromisoformat(text)
    if d.tzinfo is None: d = d.replace(tzinfo=IRL)
    return d.astimezone(timezone.utc).replace(tzinfo=None)

def local_midnight_utc(day=False):
    """Start of today (or of this month) in Irish time, as naive UTC."""
    n = datetime.now(IRL)
    start = n.replace(hour=0, minute=0, second=0, microsecond=0) if day else n.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).replace(tzinfo=None)

# ---------- database layer: SQLite locally, Postgres on Render ----------
class Row(dict):
    def __init__(self, cols, vals):
        super().__init__(zip(cols, vals)); self._v = tuple(vals)
    def __getitem__(self, k):
        return self._v[k] if isinstance(k, int) else super().__getitem__(k)
    def __getattr__(self, k):
        try: return super().__getitem__(k)
        except KeyError: raise AttributeError(k)

class Result:
    def __init__(self, cur):
        self.cur = cur
        self.cols = [c[0] for c in cur.description] if cur.description else []
        self.rowcount = cur.rowcount
    def fetchone(self):
        r = self.cur.fetchone(); return Row(self.cols, r) if r is not None else None
    def fetchall(self):
        return [Row(self.cols, r) for r in self.cur.fetchall()]
    def __iter__(self): return iter(self.fetchall())

class DB:
    def __init__(self):
        self.conn = psycopg.connect(DATABASE_URL) if PG else sqlite3.connect(DB_PATH)
    def _sql(self, q):
        if PG:
            q = (q.replace("?", "%s").replace("GROUP_CONCAT(t.number)", "string_agg(t.number::text, ',')")
                  .replace("INTEGER PRIMARY KEY", "SERIAL PRIMARY KEY").replace(" BLOB", " BYTEA"))
        return q
    def execute(self, q, params=()):
        cur = self.conn.cursor(); cur.execute(self._sql(q), tuple(params)); return Result(cur)
    def executemany(self, q, seq):
        cur = self.conn.cursor(); cur.executemany(self._sql(q), list(seq))
    def lock_comp(self, cid):
        if PG: self.execute("SELECT id FROM comps WHERE id=? FOR UPDATE", (cid,))
        else: self.conn.execute("BEGIN IMMEDIATE")
    def commit(self): self.conn.commit()
    def rollback(self): self.conn.rollback()
    def close(self): self.conn.close()

def db():
    if "db" not in g: g.db = DB()
    return g.db

@app.teardown_appcontext
def close_db(e):
    d = g.pop("db", None)
    if d: d.close()

SCHEMA = [
 "CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, email TEXT UNIQUE, name TEXT, pw TEXT, is_admin INT DEFAULT 0, created TEXT)",
 """CREATE TABLE IF NOT EXISTS comps(id INTEGER PRIMARY KEY, title TEXT, category TEXT, label TEXT, price REAL,
    max_tickets INT, max_per_user INT DEFAULT 100, ends_at TEXT, question TEXT, answer TEXT, wrong1 TEXT, wrong2 TEXT,
    status TEXT DEFAULT 'live', winner_ticket INT, winner_user INT, drawn_at TEXT, seed TEXT)""",
 """CREATE TABLE IF NOT EXISTS instant_wins(id INTEGER PRIMARY KEY, comp_id INT, number INT, prize TEXT,
    user_id INT, won_at TEXT, UNIQUE(comp_id, number))""",
 """CREATE TABLE IF NOT EXISTS tickets(id INTEGER PRIMARY KEY, comp_id INT, user_id INT, number INT, bought TEXT,
    UNIQUE(comp_id, number))""",
 "CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT)",
 "CREATE TABLE IF NOT EXISTS images(id INTEGER PRIMARY KEY, comp_id INT, mime TEXT, data BLOB, created TEXT)",
 """CREATE TABLE IF NOT EXISTS email_log(id INTEGER PRIMARY KEY, to_addr TEXT, subject TEXT, status TEXT, created TEXT)""",
 """CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, user_id INT, comp_id INT, qty INT, unit_price REAL,
    total REAL, status TEXT, created TEXT)""",
]
# new columns added to existing databases without losing data
MIGRATIONS = [
 ("users","first_name","TEXT"),("users","last_name","TEXT"),("users","dob","TEXT"),("users","county","TEXT"),
 ("users","publish_consent","INT DEFAULT 0"),("users","email_verified","INT DEFAULT 0"),("users","verify_token","TEXT"),
 ("users","reset_token","TEXT"),("users","reset_expires","TEXT"),("users","monthly_limit","REAL"),
 ("users","excluded_until","TEXT"),("users","marketing","INT DEFAULT 0"),
 ("comps","retail_value","REAL"),("comps","cash_alt","REAL"),("comps","description","TEXT"),("comps","specs","TEXT"),
 ("comps","images","TEXT"),("comps","featured","INT DEFAULT 0"),("comps","min_sell_pct","INT DEFAULT 0"),
 ("comps","winner_photo","TEXT"),
 ("comps","winner_published","INT DEFAULT 0"),("comps","winner_contacted_at","TEXT"),("comps","admin_note","TEXT"),
 ("comps","extended_at","TEXT"),("instant_wins","payout_status","TEXT DEFAULT 'pending'"),
 ("orders","stripe_session","TEXT"),("orders","payment_intent","TEXT"),("orders","refunded","REAL DEFAULT 0"),
 ("orders","receipt_url","TEXT"),("orders","fulfilled_at","TEXT"),("orders","note","TEXT"),("tickets","order_id","INT"),
]

SEED = [
 dict(title="Range Rover Velar or €60,000 cash", category="cars", label="CAR", price=0.99, max_tickets=49000, max_per_user=250, hours=3*24+5,
      retail=78500, cash=60000, featured=1,
      desc="A brand-new Range Rover Velar Dynamic SE, delivered to your door anywhere in Ireland, with the first year's motor tax paid. Prefer the money? Take €60,000 tax-free cash instead.",
      specs="Engine: 2.0 P250 petrol, 250 PS|Transmission: 8-speed automatic, AWD|Colour: Varesine Blue|Wheels: 21-inch alloys|Delivery: Free, anywhere in Ireland",
      images="/static/prizes/range-rover.jpg"),
 dict(title="€100,000 Cash Instant Spin", category="cash", label="€100K", price=4.99, max_tickets=12000, max_per_user=100, hours=3*24+11,
      retail=100000, cash=None, desc="€100,000 tax-free cash paid by bank transfer, plus 179 instant cash prizes to be won the moment you buy.",
      specs="Main prize: €100,000 tax-free|Paid by: bank transfer within 7 days|Instant wins: 179 cash prizes", images="/static/prizes/cash-100k.jpg"),
 dict(title="iPad Pro + AirPods Pro bundle", category="tech", label="iPad", price=1.49, max_tickets=3500, max_per_user=50, hours=11,
      retail=1650, cash=1200, desc="The latest 11-inch iPad Pro with Apple Pencil Pro and AirPods Pro. Brand new, sealed, with full Apple warranty.",
      specs="iPad Pro 11-inch, 256 GB, Wi-Fi|Apple Pencil Pro included|AirPods Pro (latest generation)|Full Apple warranty",
      images="/static/prizes/ipad-airpods.jpg"),
 dict(title="Dyson V15 Detect vacuum", category="tech", label="DYSON", price=0.99, max_tickets=2000, max_per_user=50, hours=9,
      retail=749, cash=550, desc="Dyson's most powerful cordless vacuum, with laser dust detection.",
      specs="Run time: up to 60 minutes|Laser dust detection|LCD particle counter|2-year warranty", images="/static/prizes/dyson-vacuum.jpg"),
 dict(title="€2,000 tax-free cash", category="cash", label="€2K", price=0.49, max_tickets=4000, max_per_user=100, hours=34,
      retail=2000, cash=None, desc="€2,000 straight to your bank account.", specs="Paid by: bank transfer within 3 days", images="/static/prizes/cash-2k.jpg"),
 dict(title="Winter sun cruise for two", category="trips", label="CRUISE", price=2.99, max_tickets=2500, max_per_user=50, hours=30*24,
      retail=5000, cash=4000, desc="A 7-night Canary Islands cruise for two, with flights from Dublin and all meals included.",
      specs="Duration: 7 nights|Flights: return from Dublin|Cabin: balcony|Board: full board", images="/static/prizes/cruise.jpg"),
 dict(title="BMW 1 Series for €1 · charity draw", category="cars", label="BMW", price=1.00, max_tickets=20000, max_per_user=200, hours=26,
      retail=38000, cash=30000, desc="A new BMW 118i M Sport. 20% of ticket sales go to Feed Our Homeless.",
      specs="Engine: 1.5 petrol, 136 PS|Transmission: 7-speed automatic|Charity share: 20% of ticket sales", images="/static/prizes/bmw.jpg"),
 dict(title="€1,000 flight voucher", category="trips", label="FLIGHT", price=0.79, max_tickets=3000, max_per_user=50, hours=52,
      retail=1000, cash=800, desc="€1,000 to spend on flights with any airline from an Irish airport.", specs="Valid: 12 months|Any airline, any destination", images="/static/prizes/flight.jpg"),
]

def add_col(d, table, col, typ):
    try:
        d.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}"); d.commit()
    except Exception:
        d.rollback()

def init_db():
    d = DB()
    for st in SCHEMA: d.execute(st)
    d.commit()
    for t, c, ty in MIGRATIONS: add_col(d, t, c, ty)
    if not d.execute("SELECT 1 FROM users WHERE email=?", (ADMIN_EMAIL,)).fetchone():
        d.execute("INSERT INTO users(email,name,first_name,pw,is_admin,email_verified,created) VALUES(?,?,?,?,1,1,?)",
                  (ADMIN_EMAIL, "Admin", "Admin", generate_password_hash(ADMIN_PASSWORD), utcnow().isoformat()))
    d.execute("UPDATE users SET email_verified=1 WHERE is_admin=1")
    if not d.execute("SELECT 1 FROM comps").fetchone():
        now = utcnow(); q = ("How many days are in a leap year?", "366", "365", "364")
        for s in SEED:
            d.execute("""INSERT INTO comps(title,category,label,price,max_tickets,max_per_user,ends_at,question,answer,wrong1,wrong2)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                      (s["title"],s["category"],s["label"],s["price"],s["max_tickets"],s["max_per_user"],
                       (now+timedelta(hours=s["hours"])).isoformat(),*q))
    # fill in prize details for demo competitions that don't have them yet
    rows = d.execute("SELECT id FROM comps WHERE retail_value IS NULL ORDER BY id").fetchall()
    for r in rows:
        if r["id"] <= len(SEED):
            s = SEED[r["id"]-1]
            d.execute("""UPDATE comps SET title=?,retail_value=?,cash_alt=?,description=?,specs=?,images=?,featured=?,max_per_user=?
                         WHERE id=?""", (s["title"],s["retail"],s["cash"],s["desc"],s["specs"],s["images"],s.get("featured",0),
                                         s["max_per_user"],r["id"]))
    # use the bundled prize photos for the demo competitions unless an admin has set real ones
    for i, s in enumerate(SEED, start=1):
        d.execute("""UPDATE comps SET images=? WHERE id=? AND (images IS NULL OR images='' OR images LIKE ?)""",
                  (s["images"], i, "https://images.unsplash%"))
    if not d.execute("SELECT 1 FROM instant_wins").fetchone():
        demo = {1: [("€500 cash", 5), ("€50 cash", 40), ("10 free tickets", 100)],
                2: [("€5,000 cash", 1), ("€1,000 cash", 3), ("€100 cash", 25), ("€20 cash", 150)],
                3: [("AirPods Pro", 2), ("€25 cash", 30)]}
        for cid, prizes in demo.items():
            row = d.execute("SELECT max_tickets FROM comps WHERE id=?", (cid,)).fetchone()
            if row: add_instant_wins(d, cid, row[0], prizes)
    d.commit(); d.close()

def add_instant_wins(d, cid, max_tickets, prizes):
    used = {x[0] for x in d.execute("SELECT number FROM instant_wins WHERE comp_id=?", (cid,))}
    pool = [n for n in range(1, max_tickets + 1) if n not in used]
    nums = iter(random.SystemRandom().sample(pool, min(sum(c for _, c in prizes), len(pool))))
    for name, count in prizes:
        for _ in range(count):
            n = next(nums, None)
            if n is None: return
            d.execute("INSERT INTO instant_wins(comp_id,number,prize) VALUES(?,?,?)", (cid, n, name))

def parse_prizes(text):
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line: continue
        if " x " in line.lower():
            i = line.lower().rindex(" x "); out.append((line[:i].strip(), max(1, int(line[i+3:].strip()))))
        else: out.append((line, 1))
    return out

# ---------- email ----------
def site_root():
    if SITE_URL: return SITE_URL
    return request.url_root.rstrip("/") if has_request_context() else ""

def log_email(to, subject, status):
    try:
        d = DB()
        d.execute("INSERT INTO email_log(to_addr,subject,status,created) VALUES(?,?,?,?)", (to, subject, status[:250], utcnow().isoformat()))
        d.commit(); d.close()
    except Exception:
        app.logger.exception("couldn't log email")

def _deliver(to, subject, html):
    try:
        req = urllib.request.Request("https://api.resend.com/emails", method="POST",
            data=json.dumps({"from": EMAIL_FROM, "to": [to], "subject": subject, "html": html}).encode(),
            headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json", "User-Agent": "DrawDrop/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            log_email(to, subject, f"sent ({r.status})")
    except urllib.error.HTTPError as e:
        log_email(to, subject, f"failed {e.code}: {e.read()[:180].decode(errors='ignore')}")
    except Exception as e:
        log_email(to, subject, f"failed: {e}")

def send_email(to, subject, template, **ctx):
    """Render templates/email/<template>.html and send it with Resend in the background."""
    if not to: return False
    html = render_template(f"email/{template}.html", subject=subject, site=site_root(), **ctx)
    if not EMAIL_ON:
        log_email(to, subject, "not sent: RESEND_API_KEY not set"); print(f"[email to {to}] {subject}", flush=True)
        return False
    threading.Thread(target=_deliver, args=(to, subject, html), daemon=True).start()
    return True

def entrant_users(cid):
    return db().execute("""SELECT DISTINCT u.id, u.email, u.first_name FROM tickets t JOIN users u ON u.id=t.user_id
                           WHERE t.comp_id=?""", (cid,)).fetchall()

# ---------- business settings ----------
BIZ_FIELDS = [
 ("trading_name", "Trading name", "DrawDrop"),
 ("company_name", "Registered company name", ""),
 ("company_number", "CRO company number", ""),
 ("address", "Registered address", ""),
 ("contact_email", "Customer support email", ""),
 ("support_phone", "Support phone (optional)", ""),
 ("postal_address", "Postal entry address", ""),
 ("eligible", "Who can enter", "Residents of the Republic of Ireland aged 18 or over"),
 ("licence", "Licence or authorisation details", ""),
 ("claim_days", "Days a winner has to reply before a redraw", "14"),
 ("legal_updated", "Legal pages last updated", "Draft, December 2026"),
]
def get_biz():
    if "biz" not in g:
        vals = {k: v for k, _, v in BIZ_FIELDS}; vals["terms_reviewed"] = ""
        try:
            for r in db().execute("SELECT k, v FROM settings").fetchall():
                vals[r["k"]] = r["v"]
        except Exception:
            db().rollback()
        g.biz = vals
    return g.biz

def set_setting(k, v):
    if db().execute("UPDATE settings SET v=? WHERE k=?", (v, k)).rowcount == 0:
        db().execute("INSERT INTO settings(k, v) VALUES(?, ?)", (k, v))
    g.pop("biz", None)

# ---------- prize photos (stored in the database so they survive redeploys) ----------
MAX_PHOTOS = 8
def save_uploads(cid, files):
    """Resize uploaded photos to max 1600px JPEG, store them, return their /img/<id> URLs."""
    from PIL import Image, ImageOps
    import io
    urls, bad = [], []
    for f in files:
        if not f or not f.filename: continue
        try:
            im = ImageOps.exif_transpose(Image.open(f.stream))
            if im.mode in ("RGBA", "LA", "P"):
                bg = Image.new("RGB", im.size, (20, 6, 46)); im = im.convert("RGBA"); bg.paste(im, mask=im.split()[3]); im = bg
            im = im.convert("RGB"); im.thumbnail((1600, 1600))
            buf = io.BytesIO(); im.save(buf, "JPEG", quality=84, optimize=True, progressive=True)
            db().execute("INSERT INTO images(comp_id, mime, data, created) VALUES(?,?,?,?)",
                         (cid, "image/jpeg", buf.getvalue(), utcnow().isoformat()))
            urls.append(f"/img/{db().execute('SELECT MAX(id) FROM images').fetchone()[0]}")
        except Exception:
            bad.append(f.filename)
    if bad: flash(f"These files couldn't be read as photos: {', '.join(bad)}")
    return urls

@app.route("/img/<int:iid>")
def image(iid):
    r = db().execute("SELECT mime, data FROM images WHERE id=?", (iid,)).fetchone()
    if not r: abort(404)
    resp = app.response_class(bytes(r["data"]), mimetype=r["mime"])
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp

SAMPLE_TITLES = [x["title"] for x in SEED]

# ---------- helpers ----------
def current_user():
    uid = session.get("uid")
    return db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone() if uid else None

def public_name(u):
    """Only show a winner's first name and county if they've agreed to it."""
    if not u: return "Winner"
    if u["is_admin"]: return None              # test draws by staff are never shown publicly
    if u["publish_consent"]:
        n = u["first_name"] or (u["name"] or "").split(" ")[0] or "Winner"
        return f"{n} from {u['county']}" if u["county"] else n
    return f"A winner from {u['county']}" if u["county"] else "A verified winner"

@app.template_filter("money")
def money(v, dp=None):
    if v is None: return ""
    if dp is None: dp = 0 if float(v) == int(v) and v >= 100 else 2
    return f"€{v:,.{dp}f}"

@app.template_filter("num")
def num(v): return f"{int(v or 0):,}"

@app.template_filter("dt")
def dt(v):
    """Full date and time in Irish time, e.g. 'Fri 18 Dec 2026, 20:00 GMT'."""
    d = to_local(v)
    return f"{d:%a %d %b %Y, %H:%M} {d.tzname()}" if d else ""

@app.template_filter("dts")
def dts(v):
    """Short date and time in Irish time, e.g. '18 Dec 20:00'."""
    d = to_local(v)
    return f"{d:%d %b %Y %H:%M}" if d else ""

@app.template_filter("dd")
def dd(v):
    d = to_local(v)
    return f"{d:%d %b %Y}" if d else ""

@app.template_filter("dtinput")
def dtinput(v):
    """Value for a datetime-local input, in Irish time."""
    d = to_local(v)
    return f"{d:%Y-%m-%dT%H:%M}" if d else ""

@app.context_processor
def inject():
    u = current_user(); n = 0
    if u: n = db().execute("SELECT COUNT(*) FROM tickets WHERE user_id=?", (u["id"],)).fetchone()[0]
    return dict(user=u, my_count=n, grads=GRADS, counties=COUNTIES, stripe_on=STRIPE_ON, nl="\n", now_iso=utcnow().isoformat(), biz=get_biz(),
                stripe_test=STRIPE_SECRET_KEY.startswith("sk_test_"))

def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if not current_user():
            flash("Log in to continue"); return redirect(url_for("login", next=request.path))
        return f(*a, **k)
    return w

def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        u = current_user()
        if not u or not u["is_admin"]: abort(403)
        return f(*a, **k)
    return w

def decorate(c):
    c = dict(c)
    c["sold"] = db().execute("SELECT COUNT(*) FROM tickets WHERE comp_id=?", (c["id"],)).fetchone()[0]
    c["left"] = c["max_tickets"] - c["sold"]
    c["pct"] = round(c["sold"] / c["max_tickets"] * 100, 1) if c["max_tickets"] else 0
    end = datetime.fromisoformat(c["ends_at"]); ms = (end - utcnow()).total_seconds()
    c["ends_ms"] = int(end.replace(tzinfo=timezone.utc).timestamp() * 1000)
    c["secs_left"] = ms
    if c["status"] == "drawn": c["when"] = "Drawn"
    elif c["status"] == "draft": c["when"] = "Draft"
    elif c["status"] == "cancelled": c["when"] = "Cancelled"
    elif c["status"] == "paused": c["when"] = "Paused"
    elif c["status"] == "archived": c["when"] = "Archived"
    elif c["left"] <= 0: c["when"] = "Sold out"
    elif ms <= 0: c["when"] = "Closed"
    elif ms < 3600*6: c["when"] = "Ending soon"
    elif to_local(end).date() == datetime.now(IRL).date(): c["when"] = "Draw tonight"
    elif ms < 86400: c["when"] = "Draw tomorrow"
    else: c["when"] = f"Draw {to_local(end):%a %d %b}"
    c["open"] = c["status"] == "live" and c["left"] > 0 and ms > 0
    iw = db().execute("SELECT COUNT(*), SUM(CASE WHEN user_id IS NULL THEN 1 ELSE 0 END) FROM instant_wins WHERE comp_id=?", (c["id"],)).fetchone()
    c["iw_total"], c["iw_left"] = iw[0], (iw[1] or 0)
    c["image_list"] = [x for x in (c.get("images") or "").split("|") if x.strip()]
    c["spec_list"] = [x.split(":", 1) if ":" in x else ["", x] for x in (c.get("specs") or "").split("|") if x.strip()]
    c["odds"] = c["max_tickets"]
    c["grad"] = GRADS[c["id"] % len(GRADS)]
    return c

def iw_summary(cid):
    return db().execute("""SELECT prize, COUNT(*) total, SUM(CASE WHEN user_id IS NULL THEN 1 ELSE 0 END) remaining
        FROM instant_wins WHERE comp_id=? GROUP BY prize ORDER BY COUNT(*)""", (cid,)).fetchall()

def all_comps(include_drafts=False):
    sql = "SELECT * FROM comps WHERE status!='archived'" + ("" if include_drafts else " AND status!='draft'") + " ORDER BY ends_at"
    return [decorate(r) for r in db().execute(sql).fetchall()]

# ---------- public pages ----------
@app.route("/")
def home():
    comps = all_comps()
    live = [c for c in comps if c["open"]]
    featured = next((c for c in live if c.get("featured")), None) or (max(live, key=lambda c: c["retail_value"] or 0) if live else None)
    others = [c for c in live if not featured or c["id"] != featured["id"]]
    ending = sorted(others, key=lambda c: c["secs_left"])[:4]
    rest = [c for c in others if c not in ending]
    feed = []
    for w in db().execute("""SELECT i.prize,i.user_id,c.title FROM instant_wins i JOIN comps c ON c.id=i.comp_id
                             WHERE i.user_id IS NOT NULL ORDER BY i.won_at DESC LIMIT 20""").fetchall():
        name = public_name(db().execute("SELECT * FROM users WHERE id=?", (w["user_id"],)).fetchone())
        if name: feed.append(dict(name=name, prize=w["prize"], title=w["title"]))
    stats = dict(
        draws=db().execute("SELECT COUNT(*) FROM comps WHERE status='drawn'").fetchone()[0],
        live=len(live),
        iw_left=sum(c["iw_left"] for c in live))
    return render_template("home.html", featured=featured, ending=ending, rest=rest, feed=feed[:12], stats=stats,
                           fiw=iw_summary(featured["id"]) if featured else [])

@app.route("/competitions")
def competitions():
    a = request.args
    cat, q, status, sort = a.get("cat","all"), a.get("q","").strip().lower(), a.get("status","live"), a.get("sort","ending")
    try: maxp = float(a.get("maxp") or 0)
    except ValueError: maxp = 0
    closing = a.get("closing","any")
    comps = all_comps()
    def keep(c):
        if cat != "all" and c["category"] != cat: return False
        if q and q not in c["title"].lower(): return False
        if maxp and c["price"] > maxp: return False
        if status == "live" and not c["open"]: return False
        if status == "ending" and not (c["open"] and c["secs_left"] < 86400): return False
        if status == "soldout" and c["left"] > 0: return False
        if status == "drawn" and c["status"] != "drawn": return False
        if closing == "today" and not (0 < c["secs_left"] < 86400): return False
        if closing == "week" and not (0 < c["secs_left"] < 7*86400): return False
        return True
    res = [c for c in comps if keep(c)]
    key = {"ending": lambda c: c["secs_left"], "price": lambda c: c["price"],
           "value": lambda c: -(c["retail_value"] or 0), "sold": lambda c: -c["pct"]}.get(sort, lambda c: c["secs_left"])
    res.sort(key=key)
    return render_template("competitions.html", comps=res, a=a)

@app.route("/comp/<int:cid>", methods=["GET","POST"])
def comp(cid):
    r = db().execute("SELECT * FROM comps WHERE id=?", (cid,)).fetchone()
    if not r: abort(404)
    if r["status"] == "draft" and not (current_user() and current_user()["is_admin"]): abort(404)
    c = decorate(r)
    u = current_user()
    mine = db().execute("SELECT COUNT(*) FROM tickets WHERE comp_id=? AND user_id=?", (cid, u["id"])).fetchone()[0] if u else 0
    if request.method == "POST":
        if not u: return redirect(url_for("login", next=request.path))
        block = entry_blocker(u)
        if block: flash(block); return redirect(request.path)
        if not c["open"]: flash("This competition is closed"); return redirect(request.path)
        if request.form.get("answer") != c["answer"]:
            flash("That answer isn't right, so no entries were made. Have another go."); return redirect(request.path)
        try: qty = max(1, int(request.form.get("qty", 1)))
        except ValueError: qty = 1
        allowed = c["max_per_user"] - mine
        if allowed <= 0: flash(f"You've reached the {c['max_per_user']}-entry limit for this draw"); return redirect(request.path)
        if qty > allowed: flash(f"You can buy {allowed} more entries for this draw, so we've reduced your order"); qty = allowed
        total = round(qty * c["price"], 2)
        if u["monthly_limit"]:
            spent = month_spend(u["id"])
            if spent + total > u["monthly_limit"]:
                flash(f"This would take you over your monthly limit of {money(u['monthly_limit'])} "
                      f"(you've spent {money(spent,2)} this month)."); return redirect(request.path)
        if c["left"] <= 0: flash("Sorry, this competition has just sold out"); return redirect(request.path)
        qty = min(qty, c["left"]); total = round(qty * c["price"], 2); now = utcnow().isoformat()
        d = db()
        d.execute("INSERT INTO orders(user_id,comp_id,qty,unit_price,total,status,created) VALUES(?,?,?,?,?,?,?)",
                  (u["id"], cid, qty, c["price"], total, "pending" if STRIPE_ON else "demo", now))
        d.commit()
        oid = d.execute("SELECT MAX(id) FROM orders WHERE user_id=?", (u["id"],)).fetchone()[0]
        if not STRIPE_ON:
            fulfil_order(oid, demo=True)
            return redirect(url_for("reveal", oid=oid))
        try:
            cs = stripe.checkout.Session.create(
                mode="payment",
                customer_email=u["email"],
                line_items=[{"quantity": qty, "price_data": {
                    "currency": "eur", "unit_amount": int(round(c["price"] * 100)),
                    "product_data": {"name": f"{c['title']} – competition entry",
                                     "description": f"Entries close {dt(c['ends_at'])}. Max {c['max_per_user']} per person."}}}],
                metadata={"order_id": str(oid), "comp_id": str(cid), "user_id": str(u["id"])},
                payment_intent_data={"metadata": {"order_id": str(oid)}},
                success_url=url_for("checkout_success", _external=True) + "?session_id={CHECKOUT_SESSION_ID}",
                cancel_url=url_for("checkout_cancel", oid=oid, _external=True),
                expires_at=int((datetime.now(timezone.utc) + timedelta(minutes=31)).timestamp()))
        except Exception as e:
            app.logger.exception("Stripe checkout failed")
            d.execute("UPDATE orders SET status='failed', note=? WHERE id=?", (str(e)[:200], oid)); d.commit()
            flash("We couldn't start the payment. You haven't been charged. Please try again."); return redirect(request.path)
        d.execute("UPDATE orders SET stripe_session=? WHERE id=?", (cs.id, oid)); d.commit()
        return redirect(cs.url, code=303)
    opts = [c["answer"], c["wrong1"], c["wrong2"]]; random.shuffle(opts)
    return render_template("comp.html", c=c, opts=opts, mine=mine, iws=iw_summary(cid),
                           blocker=entry_blocker(u) if u else None)

def entry_blocker(u):
    if u["excluded_until"] and u["excluded_until"] > utcnow().isoformat():
        return f"Your account is paused until {dd(u['excluded_until'])}, so you can't enter competitions."
    if not u["email_verified"]: return "Please verify your email address before entering."
    if not u["dob"] and not u["is_admin"]: return "Please add your date of birth in Account & safety before entering."
    return None

def month_spend(uid):
    """Paid orders this month, plus checkouts started in the last 35 minutes that might still be paid."""
    start = local_midnight_utc().isoformat()
    recent = (utcnow() - timedelta(minutes=35)).isoformat()
    return db().execute("""SELECT COALESCE(SUM(total - COALESCE(refunded,0)),0) FROM orders WHERE user_id=? AND created>=?
        AND (status IN ('paid','demo','demo – not charged','paid – part refunded','part refunded','refunded','demo – refunded') OR (status='pending' AND created>=?))""",
        (uid, start, recent)).fetchone()[0]

# ---------- payments ----------
def fulfil_order(oid, demo=False, payment_intent=None, status_override=None):
    """Turn a paid order into ticket numbers. Safe to call more than once (webhook + success page)."""
    d = DB()
    try:
        o = d.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not o or o["fulfilled_at"]: return
        c = d.execute("SELECT * FROM comps WHERE id=?", (o["comp_id"],)).fetchone()
        d.lock_comp(o["comp_id"])
        claimed = d.execute("UPDATE orders SET fulfilled_at=? WHERE id=? AND fulfilled_at IS NULL", (utcnow().isoformat(), oid)).rowcount
        if claimed != 1: d.rollback(); return
        taken = {x[0] for x in d.execute("SELECT number FROM tickets WHERE comp_id=?", (c["id"],))}
        mine = d.execute("SELECT COUNT(*) FROM tickets WHERE comp_id=? AND user_id=?", (c["id"], o["user_id"])).fetchone()[0]
        free = [n for n in range(1, c["max_tickets"] + 1) if n not in taken]
        n = 0 if c["status"] != "live" else max(0, min(o["qty"], len(free), c["max_per_user"] - mine))
        nums = random.SystemRandom().sample(free, n)
        won = []
        now = utcnow().isoformat()
        d.executemany("INSERT INTO tickets(comp_id,user_id,number,bought,order_id) VALUES(?,?,?,?,?)",
                      [(c["id"], o["user_id"], x, now, oid) for x in nums])
        if nums:
            ph = ",".join("?" * len(nums))
            for w in d.execute(f"SELECT id,number,prize FROM instant_wins WHERE comp_id=? AND user_id IS NULL AND number IN ({ph})", (c["id"], *nums)).fetchall():
                d.execute("UPDATE instant_wins SET user_id=?, won_at=?, payout_status='pending' WHERE id=?", (o["user_id"], now, w["id"]))
                won.append(dict(number=w["number"], prize=w["prize"]))
        short = o["qty"] - n
        refund = round(short * o["unit_price"], 2)
        status = "demo" if demo else ("refunded" if n == 0 else ("paid – part refunded" if short else "paid"))
        if status_override: status = status_override if n else status_override + " – not issued"
        d.execute("UPDATE orders SET status=?, qty=?, refunded=?, payment_intent=COALESCE(?,payment_intent), note=? WHERE id=?",
                  (status, n, 0 if demo else refund, payment_intent, f"{short} entries unavailable, refunded" if short else None, oid))
        d.commit()
        try:
            cu = d.execute("SELECT email, first_name FROM users WHERE id=?", (o["user_id"],)).fetchone()
            send_email(cu["email"], (f"⚡ You won {won[0]['prize']}! " if won else "") + f"Your entries for {c['title']}", "receipt",
                       name=cu["first_name"] or "there", comp=dict(c), nums=sorted(nums), qty=n, unit=o["unit_price"],
                       total=round(n * o["unit_price"], 2), refund=0 if demo else refund, oid=oid, demo=demo, wins=won, postal=bool(status_override))
        except Exception:
            app.logger.exception("receipt email failed for order %s", oid)
        if STRIPE_ON and not demo and payment_intent:
            try:
                if refund > 0:
                    stripe.Refund.create(payment_intent=payment_intent, amount=int(round(refund * 100)))
                pi = stripe.PaymentIntent.retrieve(payment_intent, expand=["latest_charge"])
                url = pi.latest_charge.receipt_url if pi.latest_charge else None
                if url: d.execute("UPDATE orders SET receipt_url=? WHERE id=?", (url, oid)); d.commit()
            except Exception:
                app.logger.exception("Stripe refund/receipt step failed for order %s", oid)
    finally:
        d.close()

def handle_paid_session(cs):
    if cs["payment_status"] != "paid": return None
    oid = int(cs["metadata"]["order_id"])
    fulfil_order(oid, payment_intent=cs["payment_intent"])
    return oid

@app.route("/checkout/success")
@login_required
def checkout_success():
    if not STRIPE_ON: return redirect(url_for("account", tab="orders"))
    try:
        cs = stripe.checkout.Session.retrieve(request.args.get("session_id", ""))
    except Exception:
        flash("We couldn't find that payment."); return redirect(url_for("account", tab="orders"))
    if int(cs["metadata"]["user_id"]) != current_user()["id"]: abort(403)
    oid = handle_paid_session(cs)
    if not oid:
        flash("Your payment is still processing. Your tickets will appear here as soon as it's confirmed.")
        return redirect(url_for("account", tab="orders"))
    return redirect(url_for("reveal", oid=oid))

@app.route("/checkout/cancel/<int:oid>")
@login_required
def checkout_cancel(oid):
    o = db().execute("SELECT * FROM orders WHERE id=? AND user_id=?", (oid, current_user()["id"])).fetchone()
    if o and o["status"] == "pending":
        db().execute("UPDATE orders SET status='cancelled' WHERE id=?", (oid,)); db().commit()
        if STRIPE_ON and o["stripe_session"]:
            try: stripe.checkout.Session.expire(o["stripe_session"])
            except Exception: pass
    flash("Payment cancelled. You haven't been charged.")
    return redirect(url_for("comp", cid=o["comp_id"]) if o else url_for("home"))

@app.route("/stripe/webhook", methods=["POST"])
def stripe_webhook():
    if not STRIPE_ON or not STRIPE_WEBHOOK_SECRET: abort(404)
    try:
        event = stripe.Webhook.construct_event(request.get_data(), request.headers.get("Stripe-Signature", ""), STRIPE_WEBHOOK_SECRET)
    except Exception:
        return "bad signature", 400
    obj = event["data"]["object"]
    if event["type"] in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        handle_paid_session(obj)
    elif event["type"] == "checkout.session.expired":
        oid = int(obj["metadata"]["order_id"])
        db().execute("UPDATE orders SET status='expired' WHERE id=? AND status='pending'", (oid,)); db().commit()
    return "ok", 200

@app.route("/order/<int:oid>/reveal")
@login_required
def reveal(oid):
    o = db().execute("SELECT o.*, c.title, c.id cid FROM orders o JOIN comps c ON c.id=o.comp_id WHERE o.id=? AND o.user_id=?",
                     (oid, current_user()["id"])).fetchone()
    if not o: abort(404)
    if not o["fulfilled_at"]:
        flash("Your payment is still being confirmed. Refresh in a moment."); return redirect(url_for("account", tab="orders"))
    nums = sorted(r["number"] for r in db().execute("SELECT number FROM tickets WHERE order_id=?", (oid,)).fetchall())
    wins = []
    if nums:
        ph = ",".join("?" * len(nums))
        wins = [dict(number=w["number"], prize=w["prize"]) for w in db().execute(
            f"SELECT number,prize FROM instant_wins WHERE comp_id=? AND user_id=? AND number IN ({ph})",
            (o["cid"], current_user()["id"], *nums)).fetchall()]
    has_iw = db().execute("SELECT COUNT(*) FROM instant_wins WHERE comp_id=?", (o["cid"],)).fetchone()[0] > 0
    if o["refunded"]: flash(f"{o['note']}: {money(o['refunded'],2)} is on its way back to your card.")
    return render_template("spin.html", d=dict(comp=o["title"], nums=nums, wins=wins, has_iw=has_iw,
                                              total=round(o["total"] - (o["refunded"] or 0), 2)))

@app.route("/spin")
@login_required
def spin():
    data = session.pop("last_spin", None)
    if not data: return redirect(url_for("account"))
    return render_template("spin.html", d=data)

@app.route("/winners")
def winners():
    rows = db().execute("""SELECT c.*, u.id uid FROM comps c LEFT JOIN users u ON u.id=c.winner_user
                           WHERE c.status='drawn' ORDER BY c.drawn_at DESC""").fetchall()
    out = []
    for r in rows:
        w = db().execute("SELECT * FROM users WHERE id=?", (r["uid"],)).fetchone() if r["uid"] else None
        name = public_name(w)
        if name and r["winner_published"]: out.append(dict(c=decorate(r), name=name))
    iws = []
    for r in db().execute("""SELECT i.prize,i.number,i.won_at,i.user_id,c.title FROM instant_wins i JOIN comps c ON c.id=i.comp_id
                             WHERE i.user_id IS NOT NULL ORDER BY i.won_at DESC LIMIT 40""").fetchall():
        name = public_name(db().execute("SELECT * FROM users WHERE id=?", (r["user_id"],)).fetchone())
        if name: iws.append(dict(r, name=name))
    return render_template("winners.html", winners=out, iws=iws)

@app.route("/draws")
def draws():
    comps = all_comps()
    upcoming = sorted([c for c in comps if c["status"] != "drawn"], key=lambda c: c["ends_at"])
    done = sorted([c for c in comps if c["status"] == "drawn"], key=lambda c: c["drawn_at"] or "", reverse=True)
    for c in done:
        w = db().execute("SELECT * FROM users WHERE id=?", (c["winner_user"],)).fetchone()
        c["public_winner"] = ((public_name(w) or "Staff test draw (not a real result)")
                              if (c.get("winner_published") or (w and w["is_admin"])) else "Being confirmed")
    return render_template("draws.html", upcoming=upcoming, done=done)

@app.route("/draws/<int:cid>/verify")
def verify_draw(cid):
    c = db().execute("SELECT * FROM comps WHERE id=? AND status='drawn'", (cid,)).fetchone()
    if not c: abort(404)
    tix = db().execute("SELECT number FROM tickets WHERE comp_id=? ORDER BY number", (cid,)).fetchall()
    numbers = [t["number"] for t in tix]
    check = random.Random(c["seed"]).choice(numbers) if numbers and c["seed"] else None
    return render_template("verify.html", c=decorate(c), entries=len(numbers), check=check)

@app.route("/how-it-works")
def how(): return render_template("how.html")

# ---------- installable app (PWA) ----------
@app.route("/manifest.webmanifest")
def manifest():
    data = {"name": "DrawDrop prize competitions", "short_name": "DrawDrop", "id": "/", "start_url": "/?source=app",
            "scope": "/", "display": "standalone", "orientation": "portrait", "background_color": "#14062E",
            "theme_color": "#14062E", "description": "Win cars, cash, tech and trips.",
            "icons": [{"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                      {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                      {"src": "/static/icons/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}]}
    return app.response_class(json.dumps(data), mimetype="application/manifest+json")

@app.route("/sw.js")
def service_worker():
    r = app.send_static_file("sw.js")
    r.headers["Cache-Control"] = "no-cache"; r.headers["Service-Worker-Allowed"] = "/"
    return r

@app.route("/offline")
def offline():
    return render_template("offline.html")

# ---------- legal & trust pages ----------
LEGAL_PAGES = [("terms", "Competition terms"), ("free-entry", "Free postal entry"), ("privacy", "Privacy policy"),
               ("cookies", "Cookie policy"), ("responsible-play", "Responsible play"), ("faq", "FAQs"), ("complaints", "Complaints & contact")]
@app.route("/<any('terms','free-entry','privacy','cookies','responsible-play','faq','complaints'):page>")
def legal(page):
    return render_template(f"legal/{page.replace('-', '_')}.html", pages=LEGAL_PAGES, page=page,
                           title=dict(LEGAL_PAGES)[page])

# ---------- accounts ----------
def age_from(dob):
    b = date.fromisoformat(dob); t = date.today()
    return t.year - b.year - ((t.month, t.day) < (b.month, b.day))

def send_link(kind, link, to=None, name=""):
    print(f"[email:{kind}] {link}", flush=True)
    if to and EMAIL_ON:
        tpl = "verify" if kind == "verification" else "reset"
        subj = "Confirm your email for DrawDrop" if tpl == "verify" else "Reset your DrawDrop password"
        send_email(to, subj, tpl, link=link, name=name or "there")
    elif DEMO_EMAIL:
        flash(f"Demo mode – no email sent. Your {kind} link: {link}")

@app.route("/register", methods=["GET","POST"])
def register():
    f = request.form
    if request.method == "POST":
        errors = []
        e = f.get("email","").strip().lower(); fn = f.get("first_name","").strip(); ln = f.get("last_name","").strip()
        p = f.get("password",""); dob = f.get("dob","")
        if not fn or not ln: errors.append("Enter your first and last name.")
        if "@" not in e or "." not in e.split("@")[-1]: errors.append("Enter a valid email address.")
        if len(p) < 8 or p.isalpha() or p.isdigit(): errors.append("Password must be at least 8 characters and mix letters and numbers.")
        if p != f.get("password2"): errors.append("The two passwords don't match.")
        try:
            if age_from(dob) < 18: errors.append("You must be 18 or over to join DrawDrop.")
        except ValueError: errors.append("Enter your date of birth.")
        if f.get("county") not in COUNTIES: errors.append("Choose your county.")
        if not f.get("terms"): errors.append("You need to accept the terms and conditions.")
        if not errors:
            tok = secrets.token_urlsafe(24)
            try:
                db().execute("""INSERT INTO users(email,name,first_name,last_name,dob,county,pw,publish_consent,marketing,verify_token,created)
                                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                             (e, f"{fn} {ln}", fn, ln, dob, f["county"], generate_password_hash(p),
                              1 if f.get("publish") else 0, 1 if f.get("marketing") else 0, tok, utcnow().isoformat()))
                db().commit()
            except IntegrityErrors:
                db().rollback(); errors.append("That email is already registered. Try logging in or resetting your password.")
        if errors:
            return render_template("auth.html", mode="register", errors=errors, f=f)
        session["uid"] = db().execute("SELECT id FROM users WHERE email=?", (e,)).fetchone()[0]
        send_link("verification", url_for("verify_email", token=tok, _external=True), to=current_user()["email"], name=current_user()["first_name"])
        flash(f"Welcome, {fn}! Check your email to verify your account.")
        return redirect(url_for("account"))
    return render_template("auth.html", mode="register", errors=[], f={})

@app.route("/verify/<token>")
def verify_email(token):
    u = db().execute("SELECT id FROM users WHERE verify_token=?", (token,)).fetchone()
    if not u: flash("That verification link isn't valid or has already been used."); return redirect(url_for("home"))
    db().execute("UPDATE users SET email_verified=1, verify_token=NULL WHERE id=?", (u["id"],)); db().commit()
    flash("Email verified. You can now enter competitions."); return redirect(url_for("account"))

@app.route("/resend-verification")
@login_required
def resend_verification():
    tok = secrets.token_urlsafe(24)
    db().execute("UPDATE users SET verify_token=? WHERE id=?", (tok, current_user()["id"])); db().commit()
    send_link("verification", url_for("verify_email", token=tok, _external=True), to=current_user()["email"], name=current_user()["first_name"])
    return redirect(url_for("account", tab="safety"))

@app.route("/login", methods=["GET","POST"])
def login():
    if request.method == "POST":
        u = db().execute("SELECT * FROM users WHERE email=?", (request.form["email"].strip().lower(),)).fetchone()
        if u and check_password_hash(u["pw"], request.form["password"]):
            session["uid"] = u["id"]; nxt = request.args.get("next")
            return redirect(nxt if nxt and nxt.startswith("/") else url_for("home"))
        return render_template("auth.html", mode="login", errors=["That email and password don't match an account."], f=request.form)
    return render_template("auth.html", mode="login", errors=[], f={})

@app.route("/forgot", methods=["GET","POST"])
def forgot():
    if request.method == "POST":
        u = db().execute("SELECT id FROM users WHERE email=?", (request.form["email"].strip().lower(),)).fetchone()
        if u:
            tok = secrets.token_urlsafe(24)
            db().execute("UPDATE users SET reset_token=?, reset_expires=? WHERE id=?",
                         (tok, (utcnow()+timedelta(hours=1)).isoformat(), u["id"])); db().commit()
            send_link("password reset", url_for("reset", token=tok, _external=True), to=request.form["email"].strip().lower())
        flash("If that email has an account, we've sent a reset link. It works for 1 hour.")
        return redirect(url_for("login"))
    return render_template("auth.html", mode="forgot", errors=[], f={})

@app.route("/reset/<token>", methods=["GET","POST"])
def reset(token):
    u = db().execute("SELECT * FROM users WHERE reset_token=?", (token,)).fetchone()
    if not u or (u["reset_expires"] or "") < utcnow().isoformat():
        flash("That reset link has expired. Request a new one."); return redirect(url_for("forgot"))
    if request.method == "POST":
        p = request.form["password"]
        if len(p) < 8 or p.isalpha() or p.isdigit() or p != request.form.get("password2"):
            return render_template("auth.html", mode="reset", errors=["Passwords must match, be 8+ characters and mix letters and numbers."], f={})
        db().execute("UPDATE users SET pw=?, reset_token=NULL, reset_expires=NULL WHERE id=?", (generate_password_hash(p), u["id"]))
        db().commit(); flash("Password updated. Log in with your new password."); return redirect(url_for("login"))
    return render_template("auth.html", mode="reset", errors=[], f={})

@app.route("/logout")
def logout():
    session.clear(); return redirect(url_for("home"))

@app.route("/my-tickets")
def my_tickets(): return redirect(url_for("account", tab="tickets"))

@app.route("/account", methods=["GET","POST"])
@login_required
def account():
    u = current_user(); tab = request.args.get("tab", "tickets")
    if request.method == "POST":
        f = request.form; action = f.get("action")
        if action == "profile":
            county = f.get("county") if f.get("county") in COUNTIES else u["county"]
            dob = f.get("dob") or u["dob"]
            try:
                if dob and age_from(dob) < 18: flash("You must be 18 or over."); return redirect(url_for("account", tab="safety"))
            except ValueError: dob = u["dob"]
            db().execute("UPDATE users SET county=?, dob=?, publish_consent=?, marketing=? WHERE id=?",
                         (county, dob, 1 if f.get("publish") else 0, 1 if f.get("marketing") else 0, u["id"]))
            flash("Details saved")
        elif action == "limit":
            v = f.get("monthly_limit","").strip()
            new = float(v) if v else None
            if u["monthly_limit"] and (new is None or new > u["monthly_limit"]):
                flash("To protect you, limit increases or removals need to be requested from support and take 24 hours.")
            else:
                db().execute("UPDATE users SET monthly_limit=? WHERE id=?", (new, u["id"])); flash("Monthly spend limit saved")
        elif action == "exclude":
            days = int(f.get("days", 0))
            if days in (1, 7, 30, 180, 365):
                until = (utcnow()+timedelta(days=days)).isoformat()
                db().execute("UPDATE users SET excluded_until=? WHERE id=?", (until, u["id"]))
                flash(f"Your account is paused until {dd(until)}. This can't be undone early.")
        elif action == "password":
            if not check_password_hash(u["pw"], f.get("current","")): flash("Your current password is wrong")
            elif len(f.get("new","")) < 8: flash("New password must be at least 8 characters")
            else:
                db().execute("UPDATE users SET pw=? WHERE id=?", (generate_password_hash(f["new"]), u["id"])); flash("Password changed")
        db().commit(); return redirect(url_for("account", tab=tab))
    tickets = db().execute("""SELECT c.id,c.title,c.status,c.ends_at,c.winner_ticket,c.winner_user,COUNT(t.id) n,GROUP_CONCAT(t.number) nums
        FROM tickets t JOIN comps c ON c.id=t.comp_id WHERE t.user_id=?
        GROUP BY c.id,c.title,c.status,c.ends_at,c.winner_ticket,c.winner_user ORDER BY c.ends_at""", (u["id"],)).fetchall()
    tickets = [dict(t, numlist=sorted(int(x) for x in (t["nums"] or "").split(",") if x)) for t in tickets]
    iws = db().execute("""SELECT i.number,i.prize,i.won_at,c.title FROM instant_wins i JOIN comps c ON c.id=i.comp_id
        WHERE i.user_id=? ORDER BY i.won_at DESC""", (u["id"],)).fetchall()
    main_wins = db().execute("SELECT * FROM comps WHERE winner_user=? ORDER BY drawn_at DESC", (u["id"],)).fetchall()
    orders = db().execute("""SELECT o.*, c.title FROM orders o JOIN comps c ON c.id=o.comp_id WHERE o.user_id=?
        ORDER BY o.created DESC""", (u["id"],)).fetchall()
    return render_template("account.html", tab=tab, tickets=tickets, iws=iws, main_wins=main_wins, orders=orders,
                           spent=month_spend(u["id"]), live=[t for t in tickets if t["status"] != "drawn"])

# ---------- admin ----------
PAID = ("paid", "paid – part refunded", "part refunded")

def stripe_refund(o, amount):
    """Refund `amount` euro of an order. Returns (ok, message)."""
    if amount <= 0: return False, "Nothing to refund"
    if o["status"] in ("demo", "demo – not charged") or not o["payment_intent"]:
        return True, "demo order, no money moved"
    if not STRIPE_ON: return False, "Stripe isn't connected, so this paid order can't be refunded here"
    try:
        stripe.Refund.create(payment_intent=o["payment_intent"], amount=int(round(amount * 100)),
                             metadata={"order_id": str(o["id"])})
        return True, "refunded through Stripe"
    except Exception as e:
        app.logger.exception("refund failed")
        return False, f"Stripe refused the refund: {getattr(e, 'user_message', None) or e}"

def refund_order(oid, amount=None, remove_tickets=True, reason=""):
    o = db().execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if not o: return False, "Order not found"
    remaining = round(o["total"] - (o["refunded"] or 0), 2)
    amount = remaining if amount is None else min(round(amount, 2), remaining)
    ok, msg = stripe_refund(o, amount)
    if not ok: return False, msg
    new_ref = round((o["refunded"] or 0) + amount, 2)
    full = new_ref >= round(o["total"], 2) - 0.001
    demo = o["status"] in ("demo", "demo – not charged", "demo – refunded")
    status = ("demo – refunded" if demo else "refunded") if full else "part refunded"
    db().execute("UPDATE orders SET refunded=?, status=?, note=? WHERE id=?",
                 (new_ref, status, (reason or "Refunded by DrawDrop")[:200], oid))
    if full and remove_tickets:
        db().execute("DELETE FROM tickets WHERE order_id=?", (oid,))
    db().commit()
    u = db().execute("SELECT email, first_name FROM users WHERE id=?", (o["user_id"],)).fetchone()
    c = db().execute("SELECT title FROM comps WHERE id=?", (o["comp_id"],)).fetchone()
    if u and not demo:
        send_email(u["email"], f"Refund for your {c['title']} entries", "refund", name=u["first_name"] or "there",
                   comp_title=c["title"], amount=amount, reason=reason, oid=oid, full=full)
    return True, f"{money(amount, 2)} {msg}"

def admin_stats():
    q = lambda sql, *a: db().execute(sql, a).fetchone()[0]
    today = local_midnight_utc(day=True).isoformat()
    ph = ",".join("?" * len(PAID))
    return dict(
        revenue=q(f"SELECT COALESCE(SUM(total - COALESCE(refunded,0)),0) FROM orders WHERE status IN ({ph})", *PAID),
        today=q(f"SELECT COALESCE(SUM(total - COALESCE(refunded,0)),0) FROM orders WHERE status IN ({ph}) AND created>=?", *PAID, today),
        refunds=q("SELECT COALESCE(SUM(refunded),0) FROM orders WHERE status NOT LIKE 'demo%'"),
        orders=q(f"SELECT COUNT(*) FROM orders WHERE status IN ({ph})", *PAID),
        users=q("SELECT COUNT(*) FROM users WHERE is_admin=0"),
        pending=q("SELECT COUNT(*) FROM orders WHERE status='pending'"),
        unfulfilled=q(f"SELECT COUNT(*) FROM orders WHERE status IN ({ph}) AND fulfilled_at IS NULL", *PAID),
        iw_pending=q("SELECT COUNT(*) FROM instant_wins WHERE user_id IS NOT NULL AND COALESCE(payout_status,'pending')='pending'"),
        unpublished=q("SELECT COUNT(*) FROM comps WHERE status='drawn' AND COALESCE(winner_published,0)=0"))

def comp_form_errors(f, draft=True):
    errs = []
    try:
        if draft and local_to_utc(f["ends_at"]) <= utcnow() + timedelta(hours=1): errs.append("The draw date must be at least an hour from now.")
    except (KeyError, ValueError): errs.append("Enter a valid draw date and time.")
    try:
        if draft and float(f["price"]) <= 0: errs.append("Ticket price must be above zero.")
        if draft and int(f["max_tickets"]) < 1: errs.append("Total tickets must be at least 1.")
        if int(f["max_per_user"]) < 1: errs.append("Max per person must be at least 1.")
        if draft and int(f["max_per_user"]) > int(f["max_tickets"]): errs.append("Max per person can't be more than the total tickets.")
    except (KeyError, ValueError): errs.append("Price, total tickets and max per person must be numbers.")
    a, w1, w2 = (f.get("answer","").strip().lower(), f.get("wrong1","").strip().lower(), f.get("wrong2","").strip().lower())
    if not f.get("question","").strip() or not a or not w1 or not w2: errs.append("Add a question with one correct and two wrong answers.")
    elif len({a, w1, w2}) < 3: errs.append("The three answers must all be different.")
    return errs

@app.route("/admin", methods=["GET","POST"])
@admin_required
def admin():
    if request.method == "POST":
        f = request.form; act = f.get("action", "create")
        if act == "archive_samples":
            ph = ",".join("?" * len(SAMPLE_TITLES))
            n = db().execute(f"""UPDATE comps SET status='archived', featured=0 WHERE id<=? AND title IN ({ph})
                                 AND status IN ('live','paused','draft')""", (len(SEED), *SAMPLE_TITLES)).rowcount
            db().commit(); flash(f"{n} sample competition{'s' if n != 1 else ''} hidden. Their test orders are still in Orders.")
            return redirect(url_for("admin"))
        errs = comp_form_errors(f)
        if errs:
            for e in errs: flash(e)
            return redirect(url_for("admin") + "#create")
        fl = lambda k: float(f[k]) if f.get(k) else None
        status = "live" if f.get("publish") else "draft"
        db().execute("""INSERT INTO comps(title,category,label,price,max_tickets,max_per_user,ends_at,question,answer,wrong1,wrong2,
                        retail_value,cash_alt,description,specs,images,featured,min_sell_pct,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (f["title"].strip(),f["category"],f["label"][:8].upper(),float(f["price"]),int(f["max_tickets"]),int(f["max_per_user"]),
             local_to_utc(f["ends_at"]).isoformat(),f["question"].strip(),f["answer"].strip(),f["wrong1"].strip(),f["wrong2"].strip(),
             fl("retail_value"),fl("cash_alt"),f.get("description"),f.get("specs","").replace("\r","").replace("\n","|"),
             f.get("images","").replace("\r","").replace("\n","|"),0,int(f.get("min_sell_pct") or 0),status))
        cid = db().execute("SELECT MAX(id) FROM comps").fetchone()[0]
        urls = save_uploads(cid, request.files.getlist("photos")[:MAX_PHOTOS])
        if urls:
            cur = [x for x in (f.get("images","").replace("\r","").split("\n")) if x.strip()]
            db().execute("UPDATE comps SET images=? WHERE id=?", ("|".join(urls + cur), cid))
        if f.get("featured") and status == "live": db().execute("UPDATE comps SET featured=CASE WHEN id=? THEN 1 ELSE 0 END", (cid,))
        try: prizes = parse_prizes(f.get("instant_wins", ""))
        except ValueError: prizes = []; flash("Couldn't read the instant win list, so none were added")
        if prizes: add_instant_wins(db(), cid, int(f["max_tickets"]), prizes)
        db().commit()
        flash("Competition published" if status == "live" else "Saved as a draft. Check it with Preview, then click Publish.")
        return redirect(url_for("admin_comp", cid=cid))
    st = admin_stats()
    recent = db().execute("""SELECT o.*, u.email, c.title FROM orders o JOIN users u ON u.id=o.user_id JOIN comps c ON c.id=o.comp_id
                             ORDER BY o.created DESC LIMIT 8""").fetchall()
    comps = all_comps(include_drafts=True)
    ph = ",".join("?" * len(SAMPLE_TITLES))
    samples = db().execute(f"SELECT COUNT(*) FROM comps WHERE id<=? AND title IN ({ph}) AND status IN ('live','paused','draft')",
                           (len(SEED), *SAMPLE_TITLES)).fetchone()[0]
    emails = db().execute("SELECT * FROM email_log ORDER BY id DESC LIMIT 8").fetchall()
    return render_template("admin/dashboard.html", st=st, recent=recent, comps=comps, emails=emails, email_on=EMAIL_ON, samples=samples)

@app.route("/admin/orders")
@admin_required
def admin_orders():
    a = request.args; q = a.get("q","").strip().lower(); status = a.get("status","all"); cid = a.get("comp","")
    sql = """SELECT o.*, u.email, u.name, c.title FROM orders o JOIN users u ON u.id=o.user_id JOIN comps c ON c.id=o.comp_id WHERE 1=1"""
    args = []
    if q:
        sql += " AND (LOWER(u.email) LIKE ? OR LOWER(u.name) LIKE ? OR LOWER(c.title) LIKE ? OR CAST(o.id AS TEXT)=?)"
        like = "%" + q + "%"; args += [like, like, like, q.replace("dd-","").lstrip("0") or "0"]
    if status == "problems":
        sql += " AND ((o.status IN ('paid','paid – part refunded','part refunded') AND o.fulfilled_at IS NULL) OR o.status='failed')"
    elif status == "refunded": sql += " AND (o.status LIKE ?)"; args.append("%refunded%")
    elif status == "postal": sql += " AND (o.status LIKE ?)"; args.append("postal%")
    elif status != "all": sql += " AND o.status=?"; args.append(status)
    if cid: sql += " AND o.comp_id=?"; args.append(int(cid))
    rows = db().execute(sql + " ORDER BY o.created DESC LIMIT 300", args).fetchall()
    comps = db().execute("SELECT id,title FROM comps ORDER BY id DESC").fetchall()
    return render_template("admin/orders.html", rows=rows, a=a, comps=comps, stripe_test=STRIPE_SECRET_KEY.startswith("sk_test_"))

@app.route("/admin/orders/<int:oid>", methods=["GET","POST"])
@admin_required
def admin_order(oid):
    o = db().execute("""SELECT o.*, u.email, u.name, u.id uid, c.title, c.id cid FROM orders o JOIN users u ON u.id=o.user_id
                        JOIN comps c ON c.id=o.comp_id WHERE o.id=?""", (oid,)).fetchone()
    if not o: abort(404)
    if request.method == "POST":
        act = request.form.get("action")
        if act == "refund":
            amt = request.form.get("amount","").strip()
            ok, msg = refund_order(oid, float(amt) if amt else None, remove_tickets=bool(request.form.get("remove")),
                                   reason=request.form.get("reason",""))
            flash(("Refund done: " if ok else "Refund failed: ") + msg)
        elif act == "fulfil":
            if o["status"] in PAID and not o["fulfilled_at"]:
                fulfil_order(oid, payment_intent=o["payment_intent"]); flash("Tickets issued for this order")
        elif act == "check" and STRIPE_ON and o["stripe_session"]:
            try:
                cs = stripe.checkout.Session.retrieve(o["stripe_session"])
                if handle_paid_session(cs): flash("Stripe says this was paid, so tickets have been issued")
                else: flash(f"Stripe status: {cs['status']} / {cs['payment_status']}")
            except Exception as e: flash(f"Couldn't reach Stripe: {e}")
        return redirect(url_for("admin_order", oid=oid))
    tickets = [r["number"] for r in db().execute("SELECT number FROM tickets WHERE order_id=? ORDER BY number", (oid,)).fetchall()]
    wins = db().execute("SELECT * FROM instant_wins WHERE user_id=? AND comp_id=? AND number IN (SELECT number FROM tickets WHERE order_id=?)",
                        (o["uid"], o["cid"], oid)).fetchall()
    return render_template("admin/order.html", o=o, tickets=tickets, wins=wins, stripe_test=STRIPE_SECRET_KEY.startswith("sk_test_"))

@app.route("/admin/comp/<int:cid>", methods=["GET","POST"])
@admin_required
def admin_comp(cid):
    r = db().execute("SELECT * FROM comps WHERE id=?", (cid,)).fetchone()
    if not r: abort(404)
    imgs = [x for x in (r["images"] or "").split("|") if x.strip()]
    if request.method == "POST":
        f = request.form; act = f.get("action")
        if act == "edit":
            draft = r["status"] == "draft"
            errs = comp_form_errors(f, draft=draft)
            if errs:
                for e in errs: flash(e)
                return redirect(url_for("admin_comp", cid=cid) + "#edit")
            fl = lambda k: float(f[k]) if f.get(k) else None
            db().execute("""UPDATE comps SET title=?,category=?,label=?,description=?,specs=?,images=?,retail_value=?,cash_alt=?,
                            max_per_user=?,question=?,answer=?,wrong1=?,wrong2=?,min_sell_pct=?,admin_note=? WHERE id=?""",
                (f["title"].strip(),f["category"],f["label"][:8].upper(),f.get("description"),f.get("specs","").replace("\r","").replace("\n","|"),
                 "|".join(x.strip() for x in f.get("images","").replace("\r","").split("\n") if x.strip()),fl("retail_value"),fl("cash_alt"),
                 int(f["max_per_user"]),f["question"].strip(),f["answer"].strip(),f["wrong1"].strip(),f["wrong2"].strip(),
                 int(f.get("min_sell_pct") or 0),f.get("admin_note"),cid))
            if draft:
                db().execute("UPDATE comps SET price=?, max_tickets=?, ends_at=? WHERE id=?",
                             (float(f["price"]), int(f["max_tickets"]), local_to_utc(f["ends_at"]).isoformat(), cid))
                if f.get("replace_iw"):
                    try:
                        prizes = parse_prizes(f.get("instant_wins", ""))
                        db().execute("DELETE FROM instant_wins WHERE comp_id=?", (cid,))
                        if prizes: add_instant_wins(db(), cid, int(f["max_tickets"]), prizes)
                    except ValueError: flash("Couldn't read the instant win list, so it wasn't changed")
            db().commit(); flash("Saved")
        elif act == "upload":
            room = MAX_PHOTOS - len(imgs)
            if room <= 0: flash(f"A competition can have up to {MAX_PHOTOS} photos. Remove one first.")
            else:
                urls = save_uploads(cid, request.files.getlist("photos")[:room])
                if urls:
                    db().execute("UPDATE comps SET images=? WHERE id=?", ("|".join(imgs + urls), cid)); db().commit()
                    flash(f"{len(urls)} photo{'s' if len(urls) != 1 else ''} added")
        elif act in ("img_main", "img_remove"):
            try: i = int(f.get("i", -1))
            except ValueError: i = -1
            if 0 <= i < len(imgs):
                url = imgs.pop(i)
                if act == "img_main": imgs.insert(0, url)
                elif url.startswith("/img/"):
                    db().execute("DELETE FROM images WHERE id=? AND comp_id=?", (int(url.split("/")[-1]), cid))
                db().execute("UPDATE comps SET images=? WHERE id=?", ("|".join(imgs), cid)); db().commit()
                flash("Main photo changed" if act == "img_main" else "Photo removed")
        elif act == "publish":
            if r["status"] != "draft": flash("Only drafts can be published")
            elif datetime.fromisoformat(r["ends_at"]) <= utcnow(): flash("The draw date has passed. Edit it before publishing.")
            else:
                db().execute("UPDATE comps SET status='live' WHERE id=?", (cid,)); db().commit()
                flash("Published. It's now live on the site." + ("" if imgs else " Tip: add a photo, as it currently has none."))
        elif act == "delete_draft":
            if r["status"] != "draft" or db().execute("SELECT COUNT(*) FROM orders WHERE comp_id=?", (cid,)).fetchone()[0]:
                flash("Only drafts with no orders can be deleted")
            else:
                db().execute("DELETE FROM instant_wins WHERE comp_id=?", (cid,)); db().execute("DELETE FROM images WHERE comp_id=?", (cid,))
                db().execute("DELETE FROM comps WHERE id=?", (cid,)); db().commit(); flash("Draft deleted")
                return redirect(url_for("admin"))
        elif act == "duplicate":
            db().execute("""INSERT INTO comps(title,category,label,price,max_tickets,max_per_user,ends_at,question,answer,wrong1,wrong2,
                            retail_value,cash_alt,description,specs,images,featured,min_sell_pct,status)
                            SELECT title || ' (copy)',category,label,price,max_tickets,max_per_user,?,question,answer,wrong1,wrong2,
                            retail_value,cash_alt,description,specs,images,0,min_sell_pct,'draft' FROM comps WHERE id=?""",
                         (local_to_utc((datetime.now(IRL) + timedelta(days=7)).replace(hour=20, minute=0, second=0, microsecond=0).replace(tzinfo=None).isoformat()).isoformat(), cid))
            new = db().execute("SELECT MAX(id) FROM comps").fetchone()[0]
            prizes = [(w["prize"], w["total"]) for w in iw_summary(cid)]
            if prizes: add_instant_wins(db(), new, r["max_tickets"], prizes)
            db().commit(); flash("Copied as a new draft, closing in 7 days at 20:00. Change anything you need, then Publish.")
            return redirect(url_for("admin_comp", cid=new))
        elif act == "postal":
            em = f.get("email","").strip().lower()
            u = db().execute("SELECT * FROM users WHERE email=?", (em,)).fetchone()
            c0 = decorate(r)
            mine = db().execute("SELECT COUNT(*) FROM tickets WHERE comp_id=? AND user_id=?", (cid, u["id"])).fetchone()[0] if u else 0
            if not u: flash(f"No DrawDrop account uses {em}. Postal entrants need a free account so we can give them a ticket number.")
            elif not f.get("answer_ok"): flash("Postal entries with a wrong or missing answer don't get a ticket. Nothing was added.")
            elif not c0["open"]: flash("This competition isn't open, so the postal entry can't be added.")
            elif mine >= r["max_per_user"]: flash(f"{u['email']} already has the maximum {r['max_per_user']} entries.")
            else:
                db().execute("INSERT INTO orders(user_id,comp_id,qty,unit_price,total,status,created,note) VALUES(?,?,?,?,?,?,?,?)",
                             (u["id"], cid, 1, 0, 0, "postal pending", utcnow().isoformat(), f"Postal entry received {f.get('received') or utcnow().date().isoformat()}"))
                db().commit()
                oid = db().execute("SELECT MAX(id) FROM orders WHERE user_id=?", (u["id"],)).fetchone()[0]
                fulfil_order(oid, demo=True, status_override="postal")
                t = db().execute("SELECT number FROM tickets WHERE order_id=?", (oid,)).fetchone()
                flash(f"Postal entry added for {u['email']}: ticket #{t['number']}" if t else "The entry couldn't be issued (sold out or at the limit).")
        elif act == "extend":
            if r["extended_at"]: flash("This competition has already been extended once.")
            else:
                days = max(1, min(7, int(f.get("days", 1))))
                new_end = (datetime.fromisoformat(r["ends_at"]) + timedelta(days=days)).isoformat()
                db().execute("UPDATE comps SET ends_at=?, extended_at=?, admin_note=? WHERE id=?",
                             (new_end, utcnow().isoformat(), f"Extended {days}d: {f.get('reason','')}", cid))
                db().commit()
                for u in entrant_users(cid):
                    send_email(u["email"], f"New closing date for {r['title']}", "notice", name=u["first_name"] or "there",
                               heading="The draw has been moved", body=f"{r['title']} now closes {dt(new_end)}. Reason: {f.get('reason') or 'not given'}. Your entries still count.",
                               link=url_for("comp", cid=cid, _external=True))
                flash(f"Extended by {days} day(s). Entrants have been emailed.")
        elif act in ("pause", "resume"):
            db().execute("UPDATE comps SET status=? WHERE id=? AND status IN ('live','paused')", ("paused" if act == "pause" else "live", cid))
            db().commit(); flash("Competition paused, so nobody can enter" if act == "pause" else "Competition reopened")
        elif act == "archive":
            db().execute("UPDATE comps SET status='archived', featured=0 WHERE id=?", (cid,)); db().commit(); flash("Archived")
        elif act == "feature":
            if r["status"] != "live": flash("Only live competitions can be featured")
            else:
                db().execute("UPDATE comps SET featured=CASE WHEN id=? THEN 1 ELSE 0 END", (cid,)); db().commit(); flash("Now featured on the homepage")
        elif act == "cancel":
            if f.get("confirm") != "CANCEL": flash("Type CANCEL to confirm")
            else:
                db().execute("UPDATE comps SET status='cancelled', featured=0, admin_note=? WHERE id=?", (f.get("reason"), cid)); db().commit()
                done, failed = 0, []
                for o in db().execute("""SELECT id FROM orders WHERE comp_id=? AND (status IN ('paid','paid – part refunded','part refunded','demo','demo – not charged'))""", (cid,)).fetchall():
                    ok, msg = refund_order(o["id"], None, remove_tickets=True, reason=f"Competition cancelled: {f.get('reason','')}")
                    done += ok
                    if not ok: failed.append(f"DD-{o['id']:05d} ({msg})")
                db().execute("UPDATE instant_wins SET user_id=NULL, won_at=NULL WHERE comp_id=? AND COALESCE(payout_status,'pending')='pending'", (cid,))
                db().commit()
                flash(f"Cancelled. {done} orders refunded." + (f" Check these: {', '.join(failed)}" if failed else ""))
        elif act == "draw":
            return draw(cid)
        elif act == "contacted":
            db().execute("UPDATE comps SET winner_contacted_at=? WHERE id=?", (utcnow().isoformat(), cid)); db().commit(); flash("Marked as contacted")
        elif act == "publish_winner":
            if f.get("photo"): db().execute("UPDATE comps SET winner_photo=? WHERE id=?", (f["photo"].strip(), cid))
            db().execute("UPDATE comps SET winner_published=? WHERE id=?", (1 if f.get("publish") else 0, cid)); db().commit()
            flash("Winner published on the Winners page" if f.get("publish") else "Winner hidden from the Winners page")
        elif act == "email_winner":
            w = db().execute("SELECT * FROM users WHERE id=?", (r["winner_user"],)).fetchone()
            if w:
                send_email(w["email"], f"🏆 You've won {r['title']}!", "winner", name=w["first_name"] or "there", comp=dict(r),
                           ticket=r["winner_ticket"], link=url_for("account", tab="wins", _external=True))
                flash(f"Winner email sent to {w['email']}" if EMAIL_ON else "Email isn't connected yet, so nothing was sent (see Settings)")
        return redirect(url_for("admin_comp", cid=cid))
    c = decorate(r)
    orders = db().execute("""SELECT o.*, u.email FROM orders o JOIN users u ON u.id=o.user_id WHERE o.comp_id=? ORDER BY o.created DESC LIMIT 100""", (cid,)).fetchall()
    iws = db().execute("""SELECT i.*, u.email, u.name FROM instant_wins i LEFT JOIN users u ON u.id=i.user_id WHERE i.comp_id=?
                          ORDER BY (i.user_id IS NULL), i.won_at DESC, i.prize""", (cid,)).fetchall()
    winner = db().execute("SELECT * FROM users WHERE id=?", (r["winner_user"],)).fetchone() if r["winner_user"] else None
    entrants = db().execute("SELECT COUNT(DISTINCT user_id) FROM tickets WHERE comp_id=?", (cid,)).fetchone()[0]
    iws_sum = iw_summary(cid)
    return render_template("admin/comp.html", c=c, orders=orders, iws=iws, winner=winner, entrants=entrants,
                           wname=public_name(winner) if winner else None, iws_sum=iws_sum, max_photos=MAX_PHOTOS,
                           iw_text="\n".join(f"{w['prize']} x {w['total']}" for w in iws_sum),
                           sample_photos=any(x.startswith("/static/prizes/") for x in c["image_list"]))

@app.route("/admin/instant-win/<int:iid>", methods=["POST"])
@admin_required
def admin_iw(iid):
    st = request.form.get("status")
    if st in ("pending", "paid", "delivered", "credited"):
        db().execute("UPDATE instant_wins SET payout_status=? WHERE id=?", (st, iid)); db().commit()
    return redirect(request.referrer or url_for("admin"))

@app.route("/admin/customers")
@admin_required
def admin_customers():
    q = request.args.get("q","").strip().lower()
    sql = """SELECT u.*, (SELECT COUNT(*) FROM tickets t WHERE t.user_id=u.id) tix,
             (SELECT COALESCE(SUM(total-COALESCE(refunded,0)),0) FROM orders o WHERE o.user_id=u.id AND o.status IN ('paid','paid – part refunded','part refunded')) spent
             FROM users u"""
    args = []
    if q:
        sql += " WHERE LOWER(u.email) LIKE ? OR LOWER(u.name) LIKE ? OR LOWER(COALESCE(u.county,'')) LIKE ?"; args = ["%"+q+"%"]*3
    rows = db().execute(sql + " ORDER BY u.id DESC LIMIT 200", args).fetchall()
    return render_template("admin/customers.html", rows=rows, q=q)

@app.route("/admin/customers/<int:uid>", methods=["GET","POST"])
@admin_required
def admin_customer(uid):
    u = db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not u: abort(404)
    if request.method == "POST":
        act = request.form.get("action")
        if act == "verify": db().execute("UPDATE users SET email_verified=1 WHERE id=?", (uid,)); flash("Email marked as verified")
        elif act == "reset":
            tok = secrets.token_urlsafe(24)
            db().execute("UPDATE users SET reset_token=?, reset_expires=? WHERE id=?", (tok, (utcnow()+timedelta(hours=1)).isoformat(), uid))
            db().commit()
            link = url_for("reset", token=tok, _external=True)
            send_email(u["email"], "Reset your DrawDrop password", "reset", link=link, name=u["first_name"] or "there")
            flash("Password reset email sent" if EMAIL_ON else f"Email not connected. Reset link: {link}")
        elif act == "limit":
            v = request.form.get("monthly_limit","").strip()
            db().execute("UPDATE users SET monthly_limit=? WHERE id=?", (float(v) if v else None, uid)); flash("Spend limit updated")
        elif act == "exclude":
            days = int(request.form.get("days", 0))
            until = (utcnow()+timedelta(days=days)).isoformat() if days else None
            db().execute("UPDATE users SET excluded_until=? WHERE id=?", (until, uid))
            flash(f"Account paused until {dd(until)}" if until else "Pause removed")
        db().commit(); return redirect(url_for("admin_customer", uid=uid))
    orders = db().execute("SELECT o.*, c.title FROM orders o JOIN comps c ON c.id=o.comp_id WHERE o.user_id=? ORDER BY o.created DESC", (uid,)).fetchall()
    tickets = db().execute("""SELECT c.id, c.title, c.status, COUNT(t.id) n FROM tickets t JOIN comps c ON c.id=t.comp_id
                              WHERE t.user_id=? GROUP BY c.id, c.title, c.status ORDER BY c.id DESC""", (uid,)).fetchall()
    iws = db().execute("SELECT i.*, c.title FROM instant_wins i JOIN comps c ON c.id=i.comp_id WHERE i.user_id=? ORDER BY i.won_at DESC", (uid,)).fetchall()
    wins = db().execute("SELECT * FROM comps WHERE winner_user=?", (uid,)).fetchall()
    emails = db().execute("SELECT * FROM email_log WHERE to_addr=? ORDER BY id DESC LIMIT 20", (u["email"],)).fetchall()
    return render_template("admin/customer.html", u=u, orders=orders, tickets=tickets, iws=iws, wins=wins, emails=emails,
                           spent=month_spend(uid))

@app.route("/admin/settings", methods=["GET","POST"])
@admin_required
def admin_settings():
    if request.method == "POST":
        f = request.form
        if f.get("action") == "biz":
            for k, _, _ in BIZ_FIELDS: set_setting(k, f.get(k, "").strip())
            set_setting("terms_reviewed", "1" if f.get("terms_reviewed") else "")
            db().commit(); flash("Business details saved. They now appear on the legal pages and in the footer.")
        else:
            to = f.get("to") or current_user()["email"]
            send_email(to, "DrawDrop test email", "notice", name=current_user()["first_name"] or "there", heading="Email is working",
                       body="If you can read this, DrawDrop can send emails.", link=url_for("home", _external=True))
            flash(f"Test email queued to {to}. It appears in the log below within a few seconds." if EMAIL_ON else "RESEND_API_KEY isn't set, so nothing was sent.")
        return redirect(url_for("admin_settings"))
    biz = get_biz()
    ph = ",".join("?" * len(SAMPLE_TITLES))
    samples = db().execute(f"SELECT COUNT(*) FROM comps WHERE id<=? AND title IN ({ph}) AND status IN ('live','paused')",
                           (len(SEED), *SAMPLE_TITLES)).fetchone()[0]
    ai = db().execute("SELECT COUNT(*) FROM comps WHERE status='live' AND images LIKE ?", ("%/static/prizes/%",)).fetchone()[0]
    checks = [
        ("Business details filled in", all(biz.get(k) for k in ("company_name", "address", "contact_email", "postal_address")), "Fill in the form below"),
        ("Licence or authorisation recorded", bool(biz.get("licence")), "Get Irish legal advice on whether DrawDrop needs a licence under the Gambling Regulation Act 2024"),
        ("Legal pages reviewed by a solicitor", biz.get("terms_reviewed") == "1", "Have a solicitor review Terms, Privacy and Free entry, then tick the box below"),
        ("Stripe connected", STRIPE_ON, "Add STRIPE_SECRET_KEY in Render"),
        ("Stripe webhook signing secret set", bool(STRIPE_WEBHOOK_SECRET), "Add STRIPE_WEBHOOK_SECRET in Render"),
        ("Stripe in live mode", STRIPE_SECRET_KEY.startswith("sk_live_"), "Only once the legal side is settled and Stripe has approved the business"),
        ("Email connected", EMAIL_ON, "Add RESEND_API_KEY in Render"),
        ("Sending from your own domain", EMAIL_ON and "resend.dev" not in EMAIL_FROM, "Verify a domain in Resend and set EMAIL_FROM"),
        ("Sample competitions hidden", samples == 0, "Use 'Hide sample competitions' on the Dashboard"),
        ("No live competitions using AI sample photos", ai == 0, "Upload real photos of the actual prizes"),
    ]
    emails = db().execute("SELECT * FROM email_log ORDER BY id DESC LIMIT 50").fetchall()
    return render_template("admin/settings.html", emails=emails, email_on=EMAIL_ON, email_from=EMAIL_FROM,
                           stripe_on=STRIPE_ON, stripe_test=STRIPE_SECRET_KEY.startswith("sk_test_"),
                           webhook=bool(STRIPE_WEBHOOK_SECRET), site_url=SITE_URL or request.url_root,
                           fields=BIZ_FIELDS, b=biz, checks=checks)

@app.route("/admin/feature/<int:cid>", methods=["POST"])
@admin_required
def feature(cid):
    db().execute("UPDATE comps SET featured=CASE WHEN id=? THEN 1 ELSE 0 END", (cid,)); db().commit()
    flash("Featured competition updated"); return redirect(url_for("admin"))

@app.route("/admin/draw/<int:cid>", methods=["POST"])
@admin_required
def draw(cid):
    c = db().execute("SELECT * FROM comps WHERE id=?", (cid,)).fetchone()
    if not c or c["status"] not in ("live", "paused"): flash("This competition can't be drawn"); return redirect(url_for("admin_comp", cid=cid))
    tix = db().execute("SELECT number,user_id FROM tickets WHERE comp_id=? ORDER BY number", (cid,)).fetchall()
    if not tix: flash("No tickets sold, so there's nothing to draw"); return redirect(url_for("admin_comp", cid=cid))
    seed = secrets.token_hex(16)
    win_no = random.Random(seed).choice([t["number"] for t in tix])   # anyone can re-run this from the seed
    win = next(t for t in tix if t["number"] == win_no)
    db().execute("UPDATE comps SET status='drawn',winner_ticket=?,winner_user=?,drawn_at=?,seed=?,winner_published=0,featured=0 WHERE id=?",
                 (win_no, win["user_id"], utcnow().isoformat(), seed, cid))
    db().commit()
    w = db().execute("SELECT * FROM users WHERE id=?", (win["user_id"],)).fetchone()
    # tell every other entrant the result
    for u in entrant_users(cid):
        if u["id"] != win["user_id"]:
            send_email(u["email"], f"The {c['title']} draw result", "notice", name=u["first_name"] or "there",
                       heading=f"Winning ticket: #{win_no}", body=f"The {c['title']} draw has taken place and the winning ticket was #{win_no}. It wasn't one of yours this time, but your entries were in the draw. You can check the result yourself on the Live draw centre.",
                       link=url_for("verify_draw", cid=cid, _external=True))
    flash(f"Winner: ticket #{win_no} ({w['name']}, {w['email']}). Contact them, then send the winner email and publish.")
    return redirect(url_for("admin_comp", cid=cid))

init_db()
if __name__ == "__main__":
    app.run(debug=True)
