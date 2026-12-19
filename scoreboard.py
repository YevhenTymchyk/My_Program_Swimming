#!/usr/bin/env python3
"""
Табло плавання: запускає локальний сервер і відкриває два вікна.
  1) Табло   - на весь екран на другому моніторі (LED-екран)
  2) Пульт   - вікно оператора на основному моніторі

Запуск:  py scoreboard.py            (або подвійний клік на start.bat)
Опції:   --monitor 2   номер монітора для табло (1 = основний)
         --port 8765   порт сервера
         --no-open     не відкривати вікна (лише сервер)
Потрібні тільки Python 3.8+ і Microsoft Edge або Google Chrome.
"""
import argparse, json, os, queue, subprocess, sys, threading, time, webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from sources import QuantumLink, MeetDB, browse_file
import updater

BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(BASE, "static")
STATE_FILE = os.path.join(BASE, "state.json")
CONFIG_FILE = os.path.join(BASE, "config.json")

DEFAULT_STATE = {
    "mode": "results",          # results | flag | pool | warmup | alert | blank
    "prevMode": "results",
    "heat": {"event": "200 м комплексне плавання – чоловіки", "heat": 1,
             "lanes": [{"lane": i, "name": "", "club": "", "time": None, "place": None} for i in range(1, 9)],
             "start": None, "stopped": None, "phase": "list"},
    "pool": {"title": "Чемпіонат області з плавання", "name": "Басейн «Назва»",
             "details": "25 м · 8 доріжок", "water": "27", "text": ""},
    "warmup": {"end": None, "text": "Розминка для учасників"},
    "alert": {"since": None, "text": "Просимо всіх пройти до укриття"},
    "flag": {"text": ""},
    "quantum": {"connected": False, "sim": False},
    "conn": {},
    "board": {"fullscreen": True},
}

lock = threading.Lock()
clients = []


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
        merged = json.loads(json.dumps(DEFAULT_STATE))
        deep_merge(merged, s)
        return merged
    except Exception:
        return json.loads(json.dumps(DEFAULT_STATE))


def deep_merge(dst, src):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v)
        else:
            dst[k] = v


state = load_state()


def save_state():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def broadcast():
    data = json.dumps(state, ensure_ascii=False)
    for q in list(clients):
        q.put(data)


def apply_patch(patch):
    """Цю ж функцію пізніше викликатиме модуль, що читає дріт пульта Quantum."""
    with lock:
        deep_merge(state, patch)
        save_state()
    broadcast()


# ---------- підключення ----------
quantum = QuantumLink(lambda p: apply_patch(p))
mdb = MeetDB()


def heat_lanes(event_no, heat):
    """Склад запливу з бази: 8 доріжок (порожні, якщо бази немає)."""
    r = mdb.heat(event_no, heat) if mdb.status()["ok"] else {"event": "", "lanes": []}
    lanes = [{"lane": i, "name": "", "club": "", "code": "", "time": None, "place": None, "splits": [],
              "status": "", "reaction": None} for i in range(1, 9)]
    for l in r["lanes"]:
        if 1 <= l["lane"] <= 8:
            lanes[l["lane"] - 1].update(l)
    return r["event"], lanes


def on_quantum(ev):
    """Подія з пульта Quantum → стан табло.
    0 = заплив вибрано (склад з бази), 2S = старт (секундомір веде програма), 2A = дотик,
    3 = статус доріжки (DSQ/DNF/DNS), 1 = кінець запливу / офіційно."""
    mode, kind = ev.get("mode"), ev.get("kind")
    with lock:
        H = state.setdefault("heat", {})
        key = (ev.get("event"), ev.get("heat"))
        same = H.get("qkey") == list(key) or key[0] is None
        if mode == "0" or (mode == "2" and not same):
            if key[0] is None:
                return
            name, lanes = heat_lanes(*key)
            H.update({"event": name or f"№ {key[0]}", "heat": key[1], "lanes": lanes, "phase": "list",
                      "start": None, "stopped": None, "qkey": list(key)})
        lanes = H.get("lanes") or heat_lanes(*key)[1]
        H["lanes"] = lanes
        lane = next((l for l in lanes if l.get("lane") == ev.get("lane")), None)
        if mode == "2" and kind == "S":
            H.update({"phase": "race", "start": int(time.time() * 1000), "stopped": None})
            for l in lanes:
                l.update({"time": None, "place": None, "splits": [], "status": "", "reaction": None})
        elif mode == "2" and kind == "R" and lane is not None:
            # відрив від тумбочки: «+ 0.52» (мінус — фальстарт)
            txt = ev.get("text", "").replace(" ", "")
            try:
                lane["reaction"] = round(float(txt) * 1000)
            except ValueError:
                pass
        elif mode == "2" and kind == "I" and lane is not None and ev.get("ms") is not None:
            # проміжний час: коло × довжина басейну; зберігаємо за номером кола (дотики можуть прийти не по порядку)
            plen = mdb.pool_len or 50
            lap = ev.get("lap") or 1
            sp = [s for s in lane.get("splits") or [] if s.get("dist") != lap * plen]
            sp.append({"dist": lap * plen, "time": ev["ms"]})
            lane["splits"] = sorted(sp, key=lambda s: s["dist"])
            if H.get("phase") in ("list", None):
                H["phase"] = "race"
        elif mode == "2" and kind == "A" and lane is not None and ev.get("ms") is not None:
            # фініш (7B… — резервний час кнопкою, його не показуємо)
            lane["time"], lane["place"] = ev["ms"], ev.get("place")
            if H.get("phase") in ("list", None):
                H["phase"] = "race"
            done = [l for l in lanes if l.get("name") and l.get("time") is None and not l.get("status")]
            if not done or not any(l.get("name") for l in lanes):
                H["phase"] = "result"
            H["stopped"] = max(l["time"] for l in lanes if l.get("time") is not None)
        elif mode == "3" and lane is not None:
            st = ev.get("text", "").upper()
            lane["status"] = st if st in ("DSQ", "DNF", "DNS") else ""
        elif mode == "1":
            H["phase"] = "official"
        save_state()
    broadcast()


