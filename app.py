import os, random, secrets, sqlite3
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, flash, g, abort
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-change-me")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "drawdrop.db"))
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@drawdrop.test")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")
GRADS = [("#FF2E88","#7B2FF7"),("#FFB800","#FF4D00"),("#00C2FF","#6A1BFF"),("#00E5A0","#0077FF"),
         ("#FF5F6D","#FFC371"),("#B620E0","#FF2E88"),("#FFD60A","#FF2E88"),("#3A86FF","#00E0FF")]

if PG:
    import psycopg
    IntegrityErrors = (sqlite3.IntegrityError, psycopg.IntegrityError)
else:
    IntegrityErrors = (sqlite3.IntegrityError,)

def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)

# --- small database layer: SQLite on your PC, Postgres on Render ---
class Row(dict):
    def __init__(self, cols, vals):
        super().__init__(zip(cols, vals)); self._v = tuple(vals)
    def __getitem__(self, k):
        return self._v[k] if isinstance(k, int) else super().__getitem__(k)

class Result:
    def __init__(self, cur):
        self.cur = cur
        self.cols = [c[0] for c in cur.description] if cur.description else []
    def fetchone(self):
        r = self.cur.fetchone()
        return Row(self.cols, r) if r is not None else None
    def fetchall(self):
        return [Row(self.cols, r) for r in self.cur.fetchall()]
    def __iter__(self):
        return iter(self.fetchall())

class DB:
    def __init__(self):
        self.conn = psycopg.connect(DATABASE_URL) if PG else sqlite3.connect(DB_PATH)
    def _sql(self, q):
        if PG:
            q = (q.replace("?", "%s")
                  .replace("GROUP_CONCAT(t.number)", "string_agg(t.number::text, ',')")
                  .replace("INTEGER PRIMARY KEY", "SERIAL PRIMARY KEY"))
        return q
    def execute(self, q, params=()):
        cur = self.conn.cursor(); cur.execute(self._sql(q), tuple(params)); return Result(cur)
    def executemany(self, q, seq):
        cur = self.conn.cursor(); cur.executemany(self._sql(q), list(seq))
    def lock_comp(self, cid):
        # stops two buyers getting the same ticket numbers at the same moment
        if PG: self.execute("SELECT id FROM comps WHERE id=? FOR UPDATE", (cid,))
        else: self.conn.execute("BEGIN IMMEDIATE")
    def commit(self): self.conn.commit()
    def rollback(self): self.conn.rollback()
    def close(self): self.conn.close()

def db():
    if "db" not in g:
        g.db = DB()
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
]

