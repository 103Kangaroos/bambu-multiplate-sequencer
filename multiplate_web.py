#!/usr/bin/env python3
"""
Browser UI for multiplate.py.

Starts a small web server on this computer only (127.0.0.1) and opens the page in your browser.
Nothing is sent anywhere else. Close the console window (or press Ctrl+C) to stop it.

    py multiplate_web.py [--port 8765] [--no-browser]
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
import webbrowser
import zipfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import multiplate as mp
import multiplate_filaments as mf

HERE = Path(__file__).resolve().parent
WEB = HERE / "web"
SETTINGS = Path(os.environ.get("APPDATA", Path.home())) / "BambuMultiplate" / "settings.json"
DEFAULT_OUT = Path.home() / "Downloads"
TOKEN = secrets.token_urlsafe(16)          # every API call must carry it: other web pages cannot
UPLOADS = Path(tempfile.mkdtemp(prefix="multiplate_web_"))

LOCK = threading.Lock()
PLATES: dict[str, mp.Plate] = {}           # uid -> loaded plate (copy 1)
WRITTEN: set[str] = set()                  # files this server wrote (the only ones it will open/serve)
LAUNCHED: dict[int, subprocess.Popen] = {}  # Bambu Studio windows opened from here, by process id
_next = [0]


# ----------------------------------------------------------------------------- settings
def load_settings() -> dict:
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"Ignoring settings file {SETTINGS}: {e}")
        return {}


def save_settings(d: dict):
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps(d, indent=2), encoding="utf-8")


def options_json() -> dict:
    s = load_settings()
    o = mp.Options.from_json(s.get("options", {}))
    d = o.to_json()
    d["out_dir"] = s.get("out_dir") or str(DEFAULT_OUT)
    d["default_wait"] = int(s.get("default_wait", 60))
    d["defaults"] = {"plate_gap_template": mp.DEFAULT_PLATE_GAP_TEMPLATE,
                     "object_gap_template": mp.DEFAULT_OBJECT_GAP_TEMPLATE}
    return d


def options_from(d: dict) -> mp.Options:
    o = mp.Options.from_json({k: v for k, v in d.items() if k in mp.Options().__dict__})

    def num(name, allow_none=False, cast=float):
        v = getattr(o, name)
        if v in (None, "") and allow_none:
            setattr(o, name, None)
            return
        try:
            setattr(o, name, cast(v))
        except (TypeError, ValueError):
            raise mp.MergeError(f"'{name.replace('_', ' ')}' must be a number (got '{v}').")
    for n in ("park_x", "park_y", "retract"):
        num(n, True)
    for n in ("plate_lift", "object_lift", "purge_shift"):
        num(n)
    for n in ("nozzle_standby", "object_standby"):
        num(n, cast=int)
    o.purge = bool(o.purge)
    return o


# ----------------------------------------------------------------------------- plates
def sliced_profile(p: mp.Plate, slot: str | None) -> str:
    names = [n.strip('"') for n in p.config.get("filament_settings_id", "").split(";")]
    i = int(slot or 1) - 1
    return names[i] if i < len(names) else ""


def plate_info(uid: str, p: mp.Plate) -> dict:
    names = dict(p.objects)
    x0, y0, x1, y1 = mp.printable_area(p.config)
    return {
        "uid": uid, "file": p.source.name, "index": p.index, "name": p.name, "label": p.label,
        "by_object": p.by_object, "printer": p.printer_model, "bed_type": p.bed_type,
        "nozzle": p.config.get("nozzle_diameter", "").split(",")[0],
        "minutes": round(p.prediction / 60, 1), "weight": p.weight,
        "nozzle_temp": p.start_nozzle_temp, "bed_temp": p.start_bed_temp,
        "filaments": [{"slot": f.get("id"), "id": f.get("tray_info_idx"), "profile": sliced_profile(p, f.get("id")),
                       "type": f.get("type"), "color": f.get("color"), "g": f.get("used_g")} for f in p.filaments],
        "objects": [{"id": oid, "name": names.get(oid, f"object {oid}"), "bbox": p.footprints[oid]}
                    for oid in p.object_order],
        "gaps": [{"from": b.obj_from, "to": b.obj_to} for b in p.boundaries],
        "bed": [x0, y0, x1, y1], "height": mp.first_float(p.config.get("printable_height"), 250),
        "park": mp.auto_park(p.config), "has_thumb": "plate_{n}.png" in p.images,
        "has_purge": bool(p.purge_block), "rib_overlap": p.rib_overlap, "ribs": True,
    }


def load_upload(name: str, data: bytes) -> list[dict]:
    d = UPLOADS / secrets.token_hex(4)
    d.mkdir()
    path = d / Path(name).name
    path.write_bytes(data)
    return load_path(path)


def load_path(path: Path, log=mp.log_default) -> list[dict]:
    if path.suffix.lower() != ".3mf" or not path.is_file():
        raise mp.MergeError(f"{path} is not a 3MF file on this computer.")
    plates = mp.load_3mf(path, log)
    out = []
    with LOCK:
        for p in plates:
            _next[0] += 1
            uid = str(_next[0])
            PLATES[uid] = p
            out.append(plate_info(uid, p))
    return out


# ----------------------------------------------------------------------------- files from Make a 3MF
class Inbox:
    """Watches Downloads for 3MF files saved by the slice viewer's Make a 3MF page, slices them in the background
    (Bambu Studio's command line, no window) and hands them to the page."""
    FOLDER = DEFAULT_OUT
    MARK = b"Made with Make a 3MF"     # the page writes this as the project description
    GRACE = 600                        # also take files saved up to this many seconds before the program started

    def __init__(self):
        self.on = bool(load_settings().get("watch", True))
        self.since = time.time() - self.GRACE
        self.seen: dict[tuple, bool] = {}
        self.sizes: dict[Path, tuple] = {}
        self.ready: list[dict] = []        # the latest version of each file, numbered: every page gets them all
        self.count = 0
        self.working = ""
        self.url = ""                      # the page, opened again if a file arrives and no page is there
        self.asked = time.time()           # when a page last asked for files

    def is_ours(self, path: Path) -> bool:
        with zipfile.ZipFile(path) as z:
            with z.open("3D/3dmodel.model") as f:
                return self.MARK in f.read(8192)

    def scan(self):
        new = []
        for path in self.FOLDER.glob("*.3mf"):
            if path.name.lower().endswith(".gcode.3mf"):
                continue
            st = path.stat()
            key = (path, st.st_mtime_ns, st.st_size)
            if st.st_mtime < self.since or key in self.seen:
                continue
            if self.sizes.get(path) != key:      # still being written: look again next time
                self.sizes[path] = key
                continue
            self.seen[key] = True
            try:
                if self.is_ours(path):
                    new.append((st.st_mtime, path))
            except (OSError, KeyError, zipfile.BadZipFile):
                pass
        for _, path in sorted(new):
            self.take(path)

    def take(self, path: Path):
        self.working = path.name
        if self.url and time.time() - self.asked > 90:   # a page in the background still asks once a minute
            self.asked = time.time()
            webbrowser.open(self.url)
        item, notes = {"name": path.name}, []
        try:
            item["plates"] = load_path(path, notes.append)
            item["warnings"] = [n for n in notes if n.startswith(mp.SLICE_WARNING)]
        except mp.MergeError as e:
            item["error"] = str(e)
        except Exception as e:
            traceback.print_exc()
            item["error"] = f"{type(e).__name__}: {e}"
        with LOCK:
            self.count += 1
            item["n"] = self.count
            self.ready = [i for i in self.ready if i["name"] != item["name"]] + [item]
        self.working = ""

    def collect(self, after: int) -> dict:
        self.asked = time.time()
        with LOCK:
            items = [i for i in self.ready if i["n"] > after]
        return {"ok": True, "on": self.on, "working": self.working, "items": items}

    def run(self):
        while True:
            time.sleep(1.5)
            try:
                if self.on:
                    self.scan()
            except OSError:
                pass          # a file vanished or is locked: next round


INBOX = Inbox()


def make_job(body: dict) -> mp.Job:
    entries = [e for e in body.get("entries", []) if e.get("included", True)]
    if not entries:
        raise mp.MergeError("No plates are switched on.")
    plates, pgaps, ogaps, ribs = [], [], {}, {}
    with LOCK:
        for i, e in enumerate(entries):
            base = PLATES.get(str(e["uid"]))
            if base is None:
                raise mp.MergeError("A plate in the list is no longer loaded (the server was restarted). "
                                    "Remove it and add its file again.")
            p = base.make_copy(int(e.get("copy", 1)))
            plates.append(p)
            if e.get("rib") not in (None, ""):
                try:
                    ribs[i] = float(e["rib"])
                except (TypeError, ValueError):
                    raise mp.MergeError(f"The rib overlap of plate {i + 1} must be a number (got '{e['rib']}').")
            for k, g in enumerate(e.get("obj_gaps", [])[:len(p.boundaries)]):
                ogaps[(i, k)] = mp.Gap.from_json(g)
            if i < len(entries) - 1:
                pgaps.append(mp.Gap.from_json(e.get("gap_after") or {}))
    used = {f.get("id") for p in plates for f in p.filaments}
    chosen = {int(slot): mp.pick_filament(name, plates[0])
              for slot, name in (body.get("filaments") or {}).items() if name and slot in used}
    return mp.Job(plates, pgaps, ogaps, options_from(body.get("options", {})), chosen, ribs)


def result_json(job: mp.Job, res: mp.BuildResult) -> dict:
    return {"ok": True, "warnings": res.warnings, "summary": res.summary, "marks": res.marks,
            "pauses": res.pauses, "waits": res.waits, "minutes": res.total_minutes,
            "plates": len(job.plates)}


def safe_name(name: str) -> str:
    name = "".join(c for c in name if c not in '<>:"/\\|?*').strip().strip(".") or "multiplate"
    if name.lower().endswith(".gcode.3mf"):
        name = name[:-10]
    elif name.lower().endswith(".3mf"):
        name = name[:-4]
    return name + ".gcode.3mf"


# ----------------------------------------------------------------------------- opening Bambu Studio
def studio_windows(pid: int) -> list[tuple[int, str]]:
    """Visible windows of a process, topmost first: (handle, title)."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.WinDLL("user32")
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    u.EnumWindows.argtypes = [proc, wintypes.LPARAM]
    u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u.IsWindowVisible.argtypes = [wintypes.HWND]
    u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    found = []

    def each(h, _):
        owner = wintypes.DWORD()
        u.GetWindowThreadProcessId(h, ctypes.byref(owner))
        if owner.value == pid and u.IsWindowVisible(h):
            buf = ctypes.create_unicode_buffer(300)
            u.GetWindowTextW(h, buf, 300)
            found.append((h, buf.value))
        return True
    u.EnumWindows(proc(each), 0)
    return found


def raise_window(handle: int):
    """Put a window on top. Windows does not let a background program take the focus, so it would stay behind the
    browser; making it topmost for a moment is allowed and leaves it in front."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.WinDLL("user32")
    u.IsIconic.argtypes = [wintypes.HWND]
    u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]
    u.SetForegroundWindow.argtypes = [wintypes.HWND]
    if u.IsIconic(handle):
        u.ShowWindow(handle, 9)                          # SW_RESTORE
    for after in (-1, -2):                               # HWND_TOPMOST, then HWND_NOTOPMOST
        u.SetWindowPos(handle, after, 0, 0, 0, 0, 0x13)  # keep size and position, do not activate
    u.SetForegroundWindow(handle)