quantum.on_event = on_quantum


def load_config():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"baud": 9600, "format": "8N1"}


config = load_config()


def save_config():
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=1)


def conn_status():
    return {"serial": quantum.status(), "mdb": mdb.status(),
            "cfg": {k: config.get(k) for k in ("port", "baud", "format", "mdb")}}


def status_loop():
    last = None
    while True:
        cur = conn_status()
        cur_key = json.dumps(cur, sort_keys=True)
        if cur_key != last:
            last = cur_key
            with lock:
                state["conn"] = cur
                state["quantum"] = {"connected": cur["serial"]["receiving"], "sim": False}
            broadcast()
        time.sleep(1)


def pool_from_mdb():
    """Заповнює екран «Басейн» з бази. Порожні поля бази не затирають ручні."""
    m = {k: v for k, v in (mdb.meet or {}).items() if v}
    if m:
        apply_patch({"pool": m})
    return bool(m)


def api(path, q, body):
    try:
        return _api(path, q, body)
    except Exception as e:
        import traceback; traceback.print_exc()
        return {"ok": False, "error": f"Помилка програми: {type(e).__name__}: {e}"}


def _api(path, q, body):
    if path == "/api/ports":
        return QuantumLink.ports()
    if path == "/api/serial/connect":
        config.update({k: body[k] for k in ("port", "baud", "format") if k in body}); save_config()
        ok = quantum.connect(config["port"], config.get("baud", 9600), config.get("format", "8N1"))
        return {"ok": ok, "error": quantum.error}
    if path == "/api/serial/disconnect":
        quantum.disconnect(); return {"ok": True}
    if path == "/api/board/fullscreen":
        if not board_win.browser:
            return {"ok": False, "error": "Вікно табло відкрите не програмою"}
        threading.Thread(target=board_win.set_fullscreen, args=(bool(body.get("on")),), daemon=True).start()
        return {"ok": True}
    if path == "/api/update/check":
        return updater.check()
    if path == "/api/update/apply":
        r = updater.apply()
        if r.get("ok"):
            threading.Timer(1.0, restart_event.set).start()
        return r
    if path == "/api/raw":
        return {"text": quantum.raw_text()}
    if path == "/api/mdb/browse":
        return {"path": browse_file()}
    if path == "/api/mdb/open":
        config["mdb"] = body.get("path", "")
        if "password" in body:
            config["mdb_password"] = body["password"]
        save_config()
        ok = mdb.open(config["mdb"], config.get("mdb_password", ""))
        if ok:
            pool_from_mdb()
        return {"ok": ok, "error": mdb.error, "info": mdb.info}
    if path == "/api/pool/from-mdb":
        if not mdb.status()["ok"]:
            return {"ok": False, "error": "База не підключена: " + (mdb.error or "відкрийте її на вкладці «Підключення»")}
        ok = pool_from_mdb()
        return {"ok": ok, "error": "" if ok else "У базі не знайшлося назви змагань чи басейну. Надішліть schema.txt з папки програми."}
    if path == "/api/mdb/tree":
        return mdb.tree()
    if path == "/api/mdb/heat":
        try:
            ev, ht = int(q.get("event", ["0"])[0]), int(q.get("heat", ["0"])[0])
        except ValueError:
            return {"error": "Невірний номер"}
        return mdb.heat(ev, ht)
    if path == "/api/mdb/show":
        if not mdb.status()["ok"]:
            return {"ok": False, "error": "База не підключена: " + (mdb.error or "відкрийте її на вкладці «Підключення»")}
        try:
            key = (int(body.get("event", 0)), int(body.get("heat", 0)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "Не обрано програму або заплив"}
        name, lanes = heat_lanes(*key)
        count = sum(1 for l in lanes if l.get("name"))
        if not count:
            return {"ok": False, "error": f"У базі немає спортсменів для № {key[0]} заплив {key[1]}"}
        apply_patch({"mode": "results", "heat": {"event": name, "heat": key[1], "lanes": lanes, "qkey": list(key),
                              "phase": "list", "start": None, "stopped": None}})
        return {"ok": True, "count": count}
    return None


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_file(self, name, ctype):
        try:
            with open(os.path.join(STATIC, name), "rb") as f:
                body = f.read()
        except FileNotFoundError:
            self.send_error(404); return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path); p = u.path
        if p.startswith("/api/"):
            r = api(p, parse_qs(u.query), {})
            return self.send_json(r) if r is not None else self.send_error(404)
        if p in ("/", "/control"):
            return self.send_file("control.html", "text/html; charset=utf-8")
        if p in ("/board", "/board.html"):
            return self.send_file("board.html", "text/html; charset=utf-8")
        if p.startswith("/fonts/"):
            name = os.path.basename(p)
            ctype = "text/css" if name.endswith(".css") else "font/woff2"
            return self.send_file(os.path.join("fonts", name), ctype)
        if p == "/state":
            body = json.dumps(state, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers(); self.wfile.write(body); return
        if p == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            q = queue.Queue()
            q.put(json.dumps(state, ensure_ascii=False))
            clients.append(q)
            try:
                while True:
                    try:
                        data = q.get(timeout=15)
                        self.wfile.write(f"data: {data}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except Exception:
                pass
            finally:
                clients.remove(q)
            return
        self.send_error(404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        if self.path.startswith("/api/"):
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                body = {}
            r = api(self.path, {}, body if isinstance(body, dict) else {})
            return self.send_json(r) if r is not None else self.send_error(404)
        if self.path != "/state":
            return self.send_error(404)
        try:
            patch = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(patch, dict):
                raise ValueError
        except Exception:
            return self.send_error(400)
        apply_patch(patch)
        self.send_response(204); self.end_headers()


# ---------- монітори та вікна ----------
def monitors():
    """Список моніторів [(x, y, w, h, primary)], основний перший. Лише Windows."""
    if sys.platform != "win32":
        return [(0, 0, 1920, 1080, True)]
    import ctypes
    from ctypes import wintypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try: ctypes.windll.user32.SetProcessDPIAware()
        except Exception: pass

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]
    res = []
    Proc = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HMONITOR, wintypes.HDC,
                              ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

    def cb(h, hdc, rc, lp):
        mi = MONITORINFO(); mi.cbSize = ctypes.sizeof(MONITORINFO)
        ctypes.windll.user32.GetMonitorInfoW(h, ctypes.byref(mi))
        r = mi.rcMonitor
        res.append((r.left, r.top, r.right - r.left, r.bottom - r.top, bool(mi.dwFlags & 1)))
        return 1
    ctypes.windll.user32.EnumDisplayMonitors(None, None, Proc(cb), 0)
    res.sort(key=lambda m: (not m[4], m[0]))
    return res or [(0, 0, 1920, 1080, True)]


def find_browser():
    cands = [
        r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
        r"%LocalAppData%\Google\Chrome\Application\chrome.exe",
    ]
    for c in cands:
        p = os.path.expandvars(c)
        if os.path.isfile(p):
            return p
    return None


class BoardWindow:
    """Вікно табло. Повний екран = режим кіоску (без рамки й кнопок, не перетягується).
    Перемикання перезапускає вікно табло; якщо його закрили, воно відкривається знову."""

    def __init__(self):
        self.proc = None
        self.fullscreen = True
        self.browser = None
        self.url = ""
        self.mon = (0, 0, 1920, 1080, True)
        self.prof = ""
        self.lock = threading.Lock()
        self.stopping = False

    def setup(self, browser, url, mon, prof):
        self.browser, self.url, self.mon, self.prof = browser, url, mon, prof

    def _kill(self):
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                p.terminate()
            try: p.wait(timeout=5)
            except Exception: pass

    def launch(self):
        if not self.browser:
            return
        x, y, w, h, _ = self.mon
        args = [self.browser, f"--user-data-dir={self.prof}", "--no-first-run",
                "--disable-features=Translate", "--autoplay-policy=no-user-gesture-required",
                "--disable-pinch", "--overscroll-history-navigation=0", f"--window-position={x},{y}",
                # чіткість на LED: 1 піксель сторінки = 1 піксель табло, без кольорового ClearType
                "--force-device-scale-factor=1", "--disable-lcd-text"]
        if self.fullscreen:
            args += ["--kiosk", "--edge-kiosk-type=fullscreen", f"{self.url}/board"]
        else:
            args += [f"--app={self.url}/board", f"--window-size={max(640, w * 2 // 3)},{max(360, h * 2 // 3)}",
                     f"--window-position={x + w // 6},{y + h // 6}"]
        self.proc = subprocess.Popen(args)

    def set_fullscreen(self, on):
        with self.lock:
            if on == self.fullscreen and self.proc and self.proc.poll() is None:
                return
            self.fullscreen = bool(on)
            self._kill()
            time.sleep(0.8)
            self.launch()
        apply_patch({"board": {"fullscreen": self.fullscreen}})

    def watchdog(self):
        while not self.stopping:
            time.sleep(2)
            with self.lock:
                if self.browser and not self.stopping and (self.proc is None or self.proc.poll() is not None):
                    self.launch()

    def stop(self):
        self.stopping = True
        with self.lock:
            self._kill()


board_win = BoardWindow()
restart_event = threading.Event()
RESTART_FLAG = os.path.join(BASE, "restart.flag")
RESTART_CODE = 3


def open_windows(port, mon_index, control=True):
    mons = monitors()
    print("Монітори:")
    for i, m in enumerate(mons, 1):
        print(f"  {i}: {m[2]}x{m[3]} у позиції ({m[0]},{m[1]}){'  основний' if m[4] else ''}")
    board_mon = mons[min(mon_index, len(mons)) - 1] if mon_index else (mons[1] if len(mons) > 1 else mons[0])
    main = mons[0]
    if len(mons) == 1:
        print("Другий монітор не знайдено: табло відкриється на основному екрані (вимкніть повний екран у пульті).")
    br = find_browser()
    url = f"http://127.0.0.1:{port}"
    if not br:
        print("Edge/Chrome не знайдено, відкриваю у звичайному браузері.")
        webbrowser.open(url + "/board"); webbrowser.open(url + "/"); return
    prof = os.path.join(os.environ.get("TEMP", BASE), "swim_scoreboard")
    board_win.setup(br, url, board_mon, prof + "_board")
    board_win.fullscreen = len(mons) > 1
    with lock:
        state["board"] = {"fullscreen": board_win.fullscreen}
    board_win.launch()
    threading.Thread(target=board_win.watchdog, daemon=True).start()
    if not control:
        return
    time.sleep(1.0)
    mx, my, mw, mh, _ = main
    subprocess.Popen([br, f"--app={url}/", f"--user-data-dir={prof}_control", "--no-first-run",
                      f"--window-position={mx + 40},{my + 40}",
                      f"--window-size={max(1000, mw - 80)},{max(700, mh - 120)}"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--monitor", type=int, default=0)
    ap.add_argument("--no-open", action="store_true")
    ap.add_argument("--host", default="127.0.0.1",
                    help="0.0.0.0 - щоб пульт можна було відкрити з іншого комп'ютера в мережі")
    a = ap.parse_args()
    srv = ThreadingHTTPServer((a.host, a.port), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=status_loop, daemon=True).start()
    if config.get("port"):
        print("Підключаюсь до порту", config["port"], "OK" if quantum.connect(config["port"], config.get("baud", 9600), config.get("format", "8N1")) else quantum.error)
    if config.get("mdb"):
        ok = mdb.open(config["mdb"], config.get("mdb_password", ""))
        print("Відкриваю базу", config["mdb"], "OK" if ok else mdb.error)
        if ok:
            pool_from_mdb()
    print(f"Сервер табло працює: http://127.0.0.1:{a.port}  (пульт)  /board  (табло)")
    restarted = os.path.exists(RESTART_FLAG)
    if restarted:
        try: os.remove(RESTART_FLAG)
        except OSError: pass
    with lock:
        state["version"] = updater.local_version()
    print("Версія програми:", state["version"])
    if not a.no_open:
        open_windows(a.port, a.monitor, control=not restarted)
    print("Не закривайте це вікно, поки йдуть змагання. Ctrl+C - вихід.")
    try:
        while not restart_event.wait(1):
            pass
    except KeyboardInterrupt:
        pass
    board_win.stop()
    if restart_event.is_set():
        print("Оновлення встановлено, перезапускаю програму…")
        quantum.disconnect()
        srv.shutdown(); srv.server_close()
        with open(RESTART_FLAG, "w") as f:
            f.write("1")
        sys.exit(RESTART_CODE)


if __name__ == "__main__":
    for st in (sys.stdout, sys.stderr):
        try: st.reconfigure(encoding="utf-8", errors="replace")
        except Exception: pass
    main()
