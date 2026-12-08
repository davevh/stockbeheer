"""Stockbeheer - lokaal programma (prototype).

Start met:  python app.py   (of dubbelklik op start.bat)
Het programma opent zelf je browser op http://127.0.0.1:8765
Alle gegevens staan in data/stock.db op deze pc. Niets gaat naar internet,
behalve als je zelf de onFact-koppeling gebruikt.
Werkt met standaard Python 3.10+ zonder extra pakketten.
"""
import csv, hashlib, io, json, os, shutil, subprocess, sys, socket, sqlite3, threading, zipfile, time, urllib.error, urllib.parse, urllib.request, webbrowser, atexit
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.6.1"
# Waar het programma naar updates kijkt (GitHub). Leeg = geen automatische updates.
UPDATE_MANIFEST = os.environ.get("UPDATE_MANIFEST", "https://raw.githubusercontent.com/davevh/stockbeheer/main/update.json")
UPDATE_FILES = ("app.py", "start.bat", "static/index.html")  # alleen deze bestanden mag een update vervangen
FROZEN = getattr(sys, "frozen", False)  # True als verpakt als .app / .exe
BASE = os.path.dirname(os.path.abspath(__file__))
RES = getattr(sys, "_MEIPASS", BASE)    # waar index.html zit
# Als losse app staan de gegevens in Documenten/Stockbeheer, zodat ze een update overleven.
HOME = os.path.join(os.path.expanduser("~"), "Documents", "Stockbeheer") if FROZEN else BASE
DATA = os.path.join(HOME, "data")
DB_PATH = os.path.join(DATA, "stock.db")
SEED = os.path.join(RES, "seed", "stock.db")
PORT = 8765
LOCK = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, sort INTEGER DEFAULT 0, onfact_id INTEGER);
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES groups(id),
  name TEXT NOT NULL, color TEXT DEFAULT '', code TEXT DEFAULT '',
  purchase_price REAL DEFAULT 0, min_stock REAL DEFAULT 0, min_active INTEGER DEFAULT 0,
  note TEXT DEFAULT '', sort INTEGER DEFAULT 0, active INTEGER DEFAULT 1, onfact_id INTEGER);
CREATE TABLE IF NOT EXISTS movements(
  id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL REFERENCES products(id),
  date TEXT NOT NULL, qty REAL NOT NULL, kind TEXT NOT NULL, note TEXT DEFAULT '',
  created TEXT DEFAULT (datetime('now','localtime')));
CREATE INDEX IF NOT EXISTS mv_prod ON movements(product_id, date);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""