def init_db():
    d = DB()
    for st in SCHEMA: d.execute(st)
    d.commit()
    if not d.execute("SELECT 1 FROM users WHERE email=?", (ADMIN_EMAIL,)).fetchone():
        d.execute("INSERT INTO users(email,name,pw,is_admin,created) VALUES(?,?,?,1,?)",
                  (ADMIN_EMAIL, "Admin", generate_password_hash(ADMIN_PASSWORD), utcnow().isoformat()))
    if not d.execute("SELECT 1 FROM comps").fetchone():
        now = utcnow()
        q = ("How many days are in a leap year?", "366", "365", "364")
        seed = [("Range Rover Velar or €60K","cars","CAR",0.99,49000,3*24+5),
                ("€100,000 Cash Instant Spin","cash","€100K",4.99,12000,3*24+11),
                ("iPad + AirPods bundle","tech","iPad",1.49,3500,11),
                ("Dyson V12 vacuum","tech","DYSON",0.99,2000,9),
                ("€2,000 tax-free cash","cash","€2K",0.49,4000,34),
                ("Winter sun cruise for two","trips","CRUISE",2.99,2500,30*24),
                ("BMW for €1 · charity draw","cars","BMW",1.00,20000,26),
                ("€1,000 flight voucher","trips","FLIGHT",0.79,3000,52)]
        for t,c,l,p,m,h in seed:
            d.execute("INSERT INTO comps(title,category,label,price,max_tickets,ends_at,question,answer,wrong1,wrong2) VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (t,c,l,p,m,(now+timedelta(hours=h)).isoformat(),*q))
    if not d.execute("SELECT 1 FROM instant_wins").fetchone():
        demo = {1: [("€500 cash", 5), ("€50 cash", 40), ("Free 10 tickets", 100)],
                2: [("€5,000 cash", 1), ("€1,000 cash", 3), ("€100 cash", 25), ("€20 cash", 150)],
                3: [("AirPods", 2), ("€25 cash", 30)]}
        for cid, prizes in demo.items():
            row = d.execute("SELECT max_tickets FROM comps WHERE id=?", (cid,)).fetchone()
            if row: add_instant_wins(d, cid, row[0], prizes)
    d.commit(); d.close()

def add_instant_wins(d, cid, max_tickets, prizes):
    """prizes = [(prize_name, count), ...]. Hides each prize behind a random unused ticket number."""
    used = {x[0] for x in d.execute("SELECT number FROM instant_wins WHERE comp_id=?", (cid,))}
    pool = [n for n in range(1, max_tickets + 1) if n not in used]
    total = sum(c for _, c in prizes)
    nums = iter(random.SystemRandom().sample(pool, min(total, len(pool))))
    for name, count in prizes:
        for _ in range(count):
            n = next(nums, None)
            if n is None: return
            d.execute("INSERT INTO instant_wins(comp_id,number,prize) VALUES(?,?,?)", (cid, n, name))

def parse_prizes(text):
    """'€10 cash x 50' per line -> [('€10 cash', 50)]"""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line: continue
        if " x " in line.lower():
            i = line.lower().rindex(" x "); name, cnt = line[:i].strip(), line[i+3:].strip()
            out.append((name, max(1, int(cnt))))
        else:
            out.append((line, 1))
    return out

def current_user():
    uid = session.get("uid")
    return db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone() if uid else None

@app.context_processor
def inject():
    u = current_user(); n = 0
    if u: n = db().execute("SELECT COUNT(*) FROM tickets WHERE user_id=?", (u["id"],)).fetchone()[0]
    return dict(user=u, my_count=n, grads=GRADS)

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

def sold(cid):
    return db().execute("SELECT COUNT(*) FROM tickets WHERE comp_id=?", (cid,)).fetchone()[0]

def decorate(c):
    c = dict(c); c["sold"] = sold(c["id"]); c["left"] = c["max_tickets"] - c["sold"]
    c["pct"] = round(c["sold"] / c["max_tickets"] * 100) if c["max_tickets"] else 0
    end = datetime.fromisoformat(c["ends_at"]); ms = (end - utcnow()).total_seconds()
    c["ends_ms"] = int(end.timestamp() * 1000)
    if c["status"] == "drawn": c["when"] = "Drawn"
    elif c["left"] <= 0: c["when"] = "Sold out"
    elif ms <= 0: c["when"] = "Closed"
    elif ms < 86400: c["when"] = "Draw tonight"
    else: c["when"] = f"Draw in {int(ms//86400)}d {int(ms%86400//3600)}h"
    c["open"] = c["status"] == "live" and c["left"] > 0 and ms > 0
    iw = db().execute("SELECT COUNT(*), SUM(CASE WHEN user_id IS NULL THEN 1 ELSE 0 END) FROM instant_wins WHERE comp_id=?", (c["id"],)).fetchone()
    c["iw_total"], c["iw_left"] = iw[0], (iw[1] or 0)
    return c

@app.route("/")
def home():
    f = request.args.get("f", "all")
    rows = db().execute("SELECT * FROM comps WHERE status!='archived' ORDER BY ends_at").fetchall()
    comps = [decorate(r) for r in rows]
    live = [c for c in comps if c["open"]]
    featured = max(live, key=lambda c: c["max_tickets"]*c["price"]) if live else None
    shown = [c for c in comps if c["status"] != "drawn" and (f == "all" or c["category"] == f)]
    winners = db().execute("""SELECT c.title,c.winner_ticket,c.drawn_at,u.name FROM comps c JOIN users u ON u.id=c.winner_user
                              WHERE c.status='drawn' ORDER BY c.drawn_at DESC LIMIT 6""").fetchall()
    iw_feed = db().execute("""SELECT i.prize,u.name,c.title FROM instant_wins i JOIN users u ON u.id=i.user_id
        JOIN comps c ON c.id=i.comp_id ORDER BY i.won_at DESC LIMIT 12""").fetchall()
    return render_template("home.html", comps=shown, featured=featured, f=f, winners=winners, iw_feed=iw_feed)

@app.route("/comp/<int:cid>", methods=["GET","POST"])
def comp(cid):
    r = db().execute("SELECT * FROM comps WHERE id=?", (cid,)).fetchone()
    if not r: abort(404)
    c = decorate(r)
    if request.method == "POST":
        u = current_user()
        if not u: return redirect(url_for("login", next=request.path))
        if not c["open"]: flash("This competition is closed"); return redirect(request.path)
        if request.form.get("answer") != c["answer"]:
            flash("Wrong answer, so no tickets were added. Try again."); return redirect(request.path)
        try: qty = max(1, min(100, int(request.form.get("qty", 1))))
        except ValueError: qty = 1
        mine = db().execute("SELECT COUNT(*) FROM tickets WHERE comp_id=? AND user_id=?", (cid,u["id"])).fetchone()[0]
        qty = min(qty, c["max_per_user"] - mine)
        if qty <= 0: flash("You've reached the ticket limit for this draw"); return redirect(request.path)
        d = db()
        d.lock_comp(cid)
        taken = {x[0] for x in d.execute("SELECT number FROM tickets WHERE comp_id=?", (cid,))}
        free = [n for n in range(1, c["max_tickets"]+1) if n not in taken]
        nums = random.sample(free, min(qty, len(free)))
        now = utcnow().isoformat()
        d.executemany("INSERT INTO tickets(comp_id,user_id,number,bought) VALUES(?,?,?,?)", [(cid,u["id"],n,now) for n in nums])
        wins = []
        if nums:
            q = ",".join("?" * len(nums))
            for w in d.execute(f"SELECT id,number,prize FROM instant_wins WHERE comp_id=? AND user_id IS NULL AND number IN ({q})", (cid, *nums)).fetchall():
                d.execute("UPDATE instant_wins SET user_id=?, won_at=? WHERE id=?", (u["id"], now, w["id"]))
                wins.append({"number": w["number"], "prize": w["prize"]})
        d.commit()
        session["last_spin"] = {"comp": c["title"], "nums": sorted(nums), "wins": wins, "has_iw": c["iw_total"] > 0}
        return redirect(url_for("spin"))
    opts = [c["answer"], c["wrong1"], c["wrong2"]]; random.shuffle(opts)
    return render_template("comp.html", c=c, opts=opts)

@app.route("/spin")
@login_required
def spin():
    data = session.pop("last_spin", None)
    if not data: return redirect(url_for("my_tickets"))
    if not data["has_iw"]:
        flash(f"{len(data['nums'])} tickets added to {data['comp']}"); return redirect(url_for("my_tickets"))
    return render_template("spin.html", d=data)

@app.route("/register", methods=["GET","POST"])
def register():
    if request.method == "POST":
        e = request.form["email"].strip().lower(); n = request.form["name"].strip(); p = request.form["password"]
        if not request.form.get("age"): flash("You must be 18 or over"); return redirect(request.path)
        if len(p) < 6: flash("Password must be at least 6 characters"); return redirect(request.path)
        try:
            db().execute("INSERT INTO users(email,name,pw,created) VALUES(?,?,?,?)",
                               (e, n, generate_password_hash(p), utcnow().isoformat()))
            db().commit()
        except IntegrityErrors:
            db().rollback(); flash("That email is already registered"); return redirect(request.path)
        session["uid"] = db().execute("SELECT id FROM users WHERE email=?", (e,)).fetchone()[0]; flash(f"Welcome, {n}!"); return redirect(url_for("home"))
    return render_template("auth.html", mode="register")

@app.route("/login", methods=["GET","POST"])
def login():
    if request.method == "POST":
        u = db().execute("SELECT * FROM users WHERE email=?", (request.form["email"].strip().lower(),)).fetchone()
        if u and check_password_hash(u["pw"], request.form["password"]):
            session["uid"] = u["id"]; nxt = request.args.get("next")
            return redirect(nxt if nxt and nxt.startswith("/") else url_for("home"))
        flash("Wrong email or password")
    return render_template("auth.html", mode="login")

@app.route("/logout")
def logout():
    session.clear(); return redirect(url_for("home"))

@app.route("/my-tickets")
@login_required
def my_tickets():
    rows = db().execute("""SELECT c.id,c.title,c.status,c.winner_ticket,c.winner_user,c.ends_at,COUNT(t.id) n,GROUP_CONCAT(t.number) nums
        FROM tickets t JOIN comps c ON c.id=t.comp_id WHERE t.user_id=? GROUP BY c.id,c.title,c.status,c.winner_ticket,c.winner_user,c.ends_at ORDER BY c.ends_at""", (current_user()["id"],)).fetchall()
    iws = db().execute("""SELECT i.number,i.prize,i.won_at,c.title FROM instant_wins i JOIN comps c ON c.id=i.comp_id
        WHERE i.user_id=? ORDER BY i.won_at DESC""", (current_user()["id"],)).fetchall()
    return render_template("my_tickets.html", rows=rows, iws=iws)

@app.route("/admin", methods=["GET","POST"])
@admin_required
def admin():
    if request.method == "POST":
        f = request.form
        ends = datetime.fromisoformat(f["ends_at"])
        db().execute("INSERT INTO comps(title,category,label,price,max_tickets,max_per_user,ends_at,question,answer,wrong1,wrong2) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (f["title"],f["category"],f["label"][:8].upper(),float(f["price"]),int(f["max_tickets"]),int(f["max_per_user"]),
             ends.isoformat(),f["question"],f["answer"],f["wrong1"],f["wrong2"]))
        cid = db().execute("SELECT MAX(id) FROM comps").fetchone()[0]
        try: prizes = parse_prizes(f.get("instant_wins", ""))
        except ValueError: prizes = []; flash("Couldn't read the instant win list, so none were added")
        if prizes: add_instant_wins(db(), cid, int(f["max_tickets"]), prizes)
        db().commit(); flash("Competition created"); return redirect(url_for("admin"))
    comps = [decorate(r) for r in db().execute("SELECT * FROM comps ORDER BY ends_at").fetchall()]
    users = db().execute("SELECT COUNT(*) FROM users").fetchone()[0]
    revenue = db().execute("SELECT COALESCE(SUM(c.price),0) FROM tickets t JOIN comps c ON c.id=t.comp_id").fetchone()[0]
    iw_recent = db().execute("""SELECT i.number,i.prize,i.won_at,c.title,u.name FROM instant_wins i JOIN comps c ON c.id=i.comp_id
        JOIN users u ON u.id=i.user_id ORDER BY i.won_at DESC LIMIT 20""").fetchall()
    return render_template("admin.html", comps=comps, users=users, revenue=revenue, iw_recent=iw_recent)

@app.route("/admin/draw/<int:cid>", methods=["POST"])
@admin_required
def draw(cid):
    c = db().execute("SELECT * FROM comps WHERE id=?", (cid,)).fetchone()
    if not c or c["status"] == "drawn": abort(400)
    tix = db().execute("SELECT number,user_id FROM tickets WHERE comp_id=? ORDER BY number", (cid,)).fetchall()
    if not tix: flash("No tickets sold, so there's nothing to draw"); return redirect(url_for("admin"))
    seed = secrets.token_hex(16)
    win = random.Random(seed).choice(tix)   # seed is stored so the draw can be re-checked later
    db().execute("UPDATE comps SET status='drawn',winner_ticket=?,winner_user=?,drawn_at=?,seed=? WHERE id=?",
                 (win["number"], win["user_id"], utcnow().isoformat(), seed, cid))
    db().commit()
    name = db().execute("SELECT name FROM users WHERE id=?", (win["user_id"],)).fetchone()["name"]
    flash(f"Winner of {c['title']}: ticket #{win['number']} ({name})"); return redirect(url_for("admin"))

init_db()
if __name__ == "__main__":
    app.run(debug=True)
