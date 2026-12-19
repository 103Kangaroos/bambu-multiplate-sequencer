#!/usr/bin/env python3
"""
Bambu Studio multi-plate sequencer.

Takes one or more *sliced* Bambu Studio 3MF files (.gcode.3mf, or a project
3MF which is sliced with the Bambu Studio CLI on the fly) and joins every
selected plate into ONE print job:

  * the machine start G-code (homing, bed levelling, purge ...) runs once,
    from the first plate only;
  * between plates a pause block is inserted: retract, lift, park, pause
    (M400 U1) so you can clear the bed, then re-heat to the next plate's
    first-layer temperatures and carry on;
  * the machine end G-code runs once, from the last plate only;
  * on plates sliced with "Print sequence: By object", a pause (or timed
    wait) can be put between the objects as well; the toolhead is parked and
    returned to exactly where it was before the printer continues.

The result is written as a .gcode.3mf (open it in Bambu Studio and print
plate 1, or send it to the printer) plus a plain .gcode for SD-card use.

Run `py multiplate.py --help` for the command line, or `py multiplate_gui.py`
for the UI.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import multiplate_filaments as mf
import rib_overlap

# --------------------------------------------------------------------------
# G-code markers written by Bambu Studio (verified on BambuStudio 02.09)
# --------------------------------------------------------------------------
MARK_HEADER_END = "; HEADER_BLOCK_END"
MARK_EXEC_START = "; EXECUTABLE_BLOCK_START"
MARK_EXEC_END = "; EXECUTABLE_BLOCK_END"
MARK_START_END = "; MACHINE_START_GCODE_END"
MARK_END_START = "; MACHINE_END_GCODE_START"
MARK_CONFIG_START = "; CONFIG_BLOCK_START"
MARK_CONFIG_END = "; CONFIG_BLOCK_END"

IMAGE_KINDS = ("plate_{n}.png", "plate_{n}_small.png", "plate_no_light_{n}.png",
               "top_{n}.png", "pick_{n}.png")

# --------------------------------------------------------------------------
# Default G-code templates. {placeholders} are filled in per gap.
#   {x} {y} {z}            toolhead position when the gap starts
#   {lift_z}               safe Z to move to before parking
#   {park_x} {park_y}      park position
#   {retract}              retract length (mm)
#   {wait}                 pause: "; PAUSE_PRINTING" + "M400 U1" exactly as Bambu Studio writes a layer
#                          pause (the printer parks the head itself); timed wait: "M400 S<n>"
#   {standby}              nozzle standby line - timed waits only: during a real pause the printer
#                          firmware switches the nozzle heater off by itself
#   {reheat}               object gaps: wait for the print temperature again before continuing
#   {park}                 object gaps, timed waits only: retract, lift and park (a pause parks by itself)
#   {return}               object gaps: go back to where the head was, after a park or a purge line
#   {bed_temp} {nozzle_temp}  next plate's first-layer temperatures
#   {extra}                filament switch / z-trim lines needed by the next plate
#   {purge}                purge line (copy of the start G-code's nozzle load line), when enabled
#   {prime}                plate gaps: small prime, used only when the purge line is off
#   {plate_no} {next_no} {plate_name} {next_name} {obj_from} {obj_to}
# --------------------------------------------------------------------------
DEFAULT_PLATE_GAP_TEMPLATE = """\
; ===== MULTIPLATE: plate {plate_no} ({plate_name}) finished =====
M400
M83
G1 E-{retract} F1800 ; retract
G90
G1 Z{lift_z} F900 ; move clear of the print so it can be taken off
G1 X{park_x} Y{park_y} F12000 ; park
M400
{standby}
{wait}
; ===== MULTIPLATE: resume for plate {next_no} ({next_name}) =====
M140 S{bed_temp}
M104 S{nozzle_temp}
M190 S{bed_temp} ; wait for bed
M109 S{nozzle_temp} ; wait for nozzle
{extra}
{purge}
{prime}
"""

DEFAULT_OBJECT_GAP_TEMPLATE = """\
; ===== MULTIPLATE: object gap {obj_from} -> {obj_to} =====
{park}
{standby}
{wait}
{reheat}
{purge}
{return}
; ===== MULTIPLATE: continue with {obj_to} =====
"""

# earlier default templates: saved copies of these are upgraded to the current defaults automatically
_OBJ_V3 = """\
; ===== MULTIPLATE: object gap {obj_from} -> {obj_to} =====
M400
M83
G1 E-{retract} F1800 ; retract
G90
G1 Z{lift_z} F900 ; lift above everything printed so far
G1 X{park_x} Y{park_y} F12000 ; park
M400
{standby}
{wait}
{reheat}
{purge}
G1 X{x} Y{y} F12000 ; back to where we were
G1 Z{z} F900
G1 E{retract} F1800 ; un-retract
; ===== MULTIPLATE: continue with {obj_to} =====
"""
_OLD_OBJECT_GAP_TEMPLATES = (
    _OBJ_V3.replace("{standby}\n", "").replace("{reheat}\n", "").replace("{purge}\n", ""),
    _OBJ_V3.replace("{purge}\n", ""),
    _OBJ_V3,
)
_PLATE_V2 = DEFAULT_PLATE_GAP_TEMPLATE.replace(" so it can be taken off", "")
_OLD_PLATE_GAP_TEMPLATES = (
    _PLATE_V2.replace("{purge}\n{prime}\n", "G1 E{retract} F300 ; prime\n"),
    _PLATE_V2,
)

# the same two lines Bambu Studio writes for "Add pause" on a layer
PAUSE_LINE = "; PAUSE_PRINTING\nM400 U1"

# Rib overlap (vase / single-wall prints): asked for by a tag in Bambu Studio's process notes, which it copies into the
# sliced G-code, e.g. "rib_overlap=20" = the lines of a rib run 20 % of the line width into each other (0 = just touch).
_RIB_TAG = re.compile(r"\brib_overlap\s*=\s*(\d+(?:\.\d+)?)", re.I)
RIB_MARK = "; rib_overlap:"      # header line of G-code that already has it
RIB_MAX = 80


class MergeError(Exception):
    """A problem that stops the job. The message says what to do about it."""


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------
@dataclass
class Gap:
    """What happens in a gap: 'pause' (wait for Resume), 'wait' (seconds), 'none'."""
    mode: str = "pause"
    seconds: int = 60

    def describe(self) -> str:
        if self.mode == "pause":
            return "Pause"
        if self.mode == "wait":
            return f"Wait {self.seconds}s"
        return "None"

    def to_json(self):
        return {"mode": self.mode, "seconds": self.seconds}

    @staticmethod
    def from_json(d) -> "Gap":
        return Gap(d.get("mode", "pause"), int(d.get("seconds", 60)))


@dataclass
class ObjectBoundary:
    line: int            # index into Plate.lines of the '; CHANGE_LAYER' that starts the object
    obj_from: str
    obj_to: str


@dataclass
class Plate:
    source: Path
    index: int                       # plate number inside its 3MF
    name: str
    lines: list[str]
    exec_start: int
    start_end: int
    end_start: int
    exec_end: int
    config: dict[str, str]
    by_object: bool
    boundaries: list[ObjectBoundary]
    objects: list[tuple[str, str]]   # (identify_id, name) from slice_info
    prediction: float                # seconds (slice_info)
    weight: float                    # grams
    filaments: list[dict]
    slice_plate_xml: ET.Element | None
    plate_json: bytes | None
    images: dict[str, bytes]
    layers: int
    start_bed_temp: float | None
    start_nozzle_temp: float | None
    start_tool: int | None
    start_load_block: list[str]
    start_ztrim: list[str]
    warnings: list[str] = field(default_factory=list)
    source_zip: Path | None = None    # file really read (differs when sliced on the fly)
    purge_block: list[str] = field(default_factory=list)   # nozzle load line of the start G-code
    copy_no: int = 1                  # 2, 3 ... for extra copies of the same plate in one job
    footprints: dict[str, list[float]] = field(default_factory=dict)  # object id -> xmin, ymin, xmax, ymax
    object_order: list[str] = field(default_factory=list)            # object ids in the order printed
    rib_overlap: float | None = None  # % asked for in the process notes (None = no tag, or already applied)
    rib_cache: dict = field(default_factory=dict)   # % -> (G-code lines, rib lines joined); shared between copies

    def with_ribs(self, pct: float) -> tuple["Plate", int]:
        """This plate with its rib lines moved together, and how many rib joins were found. Line numbers do not change."""
        if pct not in self.rib_cache:
            o = SimpleNamespace(**{**rib_overlap.DEFAULTS, "overlap": pct, "tip": pct, "legs": pct})
            text, joins, changed, _, _ = rib_overlap.process("\n".join(self.lines), o)
            lines = text.split("\n")
            if changed:
                lines.pop(next(i for i, ln in enumerate(lines) if ln.startswith(RIB_MARK)))
            if len(lines) != len(self.lines):
                raise MergeError(f"Internal: rib overlap changed the number of G-code lines of {self.label}.")
            self.rib_cache[pct] = lines, sum(j[2] in ("legs", "tip") for j in joins)
        c = copy.copy(self)
        c.lines, n = self.rib_cache[pct]
        return c, n

    def make_copy(self, copy_no: int) -> "Plate":
        """Another print of this plate (shares the G-code, which is only read)."""
        c = copy.copy(self)
        c.copy_no = copy_no
        return c

    @property
    def bbox(self) -> tuple[float, float, float, float] | None:
        """xmin, ymin, xmax, ymax of everything on the plate (from plate_N.json)."""
        if not self.plate_json:
            return None
        try:
            b = json.loads(self.plate_json).get("bbox_all")
            return (float(b[0]), float(b[1]), float(b[2]), float(b[3])) if b and len(b) == 4 else None
        except (ValueError, TypeError):
            return None

    @property
    def label(self) -> str:
        return (f"{self.source.name} · plate {self.index}" + (f" · {self.name}" if self.name else "")
                + (f" · copy {self.copy_no}" if self.copy_no > 1 else ""))

    @property
    def printer_model(self) -> str:
        return self.config.get("printer_model", "?")

    @property
    def bed_type(self) -> str:
        return self.config.get("curr_bed_type", "?")

    @property
    def body_max_z(self) -> float:
        hdr = header_value(self.lines, "max_z_height")
        try:
            return float(hdr) if hdr else 0.0
        except ValueError:
            return 0.0


@dataclass
class Options:
    park_x: float | None = None          # None = automatic for the printer
    park_y: float | None = None
    plate_lift: float = 100.0            # mm above the tallest point of the finished plate
    object_lift: float = 5.0             # mm above the tallest point printed so far
    retract: float | None = None         # None = from the profile
    nozzle_standby: int = 0              # 0 = keep temperature during a plate pause
    object_standby: int = 0              # 0 = keep temperature during an object pause
    purge: bool = True                   # draw a purge line before continuing after every pause
    purge_shift: float = 2.5             # move each new purge line this far into the bed (mm)
    purge_gcode: str = ""                # blank = copy the nozzle load line from the start G-code
    plate_gap_template: str = DEFAULT_PLATE_GAP_TEMPLATE
    object_gap_template: str = DEFAULT_OBJECT_GAP_TEMPLATE

    def to_json(self):
        return dict(self.__dict__)

    @staticmethod
    def from_json(d) -> "Options":
        o = Options()
        for k, v in d.items():
            if hasattr(o, k):
                setattr(o, k, v)
        if o.object_gap_template in _OLD_OBJECT_GAP_TEMPLATES:
            o.object_gap_template = DEFAULT_OBJECT_GAP_TEMPLATE
        if o.plate_gap_template in _OLD_PLATE_GAP_TEMPLATES:
            o.plate_gap_template = DEFAULT_PLATE_GAP_TEMPLATE
        return o


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def log_default(msg: str):
    print(msg)


def header_value(lines: list[str], key: str) -> str | None:
    for ln in lines[:60]:
        if ln.startswith(MARK_HEADER_END):
            break
        if ln.startswith("; " + key):
            return ln.split(":", 1)[1].strip() if ":" in ln else None
    return None


def parse_config(lines: list[str]) -> dict[str, str]:
    cfg: dict[str, str] = {}
    inside = False
    for ln in lines:
        if ln.startswith(MARK_CONFIG_START):
            inside = True
            continue
        if ln.startswith(MARK_CONFIG_END):
            break
        if inside and ln.startswith("; ") and " = " in ln:
            k, v = ln[2:].split(" = ", 1)
            cfg[k.strip()] = v
    return cfg


def first_float(value: str | None, default: float | None = None) -> float | None:
    if not value:
        return default
    m = re.search(r"-?\d+(\.\d+)?", value)
    return float(m.group(0)) if m else default


def printable_area(cfg: dict[str, str]) -> tuple[float, float, float, float]:
    pts = re.findall(r"(-?[\d.]+)x(-?[\d.]+)", cfg.get("printable_area", ""))
    if not pts:
        return 0.0, 0.0, 250.0, 250.0
    xs = [float(a) for a, _ in pts]
    ys = [float(b) for _, b in pts]
    return min(xs), min(ys), max(xs), max(ys)


def auto_park(cfg: dict[str, str]) -> tuple[float, float]:
    """Toolhead at the back of the bed. Bed-slingers (A1): also to the left, so the bed comes forward."""
    x0, y0, x1, y1 = printable_area(cfg)
    model = cfg.get("printer_model", "")
    if re.search(r"\bA1\b|A1 mini", model):
        return round(x0, 1), round(y1, 1)
    return round((x0 + x1) / 2, 1), round(y1, 1)


def fmt_minutes(minutes: float) -> str:
    m = int(round(minutes))
    d, rem = divmod(m, 1440)
    h, mm = divmod(rem, 60)
    out = (f"{d}d " if d else "") + (f"{h}h " if h or d else "") + f"{mm}m"
    return out.strip()


def fnum(v: float) -> str:
    s = f"{v:.3f}".rstrip("0").rstrip(".")
    return s if s not in ("-0", "") else "0"


def rib_tag(lines: list[str], cfg: dict[str, str]) -> float | None:
    """The rib overlap asked for in the process notes, unless this G-code already has it."""
    if any(ln.startswith(RIB_MARK) for ln in lines[:400]):
        return None
    m = _RIB_TAG.search(cfg.get("process_notes", ""))
    return min(float(m.group(1)), RIB_MAX) if m else None


class _Strict(dict):
    def __missing__(self, key):
        raise MergeError(f"G-code template uses an unknown placeholder {{{key}}}. "
                         f"Known: {', '.join(sorted(self.keys()))}")


def render(template: str, values: dict) -> list[str]:
    text = template.format_map(_Strict(values))
    # drop lines that became empty because an optional placeholder was blank
    return [ln for ln in text.split("\n") if ln.strip() != ""]


# --------------------------------------------------------------------------
# Toolhead position tracking
# --------------------------------------------------------------------------
_AXES = re.compile(r"([XYZ])\s*(-?\d*\.?\d+)")


class Tracker:
    def __init__(self):
        self.pos = {"X": None, "Y": None, "Z": None}
        self.relative = False
        self.max_z = 0.0
        self.tool: int | None = None
        self.nozzle: float | None = None   # last print temperature set for the active nozzle

    def feed(self, line: str):
        if not line or line[0] == ";":
            return
        code = line.split(";", 1)[0].strip()
        if not code:
            return
        word = code.split(None, 1)[0].upper()
        if word in ("G0", "G1", "G2", "G3"):
            for ax, v in _AXES.findall(code[len(word):]):
                v = float(v)
                if self.relative and self.pos[ax] is not None:
                    self.pos[ax] += v
                else:
                    self.pos[ax] = v
            z = self.pos["Z"]
            if z is not None and z > self.max_z:
                self.max_z = z
        elif word == "G90":
            self.relative = False
        elif word == "G91":
            self.relative = True
        elif word == "G28":
            for ax in "XYZ":
                self.pos[ax] = None
        elif word in ("M104", "M109"):
            m = re.search(r"\bS(\d+(\.\d+)?)", code)
            t = re.search(r"\bT(\d+)", code)
            if (m and float(m.group(1)) > 0 and not re.search(r"\sA\b", code)
                    and (t is None or self.tool is None or int(t.group(1)) == self.tool)):
                self.nozzle = float(m.group(1))
        elif word[0] == "T" and word[1:].isdigit():
            n = int(word[1:])
            if n < 255:
                self.tool = n


# --------------------------------------------------------------------------
# Reading 3MF files
# --------------------------------------------------------------------------
def find_bambu_studio() -> Path | None:
    for p in (os.environ.get("BAMBU_STUDIO_EXE"),
              r"C:\Program Files\Bambu Studio\bambu-studio.exe",
              r"C:\Program Files (x86)\Bambu Studio\bambu-studio.exe",
              "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"):
        if p and Path(p).is_file():
            return Path(p)
    w = shutil.which("bambu-studio")
    return Path(w) if w else None


SLICE_WARNING = "Bambu Studio warns: "


def slice_with_bambu_studio(src: Path, log=log_default) -> Path:
    exe = find_bambu_studio()
    if not exe:
        raise MergeError(f"{src.name} has no sliced G-code and Bambu Studio was not found to slice it. "
                         "In Bambu Studio: Slice all, then File > Export > Export all sliced file.")
    out_dir = Path(tempfile.mkdtemp(prefix="multiplate_slice_"))
    out_name = src.stem.replace(".gcode", "") + ".gcode.3mf"
    log(f"Slicing {src.name} with Bambu Studio (all plates)...")
    cmd = [str(exe), "--slice", "0", "--outputdir", str(out_dir), "--export-3mf", out_name, str(src)]
    # no console window; subprocess.run ends the slicer itself if it ever hangs
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    result = {}
    rj = out_dir / "result.json"
    if rj.is_file():
        result = json.loads(rj.read_text(encoding="utf-8", errors="replace"))
    out = out_dir / out_name
    if result.get("return_code", proc.returncode) != 0 or not out.is_file():
        raise MergeError(f"Bambu Studio could not slice {src.name}: "
                         f"{result.get('error_string') or proc.stderr.strip() or 'exit code ' + str(proc.returncode)}")
    log(f"  sliced -> {out}")
    for pl in result.get("sliced_plates") or []:
        if pl.get("warning_message"):
            log(f"{SLICE_WARNING}{pl['warning_message']}")
    return out


def _slice_info(z: zipfile.ZipFile) -> dict[int, ET.Element]:
    try:
        root = ET.fromstring(z.read("Metadata/slice_info.config"))
    except KeyError:
        return {}
    out = {}
    for pl in root.findall("plate"):
        for md in pl.findall("metadata"):
            if md.get("key") == "index":
                out[int(md.get("value"))] = pl
    return out


def _plate_names(z: zipfile.ZipFile) -> dict[int, str]:
    try:
        root = ET.fromstring(z.read("Metadata/model_settings.config"))
    except KeyError:
        return {}
    names = {}
    for pl in root.findall("plate"):
        md = {m.get("key"): m.get("value") for m in pl.findall("metadata")}
        if md.get("plater_id"):
            names[int(md["plater_id"])] = md.get("plater_name", "") or ""
    return names


def _md(el: ET.Element | None, key: str, default=None):
    if el is None:
        return default
    for m in el.findall("metadata"):
        if m.get("key") == key:
            return m.get("value")
    return default


def _locate(lines: list[str], marker: str, src: str, start: int = 0, last: bool = False) -> int:
    found = -1
    for i in range(start, len(lines)):
        if lines[i].startswith(marker):
            found = i
            if not last:
                break
    if found < 0:
        raise MergeError(f"{src}: marker '{marker}' not found. Is this G-code from Bambu Studio?")
    return found


def parse_plate(src: Path, index: int, gcode: str, info: ET.Element | None, name: str,
                plate_json: bytes | None, images: dict[str, bytes]) -> Plate:
    label = f"{src.name} plate {index}"
    lines = gcode.split("\n")
    exec_start = _locate(lines, MARK_EXEC_START, label)
    start_end = _locate(lines, MARK_START_END, label, exec_start)
    end_start = _locate(lines, MARK_END_START, label, start_end, last=True)
    exec_end = _locate(lines, MARK_EXEC_END, label, end_start)
    cfg = parse_config(lines)
    by_object = cfg.get("print_sequence", "").strip() == "by object"

    objects = []
    if info is not None:
        for o in info.findall("object"):
            objects.append((o.get("identify_id"), o.get("name")))
    obj_names = dict(objects)

    # object boundaries: in by-object mode each object restarts at the first layer height
    boundaries: list[ObjectBoundary] = []
    if by_object:
        prev_z = None
        cur_obj = None
        pending: int | None = None
        for i in range(start_end + 1, end_start):
            ln = lines[i]
            if ln.startswith("; Z_HEIGHT:"):
                z = first_float(ln.split(":", 1)[1])
                if prev_z is not None and z is not None and z < prev_z - 1e-6:
                    j = i
                    while j > i - 4 and not lines[j].startswith("; CHANGE_LAYER"):
                        j -= 1
                    pending = j if lines[j].startswith("; CHANGE_LAYER") else i
                prev_z = z
            elif ln.startswith("; OBJECT_ID:"):
                oid = ln.split(":", 1)[1].strip()
                if pending is not None:
                    boundaries.append(ObjectBoundary(pending, obj_names.get(cur_obj, f"object {cur_obj}"),
                                                     obj_names.get(oid, f"object {oid}")))
                    pending = None
                cur_obj = oid
        if pending is not None:
            boundaries.append(ObjectBoundary(pending, obj_names.get(cur_obj, f"object {cur_obj}"), "next object"))

    # what the start G-code leaves behind: temperatures, loaded filament, z-trim
    start = lines[exec_start:start_end]
    bed = nozzle = None
    tool = None
    ztrim: list[str] = []
    for ln in start:
        code = ln.split(";", 1)[0].strip()
        m = re.match(r"M1(40|90)\s.*?S(\d+(\.\d+)?)", code)
        if m and float(m.group(2)) > 0:
            bed = float(m.group(2))
        m = re.match(r"M10(4|9)\s.*?S(\d+(\.\d+)?)", code)
        if m and float(m.group(2)) > 0 and " A" not in code and not re.search(r"\bT\d", code):
            nozzle = float(m.group(2))
        m = re.match(r"T(\d+)$", code)
        if m and int(m.group(1)) < 255:
            tool = int(m.group(1))
        if code.startswith("G29.1"):
            ztrim.append(ln)
    if bed is None:
        key = {"Cool Plate": "cool_plate_temp_initial_layer", "Engineering Plate": "eng_plate_temp_initial_layer",
               "High Temp Plate": "hot_plate_temp_initial_layer", "Textured PEI Plate": "textured_plate_temp_initial_layer",
               "Cool Plate (SuperTack)": "supertack_plate_temp_initial_layer"}.get(cfg.get("curr_bed_type", ""))
        bed = first_float(cfg.get(key or "", ""))
    if nozzle is None:
        nozzle = first_float(cfg.get("nozzle_temperature_initial_layer"))

    # the last filament-load block (M620 S<n>A ... M621 S<n>A) of the start G-code
    load_block: list[str] = []
    if tool is not None:
        a = b = None
        for i, ln in enumerate(start):
            if re.match(rf"M620 S{tool}A\b", ln):
                a = i
            if a is not None and re.match(rf"M621 S{tool}A\b", ln):
                b = i
        if a is not None and b is not None and b > a:
            load_block = start[a:b + 1]

    layers = int(first_float(header_value(lines, "total layer number"), 0) or 0)

    # where each object really prints (extruding moves, brim included) and in which order
    footprints: dict[str, list[float]] = {}
    order: list[str] = []
    cur = None
    lx = ly = None
    for i in range(start_end + 1, end_start):
        ln = lines[i]
        if ln.startswith("; OBJECT_ID:"):
            cur = ln.split(":", 1)[1].strip()
            if cur not in footprints:
                footprints[cur] = [1e9, 1e9, -1e9, -1e9]
                order.append(cur)
            continue
        if not ln.startswith(("G1 ", "G0 ", "G2 ", "G3 ")):
            continue
        mx = re.search(r"X(-?\d*\.?\d+)", ln)
        my = re.search(r"Y(-?\d*\.?\d+)", ln)
        nx = float(mx.group(1)) if mx else lx
        ny = float(my.group(1)) if my else ly
        me = re.search(r"E(\d*\.?\d+)", ln)  # positive E only: retracts are E-
        if cur is not None and me and nx is not None and ny is not None and (mx or my):
            fp = footprints[cur]
            for px, py in ((lx if lx is not None else nx, ly if ly is not None else ny), (nx, ny)):
                fp[0], fp[1], fp[2], fp[3] = min(fp[0], px), min(fp[1], py), max(fp[2], px), max(fp[3], py)
        lx, ly = nx, ny
    footprints = {k: v for k, v in footprints.items() if v[0] < 1e8}
    order = [o for o in order if o in footprints]

    # the purge ("nozzle load") line of the start G-code: from its ;===== banner to the 'load line end'
    # banner, or to the next ;===== banner when there is no end banner
    purge_block: list[str] = []
    a = next((i for i, ln in enumerate(start)
              if re.match(r";=+\s*no+z+le load line(?!.*end)", ln, re.I)), None)
    if a is not None:
        b = next((i for i in range(a + 1, len(start)) if re.match(r";=+.*load line end", start[i], re.I)), None)
        if b is None:
            b = next((i for i in range(a + 1, len(start)) if start[i].startswith(";=====")), len(start))
        purge_block = [ln.strip() for ln in start[a + 1:b] if ln.strip()]

    return Plate(
        source=src, index=index, name=name, lines=lines, exec_start=exec_start, start_end=start_end,
        end_start=end_start, exec_end=exec_end, config=cfg, by_object=by_object, boundaries=boundaries,
        objects=objects, prediction=float(_md(info, "prediction", 0) or 0),
        weight=float(_md(info, "weight", 0) or 0),
        filaments=[dict(f.attrib) for f in info.findall("filament")] if info is not None else [],
        slice_plate_xml=info, plate_json=plate_json, images=images, layers=layers,
        start_bed_temp=bed, start_nozzle_temp=nozzle, start_tool=tool, start_load_block=load_block,
        start_ztrim=ztrim, purge_block=purge_block, footprints=footprints, object_order=order,
        rib_overlap=rib_tag(lines, cfg))


def load_3mf(path: str | Path, log=log_default, allow_slicing: bool = True) -> list[Plate]:
    """Read all sliced plates of a Bambu Studio 3MF (slicing it first if it has no G-code)."""
    path = Path(path)
    if not zipfile.is_zipfile(path):
        raise MergeError(f"{path.name} is not a 3MF file.")
    with zipfile.ZipFile(path) as z:
        has_gcode = any(re.fullmatch(r"Metadata/plate_\d+\.gcode", n) for n in z.namelist())
    real = path
    if not has_gcode:
        if not allow_slicing:
            raise MergeError(f"{path.name} has no sliced G-code. Slice all plates and export the sliced file.")
        real = slice_with_bambu_studio(path, log)

    plates = []
    with zipfile.ZipFile(real) as z:
        infos = _slice_info(z)
        names = _plate_names(z)
        gnames = sorted((int(m.group(1)), n) for n in z.namelist()
                        if (m := re.fullmatch(r"Metadata/plate_(\d+)\.gcode", n)))
        for idx, gname in gnames:
            gcode = z.read(gname).decode("utf-8", errors="surrogateescape")
            images = {}
            for kind in IMAGE_KINDS:
                nm = "Metadata/" + kind.format(n=idx)
                if nm in z.namelist():
                    images[kind] = z.read(nm)
            pj = f"Metadata/plate_{idx}.json"
            plate = parse_plate(path, idx, gcode, infos.get(idx), names.get(idx, ""),
                                z.read(pj) if pj in z.namelist() else None, images)
            plate.source_zip = real  # the file the images/metadata really come from
            plates.append(plate)
    if not plates:
        raise MergeError(f"{path.name}: no plate G-code found.")
    return plates


# --------------------------------------------------------------------------
# Building the merged job
# --------------------------------------------------------------------------
@dataclass
class Job:
    plates: list[Plate]
    plate_gaps: list[Gap]                      # len(plates) - 1
    object_gaps: dict[tuple[int, int], Gap]    # (plate position, boundary number) -> Gap
    options: Options = field(default_factory=Options)
    filaments: dict[int, mf.Filament] = field(default_factory=dict)   # slot (1, 2 ...) -> profile to label it with
    ribs: dict[int, float] = field(default_factory=dict)              # plate position -> rib overlap %


@dataclass
class BuildResult:
    gcode: str
    pauses: int
    waits: int
    total_minutes: float
    warnings: list[str]
    summary: list[str]
    # things drawn on the bed by the pause blocks, for previews:
    #   {"plate": position, "kind": "purge", "x0", "x1", "y", "label"} / {"kind": "park", "x", "y", "label"}
    marks: list[dict] = field(default_factory=list)


_M73 = re.compile(r"^M73 P(\d+) R(\d+)(.*)$")
_M73L = re.compile(r"^M73 L(\d+)(.*)$")


def _first_m73_r(lines: list[str], a: int, b: int) -> int:
    for i in range(a, b):
        m = _M73.match(lines[i])
        if m:
            return int(m.group(2))
    return 0


def pick_filament(name: str, plate: Plate) -> mf.Filament:
    f = mf.find(name, plate.config)
    if f is None:
        raise MergeError(f"Filament profile '{name}' was not found in Bambu Studio for {plate.printer_model}.")
    return f


def validate(plates: list[Plate]) -> list[str]:
    if not plates:
        raise MergeError("No plates selected.")
    warnings = []
    p0 = plates[0]
    for p in plates[1:]:
        if p.printer_model != p0.printer_model:
            raise MergeError(f"Printer differs: {p0.label} is for '{p0.printer_model}', "
                             f"{p.label} is for '{p.printer_model}'. All plates must be sliced for the same printer.")
        if p.config.get("nozzle_diameter") != p0.config.get("nozzle_diameter"):
            raise MergeError(f"Nozzle diameter differs between {p0.label} and {p.label}.")
    for a, b in zip(plates, plates[1:]):
        if a.bed_type != b.bed_type:
            warnings.append(f"Build plate type changes from '{a.bed_type}' ({a.label}) to '{b.bed_type}' "
                            f"({b.label}); the bed mesh from the first plate is reused, only the z-trim is re-applied.")
    return warnings


def filament_warnings(job: Job) -> list[str]:
    """Say what a chosen filament profile does not change: the sliced temperature and flow."""
    out = []
    for slot, f in job.filaments.items():
        diffs = []
        for key, want, what, unit in (("nozzle_temperature", f.nozzle_temp, "nozzle", "\u00b0C"),
                                      ("filament_flow_ratio", f.flow, "flow ratio", "")):
            got = sorted({v for p in job.plates if any(x.get("id") == str(slot) for x in p.filaments)
                          and (v := mf.sliced_value(p.config, key, slot)) is not None})
            if want is not None and any(abs(v - want) > 1e-6 for v in got):
                diffs.append(f"{what} {' / '.join(f'{v:g}' for v in got)}{unit} (profile: {want:g}{unit})")
        if diffs:
            out.append(f"Filament {slot} is labelled '{f.name}', but the plates still print as they were sliced: "
                       f"{', '.join(diffs)}. To print with the profile's own settings, choose it in Bambu Studio and "
                       f"slice again.")
    return out


def build(job: Job, log=log_default, apply_ribs: bool = True) -> BuildResult:
    """apply_ribs=False: quick check, the rib overlap is listed but not worked out."""
    plates, opts = list(job.plates), job.options
    if len(job.plate_gaps) != len(plates) - 1:
        raise MergeError("Internal: plate gap count does not match plates.")
    warnings = validate(plates) + filament_warnings(job)
    n = len(plates)
    summary = []
    for i, pct in sorted(job.ribs.items()):
        if not 0 <= pct <= RIB_MAX:
            raise MergeError(f"Rib overlap of plate {i + 1} must be between 0 and {RIB_MAX} %.")
        found = ""
        if apply_ribs:
            plates[i], joins = plates[i].with_ribs(pct)
            found = f", {joins} rib joins"
            if not joins:
                warnings.append(f"Plate {i + 1}: no rib lines were found, so the {pct:g} % rib overlap changed nothing.")
        summary.append(f"plate {i + 1}: rib overlap {pct:g} %{found}")
    p0 = plates[0]

    # remaining-time bookkeeping (minutes) so the printer shows one progress bar for the whole job
    incl_r = []
    for i, p in enumerate(plates):
        a = p.exec_start if i == 0 else p.start_end
        b = p.exec_end if i == n - 1 else p.end_start
        incl_r.append(_first_m73_r(p.lines, a, b))
    total_r = sum(incl_r) or 1
    layers_before = [sum(p.layers for p in plates[:i]) for i in range(n)]
    total_layers = sum(p.layers for p in plates)

    out: list[str] = []
    trk = Tracker()
    pauses = waits = 0

    def emit(line: str):
        out.append(line)
        trk.feed(line)

    def wait_line(g: Gap) -> str:
        nonlocal pauses, waits
        if g.mode == "pause":
            pauses += 1
            return PAUSE_LINE
        waits += 1
        return f"M400 S{int(g.seconds)} ; MULTIPLATE timed wait"

    def retract_for(p: Plate) -> float:
        if opts.retract is not None:
            return float(opts.retract)
        return first_float(p.config.get("retraction_length"), 0.8) or 0.8

    def park_for(p: Plate) -> tuple[float, float]:
        ax, ay = auto_park(p.config)
        return (ax if opts.park_x is None else float(opts.park_x),
                ay if opts.park_y is None else float(opts.park_y))

    purges = 0
    standby_ignored: set[str] = set()
    custom_purge = [ln.strip() for ln in (opts.purge_gcode or "").split("\n") if ln.strip()]

    marks: list[dict] = []

    def purge_for(template: str, temp: float, keep_out: Plate, where: str, after: list[str],
                  safe_z: float, pos: int) -> str:
        """The purge line, moved further into the bed each time so it never lands on an earlier one."""
        nonlocal purges
        if not opts.purge:
            return ""
        if "{purge}" not in template:
            raise MergeError("The purge line is switched on, but a pause G-code template has no {purge} "
                             "placeholder. Add it (or press 'Reset to defaults' in Edit pause G-code) or switch "
                             "the purge line off.")
        if not temp:
            raise MergeError(f"Could not tell which nozzle temperature to purge at ({where}).")
        block = custom_purge or p0.purge_block
        if not block:
            raise MergeError(f"No nozzle load (purge) line was found in the start G-code of {p0.label}. Paste the "
                             f"purge G-code you want under 'Purge line' in Edit pause G-code, or switch it off.")
        purges += 1
        _, by0, _, by1 = printable_area(p0.config)
        ys = [float(v) for ln in block if re.match(r"G[01]\s", ln) for v in re.findall(r"\bY(-?\d*\.?\d+)", ln)]
        towards = 1.0 if not ys or min(ys) < (by0 + by1) / 2 else -1.0
        shift = towards * purges * float(opts.purge_shift)
        out_lines, relative, xs, ys2 = [], False, [], []
        for ln in block:
            code = ln.split(";", 1)[0].strip()
            word = code.split(None, 1)[0].upper() if code else ""
            if word == "M73":
                continue  # progress lines of the start G-code would make the printer's progress jump back
            if word == "G90":
                relative = False
            elif word == "G91":
                relative = True
            elif word in ("G0", "G1") and not relative:
                ln = re.sub(r"\bY(-?\d*\.?\d+)", lambda m: "Y" + fnum(float(m.group(1)) + shift), ln)
                xs += [float(v) for v in re.findall(r"\bX(-?\d*\.?\d+)", ln)]
                ys2 += [float(v) for v in re.findall(r"\bY(-?\d*\.?\d+)", ln)]
            elif word in ("M104", "M109") and re.search(r"\bS\d", code) and not re.search(r"\bS0\b", code):
                ln = re.sub(r"\bS\d+(\.\d+)?", "S" + fnum(temp), ln)
            out_lines.append(ln)
        if xs and ys2:
            if not (by0 - 5 <= min(ys2) and max(ys2) <= by1):
                raise MergeError(f"Purge line {purges} ({where}) would be at Y{fnum(min(ys2))}, off the bed. "
                                 f"Lower 'Shift each new purge line' or switch the purge line off.")
            fps = list(keep_out.footprints.values())
            bb = ((min(f[0] for f in fps), min(f[1] for f in fps), max(f[2] for f in fps), max(f[3] for f in fps))
                  if fps else keep_out.bbox)
            marks.append({"plate": pos, "kind": "purge", "x0": min(xs), "x1": max(xs), "y": min(ys2),
                          "label": f"purge {purges}"})
            if bb and min(xs) <= bb[2] + 5 and max(xs) >= bb[0] - 5 and \
                    min(ys2) <= bb[3] + 5 and max(ys2) + 3 >= bb[1] - 5:
                raise MergeError(f"Purge line {purges} ({where}) at Y{fnum(min(ys2))} would run into the parts of "
                                 f"{keep_out.label}. Lower 'Shift each new purge line', move the parts away from "
                                 f"the front of the plate, or switch the purge line off.")
        # get above the purge spot at a safe height first: the load line itself drops to a low Z before
        # it travels, which could hit parts already printed on this plate
        approach = []
        first = next(((mx, my) for ln in out_lines if re.match(r"G[01]\s", ln)
                      for mx, my in [(re.search(r"\bX(-?\d*\.?\d+)", ln), re.search(r"\bY(-?\d*\.?\d+)", ln))]
                      if mx and my), None)
        if first:
            approach = ["G90", f"G1 Z{fnum(safe_z)} F900 ; stay clear of printed parts",
                        f"G1 X{first[0].group(1)} Y{first[1].group(1)} F12000 ; above the purge spot"]
        return "\n".join([f"; ===== MULTIPLATE: purge line {purges} ({where}), shifted Y{shift:+g} ====="]
                         + approach + out_lines + ["G90", "M83"] + after + ["; ===== MULTIPLATE: end of purge line ====="])

    # ---- header + config + EXECUTABLE_BLOCK_START from the first plate
    max_z = max(p.body_max_z for p in plates)
    for i in range(p0.exec_start + 1):
        ln = p0.lines[i]
        if ln.startswith("; total layer number:"):
            ln = f"; total layer number: {total_layers}"
        elif ln.startswith("; max_z_height:"):
            ln = f"; max_z_height: {max_z:.2f}"
        elif ln.startswith("; model printing time:") and "total estimated time" in ln:
            ln = re.sub(r"total estimated time: .*$", f"total estimated time: {fmt_minutes(total_r)}", ln)
        out.append(ln)
        if ln.startswith(MARK_HEADER_END):
            out.append(f"; MULTIPLATE: {n} plates joined into one job, start G-code once, end G-code once")
            for k, p in enumerate(plates):
                out.append(f";   {k + 1}. {p.label}")
            if job.ribs:
                out.append(RIB_MARK + " " + ", ".join(f"plate {k + 1} {v:g}%" for k, v in sorted(job.ribs.items())))

    for i, p in enumerate(plates):
        ofs_after = sum(incl_r[i + 1:])
        last = i == n - 1
        lo = p.exec_start + 1 if i == 0 else p.start_end + 1
        hi = p.exec_end + 1 if last else p.end_start
        bmap = {b.line: (k, b) for k, b in enumerate(p.boundaries)}
        plate_max_z_at_start = trk.max_z
        trk.max_z = 0.0
        if i > 0:
            emit(f"; ===== MULTIPLATE: plate {i + 1}/{n}: {p.label} =====")
        for li in range(lo, hi):
            ln = p.lines[li]
            if li == p.start_end + 1:
                trk.max_z = 0.0  # the start G-code's own Z moves (homing, wiping) are not part of the print
            if li in bmap:
                k, b = bmap[li]
                g = job.object_gaps.get((i, k), Gap("pause"))
                if g.mode != "none":
                    x, y, z = trk.pos["X"], trk.pos["Y"], trk.pos["Z"]
                    if None in (x, y, z):
                        raise MergeError(f"{p.label}: toolhead position unknown at object gap "
                                         f"{b.obj_from} -> {b.obj_to}; cannot park safely.")
                    px, py = park_for(p)
                    height = first_float(p.config.get("printable_height"), 250) or 250
                    lift = min(height, max(z, trk.max_z) + float(opts.object_lift))
                    r = fnum(retract_for(p))
                    tmpl = opts.object_gap_template
                    print_temp = trk.nozzle or p.start_nozzle_temp
                    is_pause = g.mode == "pause"
                    # a real pause is written exactly like Bambu Studio's layer pause: the printer parks the
                    # head and handles the heater itself. A timed wait is ours, so we park and cool ourselves.
                    park = "" if is_pause else "\n".join([
                        "M400", "M83", f"G1 E-{r} F1800 ; retract", "G90",
                        f"G1 Z{fnum(lift)} F900 ; lift above everything printed so far",
                        f"G1 X{fnum(px)} Y{fnum(py)} F12000 ; park", "M400"])
                    standby = ""
                    if opts.object_standby and not is_pause:
                        if "{standby}" not in tmpl or "{reheat}" not in tmpl:
                            raise MergeError("Object nozzle standby is set, but the object pause G-code template "
                                             "has no {standby} and {reheat} placeholders. Add them (or press 'Reset "
                                             "to defaults' in Edit pause G-code) or set the standby to 0.")
                        standby = f"M104 S{int(opts.object_standby)} ; MULTIPLATE nozzle standby during the wait"
                    if not print_temp:
                        raise MergeError(f"{p.label}: could not tell the print temperature at object gap "
                                         f"{b.obj_from} -> {b.obj_to}, so it cannot be restored after the pause.")
                    reheat = f"M109 S{fnum(print_temp)} ; MULTIPLATE make sure the nozzle is at print temperature"
                    purge = purge_for(tmpl, print_temp, p, f"before {b.obj_to}",
                                      [f"G1 E-{r} F1800 ; retract after purge, as the next object expects",
                                       f"G1 Z{fnum(lift)} F900 ; lift clear before travelling back"], lift, i)
                    if park:
                        marks.append({"plate": i, "kind": "park", "x": px, "y": py, "label": "park (wait)"})
                    ret = []
                    if park or purge:
                        ret = [f"G1 X{fnum(x)} Y{fnum(y)} F12000 ; back to where we were", f"G1 Z{fnum(z)} F900"]
                        if park and not purge:
                            ret.append(f"G1 E{r} F1800 ; un-retract")
                    vals = dict(park=park, purge=purge, prime="", x=fnum(x), y=fnum(y), z=fnum(z), lift_z=fnum(lift), park_x=fnum(px), park_y=fnum(py),
                                retract=fnum(retract_for(p)), wait=wait_line(g), obj_from=b.obj_from, obj_to=b.obj_to,
                                plate_no=i + 1, plate_name=p.name or p.label, next_no=i + 1, next_name=p.name or p.label,
                                standby=standby, reheat=reheat, extra="", bed_temp="", nozzle_temp="",
                                **{"return": "\n".join(ret)})
                    if is_pause and opts.object_standby:
                        standby_ignored.add("object")
                    printed_max_z = trk.max_z
                    for t in render(opts.object_gap_template, vals):
                        emit(t)
                    trk.max_z = printed_max_z  # our own lifts are not part of the print
                    summary.append(f"plate {i + 1}: {g.describe()} between {b.obj_from} and {b.obj_to}")
            m = _M73.match(ln)
            if m:
                r = int(m.group(2)) + ofs_after
                pct = max(0, min(100, int(100 * (total_r - r) / total_r)))
                ln = f"M73 P{pct} R{r}{m.group(3)}"
            else:
                m = _M73L.match(ln)
                if m:
                    ln = f"M73 L{int(m.group(1)) + layers_before[i]}{m.group(2)}"
            emit(ln)
        plate_max = trk.max_z
        trk.max_z = max(plate_max, plate_max_z_at_start)

        if not last:
            nxt = plates[i + 1]
            g = job.plate_gaps[i]
            if g.mode == "none":
                raise MergeError(f"The gap after plate {i + 1} must be a pause or a timed wait "
                                 f"(the bed has to be cleared before the next plate).")
            extra: list[str] = []
            if nxt.start_tool is not None and trk.tool is not None and nxt.start_tool != trk.tool:
                if nxt.start_load_block:
                    extra.append(f"; MULTIPLATE: switch filament T{trk.tool} -> T{nxt.start_tool} for the next plate")
                    extra.extend(nxt.start_load_block)
                    warnings.append(f"Plate {i + 2} starts with filament T{nxt.start_tool} but plate {i + 1} ended on "
                                    f"T{trk.tool}: the filament load block from plate {i + 2}'s start G-code is inserted.")
                else:
                    raise MergeError(f"Plate {i + 2} starts with filament T{nxt.start_tool} but plate {i + 1} ended on "
                                     f"T{trk.tool}, and no load block was found to switch it.")
            if nxt.bed_type != p.bed_type and nxt.start_ztrim:
                extra.append("; MULTIPLATE: z-trim for the next build plate type")
                extra.extend(nxt.start_ztrim)
            if nxt.start_bed_temp is None or nxt.start_nozzle_temp is None:
                raise MergeError(f"Could not find the first-layer temperatures of plate {i + 2} ({nxt.label}).")
            px, py = park_for(p)
            height = first_float(p.config.get("printable_height"), 250) or 250
            z = trk.pos["Z"] or plate_max
            lift = min(height, max(z, plate_max) + float(opts.plate_lift))
            standby = (f"M104 S{int(opts.nozzle_standby)} ; MULTIPLATE nozzle standby during the wait"
                       if opts.nozzle_standby and g.mode == "wait" else "")
            if opts.nozzle_standby and g.mode == "pause":
                standby_ignored.add("plate")
            purge = purge_for(opts.plate_gap_template, nxt.start_nozzle_temp, nxt, f"before plate {i + 2}", [], lift, i + 1)
            marks.append({"plate": i, "kind": "park", "x": px, "y": py, "label": "park"})
            prime = "" if purge else f"G1 E{fnum(retract_for(p))} F300 ; prime"
            vals = dict(park="", purge=purge, prime=prime, x=fnum(trk.pos["X"] or 0), y=fnum(trk.pos["Y"] or 0), z=fnum(z), lift_z=fnum(lift),
                        park_x=fnum(px), park_y=fnum(py), retract=fnum(retract_for(p)), wait=wait_line(g),
                        standby=standby, reheat="", extra="\n".join(extra), bed_temp=fnum(nxt.start_bed_temp),
                        nozzle_temp=fnum(nxt.start_nozzle_temp), plate_no=i + 1, next_no=i + 2,
                        plate_name=p.name or p.label, next_name=nxt.name or nxt.label, obj_from="", obj_to="",
                        **{"return": ""})
            for t in render(opts.plate_gap_template, vals):
                emit(t)
            summary.append(f"after plate {i + 1}: {g.describe()} (clear the bed), then plate {i + 2}")

    for kind in sorted(standby_ignored):
        warnings.append(f"The {kind} standby temperature is not used on {kind} gaps set to Pause: during a pause "
                        f"the printer switches the nozzle heater off by itself. It is reheated to print temperature "
                        f"before continuing. Standby temperatures apply to timed waits.")

    # anything after EXECUTABLE_BLOCK_END in the first plate (normally nothing)
    out.extend(p0.lines[p0.exec_end + 1:])
    return BuildResult(mf.relabel_gcode("\n".join(out), job.filaments) if job.filaments else "\n".join(out), pauses, waits, total_r, warnings, summary, marks)


# --------------------------------------------------------------------------
# Writing the result
# --------------------------------------------------------------------------
def _merge_slice_info(job: Job, res: BuildResult, base_root: ET.Element) -> bytes:
    root = ET.Element("config")
    hdr = base_root.find("header")
    if hdr is not None:
        root.append(copy.deepcopy(hdr))
    p0 = job.plates[0]
    plate = copy.deepcopy(p0.slice_plate_xml) if p0.slice_plate_xml is not None else ET.Element("plate")
    for tag in ("object", "filament"):
        for el in plate.findall(tag):
            plate.remove(el)

    def set_md(key, value):
        for m in plate.findall("metadata"):
            if m.get("key") == key:
                m.set("value", str(value))
                return
        ET.SubElement(plate, "metadata", key=key, value=str(value))

    set_md("index", 1)
    pred = p0.prediction
    for p in job.plates[1:]:
        pred += _first_m73_r(p.lines, p.start_end, p.exec_end) * 60
    set_md("prediction", int(pred))
    set_md("weight", f"{sum(p.weight for p in job.plates):.2f}")
    set_md("pause_count", res.pauses)
    if not _md(plate, "printer_model_id"):     # Bambu Studio's command line leaves it empty
        model_id = mf.printer_model_id(p0.printer_model)
        if model_id:
            set_md("printer_model_id", model_id)
        else:
            res.warnings.append(f"The printer id of '{p0.printer_model}' was not found, so Bambu Studio may refuse to "
                                f"send this file. Slice in Bambu Studio and use File > Export > Export all sliced file.")

    insert_at = len(plate.findall("metadata"))
    seen: dict[str, str] = {}
    shared: list[str] = []
    objs = []
    for p in job.plates:
        for oid, name in p.objects:
            if oid not in seen:
                seen[oid] = p.label
                objs.append(ET.Element("object", identify_id=oid, name=name, skipped="false"))
            elif seen[oid] != p.label and oid not in shared:
                shared.append(oid)
    if shared:
        res.warnings.append(f"Object id(s) {', '.join(shared)} appear on more than one plate (copies, or files sliced "
                            f"separately): skipping such an object from the printer skips it on every plate.")

    # per-layer filament lists: shift each plate's layer ranges by the layers printed before it
    lfl = plate.find("layer_filament_lists")
    if lfl is not None:
        for el in list(lfl):
            lfl.remove(el)
        offset = 0
        for p in job.plates:
            src = p.slice_plate_xml.find("layer_filament_lists") if p.slice_plate_xml is not None else None
            for el in (list(src) if src is not None else []):
                e = copy.deepcopy(el)
                rng = e.get("layer_ranges", "")
                e.set("layer_ranges", " ".join(str(int(v) + offset) for v in rng.split() if v.lstrip("-").isdigit()))
                lfl.append(e)
            offset += p.layers
    fil: dict[str, dict] = {}
    for p in job.plates:
        for f in p.filaments:
            fid = f.get("id")
            if fid in fil:
                a = fil[fid]
                for k in ("used_m", "used_g"):
                    try:
                        a[k] = f"{float(a.get(k, 0)) + float(f.get(k, 0)):.2f}"
                    except ValueError:
                        pass
                if int(fid) not in job.filaments and (a.get("type"), a.get("color")) != (f.get("type"), f.get("color")):
                    res.warnings.append(f"Filament slot {fid} is {a.get('type')} {a.get('color')} in one plate but "
                                        f"{f.get('type')} {f.get('color')} in {p.label}. Only one can be loaded.")
            else:
                fil[fid] = dict(f)
    for slot, f in job.filaments.items():
        if str(slot) in fil:
            mf.relabel_slice_info(fil[str(slot)], f)
    for k, el in enumerate(objs + [ET.Element("filament", **f) for f in fil.values()]):
        plate.insert(insert_at + k, el)
    root.append(plate)
    ET.indent(root, "  ")
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")


def _sliced_file_parts(zin: zipfile.ZipFile, index: int) -> dict[str, bytes]:
    """The 3MF parts that describe the plates, in the form of Bambu Studio's own "Export plate sliced file".

    The source may hold several plates, and a project sliced from the command line also holds the 3D models. Left in,
    Bambu Studio opens the result as an editable project with a plate that has no G-code: it then shows 0 g of filament
    and refuses to send the job ("Not all filaments used in slicing are mapped to the printer").
    """
    names = set(zin.namelist())
    parts = {}
    n = "3D/3dmodel.model"
    if n in names:
        t = zin.read(n).decode("utf-8")
        t = re.sub(r"<resources>.*?</resources>", "<resources>\n </resources>", t, flags=re.S)
        t = re.sub(r"<build\b[^>]*?(?:/>|>.*?</build>)", "<build/>", t, flags=re.S)
        parts[n] = re.sub(r"(/Metadata/plate_)\d+", r"\g<1>1", t).encode("utf-8")

    n = "Metadata/model_settings.config"
    if n in names:
        src = next((pl for pl in ET.fromstring(zin.read(n)).findall("plate") if _md(pl, "plater_id") == str(index)), None)
        root = ET.Element("config")
        plate = ET.SubElement(root, "plate")
        files = {"gcode_file": "plate_1.gcode", "thumbnail_file": "plate_1.png",
                 "thumbnail_no_light_file": "plate_no_light_1.png", "top_file": "top_1.png",
                 "pick_file": "pick_1.png", "pattern_bbox_file": "plate_1.json"}
        ET.SubElement(plate, "metadata", key="plater_id", value="1")
        for m in (src.findall("metadata") if src is not None else []):
            if m.get("key") not in files and m.get("key") != "plater_id":
                ET.SubElement(plate, "metadata", dict(m.attrib))
        for k, v in files.items():
            ET.SubElement(plate, "metadata", key=k, value="Metadata/" + v)
        ET.indent(root, "  ")
        parts[n] = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")

    parts["Metadata/_rels/model_settings.config.rels"] = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        b' <Relationship Target="/Metadata/plate_1.gcode" Id="rel-1" '
        b'Type="http://schemas.bambulab.com/package/2021/gcode"/>\n</Relationships>')

    n = "Metadata/filament_sequence.json"
    if n in names:
        seq = json.loads(zin.read(n)).get(f"plate_{index}")
        parts[n] = json.dumps({"plate_1": seq} if seq is not None else {}, separators=(",", ":")).encode()
    return parts


def write_outputs(job: Job, res: BuildResult, out_3mf: str | Path, write_plain_gcode: bool = True,
                  log=log_default) -> list[Path]:
    out_3mf = Path(out_3mf)
    gbytes = res.gcode.encode("utf-8", errors="surrogateescape")
    p0 = job.plates[0]
    base = p0.source_zip or p0.source
    written = []
    tmp = out_3mf.with_suffix(out_3mf.suffix + ".tmp")
    with zipfile.ZipFile(base) as zin, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        try:
            base_si = ET.fromstring(zin.read("Metadata/slice_info.config"))
        except KeyError:
            base_si = ET.Element("config")
        replace = {"Metadata/plate_1.gcode": gbytes,
                   "Metadata/plate_1.gcode.md5": hashlib.md5(gbytes).hexdigest().upper().encode(),
                   "Metadata/slice_info.config": _merge_slice_info(job, res, base_si)}
        replace.update(_sliced_file_parts(zin, p0.index))
        if p0.plate_json is not None:
            replace["Metadata/plate_1.json"] = p0.plate_json
        for kind, data in p0.images.items():
            replace["Metadata/" + kind.format(n=1)] = data
        ps = "Metadata/project_settings.config"
        if job.filaments and ps in zin.namelist():
            replace[ps] = mf.relabel_project(zin.read(ps), job.filaments)
        for item in zin.infolist():
            nm = item.filename
            if nm in replace:
                continue
            if re.fullmatch(r"Metadata/plate_\d+\.(gcode|gcode\.md5|json)", nm):
                continue  # other plates' G-code is now inside plate 1
            if re.fullmatch(r"Metadata/(plate|plate_no_light|top|pick)_\d+(_small)?\.png", nm):
                continue  # pictures of other plates (the first plate's are in replace)
            if nm.startswith(("3D/Objects/", "3D/_rels/")):
                continue  # 3D models: a sliced file has none
            zout.writestr(item, zin.read(nm))
        # Bambu Studio reads the parts in file order and drops the filament list when it comes before the plates
        last = "Metadata/slice_info.config"
        for nm in [n for n in replace if n != last] + [last]:
            zout.writestr(nm, replace[nm])
    os.replace(tmp, out_3mf)
    written.append(out_3mf)
    if write_plain_gcode:
        name = out_3mf.name
        stem = name[:-len(".gcode.3mf")] if name.lower().endswith(".gcode.3mf") else out_3mf.stem
        g = out_3mf.with_name(stem + ".gcode")
        g.write_bytes(gbytes)
        written.append(g)
    for w in written:
        log(f"Wrote {w}")
    return written


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------
def _parse_gap(s: str) -> Gap:
    s = s.strip().lower()
    if s in ("pause", "p"):
        return Gap("pause")
    if s in ("none", "off", "0"):
        return Gap("none")
    m = re.fullmatch(r"(wait:)?(\d+)s?", s)
    if m:
        return Gap("wait", int(m.group(2)))
    raise SystemExit(f"Gap must be pause, none or wait:<seconds>, not '{s}'")


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Join the plates of Bambu Studio 3MF files into one job with pauses.")
    ap.add_argument("inputs", nargs="+", help="sliced .gcode.3mf (or project .3mf, sliced on the fly)")
    ap.add_argument("-o", "--output", help="output .gcode.3mf (default: <first input>_multiplate.gcode.3mf)")
    ap.add_argument("--plates", help="which plates and order, e.g. 1,3,2 (counted over all inputs)")
    ap.add_argument("--copies", type=int, default=1, help="print the whole sequence this many times")
    ap.add_argument("--plate-gap", default="pause", help="pause | wait:<s> (default pause)")
    ap.add_argument("--object-gap", default="pause", help="pause | wait:<s> | none (by-object plates)")
    ap.add_argument("--park", help="X,Y park position (default: automatic)")
    ap.add_argument("--plate-lift", type=float, default=100.0)
    ap.add_argument("--object-lift", type=float, default=5.0)
    ap.add_argument("--standby", type=int, default=0, help="nozzle temp during plate pauses (0 = keep)")
    ap.add_argument("--object-standby", type=int, default=0, help="nozzle temp during object pauses (0 = keep)")
    ap.add_argument("--no-purge", action="store_true", help="no purge line before continuing after a pause")
    ap.add_argument("--purge-shift", type=float, default=2.5, help="move each new purge line this far (mm)")
    ap.add_argument("--filament", action="append", default=[], metavar="[SLOT=]PROFILE",
                    help="label a filament slot with this Bambu Studio profile (default slot 1; repeatable)")
    ap.add_argument("--rib-overlap", default="file", help="file (default: the rib_overlap=N tag in the process notes) | "
                    "off | a %% of the line width for every plate")
    ap.add_argument("--no-gcode", action="store_true", help="do not write the plain .gcode")
    a = ap.parse_args(argv)

    try:
        plates = []
        for f in a.inputs:
            plates += load_3mf(f)
        if a.plates:
            idx = [int(x) - 1 for x in a.plates.split(",")]
            plates = [plates[i] for i in idx]
        plates = plates * max(1, a.copies)
        seen: dict[tuple, int] = {}
        for k, p in enumerate(plates):   # number repeated plates: copy 2, copy 3 ...
            key = (str(p.source), p.index)
            seen[key] = seen.get(key, 0) + 1
            plates[k] = p.make_copy(seen[key])
        opts = Options(plate_lift=a.plate_lift, object_lift=a.object_lift, nozzle_standby=a.standby,
                       object_standby=a.object_standby, purge=not a.no_purge, purge_shift=a.purge_shift)
        if a.park:
            opts.park_x, opts.park_y = (float(v) for v in a.park.split(","))
        pg, og = _parse_gap(a.plate_gap), _parse_gap(a.object_gap)
        job = Job(plates, [copy.copy(pg) for _ in plates[1:]],
                  {(i, k): copy.copy(og) for i, p in enumerate(plates) for k in range(len(p.boundaries))}, opts)
        if a.rib_overlap != "off":
            job.ribs = {i: p.rib_overlap if a.rib_overlap == "file" else float(a.rib_overlap)
                        for i, p in enumerate(plates) if a.rib_overlap != "file" or p.rib_overlap is not None}
        for spec in a.filament:
            m = re.fullmatch(r"(?:(\d+)=)?(.+)", spec)
            job.filaments[int(m.group(1) or 1)] = pick_filament(m.group(2), plates[0])
        res = build(job)
        first = Path(a.inputs[0])
        stem = first.name[:-len(".gcode.3mf")] if first.name.lower().endswith(".gcode.3mf") else first.stem
        out = a.output or str(first.with_name(stem + "_multiplate.gcode.3mf"))
        write_outputs(job, res, out, not a.no_gcode)
        for s in res.summary:
            print("  " + s)
        for w in res.warnings:
            print("WARNING: " + w)
        print(f"{len(plates)} plates, {res.pauses} pauses, {res.waits} timed waits, about {fmt_minutes(res.total_minutes)} of printing.")
    except MergeError as e:
        raise SystemExit(f"ERROR: {e}")


if __name__ == "__main__":
    main()