# ---------------------------------------------------------------- database
def connect(path=DB_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db = sqlite3.connect(path, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    cols = [r[1] for r in db.execute("PRAGMA table_info(products)")]
    if "ean" not in cols:  # oudere databases bijwerken
        db.execute("ALTER TABLE products ADD COLUMN ean TEXT DEFAULT ''")
    if "sale_price" not in cols:
        db.execute("ALTER TABLE products ADD COLUMN sale_price REAL")
    db.commit()
    return db


def ensure_group(db, name):
    r = db.execute("SELECT id FROM groups WHERE name=?", (name,)).fetchone()
    if r:
        return r["id"]
    s = db.execute("SELECT COALESCE(MAX(sort),0)+1 FROM groups").fetchone()[0]
    return db.execute("INSERT INTO groups(name,sort) VALUES(?,?)", (name, s)).lastrowid


def get_setting(db, key, default=""):
    r = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def rows(cur):
    return [dict(r) for r in cur.fetchall()]


STOCK_SQL = """
SELECT p.*, g.name AS group_name,
       COALESCE((SELECT SUM(qty) FROM movements m WHERE m.product_id=p.id),0) AS stock
FROM products p JOIN groups g ON g.id=p.group_id WHERE p.active=1
"""


def products(db, group_id=None, q="", instock=False, low=False):
    sql, args = STOCK_SQL, []
    if group_id:
        sql += " AND p.group_id=?"; args.append(group_id)
    if q:
        sql += " AND (p.name LIKE ? OR p.color LIKE ? OR p.code LIKE ? OR p.note LIKE ? OR p.ean LIKE ?)"
        args += [f"%{q}%"] * 5
    sql = f"SELECT * FROM ({sql}) WHERE 1=1"
    if instock:
        sql += " AND stock<>0"
    if low:
        sql += " AND min_active=1 AND stock<=min_stock"
    sql += " ORDER BY group_name, sort, name, color"
    return rows(db.execute(sql, args))


def groups(db):
    return rows(db.execute(f"""
      SELECT g.id, g.name, g.onfact_id,
        (SELECT COUNT(*) FROM products p WHERE p.group_id=g.id AND p.active=1) AS n,
        COALESCE((SELECT SUM(CASE WHEN s.stock<>0 THEN 1 ELSE 0 END) FROM ({STOCK_SQL}) s WHERE s.group_id=g.id),0) AS n_stock,
        COALESCE((SELECT SUM(s.stock*s.purchase_price) FROM ({STOCK_SQL}) s WHERE s.group_id=g.id),0) AS value,
        COALESCE((SELECT COUNT(*) FROM ({STOCK_SQL}) s WHERE s.group_id=g.id AND s.min_active=1 AND s.stock<=s.min_stock),0) AS n_low
      FROM groups g ORDER BY g.sort, g.name"""))


def quarter_overview(db, group_id, year):
    y = int(year)
    out = []
    for p in products(db, group_id):
        mv = rows(db.execute("SELECT date, qty, kind FROM movements WHERE product_id=?", (p["id"],)))
        begin = sum(m["qty"] for m in mv if m["date"] < f"{y}-01-01")
        r = {"id": p["id"], "name": p["name"], "color": p["color"], "price": p["purchase_price"], "begin": begin}
        run = begin
        corr = 0
        for q in range(1, 5):
            lo, hi = f"{y}-{(q-1)*3+1:02d}-01", (f"{y}-{q*3+1:02d}-01" if q < 4 else f"{y+1}-01-01")
            inside = [m for m in mv if lo <= m["date"] < hi]
            qin = sum(m["qty"] for m in inside if m["kind"] == "in")
            qout = -sum(m["qty"] for m in inside if m["kind"] == "out")
            qc = sum(m["qty"] for m in inside if m["kind"] not in ("in", "out"))
            run += qin - qout + qc
            corr += qc
            r[f"in{q}"], r[f"out{q}"], r[f"rest{q}"] = qin, qout, run
        r["corr"], r["end"], r["value"] = corr, run, run * (p["purchase_price"] or 0)
        out.append(r)
    return out


# ---------------------------------------------------------------- back-ups
def backup_dir(db):
    d = get_setting(db, "backup_dir") or os.path.join(HOME, "backups")
    os.makedirs(d, exist_ok=True)
    return d


def make_backup(db, reason="auto"):
    d = backup_dir(db)
    name = f"stock_{datetime.now():%Y-%m-%d_%H%M%S}_{reason}.db"
    target = os.path.join(d, name)
    with LOCK:
        dst = sqlite3.connect(target)
        db.backup(dst)  # veilige kopie, ook terwijl het programma draait
        ok = dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        dst.close()
    if not ok:
        os.remove(target)
        raise RuntimeError("Back-up is beschadigd en werd verwijderd")
    db.execute("INSERT OR REPLACE INTO settings VALUES('last_backup',?)", (datetime.now().isoformat(timespec="seconds"),))
    db.commit()
    prune_backups(d)
    return name


def prune_backups(d):
    """Bewaar de laatste 30 back-ups plus de eerste van elke maand."""
    files = sorted(f for f in os.listdir(d) if f.startswith("stock_") and f.endswith(".db"))
    keep = set(files[-30:])
    seen = set()
    for f in files:
        month = f[6:13]
        if month not in seen:
            seen.add(month); keep.add(f)
    for f in files:
        if f not in keep:
            os.remove(os.path.join(d, f))


def list_backups(db):
    d = backup_dir(db)
    return [{"name": f, "size": os.path.getsize(os.path.join(d, f))}
            for f in sorted(os.listdir(d), reverse=True) if f.startswith("stock_") and f.endswith(".db")]


def restore_backup(db, name):
    d = backup_dir(db)
    src_path = os.path.join(d, os.path.basename(name))
    if not os.path.exists(src_path):
        raise RuntimeError("Back-up niet gevonden")
    make_backup(db, "voor-herstel")  # eerst huidige toestand bewaren
    src = sqlite3.connect(src_path)
    with LOCK:
        src.backup(db)
    src.close()


# ---------------------------------------------------------------- onFact
ONFACT_URL = os.environ.get("ONFACT_URL", "https://api5.onfact.be/v1/")
PREVIEWS = {}


def onfact_get(db, path, params=None, timeout=90, tries=3):
    with LOCK:
        key, company = get_setting(db, "onfact_key"), get_setting(db, "onfact_company")
    if not key or not company:
        raise RuntimeError("Vul eerst de API-sleutel en Company UUID in bij Back-up & instellingen")
    url = ONFACT_URL + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"X-SESSION-KEY": key, "X-COMPANY-UUID": company, "Accept": "application/json"})
    for attempt in range(tries):
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode())
            print(f"onFact {path} {params or ''}: {time.time() - t0:.1f}s")
            return data
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < tries - 1:
                time.sleep(20)  # limiet van onFact: even wachten en opnieuw
                continue
            if e.code in (401, 403):
                raise RuntimeError("onFact weigert de toegang: controleer de API-sleutel en de Company UUID")
            if e.code == 429:
                raise RuntimeError("Te veel aanvragen naar onFact, probeer binnen een minuut opnieuw")
            if e.code >= 500 and attempt < tries - 1:
                time.sleep(5)
                continue
            raise RuntimeError(f"onFact gaf foutcode {e.code} voor {path}")
        except (TimeoutError, socket.timeout) as e:
            print(f"onFact {path}: time-out na {time.time() - t0:.0f}s (poging {attempt + 1})")
            if attempt < tries - 1:
                time.sleep(3)
                continue
            raise RuntimeError(f"onFact antwoordt niet op tijd ({path}). Probeer het later nog eens.")
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)) and attempt < tries - 1:
                time.sleep(3)
                continue
            raise RuntimeError("Geen verbinding met onFact: controleer de internetverbinding")