def open_state(pid: int) -> str:
    """'starting', 'ready' (file loaded), 'question' (Bambu Studio shows its custom profile notice) or 'closed'."""
    p = LAUNCHED.get(pid)
    if p is None or p.poll() is not None:
        return "closed"
    if os.name != "nt":
        return "ready"
    state, handle = "starting", None
    for h, title in studio_windows(pid):
        if title == "Customized Preset":
            state, handle = "question", h
            break
        if title.endswith(" - BambuStudio") and title.strip("* ") != "- BambuStudio":
            state, handle = "ready", h
    if handle:
        raise_window(handle)
    return state


# ----------------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "multiplate"

    def log_message(self, fmt, *args):  # keep the console quiet apart from errors
        pass

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _authorised(self) -> bool:
        q = parse_qs(urlparse(self.path).query)
        if self.headers.get("X-Token") == TOKEN or q.get("t", [""])[0] == TOKEN:
            return True
        self._json({"ok": False, "error": "Not allowed (reload the page)."}, 403)
        return False

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    # ---- GET
    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        if path in ("/", "/index.html"):
            html = (WEB / "index.html").read_text(encoding="utf-8").replace("__TOKEN__", TOKEN)
            return self._send(200, html.encode(), "text/html; charset=utf-8")
        if path.startswith("/web/"):
            f = (WEB / path[5:]).resolve()
            if WEB in f.parents and f.is_file():
                return self._send(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream")
            return self._send(404, b"not found", "text/plain")
        if not self._authorised():
            return
        if path == "/api/options":
            return self._json(options_json())
        if path == "/api/inbox":
            return self._json(INBOX.collect(int(parse_qs(u.query).get("after", ["0"])[0])))
        if path == "/api/open_state":
            pid = parse_qs(u.query).get("pid", ["0"])[0]
            return self._json({"ok": True, "state": open_state(int(pid) if pid.isdigit() else 0)})
        if path == "/api/filaments":
            p = PLATES.get(parse_qs(u.query).get("uid", [""])[0])
            found = mf.available(p.config) if p else []
            return self._json({"ok": True, "filaments": [
                {"name": f.name, "id": f.id, "type": f.type, "user": f.user} for f in found]})
        if path.startswith("/api/thumb/"):
            uid = path.rsplit("/", 1)[1]
            p = PLATES.get(uid)
            img = p.images.get("plate_{n}.png") if p else None
            if not img:
                return self._send(404, b"", "image/png")
            return self._send(200, img, "image/png", {"Cache-Control": "max-age=3600"})
        if path == "/api/download":
            f = unquote(parse_qs(u.query).get("f", [""])[0])
            if f not in WRITTEN or not Path(f).is_file():
                return self._send(404, b"not found", "text/plain")
            name = Path(f).name
            return self._send(200, Path(f).read_bytes(), "application/octet-stream",
                              {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})
        return self._send(404, b"not found", "text/plain")

    # ---- POST
    def do_POST(self):
        path = urlparse(self.path).path
        if not self._authorised():
            return
        try:
            if path == "/api/upload":
                name = unquote(self.headers.get("X-Filename") or "upload.3mf")
                return self._json({"ok": True, "plates": load_upload(name, self._body())})
            body = json.loads(self._body() or b"{}")
            if path == "/api/load_path":
                p = Path(str(body.get("path", "")).strip().strip('"'))
                return self._json({"ok": True, "name": p.name, "plates": load_path(p)})
            if path == "/api/options":
                s = load_settings()
                o = options_from(body)
                s["options"] = o.to_json()
                s["out_dir"] = body.get("out_dir") or s.get("out_dir")
                s["default_wait"] = int(body.get("default_wait", s.get("default_wait", 60)))
                save_settings(s)
                return self._json({"ok": True})
            if path == "/api/watch":
                if body.get("on") and not INBOX.on:
                    INBOX.since = time.time()         # not the files saved while it was off
                INBOX.on = bool(body.get("on"))
                s = load_settings()
                s["watch"] = INBOX.on
                save_settings(s)
                return self._json({"ok": True})
            if path == "/api/preview":
                job = make_job(body)
                return self._json(result_json(job, mp.build(job, apply_ribs=False)))
            if path == "/api/build":
                job = make_job(body)
                res = mp.build(job)
                out_dir = Path(body.get("options", {}).get("out_dir") or DEFAULT_OUT)
                if not out_dir.is_dir():
                    raise mp.MergeError(f"Output folder {out_dir} does not exist.")
                out = out_dir / safe_name(body.get("name") or "multiplate")
                files = mp.write_outputs(job, res, out, bool(body.get("plain_gcode", True)), log=lambda m: None)
                with LOCK:
                    WRITTEN.update(str(f) for f in files)
                r = result_json(job, res)
                r["files"] = [str(f) for f in files]
                return self._json(r)
            if path == "/api/open":
                f = body.get("file", "")
                if f not in WRITTEN:
                    raise mp.MergeError("Only files built here can be opened.")
                if body.get("how") == "folder":
                    subprocess.Popen(["explorer", "/select,", f])
                else:
                    exe = mp.find_bambu_studio()
                    if not exe:
                        raise mp.MergeError("Bambu Studio was not found.")
                    p = subprocess.Popen([str(exe), f])
                    LAUNCHED[p.pid] = p
                    return self._json({"ok": True, "pid": p.pid})
                return self._json({"ok": True})
            return self._json({"ok": False, "error": "unknown call"}, 404)
        except mp.MergeError as e:
            return self._json({"ok": False, "error": str(e)})
        except Exception as e:
            traceback.print_exc()
            return self._json({"ok": False, "error": f"{type(e).__name__}: {e}"})


class Server(ThreadingHTTPServer):
    # never share a port with another program (on Windows SO_REUSEADDR would let two servers bind the same port)
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        import socket
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    srv = None
    for port in range(a.port, a.port + 20):
        try:
            srv = Server(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if srv is None:
        raise SystemExit("No free port found.")
    url = f"http://127.0.0.1:{srv.server_port}/"
    print(f"Bambu Multi-Plate Sequencer running at {url}  (close this window to stop)", flush=True)
    threading.Thread(target=INBOX.run, daemon=True).start()
    if not a.no_browser:
        INBOX.url = url
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutil.rmtree(UPLOADS, ignore_errors=True)


if __name__ == "__main__":
    main()
