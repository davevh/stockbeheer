"""Publiceert een nieuwe versie:  python publiceer.py 1.3.1 "Wat er nieuw is"
Zet het versienummer in app.py, maakt updates/stockbeheer-<versie>.zip,
zet update.json (met SHA-256) klaar en stuurt alles naar GitHub (git push)."""
import hashlib, json, os, re, subprocess, sys, zipfile

FILES = ("app.py", "start.bat", "static/index.html")
version, notes = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "")
os.chdir(os.path.dirname(os.path.abspath(__file__)))
run = lambda *c: subprocess.run(c, check=True, capture_output=True, text=True).stdout.strip()

src = open("app.py", encoding="utf-8").read()
src = re.sub(r'VERSION = "[^"]+"', f'VERSION = "{version}"', src, count=1)
open("app.py", "w", encoding="utf-8", newline="").write(src)
compile(src, "app.py", "exec")

os.makedirs("updates", exist_ok=True)
zname = f"updates/stockbeheer-{version}.zip"
with zipfile.ZipFile(zname, "w", zipfile.ZIP_DEFLATED) as z:
    for f in FILES:
        z.write(f, f)
sha = hashlib.sha256(open(zname, "rb").read()).hexdigest()

url = run("git", "remote", "get-url", "origin")
repo = re.sub(r"(\.git)?$", "", url.split("github.com/")[1].replace(":", "/"))
manifest = {"version": version, "notes": notes,
            "url": f"https://raw.githubusercontent.com/{repo}/main/{zname}", "sha256": sha}
json.dump(manifest, open("update.json", "w", encoding="utf-8"), indent=2, ensure_ascii=False)

run("git", "add", *FILES, zname, "update.json")
msg = f"Versie {version}" + (f": {notes}" if notes else "")
if os.environ.get("COMMIT_TRAILER"):
    msg += "\n\n" + os.environ["COMMIT_TRAILER"]
run("git", "commit", "-m", msg)
subprocess.run(["git", "push"], check=True)
print(f"Gepubliceerd: versie {version}")