def onfact_all(db, path, params=None, progress=None, label=""):
    """Haalt alle pagina's op (onFact geeft er max. 100 per keer)."""
    items, offset = [], 0
    while True:
        data = onfact_get(db, path, dict(params or {}, limit=100, offset=offset))
        batch = data.get("items") or []
        items += batch
        offset += len(batch)
        total = int(data.get("count") or 0)
        if progress:
            progress(f"{label}{offset} van {total} opgehaald")
        if not batch or offset >= total:
            return items
        time.sleep(0.35)  # ruim onder de limiet van 180 per minuut


# achtergrondtaken, zodat het scherm niet blijft wachten op onFact
JOBS = {}


def start_job(fn, *args):
    jid = os.urandom(6).hex()
    job = {"status": "bezig", "progress": "Bezig…", "result": None, "error": None}
    JOBS.clear()
    JOBS[jid] = job

    def prog(t):
        job["progress"] = t

    def run():
        try:
            job["result"] = fn(*args, progress=prog)
            job["status"] = "klaar"
        except Exception as e:
            job["error"] = str(e) or e.__class__.__name__
            job["status"] = "fout"
            print("Taak mislukt:", job["error"])
    threading.Thread(target=run, daemon=True).start()
    return {"job": jid}


def of_text(v):
    if isinstance(v, dict):
        v = v.get("_") or next((x for x in v.values() if x), "")
    return str(v or "").strip()


def of_num(v):
    if isinstance(v, dict):
        v = v.get("_")
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def tokens(s):
    return set("".join(c if c.isalnum() else " " for c in str(s).lower()).split())


def norm(s):
    return " ".join(sorted(tokens(s)))


def onfact_test(db):
    data = onfact_get(db, "product-groups.json", {"limit": 100})
    return {"groups": [{"id": g.get("id"), "name": g.get("name")} for g in data.get("items", [])], "count": data.get("count")}


def onfact_groups(db, progress=lambda t: None):
    progress("Productgroepen ophalen uit onFact…")
    gl = [g for g in onfact_all(db, "product-groups.json") if not g.get("deleted")]
    with LOCK:
        local = groups(db)
    out, counting = [], True
    for i, g in enumerate(gl):
        cnt = None
        if counting:
            progress(f"Artikels tellen per groep ({i + 1} van {len(gl)}): {g.get('name', '')}")
            try:
                cnt = onfact_get(db, "products.json", {"limit": 1, "q": f"productgroup_id:{g['id']}"}, timeout=10, tries=1).get("count")
            except RuntimeError as e:
                if "weigert" in str(e):
                    raise
                counting = False  # onFact is traag met tellen: sla het voor de rest over
            time.sleep(0.35)
        sug = next((l for l in local if l["onfact_id"] == g["id"]), None) or \
              next((l for l in local if norm(l["name"]) == norm(g.get("name", ""))), None)
        out.append({"id": g["id"], "name": g.get("name", ""), "count": cnt,
                    "local_id": sug["id"] if sug else None, "local_n": sug["n"] if sug else 0})
    return out


def onfact_preview(db, selections, opts, progress=lambda t: None):
    fetched = {}
    for n, sel in enumerate(selections):
        gid = int(sel["onfact_id"])
        fetched[gid] = onfact_all(db, "products.json", {"q": f"productgroup_id:{gid}"}, progress=progress,
                                  label=f"Groep {n + 1} van {len(selections)} ({sel['name']}): ")
    progress("Artikels vergelijken…")
    with LOCK:
        return _onfact_plan(db, selections, opts, fetched)


