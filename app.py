"""Stockbeheer - lokaal programma (prototype).

Start met:  python app.py   (of dubbelklik op start.bat)
Het programma opent zelf je browser op http://127.0.0.1:8765
Alle gegevens staan in data/stock.db op deze pc. Niets gaat naar internet,
behalve als je zelf de onFact-koppeling gebruikt.
Werkt met standaard Python 3.10+ zonder extra pakketten.
"""
import base64, csv, hashlib, re, io, json, os, shutil, subprocess, sys, socket, sqlite3, threading, zipfile, time, urllib.error, urllib.parse, urllib.request, webbrowser, atexit
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.13.1"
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
CREATE TABLE IF NOT EXISTS supplier_codes(
  supplier TEXT NOT NULL, code TEXT NOT NULL, product_id INTEGER NOT NULL REFERENCES products(id),
  PRIMARY KEY(supplier, code));
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY, supplier TEXT NOT NULL, ref TEXT DEFAULT '', date TEXT, expected TEXT,
  status TEXT DEFAULT 'open', note TEXT DEFAULT '', created TEXT DEFAULT (datetime('now','localtime')));
CREATE TABLE IF NOT EXISTS order_lines(
  id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id), product_id INTEGER NOT NULL REFERENCES products(id),
  qty REAL NOT NULL, received REAL DEFAULT 0, price REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS onfact_docs(
  kind TEXT NOT NULL, onfact_id INTEGER NOT NULL, number TEXT, date TEXT, customer TEXT, status TEXT DEFAULT 'open',
  data TEXT, created TEXT DEFAULT (datetime('now','localtime')), PRIMARY KEY(kind, onfact_id));
