"""Publiceert een nieuwe versie: python publiceer.py 1.3.1 "Wat er nieuw is"
Vereist git en de GitHub CLI (gh), ingelogd op de repository."""
import hashlib, json, os, re, subprocess, sys, zipfile

FILES = ("app.py", "start.bat", "static/index.html")
version, notes = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "")
here = os.path.dirname(os.path.abspath(__file__))
os.chdir(here)
run = lambda *c: subprocess.run(c, check=True, capture_output=True, text=True).stdout.strip()

src = open("app.py", encoding="utf-8").read()
src = re.sub(r'VERSION = "[^"]+"', f'VERSION = "{version}"', src, count=1)
open("app.py", "w", encoding="utf-8").write(src)
compile(src, "app.py", "exec")

os.makedirs("dist", exist_ok=True)
zpath = os.path.join("dist", "stockbeheer-update.zip")
with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
    for f in FILES:
        z.write(f, f)
sha = hashlib.sha256(open(zpath, "rb").read()).hexdigest()

repo = run("gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner")
tag = f"v{version}"
run("git", "add", *FILES)
if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode:
    run("git", "commit", "-m", f"Versie {version}")
    run("git", "push")
run("gh", "release", "create", tag, zpath, "--title", f"Stockbeheer {version}", "--notes", notes or f"Versie {version}")
manifest = {"version": version, "notes": notes,
            "url": f"https://github.com/{repo}/releases/download/{tag}/stockbeheer-update.zip", "sha256": sha}
json.dump(manifest, open("update.json", "w"), indent=2, ensure_ascii=False)
run("git", "add", "update.json")
run("git", "commit", "-m", f"update.json -> {version}")
run("git", "push")
print(f"Gepubliceerd: {tag}  ({repo})")