def _onfact_plan(db, selections, opts, fetched):
    allp = rows(db.execute("SELECT * FROM products WHERE active=1"))
    by_ofid = {p["onfact_id"]: p for p in allp if p["onfact_id"]}
    eans = {p["ean"] for p in allp if p.get("ean")}
    plan = {"opts": opts, "groups": []}
    for sel in selections:
        gid, lid = int(sel["onfact_id"]), sel.get("local_id")
        items = [i for i in fetched[gid] if not i.get("deleted") and int(i.get("productgroup_id") or gid) == gid]
        local = [p for p in allp if lid and p["group_id"] == int(lid)]
        only_link = bool(opts.get("only_link_existing")) and any(not p["onfact_id"] for p in local)
        # naam-kandidaten: lokaal (maat + kleur) moet volledig in de onFact-naam zitten, en alleen 1-op-1
        free = [p for p in local if not p["onfact_id"]]
        cand_of = {}
        for it in items:
            t = tokens(of_text(it.get("name")))
            cand_of[it["id"]] = [p["id"] for p in free if tokens(p["name"] + " " + p["color"]) and tokens(p["name"] + " " + p["color"]) <= t]
        hits_local = {}
        for oid, c in cand_of.items():
            for pid in c:
                hits_local.setdefault(pid, []).append(oid)
        lp = {p["id"]: p for p in local}
        ops, used = [], set()
        for it in items:
            name, number, ean = of_text(it.get("name")), str(it.get("number") or "").strip(), str(it.get("ean") or "").strip()
            pp, sp = of_num(it.get("purchase_price")), of_num(it.get("price"))
            match, how = by_ofid.get(it["id"]), "al gekoppeld"
            if not match and ean:
                match, how = next((p for p in local if p.get("ean") == ean and p["id"] not in used), None), "barcode"
            if not match and number:
                match, how = next((p for p in local if p["code"] == number and not p["onfact_id"] and p["id"] not in used), None), "code"
            if not match:
                c = [x for x in cand_of[it["id"]] if x not in used]
                if len(c) == 1 and hits_local.get(c[0]) == [it["id"]]:
                    match, how = lp[c[0]], "naam"
                elif c:
                    ops.append({"op": "twijfel", "of_id": it["id"], "name": name, "number": number,
                                "candidates": [f"{lp[x]['name']} {lp[x]['color']}".strip() for x in c]})
                    continue
            base = {"of_id": it["id"], "name": name, "number": number, "ean": ean, "pp": pp, "sp": sp,
                    "track": bool(it.get("track_stock")), "stock": of_num(it.get("actual_stock")), "warn": of_num(it.get("stock_warning"))}
            if match:
                used.add(match["id"])
                ch = {"onfact_id": it["id"], "sale_price": sp}
                if number and not match["code"]:
                    ch["code"] = number
                if ean and not match.get("ean") and ean not in eans:
                    ch["ean"] = ean
                if opts.get("update_prices") and pp > 0 and abs(pp - (match["purchase_price"] or 0)) > 0.004:
                    ch["purchase_price"] = pp
                ops.append(dict(base, op="koppel", how=how, pid=match["id"], local=f"{match['name']} {match['color']}".strip(),
                                old_pp=match["purchase_price"], changes=ch))
            elif only_link:
                ops.append(dict(base, op="overgeslagen"))
            else:
                ops.append(dict(base, op="nieuw"))
        only_local = [f"{p['name']} {p['color']}".strip() for p in local if p["id"] not in used and not p["onfact_id"]]
        plan["groups"].append({"onfact_id": gid, "name": sel["name"], "local_id": lid, "ops": ops, "only_local": only_local})
    token = os.urandom(8).hex()
    PREVIEWS.clear()
    PREVIEWS[token] = plan
    return {"token": token, "groups": plan["groups"]}


def onfact_apply(db, token):
    plan = PREVIEWS.pop(token, None)
    if not plan:
        raise RuntimeError("Dit voorbeeld is verlopen. Klik opnieuw op 'Voorbeeld bekijken'.")
    make_backup(db, "voor-import")
    opts = plan["opts"]
    eans = {r[0] for r in db.execute("SELECT ean FROM products WHERE active=1 AND ean<>''")}
    res = {"nieuw": 0, "gekoppeld": 0, "groepen": 0}
    for g in plan["groups"]:
        if g["local_id"]:
            lid = int(g["local_id"])
        else:
            lid = ensure_group(db, g["name"])
            res["groepen"] += 1
        db.execute("UPDATE groups SET onfact_id=? WHERE id=?", (g["onfact_id"], lid))
        for o in g["ops"]:
            if o["op"] == "koppel":
                ch = o["changes"]
                db.execute(f"UPDATE products SET {', '.join(k + '=?' for k in ch)} WHERE id=?", list(ch.values()) + [o["pid"]])
                res["gekoppeld"] += 1
            elif o["op"] == "nieuw":
                ean = o["ean"] if o["ean"] and o["ean"] not in eans else ""
                eans.add(ean)
                warn = o["track"] and o["warn"] > 0
                pid = db.execute("""INSERT INTO products(group_id,name,color,code,ean,purchase_price,sale_price,min_stock,min_active,onfact_id,sort)
                                    VALUES(?,?,?,?,?,?,?,?,?,?,9999)""",
                                 (lid, o["name"], "", o["number"], ean, o["pp"], o["sp"], o["warn"] if warn else 0, 1 if warn else 0, o["of_id"])).lastrowid
                if opts.get("take_stock") and o["track"] and o["stock"]:
                    db.execute("INSERT INTO movements(product_id,date,qty,kind,note) VALUES(?,?,?,?,?)",
                               (pid, date.today().isoformat(), o["stock"], "correctie", "Startstock uit onFact"))
                res["nieuw"] += 1
    db.commit()
    return res


# ---------------------------------------------------------------- export
def fmt(v):
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else f"{v:.2f}".replace(".", ",")
    return v