CREATE TABLE IF NOT EXISTS line_links(key TEXT PRIMARY KEY, product_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS components(
  parent_id INTEGER NOT NULL, child_id INTEGER NOT NULL, qty REAL NOT NULL DEFAULT 1, PRIMARY KEY(parent_id, child_id));
CREATE TABLE IF NOT EXISTS purchase_docs(
  id INTEGER PRIMARY KEY, supplier TEXT NOT NULL, number TEXT NOT NULL, date TEXT, total REAL,
  lines INTEGER, file_name TEXT, created TEXT DEFAULT (datetime('now','localtime')));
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
    if "onfact_id" not in [r[1] for r in db.execute("PRAGMA table_info(purchase_docs)")]:
        db.execute("ALTER TABLE purchase_docs ADD COLUMN onfact_id INTEGER")
    if "supplier" not in [r[1] for r in db.execute("PRAGMA table_info(groups)")]:
        db.execute("ALTER TABLE groups ADD COLUMN supplier TEXT DEFAULT ''")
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
       COALESCE((SELECT SUM(qty) FROM movements m WHERE m.product_id=p.id),0) AS stock,
       COALESCE((SELECT SUM(MAX(l.qty-l.received,0)) FROM order_lines l JOIN orders o ON o.id=l.order_id
                 WHERE l.product_id=p.id AND o.status='open'),0) AS on_order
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
        r["in_y"] = sum(r[f"in{q}"] for q in range(1, 5))
        r["out_y"] = sum(r[f"out{q}"] for q in range(1, 5))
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


# ---------------------------------------------------------------- onFact: verkopen → stock
def onfact_send(db, method, path, payload):
    with LOCK:
        key, company = get_setting(db, "onfact_key"), get_setting(db, "onfact_company")
    if not key or not company:
        raise RuntimeError("Vul eerst de API-sleutel en Company UUID in bij Back-up & instellingen")
    req = urllib.request.Request(ONFACT_URL + path, data=json.dumps(payload).encode() if payload is not None else None, method=method,
                                 headers={"X-SESSION-KEY": key, "X-COMPANY-UUID": company, "Accept": "application/json", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            txt = r.read().decode()
            return json.loads(txt) if txt.strip() else {}
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode()[:400]
        except Exception:
            pass
        raise RuntimeError(f"onFact weigerde ({e.code}): {detail or e.reason}")
    except urllib.error.URLError:
        raise RuntimeError("Geen verbinding met onFact: controleer de internetverbinding")


def line_key(line):
    if line.get("product_id"):
        return f"pid:{line['product_id']}"
    return "name:" + norm(of_text(line.get("name")))


def match_sale_line(db, line, cache):
    """Zoek het lokale artikel voor een factuurlijn: eerder gekoppeld, onFact-artikel, of code in de tekst."""
    k = line_key(line)
    r = db.execute("SELECT product_id FROM line_links WHERE key=?", (k,)).fetchone()
    if r and db.execute("SELECT 1 FROM products WHERE id=? AND active=1", (r[0],)).fetchone():
        return r[0], "onthouden"
    if line.get("product_id"):
        r = db.execute("SELECT id FROM products WHERE onfact_id=? AND active=1", (int(line["product_id"]),)).fetchone()
        if r:
            return r[0], "onFact-artikel"
    text = (of_text(line.get("name")) + " " + of_text(line.get("text"))).strip()
    words = set(re.findall(r"[A-Za-z0-9][A-Za-z0-9.\-/]{2,}", text))
    if words:
        if "codes" not in cache:
            cache["codes"] = {}
            for pid, code, ean in db.execute("SELECT id, code, ean FROM products WHERE active=1"):
                for c in (code, ean):
                    if c:
                        cache["codes"].setdefault(c.strip().lower(), pid)
            for sup, code, pid in db.execute("SELECT supplier, code, product_id FROM supplier_codes"):
                cache["codes"].setdefault(code.strip().lower(), pid)
        for w in words:
            pid = cache["codes"].get(w.lower())
            if pid:
                return pid, "partnummer"
    return None, ""


def expand(db, pid, qty):
    """Samengesteld artikel: geef de onderdelen terug in plaats van het artikel zelf."""
    comps = db.execute("SELECT child_id, qty FROM components WHERE parent_id=?", (pid,)).fetchall()
    if not comps:
        return [(pid, qty)]
    return [(c[0], c[1] * qty) for c in comps]


def sales_fetch(db, progress=lambda t: None):
    since = get_setting(db, "sales_since", "")
    if not since:
        raise RuntimeError("Kies eerst vanaf welke datum verkopen uit onFact verwerkt worden")
    found = 0
    for kind, path, lines_key in (("factuur", "invoices", "invoice_lines"), ("creditnota", "creditnotes", "creditnote_lines")):
        progress(f"{kind.capitalize()}s ophalen uit onFact…")
        docs = onfact_all(db, f"{path}.json", {"q": f'date >= "{since}"'})
        with LOCK:
            known = {r[0] for r in db.execute("SELECT onfact_id FROM onfact_docs WHERE kind=?", (kind,))}
        new = [d for d in docs if d.get("id") not in known and not d.get("deleted") and (d.get("date") or "") >= since]
        for n, d in enumerate(new):
            progress(f"{kind.capitalize()} {n + 1} van {len(new)} lezen")
            full = d if d.get(lines_key) else onfact_get(db, f"{path}/{d['id']}.json")
            lines = [{"name": of_text(l.get("name")), "text": re.sub("<[^>]+>", " ", of_text(l.get("text")))[:200],
                      "quantity": of_num(l.get("quantity")), "product_id": l.get("product_id"), "price": of_num(l.get("price"))}
                     for l in (full.get(lines_key) or []) if of_num(l.get("quantity"))]
            with LOCK:
                db.execute("INSERT OR IGNORE INTO onfact_docs(kind,onfact_id,number,date,customer,data) VALUES(?,?,?,?,?,?)",
                           (kind, d["id"], str(full.get("number_formatted") or full.get("number") or ""), (full.get("date") or "")[:10],
                            full.get("customer_name") or "", json.dumps(lines)))
                db.commit()
            found += 1
            time.sleep(0.35)
    return {"new": found}


def sales_pending(db):
    out, cache = [], {}
    for d in rows(db.execute("SELECT * FROM onfact_docs WHERE status='open' ORDER BY date, number")):
        lines = json.loads(d["data"] or "[]")
        for l in lines:
            pid, how = match_sale_line(db, l, cache)
            l["key"] = line_key(l)
            l["match"] = None
            if pid:
                p = db.execute("SELECT p.name, p.color, g.name FROM products p JOIN groups g ON g.id=p.group_id WHERE p.id=?", (pid,)).fetchone()
                parts = [f"{q:g}× " + " ".join(x for x in db.execute("SELECT name, color FROM products WHERE id=?", (c,)).fetchone() if x)
                         for c, q in expand(db, pid, l["quantity"])] if db.execute("SELECT 1 FROM components WHERE parent_id=?", (pid,)).fetchone() else []
                l["match"] = {"id": pid, "label": f"{p[0]} {p[1]}".strip() + f" ({p[2]})", "how": how, "parts": parts}
            else:
                l["suggestions"] = suggest_products(db, l["name"] + " " + l["text"])
        d["lines"] = lines
        d["complete"] = all(l["match"] for l in lines)
        del d["data"]
        out.append(d)
    return out


def sales_apply(db, kind, onfact_id, choices, ignore=False):
    d = db.execute("SELECT * FROM onfact_docs WHERE kind=? AND onfact_id=?", (kind, onfact_id)).fetchone()
    if not d or d["status"] != "open":
        raise RuntimeError("Dit document werd al verwerkt")
    if ignore:
        db.execute("UPDATE onfact_docs SET status='genegeerd' WHERE kind=? AND onfact_id=?", (kind, onfact_id))
        db.commit()
        return {"ok": True}
    lines = json.loads(d["data"] or "[]")
    sign = -1 if kind == "factuur" else 1  # factuur: stock eruit; creditnota: retour, stock erbij
    n = 0
    for i, l in enumerate(lines):
        ch = (choices or {}).get(str(i))
        if ch == "skip":
            continue
        pid = int(ch) if ch else None
        if not pid:
            continue
        db.execute("INSERT OR REPLACE INTO line_links VALUES(?,?)", (line_key(l), pid))
        for cid, q in expand(db, pid, l["quantity"]):
            db.execute("INSERT INTO movements(product_id,date,qty,kind,note) VALUES(?,?,?,?,?)",
                       (cid, d["date"] or date.today().isoformat(), sign * q, "out",
                        f"onFact {kind} {d['number']} {d['customer'] or ''}".strip()))
        n += 1
    db.execute("UPDATE onfact_docs SET status='geboekt' WHERE kind=? AND onfact_id=?", (kind, onfact_id))
    db.commit()
    return {"lines": n}


# ---------------------------------------------------------------- onFact: aankoop doorsturen
def find_supplier(db, name, vat=""):
    if vat:
        v = re.sub(r"[^A-Za-z0-9]", "", vat)
        for c in onfact_get(db, "contacts.json", {"limit": 20, "q": f'vat:"*{v[-8:]}*"'}).get("items", []):
            if re.sub(r"[^A-Za-z0-9]", "", c.get("vat") or "").endswith(v[-8:]):
                return c
    first = name.split()[0] if name.split() else name
    items = onfact_get(db, "contacts.json", {"limit": 50, "q": f'name:"*{first}*"'}).get("items", [])
    items = [c for c in items if not c.get("deleted")]
    exact = [c for c in items if norm(c.get("name", "")) == norm(name)]
    sup = [c for c in items if c.get("supplier")]
    return (exact or sup or items or [None])[0]


def purchase_to_onfact(db, sup, number, d, lines, pdf_b64, file_name, vat_rate):
    contact = find_supplier(db, sup, get_setting(db, "supplier_vat:" + sup, ""))
    if not contact:
        raise RuntimeError(f"Leverancier '{sup}' niet gevonden in onFact. Maak hem daar eenmalig aan als contact (leverancier).")
    plines = []
    for l in lines:
        pid = l.get("product_id")
        ofid = db.execute("SELECT onfact_id FROM products WHERE id=?", (pid,)).fetchone()[0] if pid else None
        pl = {"name": (f"[{l['code']}] " if l.get("code") else "") + l["desc"][:200], "quantity": float(l["qty"]),
              "price_excl": {"_": float(l["price"])}, "vat": vat_rate}
        if ofid:
            pl["product_id"] = ofid
        plines.append(pl)
    payload = {"date": d, "type": "invoice", "supplier_id": contact["id"], "supplier_name": contact.get("name") or sup,
               "currency_id": "EUR", "nota": f"Factuur {number} – ingelezen via Stockbeheer", "purchase_lines": plines}
    res = onfact_send(db, "POST", "purchases.json", payload)
    pur_id = res.get("id")
    att = "geen PDF"
    if pur_id and pdf_b64:
        try:
            onfact_send(db, "POST", f"purchases/{pur_id}/attachments.json",
                        {"name": file_name or f"{number}.pdf", "filename": file_name or f"{number}.pdf", "extension": "pdf",
                         "file": pdf_b64.split(",")[-1]})
            att = "PDF als bijlage toegevoegd"
        except RuntimeError as e:
            att = f"PDF kon niet als bijlage toegevoegd worden ({e})"
    return {"onfact_id": pur_id, "contact": contact.get("name"), "attachment": att}


# ---------------------------------------------------------------- bestellen
def suppliers(db):
    names = set()
    for q in ("SELECT DISTINCT supplier FROM groups", "SELECT DISTINCT supplier FROM supplier_codes",
              "SELECT DISTINCT supplier FROM purchase_docs", "SELECT DISTINCT supplier FROM orders"):
        names |= {r[0].strip() for r in db.execute(q) if r[0] and r[0].strip()}
    return sorted(names, key=str.lower)


def product_suppliers(db):
    """Leverancier per artikel: wat op een aankoopfactuur gekoppeld werd, anders de leverancier van de groep."""
    out = {r["id"]: (r["supplier"] or "").strip() for r in db.execute("SELECT p.id, g.supplier FROM products p JOIN groups g ON g.id=p.group_id")}
    for r in db.execute("SELECT product_id, supplier FROM supplier_codes"):
        out[r[0]] = r[1]
    return out


def supplier_code(db, supplier, pid):
    r = db.execute("SELECT code FROM supplier_codes WHERE supplier=? AND product_id=? LIMIT 1", (supplier, pid)).fetchone()
    if r:
        return r[0]
    r = db.execute("SELECT code FROM products WHERE id=?", (pid,)).fetchone()
    return r[0] if r else ""


def reorder(db, supplier, months=3.0):
    ps = product_suppliers(db)
    ids = [k for k, v in ps.items() if v.lower() == supplier.lower()]
    if not ids:
        return []
    since = date.fromordinal(date.today().toordinal() - 365).isoformat()
    use = {r[0]: -r[1] for r in db.execute(
        f"SELECT product_id, SUM(qty) FROM movements WHERE kind='out' AND date>=? AND product_id IN ({','.join('?'*len(ids))}) GROUP BY product_id",
        [since] + ids)}
    out = []
    for p in products(db):
        if p["id"] not in ids:
            continue
        per_month = use.get(p["id"], 0) / 12.0
        need = per_month * float(months)
        if p["min_active"]:
            need = max(need, p["min_stock"])
        avail = p["stock"] + p["on_order"]
        sug = max(0, -(-(need - avail) // 1)) if need > avail else 0  # naar boven afronden
        out.append({"id": p["id"], "name": p["name"], "color": p["color"], "group": p["group_name"],
                    "code": supplier_code(db, supplier, p["id"]), "stock": p["stock"], "on_order": p["on_order"],
                    "per_quarter": round(per_month * 3, 1), "min": p["min_stock"] if p["min_active"] else None,
                    "need": round(need, 1), "suggest": int(sug), "price": p["purchase_price"] or 0})
    out.sort(key=lambda r: (-r["suggest"], r["group"], r["name"]))
    return out


def order_detail(db, oid):
    o = db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if not o:
        raise RuntimeError("Bestelling niet gevonden")
    o = dict(o)
    o["lines"] = rows(db.execute("""SELECT l.*, p.name, p.color, g.name AS group_name FROM order_lines l
        JOIN products p ON p.id=l.product_id JOIN groups g ON g.id=p.group_id WHERE l.order_id=? ORDER BY g.name, p.name, p.color""", (oid,)))
    for l in o["lines"]:
        l["code"] = supplier_code(db, o["supplier"], l["product_id"])
    o["total"] = round(sum(l["qty"] * (l["price"] or 0) for l in o["lines"]), 2)
    return o


def orders_list(db):
    out = []
    for o in rows(db.execute("SELECT * FROM orders ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, date DESC, id DESC LIMIT 200")):
        t = db.execute("SELECT COUNT(*), COALESCE(SUM(qty),0), COALESCE(SUM(MIN(received,qty)),0), COALESCE(SUM(qty*price),0) FROM order_lines WHERE order_id=?", (o["id"],)).fetchone()
        o.update({"n": t[0], "qty": t[1], "received": t[2], "total": round(t[3], 2)})
        out.append(o)
    return out


def receive_on_orders(db, supplier, pid, qty):
    """Bij een ingeboekte aankoopfactuur: open bestellingen van die leverancier afvinken (oudste eerst)."""
    left = qty
    for l in db.execute("""SELECT l.id, l.qty, l.received, l.order_id FROM order_lines l JOIN orders o ON o.id=l.order_id
                           WHERE o.status='open' AND lower(o.supplier)=lower(?) AND l.product_id=? AND l.received<l.qty
                           ORDER BY o.date, o.id""", (supplier, pid)).fetchall():
        if left <= 0:
            break
        take = min(left, l[1] - l[2])
        db.execute("UPDATE order_lines SET received=received+? WHERE id=?", (take, l[0]))
        left -= take
        close_if_done(db, l[3])


def close_if_done(db, oid):
    r = db.execute("SELECT COUNT(*) FROM order_lines WHERE order_id=? AND received<qty", (oid,)).fetchone()[0]
    if r == 0:
        db.execute("UPDATE orders SET status='ontvangen' WHERE id=? AND status='open'", (oid,))


def order_xlsx(o):
    r = [[(f"Bestelling {o['ref'] or o['id']} – {o['supplier']}", 6)],
         [f"Datum {nl_date(o['date'])}" + (f" · verwacht {nl_date(o['expected'])}" if o.get("expected") else "")], [],
         [("Code", 1), ("Artikel", 1), ("Kleur", 1), ("Aantal", 1), ("Prijs", 1), ("Totaal", 1)]]
    for l in o["lines"]:
        r.append([l["code"], l["name"], l["color"], (l["qty"], 4), (l["price"] or 0, 2), (round(l["qty"] * (l["price"] or 0), 2), 2)])
    r += [[], [("Totaal", 1), "", "", (sum(l["qty"] for l in o["lines"]), 5), "", (o["total"], 3)]]
    return make_xlsx(r, [16, 40, 14, 10, 12, 14], "Bestelling")


def order_print_html(o, company):
    e = xml_esc
    eur = lambda v: f"€ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    q = lambda v: (f"{v:g}").replace(".", ",")
    rws = "".join(f"<tr><td>{e(l['code'])}</td><td>{e(l['name'])}</td><td>{e(l['color'])}</td><td class=r>{q(l['qty'])}</td><td class=r>{eur(l['price'] or 0)}</td><td class=r>{eur(l['qty']*(l['price'] or 0))}</td></tr>" for l in o["lines"])
    return f"""<!DOCTYPE html><html lang="nl"><head><meta charset="utf-8"><title>Bestelling {e(o['ref'] or o['id'])}</title><style>
body{{font:12px/1.45 "Segoe UI",system-ui,sans-serif;color:#1d2321;margin:28px}} h1{{font-size:19px;margin:0 0 4px}} .sub{{color:#6b7370;margin-bottom:16px}}
table{{width:100%;border-collapse:collapse}} th{{text-align:left;border-bottom:1.5px solid #1d2321;padding:5px 6px;font-size:10.5px;text-transform:uppercase}}
td{{padding:4px 6px;border-bottom:1px solid #e3e1da}} .r{{text-align:right;white-space:nowrap}} .tot td{{font-weight:700;border-bottom:0}}
.noprint{{background:#e3f0ea;padding:10px 14px;border-radius:8px;margin-bottom:16px}} @media print{{.noprint{{display:none}} body{{margin:0}}}}
</style></head><body><div class="noprint">Kies <b>Afdrukken</b> en dan <b>Opslaan als PDF</b> om de bestelling als PDF te bewaren of te mailen. <button onclick="print()">Afdrukken / PDF</button></div>
<h1>Bestelling {e(o['ref'] or o['id'])}</h1><div class="sub">Van: <b>{e(company)}</b> · Aan: <b>{e(o['supplier'])}</b> · Datum: {nl_date(o['date'])}{(' · Gewenste levering: ' + nl_date(o['expected'])) if o.get('expected') else ''}</div>
<table><thead><tr><th>Code</th><th>Artikel</th><th>Kleur</th><th class=r>Aantal</th><th class=r>Prijs</th><th class=r>Totaal</th></tr></thead><tbody>{rws}
<tr class="tot"><td colspan="3">Totaal</td><td class=r>{q(sum(l['qty'] for l in o['lines']))}</td><td></td><td class=r>{eur(o['total'])}</td></tr></tbody></table>
{('<p>' + e(o['note']) + '</p>') if o.get('note') else ''}<script>setTimeout(()=>print(),600)</script></body></html>""".encode("utf-8")


# ---------------------------------------------------------------- inventarislijst
def inventory(db, peildatum, group_ids=None, skip_zero=True):
    sql = """SELECT p.id, p.name, p.color, p.code, p.purchase_price, g.name AS group_name, g.sort AS gsort, p.sort,
                    COALESCE((SELECT SUM(qty) FROM movements m WHERE m.product_id=p.id AND m.date<=?),0) AS qty
             FROM products p JOIN groups g ON g.id=p.group_id WHERE p.active=1"""
    args = [peildatum]
    if group_ids:
        sql += f" AND p.group_id IN ({','.join('?' * len(group_ids))})"
        args += [int(x) for x in group_ids]
    sql += " ORDER BY g.sort, g.name, p.sort, p.name, p.color"
    out, cur = [], None
    for r in rows(db.execute(sql, args)):
        if skip_zero and abs(r["qty"]) < 1e-9:
            continue
        if not cur or cur["name"] != r["group_name"]:
            cur = {"name": r["group_name"], "items": [], "qty": 0, "value": 0}
            out.append(cur)
        v = round(r["qty"] * (r["purchase_price"] or 0), 2)
        cur["items"].append({"name": r["name"], "color": r["color"], "code": r["code"], "qty": r["qty"],
                             "price": r["purchase_price"] or 0, "value": v})
        cur["qty"] += r["qty"]
        cur["value"] = round(cur["value"] + v, 2)
    return {"date": peildatum, "company": get_setting(db, "company_name", "Luyten Import"), "groups": out,
            "total": round(sum(g["value"] for g in out), 2), "qty": sum(g["qty"] for g in out),
            "n": sum(len(g["items"]) for g in out), "negative": sum(1 for g in out for i in g["items"] if i["qty"] < 0)}


def xml_esc(t):
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def make_xlsx(sheet_rows, widths, title="Blad1", freeze=4):
    """Klein Excel-bestand zonder extra pakketten. Cel = waarde of (waarde, stijl): 1 vet, 2 euro, 3 vet+euro, 4 aantal, 5 vet+aantal, 6 titel."""
    def col(i):
        s = ""
        i += 1
        while i:
            i, r = divmod(i - 1, 26)
            s = chr(65 + r) + s
        return s
    xr = []
    for ri, row in enumerate(sheet_rows, 1):
        cells = []
        for ci, c in enumerate(row):
            v, st = (c if isinstance(c, tuple) else (c, 0))
            if v is None or v == "":
                if st:
                    cells.append(f'<c r="{col(ci)}{ri}" s="{st}"/>')
                continue
            ref = f"{col(ci)}{ri}"
            if isinstance(v, str) and v.startswith("="):
                cells.append(f'<c r="{ref}" s="{st}"><f>{xml_esc(v[1:])}</f></c>')
            elif isinstance(v, (int, float)):
                cells.append(f'<c r="{ref}" s="{st}"><v>{v}</v></c>')
            else:
                cells.append(f'<c r="{ref}" s="{st}" t="inlineStr"><is><t xml:space="preserve">{xml_esc(v)}</t></is></c>')
        xr.append(f'<row r="{ri}">{"".join(cells)}</row>')
    cols = "".join(f'<col min="{i+1}" max="{i+1}" width="{w}" customWidth="1"/>' for i, w in enumerate(widths))
    sheet = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             f'<sheetViews><sheetView workbookViewId="0"><pane ySplit="{freeze}" topLeftCell="A{freeze + 1}" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
             f'<cols>{cols}</cols><sheetData>{"".join(xr)}</sheetData>'
             '<pageMargins left="0.5" right="0.5" top="0.6" bottom="0.6" header="0.3" footer="0.3"/>'
             '<pageSetup orientation="portrait" fitToWidth="1" fitToHeight="0"/></worksheet>')
    styles = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
              '<numFmts count="2"><numFmt numFmtId="164" formatCode="#,##0.00 &quot;€&quot;"/><numFmt numFmtId="165" formatCode="#,##0.##"/></numFmts>'
              '<fonts count="3"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="14"/><name val="Calibri"/></font></fonts>'
              '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
              '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
              '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
              '<cellXfs count="7">'
              '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
              '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
              '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
              '<xf numFmtId="164" fontId="1" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyFont="1"/>'
              '<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>'
              '<xf numFmtId="165" fontId="1" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyFont="1"/>'
              '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
              '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
    files = {
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>',
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="{xml_esc(title[:31])}" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": sheet, "xl/styles.xml": styles,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, c in files.items():
            z.writestr(n, c)
    return buf.getvalue()


def nl_date(iso):
    y, m, d = iso.split("-")
    return f"{d}/{m}/{y}"


def inventory_xlsx(inv):
    r = [[(f"Inventaris op {nl_date(inv['date'])}" + (f" – {inv['company']}" if inv["company"] else ""), 6)],
         [f"Gewaardeerd aan de laatst gekende aankoopprijs · gemaakt op {datetime.now():%d/%m/%Y %H:%M}"], [],
         [("Productgroep", 1), ("Artikel", 1), ("Kleur", 1), ("Code", 1), ("Aantal", 1), ("Aankoopprijs", 1), ("Waarde", 1)]]
    for g in inv["groups"]:
        for i in g["items"]:
            r.append([g["name"], i["name"], i["color"], i["code"], (i["qty"], 4), (i["price"], 2), (i["value"], 3 if i["qty"] < 0 else 2)])
        r.append([(f"Totaal {g['name']}", 1), "", "", "", (g["qty"], 5), "", (g["value"], 3)])
        r.append([])
    r.append([("TOTAAL INVENTARIS", 1), "", "", "", (inv["qty"], 5), "", (inv["total"], 3)])
    return make_xlsx(r, [22, 34, 14, 14, 10, 14, 15], "Inventaris")


def inventory_print_html(inv):
    e = xml_esc
    eur = lambda v: f"€ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    q = lambda v: (f"{v:,.2f}".rstrip("0").rstrip(".") if v != int(v) else f"{int(v):,}").replace(",", ".")
    body = []
    for g in inv["groups"]:
        body.append(f'<tr class="g"><td colspan="6">{e(g["name"])}</td></tr>')
        for i in g["items"]:
            body.append(f'<tr{" class=neg" if i["qty"] < 0 else ""}><td>{e(i["name"])}</td><td>{e(i["color"])}</td><td>{e(i["code"])}</td>'
                        f'<td class=r>{q(i["qty"])}</td><td class=r>{eur(i["price"])}</td><td class=r>{eur(i["value"])}</td></tr>')
        body.append(f'<tr class="st"><td colspan="3">Totaal {e(g["name"])}</td><td class=r>{q(g["qty"])}</td><td></td><td class=r>{eur(g["value"])}</td></tr>')
    summary = "".join(f'<tr><td>{e(g["name"])}</td><td class=r>{len(g["items"])}</td><td class=r>{q(g["qty"])}</td><td class=r>{eur(g["value"])}</td></tr>' for g in inv["groups"])
    return f"""<!DOCTYPE html><html lang="nl"><head><meta charset="utf-8"><title>Inventaris {nl_date(inv['date'])}</title><style>
body{{font:11px/1.4 "Segoe UI",system-ui,sans-serif;color:#1d2321;margin:24px}} h1{{font-size:18px;margin:0}} .sub{{color:#6b7370;margin:2px 0 14px}}
table{{width:100%;border-collapse:collapse;margin-bottom:14px}} th{{text-align:left;border-bottom:1.5px solid #1d2321;padding:4px 6px;font-size:10px;text-transform:uppercase;letter-spacing:.4px}}
td{{padding:3px 6px;border-bottom:1px solid #e3e1da}} .r{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
tr.g td{{font-weight:700;padding-top:12px;border-bottom:1.5px solid #1d2321}} tr.st td{{font-weight:700;background:#f4f3ef}} tr.neg td{{color:#b23a3a}}
.tot{{font-size:14px;font-weight:700;text-align:right;margin:6px 0 24px}} .sign{{margin-top:36px;display:flex;gap:60px}} .sign div{{border-top:1px solid #1d2321;width:220px;padding-top:4px;color:#6b7370}}
@media print{{body{{margin:0}} .noprint{{display:none}} tr{{page-break-inside:avoid}} thead{{display:table-header-group}}}}
.noprint{{background:#e3f0ea;padding:10px 14px;border-radius:8px;margin-bottom:16px}} button{{font:inherit;padding:6px 12px;cursor:pointer}}
</style></head><body>
<div class="noprint">Kies <b>Afdrukken</b> en dan <b>Opslaan als PDF</b> om een PDF te maken. <button onclick="print()">Afdrukken / PDF</button></div>
<h1>Inventaris op {nl_date(inv['date'])}{(' – ' + e(inv['company'])) if inv['company'] else ''}</h1>
<div class="sub">Gewaardeerd aan de laatst gekende aankoopprijs · {inv['n']} artikels · gemaakt op {datetime.now():%d/%m/%Y %H:%M}</div>
<table><thead><tr><th>Productgroep</th><th class=r>Artikels</th><th class=r>Aantal</th><th class=r>Waarde</th></tr></thead><tbody>{summary}
<tr class="st"><td>Totaal</td><td class=r>{inv['n']}</td><td class=r>{q(inv['qty'])}</td><td class=r>{eur(inv['total'])}</td></tr></tbody></table>
<table><thead><tr><th>Artikel</th><th>Kleur</th><th>Code</th><th class=r>Aantal</th><th class=r>Aankoopprijs</th><th class=r>Waarde</th></tr></thead><tbody>{''.join(body)}</tbody></table>
<div class="tot">Totale inventariswaarde: {eur(inv['total'])}</div>
<div class="sign"><div>Datum</div><div>Handtekening</div></div>
<script>setTimeout(()=>print(),600)</script></body></html>""".encode("utf-8")


# ---------------------------------------------------------------- tellijst en exports
def read_xlsx_rows(data):
    """Leest het eerste werkblad van een .xlsx (zonder extra pakketten) als lijst van rijen."""
    z = zipfile.ZipFile(io.BytesIO(data))
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    import xml.etree.ElementTree as ET
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(ns + "si"):
            shared.append("".join(t.text or "" for t in si.iter(ns + "t")))
    sheet = next((n for n in z.namelist() if n.startswith("xl/worksheets/sheet")), None)
    if not sheet:
        raise RuntimeError("Geen werkblad gevonden in dit Excel-bestand")
    out = []
    for row in ET.fromstring(z.read(sheet)).iter(ns + "row"):
        vals = {}
        for c in row.iter(ns + "c"):
            ref = c.get("r", "")
            col = 0
            for ch in ref:
                if ch.isalpha():
                    col = col * 26 + (ord(ch.upper()) - 64)
            t, v = c.get("t"), c.find(ns + "v")
            if t == "s" and v is not None:
                val = shared[int(v.text)]
            elif t == "inlineStr":
                val = "".join(x.text or "" for x in c.iter(ns + "t"))
            elif v is not None and v.text is not None:
                try:
                    val = float(v.text)
                except ValueError:
                    val = v.text
            else:
                val = None
            vals[col - 1] = val
        if vals:
            out.append([vals.get(i) for i in range(max(vals) + 1)])
    return out


def count_sheet_rows(db, group_id, instock):
    return [p for p in products(db, group_id) if not instock or p["stock"] != 0]


def count_xlsx(db, group_id, instock, peil):
    ps = count_sheet_rows(db, group_id, instock)
    g = (db.execute("SELECT name FROM groups WHERE id=?", (group_id,)).fetchone() or ["Alle productgroepen"])[0] if group_id else "Alle productgroepen"
    r = [[(f"Tellijst {g} – {nl_date(peil)}", 6)],
         ["Vul de kolom 'Geteld' in en lees dit bestand in bij Inventaris tellen. Laat een vak leeg als je dat artikel niet telde. Kolom Nr niet wijzigen."], [],
         [("Nr", 1), ("Productgroep", 1), ("Artikel", 1), ("Kleur", 1), ("Code", 1), ("Volgens programma", 1), ("Geteld", 1), ("Verschil", 1)]]
    for i, p in enumerate(ps, start=5):
        r.append([p["id"], p["group_name"], p["name"], p["color"], p["code"], (p["stock"], 4), "", f'=IF(G{i}="","",G{i}-F{i})'])
    return make_xlsx(r, [7, 18, 30, 14, 14, 16, 10, 10], "Tellijst"), g


def count_print_html(db, group_id, instock, peil):
    ps = count_sheet_rows(db, group_id, instock)
    e = xml_esc
    g = (db.execute("SELECT name FROM groups WHERE id=?", (group_id,)).fetchone() or ["Alle productgroepen"])[0] if group_id else "Alle productgroepen"
    q = lambda v: (f"{v:g}").replace(".", ",")
    body, last = [], None
    for p in ps:
        if p["group_name"] != last:
            body.append(f'<tr class="g"><td colspan="7">{e(p["group_name"])}</td></tr>')
            last = p["group_name"]
        body.append(f'<tr><td class="nr">{p["id"]}</td><td>{e(p["name"])}</td><td>{e(p["color"])}</td><td>{e(p["code"])}</td><td class="r big">{q(p["stock"])}</td><td class="chk"><span></span></td><td class="box"></td></tr>')
    return f"""<!DOCTYPE html><html lang="nl"><head><meta charset="utf-8"><title>Tellijst {e(g)}</title><style>
body{{font:12px/1.4 "Segoe UI",system-ui,sans-serif;color:#1d2321;margin:24px}} h1{{font-size:18px;margin:0}} .sub{{color:#6b7370;margin:2px 0 14px}}
table{{width:100%;border-collapse:collapse}} th{{text-align:left;border-bottom:1.5px solid #1d2321;padding:5px 6px;font-size:10px;text-transform:uppercase}}
td{{padding:7px 6px;border-bottom:1px solid #e3e1da}} .r{{text-align:right}} .big{{font-size:14px;font-weight:700;padding-right:14px}}
td.box{{width:80px;border:1px solid #9aa19e}} td.nr{{color:#9aa19e;font-size:10px;width:30px}} td.chk{{width:56px;text-align:center}} td.chk span{{display:inline-block;width:16px;height:16px;border:1.5px solid #1d2321;border-radius:3px;vertical-align:middle}} tr.g td{{font-weight:700;padding-top:12px;border-bottom:1.5px solid #1d2321}}
.noprint{{background:#e3f0ea;padding:10px 14px;border-radius:8px;margin-bottom:16px}} @media print{{.noprint{{display:none}} body{{margin:0}} tr{{page-break-inside:avoid}} thead{{display:table-header-group}}}}
</style></head><body><div class="noprint">Druk deze lijst af en loop ermee door het magazijn. Vul daarna enkel de afwijkingen in bij Inventaris tellen. <button onclick="print()">Afdrukken</button></div>
<h1>Tellijst {e(g)}</h1><div class="sub">Telling op {nl_date(peil)} · {len(ps)} artikels · Geteld door: ____________________</div>
<p style="margin:0 0 10px">Klopt het aantal? Vink <b>✓</b> aan. Klopt het niet? Schrijf het echte aantal in het vak <b>Geteld</b>.</p>
<table><thead><tr><th>Nr</th><th>Artikel</th><th>Kleur</th><th>Code</th><th class=r>In programma</th><th style="text-align:center">✓ klopt</th><th>Geteld</th></tr></thead><tbody>{''.join(body)}</tbody></table>
<script>setTimeout(()=>print(),600)</script></body></html>""".encode("utf-8")


def count_import(db, data_b64):
    raw = base64.b64decode(data_b64.split(",")[-1])
    try:
        rws = read_xlsx_rows(raw)
    except zipfile.BadZipFile:
        raise RuntimeError("Dit is geen Excel-bestand (.xlsx)")
    hdr = next((i for i, r in enumerate(rws) if r and "Nr" in [str(x).strip() if x else "" for x in r] and "Geteld" in [str(x).strip() if x else "" for x in r]), None)
    if hdr is None:
        raise RuntimeError("Dit lijkt geen tellijst van Stockbeheer: de kolommen 'Nr' en 'Geteld' ontbreken")
    h = [str(x).strip() if x else "" for x in rws[hdr]]
    ci, cg = h.index("Nr"), h.index("Geteld")
    counts = []
    for r in rws[hdr + 1:]:
        if len(r) <= max(ci, cg) or r[ci] in (None, "") or r[cg] in (None, ""):
            continue
        try:
            counts.append({"id": int(float(r[ci])), "counted": float(str(r[cg]).replace(",", "."))})
        except ValueError:
            continue
    if not counts:
        raise RuntimeError("Er staan geen getelde aantallen in de kolom 'Geteld'")
    return {"counts": counts}


def stock_xlsx(db, group_id, instock):
    ps = [p for p in products(db, group_id) if not instock or p["stock"] != 0]
    r = [[(f"Stocklijst – {nl_date(date.today().isoformat())}", 6)], [], [],
         [("Productgroep", 1), ("Artikel", 1), ("Kleur", 1), ("Code", 1), ("Aankoopprijs", 1), ("Stock", 1), ("Onderweg", 1), ("Waarde", 1), ("Minimum", 1)]]
    for p in ps:
        r.append([p["group_name"], p["name"], p["color"], p["code"], (p["purchase_price"] or 0, 2), (p["stock"], 4), (p["on_order"], 4),
                  (round(p["stock"] * (p["purchase_price"] or 0), 2), 2), (p["min_stock"], 4) if p["min_active"] else ""])
    r += [[], [("Totaal", 1), "", "", "", "", (sum(p["stock"] for p in ps), 5), "", (round(sum(p["stock"] * (p["purchase_price"] or 0) for p in ps), 2), 3)]]
    return make_xlsx(r, [18, 30, 14, 14, 13, 9, 10, 14, 10], "Stock")


def quarter_xlsx(db, group_id, year):
    d = quarter_overview(db, group_id, year)
    g = (db.execute("SELECT name FROM groups WHERE id=?", (group_id,)).fetchone() or [""])[0]
    hdr = [("Artikel", 1), ("Kleur", 1), ("IKP", 1), ("Begin", 1)] + [(f"{a} K{q}", 1) for q in range(1, 5) for a in ("In", "Uit", "Rest")] + [("In jaar", 1), ("Uit jaar", 1), ("Correcties", 1), ("Eind", 1), ("Waarde", 1)]
    r = [[(f"Kwartaaloverzicht {g} {year}", 6)], [], [], hdr]
    for x in d:
        r.append([x["name"], x["color"], (x["price"], 2), (x["begin"], 4)] + [(x[f"{a}{q}"], 4) for q in range(1, 5) for a in ("in", "out", "rest")]
                 + [(x["in_y"], 5), (x["out_y"], 5), (x["corr"], 4), (x["end"], 4), (round(x["value"], 2), 2)])
    tot = lambda k: sum(x[k] for x in d)
    r += [[], [("Totaal", 1), "", "", (tot("begin"), 5)] + [(tot(f"{a}{q}"), 5) for q in range(1, 5) for a in ("in", "out", "rest")]
          + [(tot("in_y"), 5), (tot("out_y"), 5), (tot("corr"), 5), (tot("end"), 5), (round(tot("value"), 2), 3)]]
    return make_xlsx(r, [24, 12, 10, 8] + [7] * 12 + [9, 9, 10, 8, 12], "Kwartaal")


def low_xlsx(db):
    ps = products(db, low=True)
    r = [[(f"Lage stock – {nl_date(date.today().isoformat())}", 6)], [], [],
         [("Productgroep", 1), ("Artikel", 1), ("Kleur", 1), ("Code", 1), ("Stock", 1), ("Onderweg", 1), ("Minimum", 1), ("Tekort", 1)]]
    for p in ps:
        r.append([p["group_name"], p["name"], p["color"], p["code"], (p["stock"], 4), (p["on_order"], 4), (p["min_stock"], 4), (p["min_stock"] - p["stock"], 4)])
    return make_xlsx(r, [18, 30, 14, 14, 9, 10, 10, 9], "Lage stock")


# ---------------------------------------------------------------- aankoopfacturen (PDF)
LIB = os.path.join(BASE, "lib")
LIB_NAME = "pypdf-6.17.0"
LIB_URL = "https://raw.githubusercontent.com/davevh/stockbeheer/main/updates/lib-pypdf-6.17.0.zip"
LIB_SHA = "eeeff92f716f2c79ea37a84a5d317c95bb701944ffe2edb9772f71f50a4e836e"


def ensure_pdf_lib():
    """De PDF-lezer (pypdf, BSD-licentie) wordt één keer van GitHub gehaald."""
    if LIB not in sys.path:
        sys.path.insert(0, LIB)
    try:
        import pypdf  # noqa: F401
        return
    except ImportError:
        pass
    try:
        data = http_get(LIB_URL, timeout=60)
    except Exception:
        raise RuntimeError("De PDF-lezer kon niet gedownload worden. Controleer de internetverbinding en probeer opnieuw.")
    if hashlib.sha256(data).hexdigest() != LIB_SHA:
        raise RuntimeError("De gedownloade PDF-lezer is beschadigd. Probeer opnieuw.")
    z = zipfile.ZipFile(io.BytesIO(data))
    for n in z.namelist():
        if n.startswith("pypdf/") and ".." not in n and not n.endswith("/"):
            dest = os.path.join(LIB, *n.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as f:
                f.write(z.read(n))
    import importlib
    importlib.invalidate_caches()
    import pypdf  # noqa: F401


def pdf_text(data):
    ensure_pdf_lib()
    import pypdf
    r = pypdf.PdfReader(io.BytesIO(data))
    pages = []
    for p in r.pages:
        try:
            pages.append(p.extract_text(extraction_mode="layout") or "")
        except Exception:
            pages.append(p.extract_text() or "")
    return "\n".join(pages)


def eu_num(t):
    """Getal uit Belgische (1.234,56) of Engelse (1,234.56) schrijfwijze."""
    t = re.sub(r"[€\s]|EUR", "", t).strip()
    if "," in t and "." in t:
        if t.rfind(",") > t.rfind("."):
            t = t.replace(".", "").replace(",", ".")
        else:
            t = t.replace(",", "")
    elif "," in t:
        t = t.replace(",", ".") if t.count(",") == 1 else t.replace(",", "")
    elif t.count(".") > 1:
        t = t.replace(".", "")
    return float(t)


def num_options(t):
    """Alle zinnige lezingen van een getal: '1,000' kan 1 of 1000 zijn."""
    opts = {eu_num(t)}
    for sep in ",.":
        if t.count(sep) == 1 and len(t.split(sep)[1]) == 3 and ("," + ".").replace(sep, "") not in t:
            opts.add(float(t.replace(sep, "")))
    return opts


NUM = r"\d+(?:[.,]\d+)*"
# Leveranciers met een vast sjabloon. Een nieuwe leverancier: stuur Dave een voorbeeldfactuur.
TEMPLATES = [
    {"supplier": "Moto Master Europe BV", "detect": "Moto Master Europe",
     "number": r"Factuurnummer:.*\n\s*(\S+)", "date": r"Factuurnummer:.*\n\s*\S+\s+(\d{2}-\d{2}-\d{4})",
     "total": r"Excl\.\s*BTW\s+€\s*(" + NUM + ")",
     "code": r"^\s*\[([^\]]+)\]\s*"},
]


def parse_invoice(text):
    tpl = next((t for t in TEMPLATES if t["detect"].lower() in text.lower()), None)
    first = next((l.strip() for l in text.splitlines() if l.strip()), "Onbekende leverancier")
    head = {"supplier": tpl["supplier"] if tpl else re.split(r"\s{2,}", first)[0], "template": bool(tpl)}

    def grab(key, default=None, generic=None):
        pat = (tpl or {}).get(key) or generic
        if not pat:
            return default
        m = re.search(pat, text, re.I)
        return m.group(1).strip() if m else default
    head["number"] = grab("number", "", r"(?:factuur\s*(?:nummer|nr\.?)|invoice\s*(?:number|no\.?|nr\.?|#)|rechnungs?\s*(?:nummer|nr\.?))\s*[:#.]?\s*([A-Z0-9][\w\-/]+)")
    d = grab("date", "", r"(?:factuurdatum|datum|invoice date|rechnungsdatum|date)\s*[:]?\s*(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})")
    m = re.match(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})", d or "")
    if m:
        y = int(m.group(3)); y = y + 2000 if y < 100 else y
        head["date"] = f"{y:04d}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    else:
        head["date"] = date.today().isoformat()
    tot = grab("total", None, r"(?:totaal\s*excl\.?\s*btw|excl\.?\s*btw|subtotaal|netto|sub\s*-?total|net\s*amount|total\s*excl\.?\s*vat|nettobetrag|zwischensumme)\s*[:]?\s*(?:€|EUR)?\s*(" + NUM + ")")
    head["total"] = eu_num(tot) if tot else None
    code_re = re.compile((tpl or {}).get("code") or r"^\s*\[([^\]]+)\]\s*")
    # aantal [eenheid] prijs [€] subtotaal  aan het einde van een lijn; aantal x prijs moet het subtotaal geven
    cur_ = r"(?:€|EUR)?\s*"
    tail = re.compile(r"(" + NUM + r")\s*(?:[A-Za-z()]{1,10}\s+)?" + cur_ + r"(" + NUM + r")\s*(?:€|EUR)?\s+" + cur_ + r"(" + NUM + r")\s*(?:€|EUR)?\s*$")
    lines, cur = [], None
    rows_ = text.splitlines()
    for i, raw in enumerate(rows_):
        if not raw.strip():
            cur = None  # na een lege regel hoort tekst niet meer bij de vorige lijn
            continue
        m = tail.search(raw)
        if m:
            q = pr = sub = None
            try:
                for q_ in num_options(m.group(1)):
                    for p_ in num_options(m.group(2)):
                        for s_ in num_options(m.group(3)):
                            if q_ > 0 and abs(q_ * p_ - s_) <= max(0.02, s_ * 0.005):
                                q, pr, sub = q_, p_, s_
            except ValueError:
                pass
            if q is not None:
                left = raw[:m.start()]
                cm = code_re.match(left)
                code = cm.group(1).strip() if cm else ""
                rest = left[cm.end():] if cm else left
                chunks = [c for c in re.split(r"\s{2,}", rest.strip()) if c] if rest.strip() else []
                if not code:  # een lijnnummer (1, 2, 3 …) vooraan is geen artikelcode
                    while len(chunks) > 2 and re.fullmatch(r"\d{1,3}", chunks[0]):
                        chunks = chunks[1:]
                desc = chunks[0] if chunks else ""
                if not code:  # zonder sjabloon: een losse kolom met cijfers vooraan is de artikelcode
                    if len(chunks) > 1 and " " not in chunks[0] and re.search(r"\d", chunks[0]):
                        code, desc = chunks[0], chunks[1]
                    else:
                        w = desc.split(" ", 1)
                        if len(w) > 1 and re.search(r"\d", w[0]) and re.search(r"[A-Za-z]", w[1]):
                            code, desc = w[0], w[1]
                cur = {"code": code, "desc": desc, "qty": q, "price": pr, "subtotal": sub}
                lines.append(cur)
                continue
            # aantal staat soms los op de lijn eronder (bv. "20,00" en "Stuk(s)")
        # vervolg van de omschrijving: tekst links, zonder getallenblok
        if cur and raw.startswith(" ") and not code_re.match(raw):
            txt = re.split(r"\s{2,}", raw.strip())[0]
            if txt and len(raw) - len(raw.lstrip()) < 4 and not re.match(r"^(Stuk|stuks?|pcs|Excl|Totaal|BTW|Gebruik)", txt, re.I):
                cur["desc"] = (cur["desc"] + " " + txt).strip()
                continue
    head["lines"] = lines
    s_ = round(sum(l["subtotal"] for l in lines), 2)
    head["sum"] = s_
    head["sum_ok"] = head["total"] is not None and abs(s_ - head["total"]) < 0.05
    return head


def suggest_products(db, desc, n=3):
    t = tokens(desc)
    if not t:
        return []
    best = []
    for p in rows(db.execute("SELECT p.id, p.name, p.color, g.name AS group_name FROM products p JOIN groups g ON g.id=p.group_id WHERE p.active=1")):
        pt = tokens(p["name"] + " " + p["color"])
        if not pt:
            continue
        sc = len(t & pt) / len(t | pt)
        if sc >= 0.25:
            best.append((sc, p))
    best.sort(key=lambda x: -x[0])
    return [{"id": p["id"], "label": f"{p['name']} {p['color']}".strip() + f" ({p['group_name']})", "score": round(sc, 2)} for sc, p in best[:n]]


def purchase_preview(db, name, data_b64):
    raw = base64.b64decode(data_b64.split(",")[-1])
    if not raw.startswith(b"%PDF"):
        raise RuntimeError("Dit is geen PDF-bestand")
    text = pdf_text(raw)
    if len(text.strip()) < 20:
        raise RuntimeError("In deze PDF staat geen leesbare tekst (waarschijnlijk een scan). Die kan niet ingelezen worden.")
    inv = parse_invoice(text)
    if not inv["lines"]:
        raise RuntimeError("Er werden geen factuurlijnen gevonden. Stuur deze factuur naar Dave om een sjabloon voor deze leverancier te maken.")
    sup = inv["supplier"]
    inv["file_name"] = name
    inv["duplicate"] = bool(db.execute("SELECT 1 FROM purchase_docs WHERE supplier=? AND number=?", (sup, inv["number"])).fetchone()) if inv["number"] else False
    inv["default_group"] = int(get_setting(db, "supplier_group:" + sup, "0") or 0) or None
    inv["to_onfact"] = get_setting(db, "supplier_onfact:" + sup, "0") == "1"
    inv["onfact_ready"] = bool(get_setting(db, "onfact_key") and get_setting(db, "onfact_company"))
    for l in inv["lines"]:
        pid = None
        how = ""
        if l["code"]:
            r = db.execute("SELECT product_id FROM supplier_codes WHERE supplier=? AND code=?", (sup, l["code"])).fetchone()
            if r:
                pid, how = r[0], "eerder gekoppeld"
            else:
                r = db.execute("SELECT id FROM products WHERE active=1 AND (code=? OR ean=?)", (l["code"], l["code"])).fetchone()
                if r:
                    pid, how = r[0], "zelfde code"
        if pid:
            p = db.execute("SELECT p.name, p.color, p.purchase_price, g.name AS g FROM products p JOIN groups g ON g.id=p.group_id WHERE p.id=?", (pid,)).fetchone()
            l["match"] = {"id": pid, "label": f"{p['name']} {p['color']}".strip() + f" ({p['g']})", "how": how, "old_price": p["purchase_price"]}
        else:
            l["match"] = None
            l["suggestions"] = suggest_products(db, l["desc"])
    return inv


def purchase_apply(db, b):
    sup, number = b["supplier"].strip(), (b.get("number") or "").strip()
    d = b.get("date") or date.today().isoformat()
    make_backup(db, "voor-aankoopfactuur")
    upd_price = bool(b.get("update_prices", True))
    res = {"in": 0, "nieuw": 0, "overgeslagen": 0}
    groups_used, made = set(), {}
    for l in b["lines"]:
        act = l.get("action")
        if act == "skip":
            res["overgeslagen"] += 1
            continue
        if act == "new" and l.get("code") and l["code"] in made:
            act, l["product_id"] = "link", made[l["code"]]  # zelfde code twee keer op de factuur: één artikel
        if act == "new":
            gid = int(l["group_id"])
            if gid < 0:  # nieuwe groep met de naam van de leverancier
                gid = ensure_group(db, sup)
            groups_used.add(gid)
            pid = db.execute("INSERT INTO products(group_id,name,color,code,purchase_price,sort,note) VALUES(?,?,?,?,?,9999,?)",
                             (gid, l["desc"][:120], "", l.get("code", ""), float(l["price"]), f"Aangemaakt uit factuur {sup} {number}")).lastrowid
            if l.get("code"):
                made[l["code"]] = pid
            res["nieuw"] += 1
        else:
            pid = int(l["product_id"])
            if upd_price and float(l["price"]) > 0:
                db.execute("UPDATE products SET purchase_price=? WHERE id=?", (float(l["price"]), pid))
        if l.get("code"):
            db.execute("INSERT OR REPLACE INTO supplier_codes VALUES(?,?,?)", (sup, l["code"], pid))
        db.execute("INSERT INTO movements(product_id,date,qty,kind,note) VALUES(?,?,?,?,?)",
                   (pid, d, float(l["qty"]), "in", f"Aankoopfactuur {sup} {number}".strip()))
        receive_on_orders(db, sup, pid, float(l["qty"]))
        res["in"] += 1
    if len(groups_used) == 1:
        db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("supplier_group:" + sup, str(groups_used.pop())))
    doc_id = db.execute("INSERT INTO purchase_docs(supplier,number,date,total,lines,file_name) VALUES(?,?,?,?,?,?)",
                        (sup, number, d, b.get("total"), res["in"], b.get("file_name", ""))).lastrowid
    db.commit()
    if b.get("to_onfact"):
        db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("supplier_onfact:" + sup, "1"))
        db.commit()
        booked = []
        for l in b["lines"]:
            if l.get("action") == "skip":
                continue
            pid = l.get("product_id")
            if not pid and l.get("code"):
                r_ = db.execute("SELECT product_id FROM supplier_codes WHERE supplier=? AND code=?", (sup, l["code"])).fetchone()
                pid = r_[0] if r_ else None
            booked.append(dict(l, product_id=pid))
        try:
            r = purchase_to_onfact(db, sup, number, d, booked, b.get("pdf"), b.get("file_name"), float(b.get("vat_rate") or 0))
            db.execute("UPDATE purchase_docs SET onfact_id=? WHERE id=?", (r["onfact_id"], doc_id))
            db.commit()
            res["onfact"] = r
        except RuntimeError as e:
            res["onfact_error"] = str(e)
    elif b.get("supplier"):
        db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("supplier_onfact:" + sup, "0"))
        db.commit()
    return res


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
            gui = os.path.basename(sys.executable).lower() == "pythonw.exe"
            subprocess.Popen([sys.executable, os.path.join(BASE, "app.py")], cwd=BASE, env=env,
                             creationflags=subprocess.DETACHED_PROCESS if gui else subprocess.CREATE_NEW_CONSOLE)
        else:  # Mac/Linux: los van het Terminal-venster, anders sluit macOS ze mee af
            log = open(os.path.join(HOME, "stockbeheer.log"), "a")
            subprocess.Popen([sys.executable, os.path.join(BASE, "app.py")], cwd=BASE, env=env,
                             start_new_session=True, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        os._exit(0)
    threading.Thread(target=go, daemon=True).start()


# ---------------------------------------------------------------- snelkoppeling (Windows)
ICON_ICO = (
    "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"
)


def gui_python():
    """pythonw.exe start zonder zwart venster (zit bij de meegeleverde Python)."""
    w = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return w if os.path.exists(w) else sys.executable


def make_shortcut(db):
    if os.name != "nt":
        raise RuntimeError("Een snelkoppeling op het bureaublad maken kan alleen op Windows")
    ico = os.path.join(HOME, "stockbeheer.ico")
    with open(ico, "wb") as f:
        f.write(base64.b64decode("".join(ICON_ICO)))
    name = (get_setting(db, "company_name", "") or "").strip()
    env = dict(os.environ, SB_TARGET=gui_python(), SB_ARGS=f'"{os.path.join(BASE, "app.py")}"', SB_DIR=BASE, SB_ICON=ico,
               SB_NAME=("Stockbeheer " + name).strip())
    ps = ("$d=[Environment]::GetFolderPath('Desktop');"
          "$s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d ($env:SB_NAME + '.lnk')));"
          "$s.TargetPath=$env:SB_TARGET;$s.Arguments=$env:SB_ARGS;$s.WorkingDirectory=$env:SB_DIR;"
          "$s.IconLocation=$env:SB_ICON;$s.Description='Stockbeheer';$s.Save();Write-Output $d")
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps], env=env,
                       capture_output=True, text=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        raise RuntimeError("Snelkoppeling maken mislukt: " + (r.stderr or r.stdout).strip()[:200])
    return {"ok": True, "name": env["SB_NAME"]}


# ---------------------------------------------------------------- eigen venster + vanzelf afsluiten
def browser_candidates():
    if os.name == "nt":
        env = os.environ.get
        return [os.path.join(env("LOCALAPPDATA", ""), r"Google\Chrome\Application\chrome.exe"),
                os.path.join(env("PROGRAMFILES", ""), r"Google\Chrome\Application\chrome.exe"),
                os.path.join(env("PROGRAMFILES(X86)", ""), r"Google\Chrome\Application\chrome.exe"),
                os.path.join(env("PROGRAMFILES(X86)", ""), r"Microsoft\Edge\Application\msedge.exe"),
                os.path.join(env("PROGRAMFILES", ""), r"Microsoft\Edge\Application\msedge.exe")]
    if sys.platform == "darwin":
        return ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]
    return ["/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/microsoft-edge"]


def open_ui(url):
    """Open Stockbeheer in een eigen venster (zonder tabbladen), los van de gewone browser."""
    if os.environ.get("NO_BROWSER"):
        return
    try:
        db_ = Handler.db
        app_mode = (get_setting(db_, "app_window", "1") if db_ else "1") != "0"
    except Exception:
        app_mode = True
    if app_mode:
        exe = next((b for b in browser_candidates() if b and os.path.exists(b)), None)
        if exe:
            profile = os.path.join(HOME, "venster")  # eigen profiel = eigen venster, sluit niet mee met de gewone browser
            args = [exe, f"--app={url}", f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                    "--window-size=1400,900", "--disable-features=Translate"]
            try:
                kw = {"creationflags": subprocess.DETACHED_PROCESS} if os.name == "nt" else {"start_new_session": True}
                subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
                return
            except Exception as e:
                print("Eigen venster openen mislukt, gewone browser wordt gebruikt:", e)
    webbrowser.open(url)


ALIVE = {"last": None, "bye": None}
SERVER = {"srv": None}


def watchdog():
    """Stopt het programma (met back-up) als er geen venster meer open is."""
    prev = time.time()
    while True:
        time.sleep(3)
        now = time.time()
        if now - prev > 20:  # pc stond in slaapstand: opnieuw beginnen tellen
            if ALIVE["last"]:
                ALIVE["last"] = now
            ALIVE["bye"] = None
        prev = now
        gone = (ALIVE["bye"] and now > ALIVE["bye"]) or (ALIVE["last"] and now - ALIVE["last"] > 150)
        if gone and not RESTARTING and SERVER["srv"]:
            print("Geen venster meer open: Stockbeheer sluit af")
            SERVER["srv"].shutdown()
            return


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
            if u.path == "/favicon.ico":
                return self.send(200, base64.b64decode("".join(ICON_ICO)), "image/x-icon")
            if u.path in ("/", "/index.html"):
                with open(os.path.join(RES, "static", "index.html"), "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            with LOCK:
                res = self.api(method, u.path, qs, db)
            if isinstance(res, tuple) and res[0] == "html":
                return self.send(200, res[1], "text/html; charset=utf-8")
            if isinstance(res, tuple) and res[0] == "xlsx":
                return self.send(200, res[2], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                 {"Content-Disposition": f'attachment; filename="{res[1]}"'})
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
        if m == "GET" and path == "/api/export/stock.xlsx":
            return ("xlsx", f"Stocklijst_{date.today().isoformat()}.xlsx", stock_xlsx(db, g, qs.get("instock") == "1"))
        if m == "GET" and path == "/api/export/quarter.xlsx":
            y = qs.get("year", date.today().year)
            return ("xlsx", f"Kwartaaloverzicht_{y}.xlsx", quarter_xlsx(db, g, y))
        if m == "GET" and path == "/api/export/low.xlsx":
            return ("xlsx", f"Lage_stock_{date.today().isoformat()}.xlsx", low_xlsx(db))
        if m == "GET" and path == "/api/count/sheet.xlsx":
            data, gname = count_xlsx(db, g, qs.get("instock") == "1", qs.get("date") or date.today().isoformat())
            return ("xlsx", f"Tellijst_{gname}_{qs.get('date') or date.today().isoformat()}.xlsx".replace(" ", "_").replace("/", "-"), data)
        if m == "GET" and path == "/tellijst":
            return ("html", count_print_html(db, g, qs.get("instock") == "1", qs.get("date") or date.today().isoformat()))
        if m == "POST" and path == "/api/count/import":
            return count_import(db, self.body()["data"])
        if m == "GET" and path == "/api/export/stock.csv":
            data = products(db, g, instock=qs.get("instock") == "1")
            return ("stocklijst.csv", to_csv(
                ["Productgroep", "Artikel", "Kleur", "Code", "Aankoopprijs", "Stock", "Waarde", "Minimum"],
                [[p["group_name"], p["name"], p["color"], p["code"], p["purchase_price"], p["stock"],
                  round(p["stock"] * p["purchase_price"], 2), p["min_stock"] if p["min_active"] else ""] for p in data]))
        if m == "GET" and path == "/api/export/quarter.csv":
            data = quarter_overview(db, g, qs.get("year", date.today().year))
            hdr = ["Artikel", "Kleur", "IKP", "Begin"] + [f"{a} K{q}" for q in range(1, 5) for a in ("In", "Uit", "Rest")] + ["In jaar", "Uit jaar", "Correcties", "Eind", "Waarde"]
            return ("kwartaaloverzicht.csv", to_csv(hdr, [[r["name"], r["color"], r["price"], r["begin"]] +
                    [r[f"{a}{q}"] for q in range(1, 5) for a in ("in", "out", "rest")] + [r["in_y"], r["out_y"], r["corr"], r["end"], round(r["value"], 2)] for r in data]))
        if m == "GET" and path == "/api/settings":
            return {"version": VERSION, "windows": os.name == "nt", "app_window": get_setting(db, "app_window", "1") != "0", "has_previous": os.path.exists(os.path.join(BASE, "vorige_versie", "app.py")),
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
        if m == "GET" and path == "/api/sales":
            return {"since": get_setting(db, "sales_since", ""), "pending": sales_pending(db),
                    "done": rows(db.execute("SELECT kind, onfact_id, number, date, customer, status FROM onfact_docs WHERE status<>'open' ORDER BY date DESC LIMIT 30"))}
        if m == "POST" and path == "/api/sales/since":
            db.execute("INSERT OR REPLACE INTO settings VALUES('sales_since',?)", (self.body()["since"],))
            db.commit()
            return {"ok": True}
        if m == "POST" and path == "/api/sales/fetch":
            return start_job(sales_fetch, db)
        if m == "POST" and path == "/api/sales/apply":
            b = self.body()
            return sales_apply(db, b["kind"], int(b["onfact_id"]), b.get("choices"), bool(b.get("ignore")))
        if m == "POST" and path == "/api/purchase/onfact_delete":
            b = self.body()
            onfact_send(db, "DELETE", f"purchases/{int(b['onfact_id'])}.json", None)
            db.execute("UPDATE purchase_docs SET onfact_id=NULL WHERE onfact_id=?", (int(b["onfact_id"]),))
            db.commit()
            return {"ok": True}
        if m == "GET" and path == "/api/components":
            return rows(db.execute("SELECT c.child_id, c.qty, p.name, p.color, g.name AS group_name FROM components c JOIN products p ON p.id=c.child_id JOIN groups g ON g.id=p.group_id WHERE c.parent_id=?", (int(qs["product"]),)))
        if m == "POST" and path == "/api/components":
            b = self.body()
            par = int(b["product"])
            db.execute("DELETE FROM components WHERE parent_id=?", (par,))
            for c in b.get("items", []):
                if int(c["child_id"]) != par and float(c.get("qty") or 0) > 0:
                    db.execute("INSERT OR REPLACE INTO components VALUES(?,?,?)", (par, int(c["child_id"]), float(c["qty"])))
            db.commit()
            return {"ok": True}
        if m == "GET" and path == "/api/suppliers":
            return {"suppliers": suppliers(db), "groups": rows(db.execute("SELECT id, name, supplier FROM groups ORDER BY sort, name"))}
        if m == "POST" and path == "/api/suppliers/groups":
            for g_ in self.body().get("groups", []):
                db.execute("UPDATE groups SET supplier=? WHERE id=?", ((g_.get("supplier") or "").strip(), int(g_["id"])))
            db.commit()
            return {"ok": True}
        if m == "GET" and path == "/api/reorder":
            return reorder(db, qs.get("supplier", ""), float(qs.get("months") or 3))
        if m == "GET" and path == "/api/orders":
            return orders_list(db)
        if m == "POST" and path == "/api/orders":
            b = self.body()
            lines = [l for l in b.get("lines", []) if float(l.get("qty") or 0) > 0]
            if not lines:
                raise RuntimeError("Geen artikels met een aantal om te bestellen")
            oid = db.execute("INSERT INTO orders(supplier,ref,date,expected,note) VALUES(?,?,?,?,?)",
                             (b["supplier"].strip(), (b.get("ref") or "").strip(), b.get("date") or date.today().isoformat(),
                              b.get("expected") or None, b.get("note", ""))).lastrowid
            for l in lines:
                pr = db.execute("SELECT purchase_price FROM products WHERE id=?", (int(l["id"]),)).fetchone()[0] or 0
                db.execute("INSERT INTO order_lines(order_id,product_id,qty,price) VALUES(?,?,?,?)", (oid, int(l["id"]), float(l["qty"]), pr))
            db.commit()
            return {"id": oid}
        if path.startswith("/api/orders/") or path.startswith("/bestelling/"):
            parts = path.strip("/").split("/")
            oid = int((parts[2] if parts[0] == "api" else parts[1]).split(".")[0])
            if m == "GET" and parts[0] == "bestelling":
                return ("html", order_print_html(order_detail(db, oid), get_setting(db, "company_name", "Luyten Import")))
            if m == "GET" and path.endswith(".xlsx"):
                o = order_detail(db, oid)
                return ("xlsx", f"Bestelling_{(o['ref'] or o['id'])}_{o['supplier']}.xlsx".replace(" ", "_").replace("/", "-"), order_xlsx(o))
            if m == "GET":
                return order_detail(db, oid)
            if m == "POST" and parts[-1] == "receive":
                b = self.body()
                for l in b.get("lines", []):
                    got = float(l.get("received") or 0)
                    row = db.execute("SELECT product_id, received FROM order_lines WHERE id=? AND order_id=?", (int(l["id"]), oid)).fetchone()
                    if not row or got <= row[1]:
                        continue
                    if b.get("book"):
                        db.execute("INSERT INTO movements(product_id,date,qty,kind,note) VALUES(?,?,?,?,?)",
                                   (row[0], b.get("date") or date.today().isoformat(), got - row[1], "in", f"Ontvangst bestelling {oid}"))
                    db.execute("UPDATE order_lines SET received=? WHERE id=?", (got, int(l["id"])))
                close_if_done(db, oid)
                db.commit()
                return order_detail(db, oid)
            if m == "POST" and parts[-1] == "lines":  # lijn toevoegen, aantal wijzigen of verwijderen
                o_ = db.execute("SELECT status FROM orders WHERE id=?", (oid,)).fetchone()
                if not o_ or o_[0] != "open":
                    raise RuntimeError("Alleen een open bestelling kan aangepast worden")
                b = self.body()
                if b.get("add"):
                    pid, qty = int(b["add"]), float(b.get("qty") or 1)
                    ex = db.execute("SELECT id FROM order_lines WHERE order_id=? AND product_id=?", (oid, pid)).fetchone()
                    if ex:
                        db.execute("UPDATE order_lines SET qty=qty+? WHERE id=?", (qty, ex[0]))
                    else:
                        pr = db.execute("SELECT purchase_price FROM products WHERE id=?", (pid,)).fetchone()[0] or 0
                        db.execute("INSERT INTO order_lines(order_id,product_id,qty,price) VALUES(?,?,?,?)", (oid, pid, qty, pr))
                for l in b.get("update", []):
                    row = db.execute("SELECT received FROM order_lines WHERE id=? AND order_id=?", (int(l["id"]), oid)).fetchone()
                    if not row:
                        continue
                    q_ = float(l["qty"])
                    if q_ <= 0 and row[0] == 0:
                        db.execute("DELETE FROM order_lines WHERE id=?", (int(l["id"]),))
                    else:
                        db.execute("UPDATE order_lines SET qty=? WHERE id=?", (max(q_, row[0]), int(l["id"])))
                close_if_done(db, oid)
                db.commit()
                return order_detail(db, oid)
            if m == "POST" and parts[-1] == "status":
                st = self.body().get("status")
                if st not in ("open", "ontvangen", "geannuleerd"):
                    raise RuntimeError("Ongeldige status")
                db.execute("UPDATE orders SET status=? WHERE id=?", (st, oid))
                db.commit()
                return order_detail(db, oid)
            if m == "POST":
                b = self.body()
                db.execute("UPDATE orders SET ref=?, expected=?, note=? WHERE id=?", (b.get("ref", ""), b.get("expected") or None, b.get("note", ""), oid))
                db.commit()
                return order_detail(db, oid)
        if m == "GET" and path in ("/api/inventory", "/api/inventory.xlsx", "/inventaris"):
            inv = inventory(db, qs.get("date") or f"{date.today().year}-12-31",
                            [x for x in qs.get("groups", "").split(",") if x], qs.get("skipzero", "1") == "1")
            if path == "/api/inventory":
                return inv
            if path == "/inventaris":
                return ("html", inventory_print_html(inv))
            return ("xlsx", f"Inventaris_{inv['date']}.xlsx", inventory_xlsx(inv))
        if m == "POST" and path == "/api/purchase/parse":
            b = self.body()
            return purchase_preview(db, b.get("name", ""), b["data"])
        if m == "POST" and path == "/api/purchase/apply":
            return purchase_apply(db, self.body())
        if m == "GET" and path == "/api/purchase/docs":
            return rows(db.execute("SELECT * FROM purchase_docs ORDER BY id DESC LIMIT 50"))
        if m == "POST" and path == "/api/shortcut":
            return make_shortcut(db)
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
        if path == "/api/ping":
            ALIVE["last"], ALIVE["bye"] = time.time(), None
            return {"ok": True}
        if path == "/api/bye":
            ALIVE["bye"] = time.time() + 6  # herladen van de pagina stuurt meteen weer een ping
            return {"ok": True}
        if m == "POST" and path == "/api/window":
            db.execute("INSERT OR REPLACE INTO settings VALUES('app_window',?)", ("1" if self.body().get("on") else "0",))
            db.commit()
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
    if sys.stdout is None or sys.stderr is None:  # gestart zonder venster (pythonw)
        os.makedirs(HOME, exist_ok=True)
        sys.stdout = sys.stderr = open(os.path.join(HOME, "stockbeheer.log"), "a", buffering=1, encoding="utf-8")
    url = f"http://127.0.0.1:{PORT}"
    with socket.socket() as sck:  # draait het al? Dan enkel de browser openen
        if sck.connect_ex(("127.0.0.1", PORT)) == 0:
            open_ui(url)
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
    SERVER["srv"] = srv
    threading.Thread(target=watchdog, daemon=True).start()
    print(f"Stockbeheer draait op {url}  (sluit dit venster om te stoppen)")
    threading.Timer(0.8, lambda: open_ui(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    if RESTARTING:  # de nieuwe versie start; deze stopt zonder afsluit-back-up
        time.sleep(30)
    print("Stockbeheer afgesloten")


if __name__ == "__main__":
    main()
