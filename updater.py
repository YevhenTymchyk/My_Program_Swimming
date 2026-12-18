"""Оновлення програми з інтернету: завантажує архів, замінює файли програми, зберігає налаштування."""
import io, json, os, shutil, ssl, urllib.request, zipfile

BASE = os.path.dirname(os.path.abspath(__file__))
KEEP = {"config.json", "state.json", "schema.txt", "update.json", "captures", "restart.flag"}


def local_version():
    try:
        with open(os.path.join(BASE, "VERSION"), encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return "?"


def settings():
    try:
        with open(os.path.join(BASE, "update.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _get(url, timeout=30):
    h = {"User-Agent": "swim-scoreboard-updater", "Cache-Control": "no-cache"}
    tok = settings().get("token")
    if tok:  # для приватного репозиторію GitHub: токен лише з правом читання
        h["Authorization"] = f"Bearer {tok}"
    if "api.github.com" in url and "/contents/" in url:
        h["Accept"] = "application/vnd.github.raw"
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as r:
        return r.read()


def check():
    s = settings()
    if s.get("repo"):  # API GitHub віддає свіжу версію одразу, raw-адреса кешується до 5 хвилин
        s["version_url"] = f"https://api.github.com/repos/{s['repo']}/contents/VERSION?ref=main"
    if not s.get("version_url"):
        return {"ok": False, "local": local_version(), "error": "Адресу оновлень ще не налаштовано (update.json)"}
    try:
        remote = _get(s["version_url"] + ("&" if "?" in s["version_url"] else "?") + f"t={int(__import__('time').time())}", 15).decode("utf-8").strip()
    except Exception as e:
        return {"ok": False, "local": local_version(), "error": f"Немає зв'язку з сервером оновлень: {e}"}
    return {"ok": True, "local": local_version(), "remote": remote, "newer": remote != local_version()}


def apply():
    s = settings()
    if s.get("token") and s.get("repo"):
        s["zip_url"] = f"https://api.github.com/repos/{s['repo']}/zipball/main"
    if not s.get("zip_url"):
        return {"ok": False, "error": "Адресу оновлень ще не налаштовано (update.json)"}
    try:
        data = _get(s["zip_url"], 120)
        z = zipfile.ZipFile(io.BytesIO(data))
    except Exception as e:
        return {"ok": False, "error": f"Не вдалося завантажити оновлення: {e}"}
    # знаходимо папку, де лежить scoreboard.py
    root = None
    for n in z.namelist():
        if n.endswith("scoreboard.py") and n.count("/") <= 2:
            root = n[: -len("scoreboard.py")]
            break
    if root is None:
        return {"ok": False, "error": "В архіві оновлення немає scoreboard.py"}
    count = 0
    for n in z.namelist():
        if not n.startswith(root) or n.endswith("/"):
            continue
        rel = n[len(root):]
        if not rel or rel.split("/")[0] in KEEP or ".." in rel.split("/"):
            continue
        dst = os.path.join(BASE, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + ".new"
        with z.open(n) as src, open(tmp, "wb") as out:
            shutil.copyfileobj(src, out)
        os.replace(tmp, dst)
        count += 1
    return {"ok": True, "files": count, "version": local_version()}