def to_csv(header, data):
    buf = io.StringIO()
    buf.write("﻿")  # zodat Excel de accenten goed toont
    w = csv.writer(buf, delimiter=";")
    w.writerow(header)
    for r in data:
        w.writerow([fmt(v) for v in r])
    return buf.getvalue().encode("utf-8")


# ---------------------------------------------------------------- dashboard
def quarter_of(d):
    return d.year, (d.month - 1) // 3 + 1


def dashboard(db, group_id=None):
    today = date.today()
    prods = products(db, group_id)
    pid_ok = {p["id"] for p in prods}
    price = {p["id"]: p["purchase_price"] or 0 for p in prods}
    mv = [m for m in rows(db.execute("SELECT product_id, date, qty, kind FROM movements ORDER BY date"))
          if m["product_id"] in pid_ok]
    # laatste 8 kwartalen
    y, q = quarter_of(today)
    quarters = []
    for _ in range(8):
        quarters.insert(0, (y, q))
        y, q = (y, q - 1) if q > 1 else (y - 1, 4)
    def qstart(y, q): return f"{y}-{(q-1)*3+1:02d}-01"
    def qend(y, q): return f"{y}-{q*3+1:02d}-01" if q < 4 else f"{y+1}-01-01"
    flow, trend = [], []
    for (y, q) in quarters:
        lo, hi = qstart(y, q), qend(y, q)
        inside = [m for m in mv if lo <= m["date"] < hi]
        flow.append({"label": f"K{q} {y}", "in": sum(m["qty"] for m in inside if m["kind"] == "in"),
                     "out": -sum(m["qty"] for m in inside if m["kind"] == "out")})
        stock = {}
        for m in mv:
            if m["date"] < hi:
                stock[m["product_id"]] = stock.get(m["product_id"], 0) + m["qty"]
        trend.append({"label": f"K{q} {y}", "value": round(sum(v * price[k] for k, v in stock.items()), 2)})
    first_mv = mv[0]["date"] if mv else None
    # top 10 uitgaand laatste 12 maanden
    since = f"{today.year - 1}-{today.month:02d}-{today.day:02d}"
    outs = {}
    for m in mv:
        if m["kind"] == "out" and m["date"] >= since:
            outs[m["product_id"]] = outs.get(m["product_id"], 0) - m["qty"]
    byid = {p["id"]: p for p in prods}
    top = sorted(outs.items(), key=lambda kv: -kv[1])[:10]
    top = [{"name": f"{byid[k]['name']} {byid[k]['color']}".strip(), "group": byid[k]["group_name"], "qty": v} for k, v in top]
    # slapende stock: op stock, geen uitgaande beweging in 180 dagen
    last_out = {}
    for m in mv:
        if m["kind"] == "out":
            last_out[m["product_id"]] = m["date"]
    cutoff = date.fromordinal(today.toordinal() - 180).isoformat()
    sleep = [p for p in prods if p["stock"] > 0 and last_out.get(p["id"], "") < cutoff]
    sleep.sort(key=lambda p: -p["stock"] * (p["purchase_price"] or 0))
    sleeping = [{"name": f"{p['name']} {p['color']}".strip(), "group": p["group_name"], "stock": p["stock"],
                 "value": round(p["stock"] * (p["purchase_price"] or 0), 2), "last_out": last_out.get(p["id"])} for p in sleep[:10]]
    gl = [g for g in groups(db) if not group_id or g["id"] == int(group_id)]
    cy, cq = quarter_of(today)
    cur = next(f for f in flow if f["label"] == f"K{cq} {cy}")
    return {
        "kpi": {"value": round(sum(p["stock"] * (p["purchase_price"] or 0) for p in prods), 2),
                "in_stock": sum(1 for p in prods if p["stock"] > 0), "articles": len(prods),
                "low": sum(1 for p in prods if p["min_active"] and p["stock"] <= p["min_stock"]),
                "q_label": cur["label"], "q_in": cur["in"], "q_out": cur["out"],
                "sleep_value": round(sum(p["stock"] * (p["purchase_price"] or 0) for p in sleep), 2), "sleep_n": len(sleep)},
        "by_group": sorted([{"name": g["name"], "value": round(g["value"], 2)} for g in gl], key=lambda g: -g["value"]),
        "flow": flow, "trend": trend, "first": first_mv, "top_out": top, "sleeping": sleeping,
    }


# ---------------------------------------------------------------- updates
def vtuple(v):
    return tuple(int(x) for x in str(v).lstrip("v").split(".") if x.isdigit())


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": f"Stockbeheer/{VERSION}", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def check_update():
    if FROZEN or not UPDATE_MANIFEST or "GITHUB_GEBRUIKER" in UPDATE_MANIFEST:
        return {"current": VERSION, "available": False, "disabled": True}
    try:
        m = json.loads(http_get(UPDATE_MANIFEST + "?t=" + str(int(time.time())), timeout=10))
    except Exception:
        return {"current": VERSION, "available": False, "error": "Kon niet controleren op updates (geen internet?)"}
    return {"current": VERSION, "latest": m.get("version"), "notes": m.get("notes", ""),
            "available": vtuple(m.get("version", "0")) > vtuple(VERSION)}


