#!/usr/bin/env python3
"""UI for multiplate.py: pick Bambu Studio 3MF files, choose plates and pauses, build one print job."""
from __future__ import annotations

import json
import os
import queue
import threading
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

import multiplate as mp

APP = "Bambu Multi-Plate Sequencer"
SETTINGS = Path(os.environ.get("APPDATA", Path.home())) / "BambuMultiplate" / "settings.json"
TICK_ON, TICK_OFF = "☑", "☐"


def pkey(p: mp.Plate) -> tuple[str, int, int]:
    return (str(p.source), p.index, p.copy_no)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP)
        self.geometry("1100x760")
        self.minsize(900, 600)

        self.files: list[Path] = []
        self.plates: list[mp.Plate] = []          # in print order
        self.included: dict[tuple, bool] = {}
        self.plate_gap: dict[tuple, mp.Gap] = {}  # gap AFTER this plate
        self.obj_gap: dict[tuple, mp.Gap] = {}    # (plate key, boundary #) -> Gap
        self.row_info: dict[str, tuple] = {}      # tree iid -> ("plate", key) | ("pgap", key) | ("ogap", key, k)
        self.q: queue.Queue = queue.Queue()
        self.busy = False

        self.opts = mp.Options()
        self.default_wait = tk.IntVar(value=60)
        self._load_settings()
        self._build_ui()
        self.after(100, self._poll)

    # ------------------------------------------------------------------ settings
    def _load_settings(self):
        try:
            d = json.loads(SETTINGS.read_text(encoding="utf-8"))
            self.opts = mp.Options.from_json(d.get("options", {}))
            self.default_wait.set(int(d.get("default_wait", 60)))
        except FileNotFoundError:
            pass
        except Exception as e:  # a broken settings file should not stop the app
            print(f"Ignoring settings file {SETTINGS}: {e}")

    def _save_settings(self):
        try:
            SETTINGS.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS.write_text(json.dumps({"options": self.opts.to_json(),
                                            "default_wait": self.default_wait.get()}, indent=2), encoding="utf-8")
        except Exception as e:
            self.log(f"Could not save settings: {e}")

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        pad = dict(padx=6, pady=4)
        top = ttk.Frame(self)
        top.pack(fill="x", **pad)
        ttk.Button(top, text="Add 3MF files…", command=self.add_files).pack(side="left")
        ttk.Button(top, text="Remove file", command=self.remove_file).pack(side="left", padx=4)
        ttk.Button(top, text="Clear", command=self.clear).pack(side="left")
        ttk.Label(top, text="  Sliced .gcode.3mf files are used as-is; project .3mf files are sliced "
                            "with Bambu Studio first.", foreground="#555").pack(side="left")

        main = ttk.PanedWindow(self, orient="horizontal")
        main.pack(fill="both", expand=True, **pad)

        # --- left: print order tree
        left = ttk.Frame(main)
        main.add(left, weight=3)
        cols = ("action", "time", "info")
        self.tree = ttk.Treeview(left, columns=cols, show="tree headings", selectmode="extended")
        self.tree.heading("#0", text="Print order")
        self.tree.heading("action", text="Pause / action")
        self.tree.heading("time", text="Time")
        self.tree.heading("info", text="Info")
        self.tree.column("#0", width=430)
        self.tree.column("action", width=130, anchor="center")
        self.tree.column("time", width=70, anchor="e")
        self.tree.column("info", width=220)
        self.tree.tag_configure("plate", font=("Segoe UI", 9, "bold"))
        self.tree.tag_configure("excluded", foreground="#999")
        self.tree.tag_configure("pgap", foreground="#b35c00")
        self.tree.tag_configure("ogap", foreground="#1f5fa8")
        ysb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=ysb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        ysb.pack(side="left", fill="y")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_select())
        self.tree.bind("<Double-1>", self._on_double)
        self.tree.bind("<space>", lambda e: self.toggle_include())

        # --- right: controls
        right = ttk.Frame(main)
        main.add(right, weight=1)

        f = ttk.LabelFrame(right, text="Plates")
        f.pack(fill="x", **pad)
        row = ttk.Frame(f)
        row.pack(fill="x", padx=4, pady=4)
        ttk.Button(row, text="▲ Up", command=lambda: self.move(-1)).pack(side="left")
        ttk.Button(row, text="▼ Down", command=lambda: self.move(1)).pack(side="left", padx=4)
        ttk.Button(row, text="Include / skip", command=self.toggle_include).pack(side="left")
        row = ttk.Frame(f)
        row.pack(fill="x", padx=4, pady=(0, 4))
        ttk.Button(row, text="Copies of plate…", command=self.plate_copies).pack(side="left")
        ttk.Button(row, text="Copies of file…", command=self.file_copies).pack(side="left", padx=4)
        ttk.Button(row, text="Remove copy", command=self.remove_copies).pack(side="left")
        ttk.Label(f, text="Double-click a plate to include/skip it. 'Copies of file' repeats all of a file's "
                          "plates in order (A B, A B, …).", foreground="#555", wraplength=300).pack(anchor="w", padx=4)

        f = ttk.LabelFrame(right, text="Selected pause(s)")
        f.pack(fill="x", **pad)
        self.gap_mode = tk.StringVar(value="pause")
        self.gap_secs = tk.IntVar(value=self.default_wait.get())
        self.rb_pause = ttk.Radiobutton(f, text="Pause – wait for Resume on the printer", value="pause",
                                        variable=self.gap_mode, command=self.apply_gap)
        self.rb_wait = ttk.Radiobutton(f, text="Timed wait (seconds):", value="wait",
                                       variable=self.gap_mode, command=self.apply_gap)
        self.rb_none = ttk.Radiobutton(f, text="No pause (objects only)", value="none",
                                       variable=self.gap_mode, command=self.apply_gap)
        self.rb_pause.pack(anchor="w", padx=4)
        wr = ttk.Frame(f)
        wr.pack(anchor="w", fill="x")
        self.rb_wait.pack(in_=wr, side="left", padx=4)
        self.sp_secs = ttk.Spinbox(wr, from_=1, to=86400, width=7, textvariable=self.gap_secs,
                                   command=self.apply_gap)
        self.sp_secs.pack(side="left")
        self.sp_secs.bind("<KeyRelease>", lambda e: self.apply_gap())
        self.rb_none.pack(anchor="w", padx=4)
        self.gap_hint = ttk.Label(f, text="Select one or more pause rows in the list.", foreground="#555",
                                  wraplength=300)
        self.gap_hint.pack(anchor="w", padx=4, pady=(2, 4))
        self._set_gap_controls(False)

        f = ttk.LabelFrame(right, text="All object pauses (by-object plates)")
        f.pack(fill="x", **pad)
        row = ttk.Frame(f)
        row.pack(fill="x", padx=4, pady=4)
        ttk.Button(row, text="Pause", command=lambda: self.set_all_obj("pause")).pack(side="left")
        ttk.Button(row, text="Wait", command=lambda: self.set_all_obj("wait")).pack(side="left", padx=4)
        ttk.Spinbox(row, from_=1, to=86400, width=6, textvariable=self.default_wait).pack(side="left")
        ttk.Label(row, text="s").pack(side="left")
        ttk.Button(row, text="None", command=lambda: self.set_all_obj("none")).pack(side="left", padx=4)

        f = ttk.LabelFrame(right, text="Motion during pauses")
        f.pack(fill="x", **pad)
        self.v_park_x = tk.StringVar(value="" if self.opts.park_x is None else str(self.opts.park_x))
        self.v_park_y = tk.StringVar(value="" if self.opts.park_y is None else str(self.opts.park_y))
        self.v_plate_lift = tk.StringVar(value=str(self.opts.plate_lift))
        self.v_obj_lift = tk.StringVar(value=str(self.opts.object_lift))
        self.v_retract = tk.StringVar(value="" if self.opts.retract is None else str(self.opts.retract))
        self.v_standby = tk.StringVar(value=str(self.opts.nozzle_standby))
        self.v_obj_standby = tk.StringVar(value=str(self.opts.object_standby))
        grid = [("Park X (blank = auto)", self.v_park_x), ("Park Y (blank = auto)", self.v_park_y),
                ("Plate pause: lift Z by (mm)", self.v_plate_lift), ("Object pause: lift Z by (mm)", self.v_obj_lift),
                ("Retract (mm, blank = profile)", self.v_retract),
                ("Plate timed wait: nozzle temp (0 = keep)", self.v_standby),
                ("Object timed wait: nozzle temp (0 = keep)", self.v_obj_standby)]
        for r, (lbl, var) in enumerate(grid):
            ttk.Label(f, text=lbl).grid(row=r, column=0, sticky="w", padx=4, pady=1)
            ttk.Entry(f, textvariable=var, width=8).grid(row=r, column=1, sticky="w", padx=4, pady=1)
        r = len(grid)
        ttk.Label(f, text="During a Pause the printer turns the nozzle heater off itself and reheats on resume.",
                  foreground="#555", wraplength=300).grid(row=r, column=0, columnspan=2, sticky="w", padx=4)
        r += 1
        self.v_purge = tk.BooleanVar(value=bool(self.opts.purge))
        self.v_purge_shift = tk.StringVar(value=str(self.opts.purge_shift))
        ttk.Checkbutton(f, text="Purge line before continuing after a pause", variable=self.v_purge).grid(
            row=r, column=0, columnspan=2, sticky="w", padx=4, pady=(4, 1))
        ttk.Label(f, text="Shift each new purge line by (mm)").grid(row=r + 1, column=0, sticky="w", padx=4, pady=1)
        ttk.Entry(f, textvariable=self.v_purge_shift, width=8).grid(row=r + 1, column=1, sticky="w", padx=4, pady=1)
        self.auto_park_lbl = ttk.Label(f, text="", foreground="#555")
        self.auto_park_lbl.grid(row=r + 2, column=0, columnspan=2, sticky="w", padx=4)
        ttk.Button(f, text="Edit pause G-code…", command=self.edit_templates).grid(
            row=r + 3, column=0, columnspan=2, sticky="w", padx=4, pady=4)

        # --- bottom: output + build + log
        bot = ttk.Frame(self)
        bot.pack(fill="x", **pad)
        ttk.Label(bot, text="Output:").pack(side="left")
        self.v_out = tk.StringVar()
        ttk.Entry(bot, textvariable=self.v_out).pack(side="left", fill="x", expand=True, padx=4)
        ttk.Button(bot, text="Browse…", command=self.browse_out).pack(side="left")
        self.v_plain = tk.BooleanVar(value=True)
        ttk.Checkbutton(bot, text="also write .gcode", variable=self.v_plain).pack(side="left", padx=6)
        self.btn_build = ttk.Button(bot, text="Build print file", command=self.build)
        self.btn_build.pack(side="left")

        self.logbox = tk.Text(self, height=9, wrap="word", font=("Consolas", 9))
        self.logbox.pack(fill="both", padx=6, pady=(0, 6))
        self.logbox.tag_configure("err", foreground="#b00020")
        self.logbox.tag_configure("warn", foreground="#b35c00")
        self.logbox.tag_configure("ok", foreground="#1b7f2a")
        self.log("Add one or more Bambu Studio 3MF files. Every plate prints in order; the start G-code runs "
                 "once and the end G-code only after the last plate.")

    # ------------------------------------------------------------------ logging / threads
    def log(self, msg: str, tag: str | None = None):
        self.logbox.insert("end", msg + "\n", tag or ())
        self.logbox.see("end")

    def _poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log(*payload) if isinstance(payload, tuple) else self.log(payload)
                elif kind == "loaded":
                    path, plates = payload
                    self._add_plates(path, plates)
                elif kind == "done":
                    self.busy = False
                    self.btn_build.state(["!disabled"])
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _thread(self, fn):
        def run():
            try:
                fn()
            except mp.MergeError as e:
                self.q.put(("log", (f"ERROR: {e}", "err")))
            except Exception as e:
                self.q.put(("log", (f"ERROR: {e}\n{traceback.format_exc()}", "err")))
            finally:
                self.q.put(("done", None))
        self.busy = True
        self.btn_build.state(["disabled"])
        threading.Thread(target=run, daemon=True).start()

    # ------------------------------------------------------------------ files
    def add_files(self):
        paths = filedialog.askopenfilenames(title="Bambu Studio 3MF files",
                                            filetypes=[("3MF files", "*.3mf"), ("All files", "*.*")])
        if not paths:
            return
        paths = [Path(p) for p in paths if Path(p) not in self.files]

        def work():
            for p in paths:
                self.q.put(("log", f"Reading {p.name}…"))
                plates = mp.load_3mf(p, log=lambda m: self.q.put(("log", m)))
                self.q.put(("loaded", (p, plates)))
        self._thread(work)

    def _add_plates(self, path: Path, plates: list[mp.Plate]):
        self.files.append(path)
        for p in plates:
            k = pkey(p)
            self.plates.append(p)
            self.included[k] = True
            self.plate_gap.setdefault(k, mp.Gap("pause", self.default_wait.get()))
            for b in range(len(p.boundaries)):
                self.obj_gap.setdefault((k, b), mp.Gap("pause", self.default_wait.get()))
        seq = sum(1 for p in plates if p.by_object)
        self.log(f"  {path.name}: {len(plates)} plate(s), {seq} printed by object, printer {plates[0].printer_model}",
                 "ok")
        if not self.v_out.get():
            stem = path.name[:-len(".gcode.3mf")] if path.name.lower().endswith(".gcode.3mf") else path.stem
            self.v_out.set(str(path.with_name(stem + "_multiplate.gcode.3mf")))
        self.refresh()

    def remove_file(self):
        sel = self._selected_plate_keys()
        if not sel:
            messagebox.showinfo(APP, "Select a plate of the file to remove.")
            return
        src = sel[0][0]
        self.plates = [p for p in self.plates if str(p.source) != src]
        self.files = [f for f in self.files if str(f) != src]
        self.refresh()

    def clear(self):
        self.files.clear()
        self.plates.clear()
        self.refresh()

    # ------------------------------------------------------------------ copies
    def _register_copy(self, c: mp.Plate, like: mp.Plate):
        """Settings of a new copy start as those of the plate it copies."""
        k, src = pkey(c), pkey(like)
        self.included[k] = True
        g = self.plate_gap.get(src, mp.Gap("pause", self.default_wait.get()))
        self.plate_gap[k] = mp.Gap(g.mode, g.seconds)
        for b in range(len(c.boundaries)):
            g = self.obj_gap.get((src, b), mp.Gap("pause", self.default_wait.get()))
            self.obj_gap[(k, b)] = mp.Gap(g.mode, g.seconds)

    def _ask_count(self, what: str, current: int) -> int | None:
        return simpledialog.askinteger(APP, f"How many times should {what} print in this job?",
                                       initialvalue=current, minvalue=1, maxvalue=200, parent=self)

    def plate_copies(self):
        rows = [r for r in self._selected() if r[0] == "plate"]
        if not rows:
            messagebox.showinfo(APP, "Select the plate to copy.")
            return
        src, idx = rows[0][1][0], rows[0][1][1]
        same = [p for p in self.plates if (str(p.source), p.index) == (src, idx)]
        n = self._ask_count(same[0].label.split(" · copy")[0], len(same))
        if not n or n == len(same):
            return
        orig = min(same, key=lambda p: p.copy_no)
        if n < len(same):
            drop = {pkey(p) for p in sorted(same, key=lambda p: -p.copy_no)[:len(same) - n]}
            self.plates = [p for p in self.plates if pkey(p) not in drop]
        else:
            at = max(i for i, p in enumerate(self.plates) if (str(p.source), p.index) == (src, idx)) + 1
            top = max(p.copy_no for p in same)
            new = [orig.make_copy(top + j + 1) for j in range(n - len(same))]
            for c in new:
                self._register_copy(c, orig)
            self.plates[at:at] = new
        self.log(f"{orig.label}: printing {n} time(s).", "ok")
        self.refresh(keep=("plate", pkey(orig)))

    def file_copies(self):
        rows = [r for r in self._selected() if r[0] in ("plate", "pgap", "ogap")]
        if not rows:
            messagebox.showinfo(APP, "Select any plate of the file to copy.")
            return
        src = rows[0][1][0]
        mine = [p for p in self.plates if str(p.source) == src]
        originals = [p for p in mine if p.copy_no == 1]
        runs = max(1, len(mine) // max(1, len(originals)))
        n = self._ask_count(Path(src).name + " (all its plates)", runs)
        if not n:
            return
        at = max(i for i, p in enumerate(self.plates) if str(p.source) == src) + 1
        tail = self.plates[at:]
        self.plates = [p for p in self.plates[:at] if not (str(p.source) == src and p.copy_no > 1)]
        for c_no in range(2, n + 1):
            for o in originals:
                c = o.make_copy(c_no)
                self._register_copy(c, o)
                self.plates.append(c)
        self.plates += tail
        self.log(f"{Path(src).name}: all {len(originals)} plate(s) printing {n} time(s).", "ok")
        self.refresh(keep=("plate", pkey(originals[0])) if originals else None)

    def remove_copies(self):
        rows = [r for r in self._selected() if r[0] == "plate"]
        keys = {r[1] for r in rows if r[1][2] > 1}
        if not keys:
            messagebox.showinfo(APP, "Select one or more copies (rows ending in 'copy 2', 'copy 3' …). "
                                     "To leave out an original plate, double-click it to skip it.")
            return
        self.plates = [p for p in self.plates if pkey(p) not in keys]
        self.refresh()

    # ------------------------------------------------------------------ tree
    def refresh(self, keep: tuple | None = None):
        self.tree.delete(*self.tree.get_children())
        self.row_info.clear()
        active = [p for p in self.plates if self.included.get(pkey(p))]
        n_active = len(active)
        pos = 0
        reselect = None
        for p in self.plates:
            k = pkey(p)
            inc = self.included.get(k, True)
            if inc:
                pos += 1
            title = f"{TICK_ON if inc else TICK_OFF}  {pos if inc else '–'}. {p.label}"
            mode = "by object" if p.by_object else "by layer"
            info = f"{mode}, {len(p.objects)} object(s), {p.bed_type}"
            iid = self.tree.insert("", "end", text=title, values=("", mp.fmt_minutes(p.prediction / 60), info),
                                   tags=("plate",) if inc else ("plate", "excluded"), open=True)
            self.row_info[iid] = ("plate", k)
            if keep == ("plate", k):
                reselect = iid
            if inc and p.by_object:
                for b_no, b in enumerate(p.boundaries):
                    g = self.obj_gap[(k, b_no)]
                    cid = self.tree.insert(iid, "end", text=f"      ⏸ between {b.obj_from}  →  {b.obj_to}",
                                           values=(g.describe(), "", "object pause"), tags=("ogap",))
                    self.row_info[cid] = ("ogap", k, b_no)
            if inc and pos < n_active:
                g = self.plate_gap[k]
                gid = self.tree.insert("", "end", text="      ⏏ clear the bed, then next plate",
                                       values=(g.describe(), "", "plate pause"), tags=("pgap",))
                self.row_info[gid] = ("pgap", k)
        if reselect:
            self.tree.selection_set(reselect)
            self.tree.see(reselect)
        if active:
            ax, ay = mp.auto_park(active[0].config)
            self.auto_park_lbl.config(text=f"Auto park for {active[0].printer_model}: X{ax:g} Y{ay:g}")
        self._on_select()

    def _selected(self):
        return [self.row_info[i] for i in self.tree.selection() if i in self.row_info]

    def _selected_plate_keys(self):
        return [r[1] for r in self._selected()]

    def _on_double(self, event):
        iid = self.tree.identify_row(event.y)
        if iid and self.row_info.get(iid, ("",))[0] == "plate":
            self.tree.selection_set(iid)
            self.toggle_include()

    def toggle_include(self):
        rows = [r for r in self._selected() if r[0] == "plate"]
        for r in rows:
            self.included[r[1]] = not self.included.get(r[1], True)
        if rows:
            self.refresh(keep=rows[0])

    def move(self, d: int):
        rows = [r for r in self._selected() if r[0] in ("plate", "pgap")]
        if not rows:
            return
        k = rows[0][1]
        i = next(i for i, p in enumerate(self.plates) if pkey(p) == k)
        j = i + d
        if 0 <= j < len(self.plates):
            self.plates[i], self.plates[j] = self.plates[j], self.plates[i]
            self.refresh(keep=("plate", k))

    # ------------------------------------------------------------------ gaps
    def _set_gap_controls(self, on: bool, allow_none: bool = True):
        st = ["!disabled"] if on else ["disabled"]
        for w in (self.rb_pause, self.rb_wait, self.sp_secs):
            w.state(st)
        self.rb_none.state(["!disabled"] if on and allow_none else ["disabled"])

    def _gap_objs(self):
        out = []
        for r in self._selected():
            if r[0] == "pgap":
                out.append(self.plate_gap[r[1]])
            elif r[0] == "ogap":
                out.append(self.obj_gap[(r[1], r[2])])
        return out

    def _on_select(self):
        gaps = self._gap_objs()
        rows = self._selected()
        if not gaps:
            self._set_gap_controls(False)
            self.gap_hint.config(text="Select one or more pause rows (⏸ / ⏏) in the list. Ctrl/Shift-click "
                                      "selects several.")
            return
        only_obj = all(r[0] == "ogap" for r in rows if r[0] != "plate")
        self._set_gap_controls(True, allow_none=only_obj)
        g = gaps[0]
        self._suspend = True
        self.gap_mode.set(g.mode)
        self.gap_secs.set(g.seconds)
        self._suspend = False
        self.gap_hint.config(text=f"{len(gaps)} pause(s) selected." +
                             ("" if only_obj else " Plate pauses cannot be 'none' – the bed has to be cleared."))

    def apply_gap(self):
        if getattr(self, "_suspend", False):
            return
        try:
            secs = max(1, int(self.gap_secs.get()))
        except (tk.TclError, ValueError):
            return
        for g in self._gap_objs():
            g.mode = self.gap_mode.get()
            g.seconds = secs
        self._update_gap_rows()

    def _update_gap_rows(self):
        for iid, r in self.row_info.items():
            if r[0] == "pgap":
                self.tree.set(iid, "action", self.plate_gap[r[1]].describe())
            elif r[0] == "ogap":
                self.tree.set(iid, "action", self.obj_gap[(r[1], r[2])].describe())

    def set_all_obj(self, mode: str):
        secs = self.default_wait.get()
        for g in self.obj_gap.values():
            g.mode, g.seconds = mode, secs
        self._update_gap_rows()
        self._on_select()

    # ------------------------------------------------------------------ options
    def _read_options(self) -> mp.Options:
        def num(var, name, allow_blank=False, cast=float):
            s = var.get().strip()
            if s == "" and allow_blank:
                return None
            try:
                return cast(s)
            except ValueError:
                raise mp.MergeError(f"'{name}' must be a number (got '{s}').")
        o = self.opts
        o.park_x = num(self.v_park_x, "Park X", True)
        o.park_y = num(self.v_park_y, "Park Y", True)
        o.plate_lift = num(self.v_plate_lift, "Plate lift")
        o.object_lift = num(self.v_obj_lift, "Object lift")
        o.retract = num(self.v_retract, "Retract", True)
        o.nozzle_standby = num(self.v_standby, "Nozzle standby", cast=int)
        o.object_standby = num(self.v_obj_standby, "Object pause nozzle standby", cast=int)
        o.purge = bool(self.v_purge.get())
        o.purge_shift = num(self.v_purge_shift, "Purge line shift")
        return o

    def edit_templates(self):
        w = tk.Toplevel(self)
        w.title("Pause G-code templates")
        w.geometry("780x800")
        ttk.Label(w, text="Placeholders: {x} {y} {z} {lift_z} {park_x} {park_y} {retract} {wait} {standby} {reheat} "
                          "{park} {return} {purge} {prime} {bed_temp} {nozzle_temp} {extra} {plate_no} {next_no} {plate_name} "
                          "{next_name} {obj_from} {obj_to}", wraplength=760, foreground="#555").pack(anchor="w", padx=6,
                                                                                                    pady=4)
        texts = {}
        for key, title, h in (("plate_gap_template", "Between plates (clear the bed)", 13),
                              ("object_gap_template", "Between objects on a by-object plate", 13),
                              ("purge_gcode", "Purge line – leave blank to copy the nozzle load line from the start "
                                              "G-code (temperatures and Y position are adjusted per pause)", 7)):
            ttk.Label(w, text=title, font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=6)
            t = tk.Text(w, height=h, font=("Consolas", 9), undo=True)
            t.insert("1.0", getattr(self.opts, key))
            t.pack(fill="both", expand=True, padx=6, pady=(0, 6))
            texts[key] = t

        def save():
            for key, t in texts.items():
                setattr(self.opts, key, t.get("1.0", "end-1c"))
            self._save_settings()
            w.destroy()

        def reset():
            texts["plate_gap_template"].delete("1.0", "end")
            texts["plate_gap_template"].insert("1.0", mp.DEFAULT_PLATE_GAP_TEMPLATE)
            texts["object_gap_template"].delete("1.0", "end")
            texts["object_gap_template"].insert("1.0", mp.DEFAULT_OBJECT_GAP_TEMPLATE)
            texts["purge_gcode"].delete("1.0", "end")

        row = ttk.Frame(w)
        row.pack(fill="x", padx=6, pady=6)
        ttk.Button(row, text="Save", command=save).pack(side="right")
        ttk.Button(row, text="Cancel", command=w.destroy).pack(side="right", padx=4)
        ttk.Button(row, text="Reset to defaults", command=reset).pack(side="left")

    def browse_out(self):
        p = filedialog.asksaveasfilename(title="Save combined print file", defaultextension=".gcode.3mf",
                                         initialfile=Path(self.v_out.get()).name if self.v_out.get() else "",
                                         filetypes=[("Bambu sliced 3MF", "*.gcode.3mf")])
        if p:
            self.v_out.set(p)

    # ------------------------------------------------------------------ build
    def build(self):
        if self.busy:
            return
        try:
            opts = self._read_options()
        except mp.MergeError as e:
            self.log(f"ERROR: {e}", "err")
            return
        self._save_settings()
        plates = [p for p in self.plates if self.included.get(pkey(p))]
        if not plates:
            self.log("ERROR: no plates included.", "err")
            return
        out = self.v_out.get().strip()
        if not out:
            self.log("ERROR: choose an output file.", "err")
            return
        if not out.lower().endswith(".3mf"):
            out += ".gcode.3mf"
            self.v_out.set(out)
        job = mp.Job(plates, [self.plate_gap[pkey(p)] for p in plates[:-1]],
                     {(i, b): self.obj_gap[(pkey(p), b)] for i, p in enumerate(plates)
                      for b in range(len(p.boundaries))}, opts)
        plain = self.v_plain.get()

        def work():
            res = mp.build(job)
            mp.write_outputs(job, res, out, plain, log=lambda m: self.q.put(("log", m)))
            for s in res.summary:
                self.q.put(("log", "  " + s))
            for w in res.warnings:
                self.q.put(("log", ("WARNING: " + w, "warn")))
            self.q.put(("log", (f"Done: {len(plates)} plates, {res.pauses} pauses, {res.waits} timed waits, "
                                f"about {mp.fmt_minutes(res.total_minutes)}. Open the .gcode.3mf in Bambu Studio "
                                f"and print plate 1, or copy the .gcode to the SD card.", "ok")))
        self.log(f"Building {len(plates)} plates…")
        self._thread(work)


if __name__ == "__main__":
    App().mainloop()
