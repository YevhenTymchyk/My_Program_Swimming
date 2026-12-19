"""
Джерела даних для табло:
  QuantumLink - читає COM-порт, куди йде дріт від пульта Quantum
  MeetDB      - читає базу Meet Manager (.mdb): склад запливів, прізвища, команди
Протокол Quantum ще розшифровуємо, тому зараз сирі дані пишуться у файл captures/*.bin,
а parse() - місце, куди додамо розбір.
"""
import os, threading, time, datetime

BASE = os.path.dirname(os.path.abspath(__file__))


def parse_time(txt):
    """«56.42», «1:13.32», «1:02:03.45» → мілісекунди; інакше None."""
    try:
        parts = txt.split(":")
        sec = float(parts[-1])
        mins = int(parts[-2]) if len(parts) > 1 else 0
        hrs = int(parts[-3]) if len(parts) > 2 else 0
        return round(((hrs * 60 + mins) * 60 + sec) * 1000)
    except (ValueError, IndexError):
        return None


class QuantumLink:
    def __init__(self, on_patch):
        self.on_patch = on_patch
        self.ser = None
        self.thread = None
        self.stop_flag = threading.Event()
        self.total = 0
        self.last_rx = 0
        self.tail = bytearray()
        self.error = ""
        self.port = None
        self.buf = bytearray()
        self.head = None
        self.on_event = None

    @staticmethod
    def ports():
        try:
            from serial.tools import list_ports
        except ImportError:
            return {"error": "Не встановлено pyserial. Перезапустіть start.bat, він доставить його сам."}
        return {"ports": [{"device": p.device, "desc": p.description} for p in list_ports.comports()]}

    def connect(self, port, baud=9600, fmt="8N1"):
        self.disconnect()
        try:
            import serial
        except ImportError:
            self.error = "Не встановлено pyserial"
            return False
        par = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN, "O": serial.PARITY_ODD}[fmt[1].upper()]
        try:
            self.ser = serial.Serial(port, baudrate=int(baud), bytesize=int(fmt[0]), parity=par,
                                     stopbits=int(fmt[2]), timeout=0.05)
        except Exception as e:
            self.error = f"Не вдалося відкрити {port}: {e}. Можливо, порт зайнятий іншою програмою."
            self.ser = None
            return False
        self.port, self.error, self.total = port, "", 0
        self.stop_flag.clear()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return True

    def disconnect(self):
        self.stop_flag.set()
        if self.thread:
            self.thread.join(timeout=1)
        if self.ser:
            try: self.ser.close()
            except Exception: pass
        self.ser, self.thread, self.port = None, None, None

    def _run(self):
        os.makedirs(os.path.join(BASE, "captures"), exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        f = open(os.path.join(BASE, "captures", f"quantum_{stamp}.bin"), "ab")
        try:
            while not self.stop_flag.is_set():
                try:
                    chunk = self.ser.read(4096)
                except Exception as e:
                    self.error = f"Зв'язок з портом втрачено: {e}"
                    break
                if chunk:
                    f.write(chunk); f.flush()
                    self.total += len(chunk)
                    self.last_rx = time.time()
                    self.tail = (self.tail + chunk)[-600:]
                    self.parse(chunk)
        finally:
            f.close()

    def parse(self, chunk):
        """Протокол виходу на табло Quantum (розібрано з запису 19.12):
        кадр = 01 … 04. Після 01 02 08 іде або заголовок, або рядок даних (починається з 0A).
        Заголовок (16 символів): [0] режим 0 вибрано / 2 заплив / 3 статус / 1 кінець,
          [1] тип S старт / A дотик, [6:12] «1» + № програми (3 цифри) + заплив (2), [15] місце.
        Дані: [доріжка] [коло] 02 [12 символів вирівняно праворуч: час або DSQ/DNF/DNS].
        Кадр 01 12 … 04 — сигнал «на зв'язку», без даних."""
        self.buf.extend(chunk)
        while True:
            a = self.buf.find(1)
            if a < 0:
                self.buf.clear(); return
            b = self.buf.find(4, a + 1)
            if b < 0:
                del self.buf[:a]
                if len(self.buf) > 512: self.buf.clear()
                return
            frame = bytes(self.buf[a + 1:b]); del self.buf[:b + 1]
            try:
                self._frame(frame)
            except Exception as e:  # кривий кадр не має зупиняти читання
                self.error = f"Не вдалося розібрати кадр {frame.hex(' ')}: {e}"

    def _frame(self, f):
        if len(f) < 3 or f[0] != 2 or f[1] != 8:
            return
        body = f[2:]
        if body[:1] == b"\n":
            if self.head is None:
                return
            head, self.head = self.head, None
            left, _, right = body[1:].partition(b"\x02")
            parts = left.decode("latin-1").split()
            ev = dict(head)
            ev["lane"] = int(parts[0]) if parts and parts[0].isdigit() else None
            ev["lap"] = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
            txt = right.decode("latin-1").strip()
            ev["text"] = txt
            ev["ms"] = parse_time(txt)
            if self.on_event:
                self.on_event(ev)
            return
        t = body.decode("latin-1")
        num = t[6:12].strip()
        ev = {"mode": t[:1], "kind": t[1:2].strip(), "code": t[3:5]}
        ev["event"] = int(num[-5:-2]) if len(num) >= 5 and num[-5:].isdigit() else None
        ev["heat"] = int(num[-2:]) if len(num) >= 2 and num[-2:].isdigit() else None
        pl = t[12:].strip()
        ev["place"] = int(pl) if pl.isdigit() and int(pl) > 0 else None
        self.head = ev

    def status(self):
        alive = bool(self.ser) and time.time() - self.last_rx < 5
        return {"port": self.port, "open": bool(self.ser), "receiving": alive,
                "bytes": self.total, "error": self.error}

    def raw_text(self):
        names = {2: "<STX>", 3: "<ETX>", 4: "<EOT>", 1: "<SOH>", 13: "<CR>", 10: "<LF>\n"}
        return "".join(chr(b) if 32 <= b < 127 else names.get(b, f"<{b:02X}>") for b in self.tail)


class MeetDB:
    """Читання бази Meet Manager через ODBC-драйвер Microsoft Access."""

    def __init__(self):
        self.path = None
        self.error = ""
        self.info = ""
        self.tables = []
        self.heats = {}      # (event_no, heat) -> [{lane, name, club}]
        self.events = {}     # event_no -> назва
        self.meet = {}       # дані про змагання й басейн для екрана «Басейн»
        self.evmeta = {}     # event_no -> {session, sorder, disc}
        self.evdist = {}     # event_no -> дистанція в метрах (для одного плавця)
        self.pool_len = 0    # 50 / 25, 0 = невідомо
        self.sessions = {}   # session key -> назва

    @staticmethod
    def drivers():
        try:
            import pyodbc
            return [d for d in pyodbc.drivers() if "Access" in d or "mdb" in d.lower()]
        except ImportError:
            return []

    def open(self, path, password=""):
        self.path, self.error, self.info, self.heats, self.events, self.tables, self.meet = path, "", "", {}, {}, [], {}
        self.evdist, self.pool_len = {}, 0
        self.evmeta, self.sessions = {}, {}
        if not os.path.isfile(path):
            self.error = "Файл не знайдено"
            return False
        try:
            import pyodbc
        except ImportError:
            self.error = "Не встановлено pyodbc. Перезапустіть start.bat."
            return False
        drv = self.drivers()
        if not drv:
            self.error = ("На комп'ютері немає драйвера Microsoft Access. Встановіть "
                          "«Microsoft Access Database Engine 2016 Redistributable» тієї ж розрядності, що й Python (зазвичай x64).")
            return False
        cs = f"DRIVER={{{drv[0]}}};DBQ={path};"
        if password:
            cs += f"PWD={password};"
        try:
            con = pyodbc.connect(cs, readonly=True, autocommit=True)
        except Exception as e:
            self.error = f"Не вдалося відкрити базу: {e}"
            return False
        try:
            cur = con.cursor()
            self.tables = sorted(t.table_name for t in cur.tables(tableType="TABLE"))
            low = {t.lower() for t in self.tables}
            if {"athlete", "club", "swimevent", "swimresult"} <= low:
                self._load_splash(cur)
            else:
                self._load_hytek(cur)
        except Exception as e:
            self.error = f"Базу відкрито, але структура незнайома: {e}"
        finally:
            self._dump_schema(cur)
            con.close()
        return not self.error

    def _load_hytek(self, cur):
        """Схема Hy-Tek Meet Manager: Athlete, Team, Event, Entry."""
        need = {"athlete", "team", "event", "entry"}
        low = {t.lower(): t for t in self.tables}
        if not need <= set(low):
            self.error = "Таблиці Hy-Tek не знайдено. Таблиці у файлі: " + ", ".join(self.tables)
            return

        def rows(table):
            cur.execute(f"SELECT * FROM [{low[table]}]")
            cols = [c[0].lower() for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

        teams = {t.get("team_no"): (t.get("team_name") or t.get("team_short") or t.get("team_abbr") or "").strip()
                 for t in rows("team")}
        aths = {a.get("ath_no"): a for a in rows("athlete")}
        strokes = {"A": "вільний стиль", "B": "на спині", "C": "брас", "D": "батерфляй", "E": "комплексне плавання"}
        sexes = {"M": "чоловіки", "F": "жінки", "W": "жінки", "B": "юнаки", "G": "дівчата", "X": "змішані"}
        ev_by_ptr = {}
        for e in rows("event"):
            no = e.get("event_no")
            name = f"{int(e.get('event_dist') or 0)} м {strokes.get(str(e.get('event_stroke') or '').upper(), '')}"
            sx = sexes.get(str(e.get("event_gender") or e.get("event_sex") or "").upper())
            if sx:
                name += f" – {sx}"
            ev_by_ptr[e.get("event_ptr")] = no
            self.events[no] = name.strip()
            self.sessions["Усі сесії"] = 0
            self.evmeta[no] = {"session": "Усі сесії", "disc": name.strip()}
        n = 0
        max_lane = 0
        for en in rows("entry"):
            no = ev_by_ptr.get(en.get("event_ptr"))
            for hk, lk in (("fin_heat", "fin_lane"), ("pre_heat", "pre_lane")):
                h, l = en.get(hk), en.get(lk)
                if h and l:
                    a = aths.get(en.get("ath_no"), {})
                    name = f"{(a.get('last_name') or '').strip()} {(a.get('first_name') or '').strip()}".strip()
                    self.heats.setdefault((no, int(h)), []).append(
                        {"lane": int(l), "name": name, "club": teams.get(a.get("team_no"), "")})
                    n += 1
                    max_lane = max(max_lane, int(l))
                    break
        self._load_meet(rows, low, max_lane)
        self.info = f"Подій: {len(self.events)}, спортсменів: {len(aths)}, команд: {len(teams)}, стартів у запливах: {n}"

    # ---------- SPLASH Meet Manager ----------
    def _load_splash(self, cur):
        low = {t.lower(): t for t in self.tables}

        def rows(table):
            if table not in low:
                return []
            cur.execute(f"SELECT * FROM [{low[table]}]")
            cols = [c[0].lower() for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

        def g(r, *ks, default=None):
            for k in ks:
                if r.get(k) not in (None, ""):
                    return r[k]
            return default

        crow = rows("club")
        clubs = {g(c, "clubid"): str(g(c, "shortname", "name", "code", default="")).strip() for c in crow}
        codes = {g(c, "clubid"): str(g(c, "code", "shortname", "name", default="")).strip() for c in crow}
        aths = {g(a, "athleteid"): a for a in rows("athlete")}
        stroke_names = {1: "вільний стиль", 2: "на спині", 3: "брас", 4: "батерфляй", 5: "комплексне плавання"}
        styles, sdist = {}, {}
        for s in rows("swimstyle"):
            try: sdist[g(s, "swimstyleid")] = int(g(s, "distance", default=0) or 0)
            except (TypeError, ValueError): pass
            dist, stroke, rc = g(s, "distance", default=0), g(s, "stroke", default=0), g(s, "relaycount", default=1)
            try:
                txt = f"{'%dx' % int(rc) if rc and int(rc) > 1 else ''}{int(dist)} м {stroke_names.get(int(stroke), '')}".strip()
            except (TypeError, ValueError):
                txt = ""
            styles[g(s, "swimstyleid")] = txt or str(g(s, "name", "uniquename", default="")).strip()
        genders = {1: "чоловіки", 2: "жінки", 3: "змішані", "M": "чоловіки", "F": "жінки", "X": "змішані"}
        sess = {}
        for se in rows("swimsession"):
            sid = g(se, "swimsessionid")
            num = g(se, "sessionnumber", "number", "sortcode")
            nm = str(g(se, "name", default="") or "").strip()
            day, tm = g(se, "startdate"), g(se, "daytime", "starttime")
            label = f"Сесія {num}" if num is not None else "Сесія"
            if hasattr(day, "strftime") and day.year > 1900:
                d = day.strftime("%d.%m")
                if d not in nm:
                    label += f" · {d}"
            if nm:
                label += f" · {nm}"
            if hasattr(tm, "strftime"):
                label += tm.strftime(" · %H:%M")
            try:
                order = int(num)
            except (TypeError, ValueError):
                order = 0
            sess[sid] = (order, label)
        ev_no = {}
        for e in rows("swimevent"):
            no = g(e, "eventnumber", "number", "sortcode")
            try:
                no = int(no)
            except (TypeError, ValueError):
                continue
            ev_no[g(e, "swimeventid")] = no
            name = styles.get(g(e, "swimstyleid"), "")
            gd = genders.get(g(e, "gender"))
            self.events[no] = f"{name} – {gd}" if gd and name else name
            so, sl = sess.get(g(e, "swimsessionid"), (0, "Усі сесії"))
            self.sessions[sl] = so
            self.evmeta[no] = {"session": sl, "disc": self.events[no]}
            self.evdist[no] = sdist.get(g(e, "swimstyleid"), 0)
        heats = {}
        for h in rows("heat"):
            heats[g(h, "heatid")] = (g(h, "swimeventid"), g(h, "heatnumber", "number", "heat"))
        n, max_lane = 0, 0

        def put(evid, heatid, lane, name, club, code=""):
            nonlocal n, max_lane
            ev, hn = heats.get(heatid, (evid, None))
            no = ev_no.get(ev if ev is not None else evid)
            try:
                hn, lane = int(hn), int(lane)
            except (TypeError, ValueError):
                return
            if no is None or lane <= 0:
                return
            self.heats.setdefault((no, hn), []).append({"lane": lane, "name": name, "club": club, "code": code})
            n += 1; max_lane = max(max_lane, lane)

        for r in rows("swimresult"):
            a = aths.get(g(r, "athleteid"), {})
            name = f"{str(g(a, 'lastname', default='')).strip()} {str(g(a, 'firstname', default='')).strip()}".strip()
            put(g(r, "swimeventid"), g(r, "heatid"), g(r, "lane", default=0), name, clubs.get(g(a, "clubid"), ""),
                codes.get(g(a, "clubid"), ""))
        for r in rows("relay"):
            club = clubs.get(g(r, "clubid"), "")
            put(g(r, "swimeventid"), g(r, "heatid"), g(r, "lane", default=0), club, "", codes.get(g(r, "clubid"), ""))
        # дані про змагання: BSGLOBAL зберігає налаштування парами «назва → значення»
        meet = {}
        glob = rows("bsglobal")
        kv = {}
        if glob and "name" in glob[0]:
            vcols = [c for c in glob[0] if c != "name" and not c.endswith("id")]
            pref = [c for c in ("value", "data", "val", "valuestr", "text", "string", "memo") if c in vcols]
            for x in glob:
                v = next((x[c] for c in (pref or vcols) if x.get(c) not in (None, "")), None)
                if isinstance(v, (bytes, bytearray)):
                    try: v = v.decode("utf-8")
                    except Exception: v = None
                kv[str(x["name"]).strip().lower()] = v
        elif glob:
            kv = {k: v for k, v in glob[0].items()}

        # SPLASH: налаштування змагань у записі MEETVALUES, рядки виду КЛЮЧ=ТИП;значення
        mv = {}
        raw = kv.get("meetvalues")
        if raw:
            for line in str(raw).replace("\r", "").split("\n"):
                if "=" in line:
                    k, v = line.split("=", 1)
                    mv[k.strip().upper()] = v.split(";", 1)[1].strip() if ";" in v else v.strip()

        def fuzzy(*parts_list):
            for parts in parts_list:
                for k, v in kv.items():
                    if v not in (None, "") and all(p in k for p in parts) and len(str(v)) < 200:
                        return str(v).strip()
            return ""
        course = (mv.get("COURSE") or fuzzy(("course",))).upper()
        length = "50 м" if course in ("1", "LCM", "L") else "25 м" if course in ("2", "3", "SCM", "S") else ""
        self.pool_len = 50 if length == "50 м" else 25 if length == "25 м" else 0
        lanes = mv.get("LANEMAX") or fuzzy(("lanemax",))
        meet["title"] = mv.get("NAME") or mv.get("NAMEEN") or fuzzy(("meet", "name"))
        place = [x for x in (mv.get("FACILITYNAME"), mv.get("CITY")) if x]
        meet["name"] = ", ".join(place) or fuzzy(("city",))
        meet["details"] = " · ".join(x for x in (length, f"{lanes} доріжок" if lanes else "") if x)
        self.meet = meet
        self.info = (f"SPLASH: подій {len(self.events)}, спортсменів {len(aths)}, клубів {len(clubs)}, "
                     f"стартів у запливах {n}")
        if not n:
            self.error = "Базу прочитано, але склад запливів не знайдено. Надішліть файл schema.txt з папки програми."

    def _dump_schema(self, cur):
        """Список таблиць і колонок (без даних спортсменів) у schema.txt, щоб налагодити читання."""
        try:
            out = []
            for t in self.tables:
                try:
                    cur.execute(f"SELECT * FROM [{t}] WHERE 1=0")
                    out.append(f"{t}: " + ", ".join(c[0] for c in cur.description))
                except Exception as e:
                    out.append(f"{t}: ? ({e})")
            for t in self.tables:
                if t.lower() in ("bsglobal", "swimstyle", "swimsession"):
                    cur.execute(f"SELECT * FROM [{t}]")
                    cols = [c[0] for c in cur.description]
                    out.append(f"\n--- {t} ---")
                    for r in cur.fetchmany(40):
                        out.append(" | ".join(f"{c}={v}" for c, v in zip(cols, r) if not isinstance(v, (bytes, bytearray))))
            out.append("\n--- результат ---\n" + (self.info or "") + "\n" + (self.error or ""))
            out.append("\nприклад запливу: " + repr(next(iter(self.heats.items()), None)))
            with open(os.path.join(BASE, "schema.txt"), "w", encoding="utf-8") as f:
                f.write("\n".join(out))
        except Exception:
            pass

    def _load_meet(self, rows, low, max_lane):
        if "meet" not in low:
            return
        r = (rows("meet") or [{}])[0]
        pick = lambda *ks: next((str(r[k]).strip() for k in ks if r.get(k) not in (None, "")), "")
        course = pick("meet_course", "course").upper()
        length = {"S": "25 м", "1": "25 м", "L": "50 м", "3": "50 м", "Y": "25 ярдів", "2": "25 ярдів"}.get(course, "")
        lanes = pick("meet_lanes", "lanes")
        details = " · ".join(x for x in (length, f"{lanes} доріжок" if lanes else "") if x)
        self.meet = {"title": pick("meet_name1", "meet_name", "meet_name2"),
                     "name": pick("meet_location", "meet_city", "meet_site"),
                     "details": details}

    def tree(self):
        """Лише те, що є в базі: сесії → дисципліни → номери програми → запливи."""
        hs = {}
        for (no, h) in self.heats:
            hs.setdefault(no, set()).add(h)
        evs = [{"no": no, "session": m["session"], "disc": m["disc"], "heats": sorted(hs[no])}
               for no, m in self.evmeta.items() if no in hs]
        evs.sort(key=lambda e: (self.sessions.get(e["session"], 0), e["no"]))
        ses = sorted({e["session"] for e in evs}, key=lambda s: self.sessions.get(s, 0))
        return {"sessions": ses, "events": evs}

    def heat(self, event_no, heat):
        return {"event": self.events.get(event_no, ""), "lanes": sorted(self.heats.get((event_no, heat), []),
                                                                      key=lambda x: x["lane"])}

    def status(self):
        return {"path": self.path, "ok": bool(self.path) and not self.error, "error": self.error, "info": self.info}


def browse_file():
    """Відкриває вікно вибору файлу Windows на цьому комп'ютері."""
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk(); root.withdraw(); root.attributes("-topmost", True)
        p = filedialog.askopenfilename(title="Оберіть базу Meet Manager",
                                       filetypes=[("Meet Manager", "*.mdb"), ("Усі файли", "*.*")])
        root.destroy()
        return p or ""
    except Exception:
        return ""