def install_update(db):
    m = json.loads(http_get(UPDATE_MANIFEST + "?t=" + str(int(time.time())), timeout=10))
    if vtuple(m["version"]) <= vtuple(VERSION):
        raise RuntimeError("Je hebt al de nieuwste versie")
    data = http_get(m["url"], timeout=60)
    if hashlib.sha256(data).hexdigest() != m["sha256"].lower():
        raise RuntimeError("De gedownloade update is niet volledig of beschadigd. Er is niets gewijzigd.")
    z = zipfile.ZipFile(io.BytesIO(data))
    files = {n: z.read(n) for n in z.namelist() if n in UPDATE_FILES}
    if "app.py" not in files or "static/index.html" not in files:
        raise RuntimeError("De update is onvolledig. Er is niets gewijzigd.")
    compile(files["app.py"], "app.py", "exec")  # mag geen fouten bevatten
    make_backup(db, "voor-update")
    prev = os.path.join(BASE, "vorige_versie")
    for n in UPDATE_FILES:  # huidige versie bewaren om terug te kunnen
        src = os.path.join(BASE, n)
        if os.path.exists(src):
            os.makedirs(os.path.dirname(os.path.join(prev, n)), exist_ok=True)
            shutil.copy2(src, os.path.join(prev, n))
    for n, content in files.items():
        tmp = os.path.join(BASE, n + ".nieuw")
        with open(tmp, "wb") as f:
            f.write(content)
        os.replace(tmp, os.path.join(BASE, n))
    return {"version": m["version"]}


def rollback_update():
    prev = os.path.join(BASE, "vorige_versie")
    if not os.path.exists(os.path.join(prev, "app.py")):
        raise RuntimeError("Er is geen vorige versie bewaard")
    for n in UPDATE_FILES:
        if os.path.exists(os.path.join(prev, n)):
            shutil.copy2(os.path.join(prev, n), os.path.join(BASE, n))


RESTARTING = False


def restart(server):
    """Sluit deze versie af en start de nieuwe in een eigen venster."""
    global RESTARTING
    RESTARTING = True

    def go():
        time.sleep(0.5)
        server.shutdown()
        server.server_close()
        env = dict(os.environ, NO_BROWSER="1")
        if os.name == "nt":  # Windows: nieuwe versie in een eigen venster
            subprocess.Popen([sys.executable, os.path.join(BASE, "app.py")], cwd=BASE, env=env,
                             creationflags=subprocess.CREATE_NEW_CONSOLE)
        else:  # Mac/Linux: los van het Terminal-venster, anders sluit macOS ze mee af
            log = open(os.path.join(HOME, "stockbeheer.log"), "a")
            subprocess.Popen([sys.executable, os.path.join(BASE, "app.py")], cwd=BASE, env=env,
                             start_new_session=True, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        os._exit(0)
    threading.Thread(target=go, daemon=True).start()


# ---------------------------------------------------------------- web
class Handler(BaseHTTPRequestHandler):
    db = None

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json", extra=None):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_DELETE(self):
        self.route("DELETE")

    def route(self, method):
        u = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        db = self.db
        try:
            if u.path in ("/", "/index.html"):
                with open(os.path.join(RES, "static", "index.html"), "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            with LOCK:
                res = self.api(method, u.path, qs, db)
            if isinstance(res, tuple):
                return self.send(200, res[1], "text/csv; charset=utf-8",
                                 {"Content-Disposition": f'attachment; filename="{res[0]}"'})
            if res is None:
                return self.send(404, {"error": "niet gevonden"})
            self.send(200, res)
        except Exception as e:  # toon fout in het scherm
            db.rollback()
            self.send(400, {"error": str(e)})

    def api(self, m, path, qs, db):
        g = qs.get("group")
        if m == "GET" and path == "/api/groups":
            return groups(db)
        if m == "POST" and path == "/api/groups":
            b = self.body()
            if b.get("id"):
                db.execute("UPDATE groups SET name=? WHERE id=?", (b["name"].strip(), b["id"]))
                gid = b["id"]
            else:
                gid = ensure_group(db, b["name"].strip())
            db.commit()
            return {"id": gid}
        if m == "GET" and path == "/api/products":
            return products(db, g, qs.get("q", ""), qs.get("instock") == "1", qs.get("low") == "1")
        if m == "POST" and path == "/api/products":
            b = self.body()
            f = ["group_id", "name", "color", "code", "ean", "purchase_price", "min_stock", "min_active", "note"]
            b["ean"] = (b.get("ean") or "").strip()
            if b["ean"]:
                dup = db.execute("SELECT name, color FROM products WHERE ean=? AND active=1 AND id<>?", (b["ean"], b.get("id") or 0)).fetchone()
                if dup:
                    raise RuntimeError(f"Barcode {b['ean']} hoort al bij {dup['name']} {dup['color']}")
            vals = [b.get(k) for k in f]
            if b.get("id"):
                db.execute(f"UPDATE products SET {', '.join(k + '=?' for k in f)} WHERE id=?", vals + [b["id"]])
                pid = b["id"]
            else:
                pid = db.execute(f"INSERT INTO products({','.join(f)},sort) VALUES({','.join('?' * len(f))},9999)", vals).lastrowid
                if float(b.get("start_stock") or 0):
                    db.execute("INSERT INTO movements(product_id,date,qty,kind,note) VALUES(?,?,?,?,?)",
                               (pid, date.today().isoformat(), float(b["start_stock"]), "correctie", "Startstock"))
            db.commit()
            return {"id": pid}
        if m == "DELETE" and path.startswith("/api/products/"):
            db.execute("UPDATE products SET active=0 WHERE id=?", (int(path.rsplit("/", 1)[1]),))
            db.commit()
            return {"ok": True}
        if m == "GET" and path == "/api/barcode":
            code = qs.get("code", "").strip()
            r = db.execute(f"SELECT * FROM ({STOCK_SQL}) WHERE ean=? OR (code<>'' AND code=?) LIMIT 1", (code, code)).fetchone()
            return {"found": bool(r), "product": dict(r) if r else None}
        if m == "GET" and path == "/api/movements":
            return rows(db.execute("SELECT * FROM movements WHERE product_id=? ORDER BY date DESC, id DESC", (qs["product"],)))
        if m == "POST" and path == "/api/movements":
            b = self.body()
            qty = abs(float(b["qty"]))
            if b["kind"] == "out":
                qty = -qty
            db.execute("INSERT INTO movements(product_id,date,qty,kind,note) VALUES(?,?,?,?,?)",
                       (b["product_id"], b.get("date") or date.today().isoformat(), qty, b["kind"], b.get("note", "")))
            db.commit()
            return {"ok": True}
        if m == "DELETE" and path.startswith("/api/movements/"):
            db.execute("DELETE FROM movements WHERE id=?", (int(path.rsplit("/", 1)[1]),))
            db.commit()
            return {"ok": True}
        if m == "GET" and path == "/api/quarter":
            return quarter_overview(db, g, qs.get("year", date.today().year))
        if m == "POST" and path == "/api/prices":
            b = self.body()
            if "percent" in b:
                f = 1 + float(b["percent"]) / 100
                db.execute("UPDATE products SET purchase_price=ROUND(purchase_price*?,2) WHERE group_id=? AND active=1", (f, b["group_id"]))
            for u in b.get("updates", []):
                db.execute("UPDATE products SET purchase_price=? WHERE id=?", (float(u["price"]), u["id"]))
            db.commit()
            return {"ok": True}
        if m == "POST" and path == "/api/count":
            b = self.body()
            d = b.get("date") or date.today().isoformat()
            n = 0
            for c in b["counts"]:
                cur = db.execute("SELECT COALESCE(SUM(qty),0) FROM movements WHERE product_id=?", (c["id"],)).fetchone()[0]
                diff = float(c["counted"]) - cur
                if abs(diff) > 1e-9:
                    db.execute("INSERT INTO movements(product_id,date,qty,kind,note) VALUES(?,?,?,?,?)",
                               (c["id"], d, diff, "telling", f"Inventaristelling: geteld {c['counted']}"))
                    n += 1
            db.commit()
            return {"corrections": n}
        if m == "GET" and path == "/api/export/stock.csv":
            data = products(db, g, instock=qs.get("instock") == "1")
            return ("stocklijst.csv", to_csv(
                ["Productgroep", "Artikel", "Kleur", "Code", "Aankoopprijs", "Stock", "Waarde", "Minimum"],
                [[p["group_name"], p["name"], p["color"], p["code"], p["purchase_price"], p["stock"],
                  round(p["stock"] * p["purchase_price"], 2), p["min_stock"] if p["min_active"] else ""] for p in data]))
        if m == "GET" and path == "/api/export/quarter.csv":
            data = quarter_overview(db, g, qs.get("year", date.today().year))
            hdr = ["Artikel", "Kleur", "IKP", "Begin"] + [f"{a} K{q}" for q in range(1, 5) for a in ("In", "Uit", "Rest")] + ["Correcties", "Eind", "Waarde"]
            return ("kwartaaloverzicht.csv", to_csv(hdr, [[r["name"], r["color"], r["price"], r["begin"]] +
                    [r[f"{a}{q}"] for q in range(1, 5) for a in ("in", "out", "rest")] + [r["corr"], r["end"], round(r["value"], 2)] for r in data]))
        if m == "GET" and path == "/api/settings":
            return {"version": VERSION, "has_previous": os.path.exists(os.path.join(BASE, "vorige_versie", "app.py")),
                    "backup_dir": backup_dir(db), "last_backup": get_setting(db, "last_backup"),
                    "onfact_company": get_setting(db, "onfact_company"), "onfact_key_set": bool(get_setting(db, "onfact_key")),
                    "backups": list_backups(db)}
        if m == "POST" and path == "/api/settings":
            b = self.body()
            for k in ("backup_dir", "onfact_company", "onfact_key"):
                if b.get(k):
                    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, b[k].strip()))
            db.commit()
            return {"ok": True}
        if m == "POST" and path == "/api/backup":
            return {"name": make_backup(db, "manueel")}
        if m == "POST" and path == "/api/restore":
            restore_backup(db, self.body()["name"])
            return {"ok": True}
        if m == "GET" and path == "/api/dashboard":
            return dashboard(db, g)
        if m == "GET" and path == "/api/tabs":
            return json.loads(get_setting(db, "tab_order", "[]") or "[]")
        if m == "POST" and path == "/api/tabs":
            order = [str(x) for x in self.body().get("order", [])][:20]
            db.execute("INSERT OR REPLACE INTO settings VALUES('tab_order',?)", (json.dumps(order),))
            db.commit()
            return {"ok": True}
        if m == "GET" and path == "/api/branding":
            return {"name": get_setting(db, "company_name", "Luyten Import"), "logo": get_setting(db, "logo", "")}
        if m == "POST" and path == "/api/branding":
            b = self.body()
            if b.get("reset"):
                db.execute("DELETE FROM settings WHERE key='logo'")
            if b.get("logo"):
                logo = b["logo"]
                ok = logo.split(";")[0] in ("data:image/png", "data:image/jpeg", "data:image/gif", "data:image/webp", "data:image/svg+xml")
                if not ok or ";base64," not in logo:
                    raise RuntimeError("Kies een afbeelding (PNG, JPG, GIF, WEBP of SVG)")
                if len(logo) > 1_500_000:
                    raise RuntimeError("Het logo is te groot (max. 1 MB)")
                db.execute("INSERT OR REPLACE INTO settings VALUES('logo',?)", (logo,))
            if "name" in b:
                db.execute("INSERT OR REPLACE INTO settings VALUES('company_name',?)", ((b["name"] or "").strip()[:60],))
            db.commit()
            return {"ok": True}
        if m == "GET" and path == "/api/update":
            return check_update()
        if m == "POST" and path == "/api/update/install":
            r = install_update(db)
            restart(self.server)
            return r
        if m == "POST" and path == "/api/update/rollback":
            rollback_update()
            restart(self.server)
            return {"ok": True}
        if m == "POST" and path == "/api/quit":
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return {"ok": True}
        if m == "POST" and path == "/api/onfact/test":
            return onfact_test(db)
        if m == "POST" and path == "/api/onfact/groups":
            return start_job(onfact_groups, db)
        if m == "POST" and path == "/api/onfact/preview":
            b = self.body()
            return start_job(onfact_preview, db, b["selections"], b.get("opts", {}))
        if m == "GET" and path == "/api/onfact/job":
            job = JOBS.get(qs.get("id"))
            if not job:
                raise RuntimeError("Deze taak bestaat niet meer. Begin opnieuw.")
            return job
        if m == "POST" and path == "/api/onfact/import":
            return onfact_apply(db, self.body()["token"])
        return None


def daily_backups(db):
    while True:
        time.sleep(3600)
        last = get_setting(db, "last_backup")
        if not last or (datetime.now() - datetime.fromisoformat(last)).total_seconds() > 86400:
            try:
                make_backup(db, "dagelijks")
            except Exception as e:
                print("Back-up mislukt:", e)


def main():
    url = f"http://127.0.0.1:{PORT}"
    with socket.socket() as sck:  # draait het al? Dan enkel de browser openen
        if sck.connect_ex(("127.0.0.1", PORT)) == 0:
            webbrowser.open(url)
            return
    if not os.path.exists(DB_PATH) and os.path.exists(SEED):
        os.makedirs(DATA, exist_ok=True)
        shutil.copy(SEED, DB_PATH)  # eerste start: ingeladen gegevens overnemen
    db = connect()
    Handler.db = db
    try:
        make_backup(db, "opstart")
    except Exception as e:
        print("Back-up bij opstart mislukt:", e)
    atexit.register(lambda: None if RESTARTING else make_backup(db, "afsluiten"))
    threading.Thread(target=daily_backups, args=(db,), daemon=True).start()
    for _ in range(20):  # na een update kan de oude versie de poort nog heel even vasthouden
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)  # alleen bereikbaar vanaf deze pc
            break
        except OSError:
            time.sleep(0.5)
    else:
        raise SystemExit("Poort 8765 is bezet")
    print(f"Stockbeheer draait op {url}  (sluit dit venster om te stoppen)")
    if not os.environ.get("NO_BROWSER"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    if RESTARTING:  # de nieuwe versie start; deze stopt zonder afsluit-back-up
        time.sleep(30)
    print("Stockbeheer afgesloten")


if __name__ == "__main__":
    main()
