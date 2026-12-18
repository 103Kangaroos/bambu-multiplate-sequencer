"""
Filament profiles installed in Bambu Studio, and relabelling a finished job with one of them.

Relabelling changes which filament the file *says* it uses (profile name, Bambu filament id, type, vendor), which is
what Bambu Studio and the printer match against the loaded spool. Temperatures, flow and speeds are baked into the
sliced G-code and are not changed.
"""
from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path

DATA = Path(os.environ.get("APPDATA", Path.home())) / "BambuStudio"
_system: dict[str, dict] | None = None
_lock = threading.Lock()


@dataclass
class Filament:
    name: str
    id: str               # Bambu filament id (tray_info_idx), e.g. GFA11 or Pc6697d5
    type: str             # PLA, PLA-AERO, PETG ...
    vendor: str
    inherits: str         # parent of a user profile, "" otherwise
    user: bool
    nozzle_temp: float | None
    flow: float | None


def _read(folder: Path) -> dict[str, dict]:
    out = {}
    for f in folder.rglob("*.json") if folder.is_dir() else ():
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and d.get("name"):
            out[d["name"]] = d
    return out


def _user_folder() -> Path | None:
    """The profile folder of the account Bambu Studio is signed in to."""
    try:
        raw = (DATA / "BambuStudio.conf").read_text(encoding="utf-8", errors="replace")
        name = json.loads(raw[:raw.rindex("}") + 1]).get("app", {}).get("preset_folder") or "default"
    except (OSError, ValueError):
        name = "default"
    return DATA / "user" / name / "filament"


def _system_profiles() -> dict[str, dict]:
    global _system
    with _lock:
        if _system is None:
            found = {}
            root = DATA / "system"
            for vendor in sorted(root.iterdir()) if root.is_dir() else ():
                found.update(_read(vendor / "filament"))
            if not found:
                return {}         # Bambu Studio not set up yet: look again next time
            _system = found
        return _system


def _first(v):
    """First real value of a profile setting ('nil' = not overridden for that nozzle type)."""
    for x in v if isinstance(v, list) else [v]:
        if x not in (None, "", "nil"):
            return str(x)
    return ""


def _num(v) -> float | None:
    try:
        return float(_first(v))
    except ValueError:
        return None


def printer_names(cfg: dict[str, str]) -> set[str]:
    """Names a profile's 'compatible printers' list may use for the printer a plate was sliced for."""
    names = {cfg.get("printer_settings_id", "").strip('"')}
    model, nozzle = cfg.get("printer_model", "").strip('"'), cfg.get("nozzle_diameter", "").split(",")[0].strip()
    if model and nozzle:
        names.add(f"{model} {nozzle} nozzle")      # covers renamed (user) printer profiles
    return names - {""}


def available(cfg: dict[str, str]) -> list[Filament]:
    """Profiles usable on the printer in this slicing config: the user's own first, then Bambu Studio's."""
    system = _system_profiles()
    user = _read(_user_folder())
    every = {**system, **user}
    printers = printer_names(cfg)

    def get(d: dict, key: str):
        seen = set()
        while d is not None and d["name"] not in seen:
            if d.get(key) not in (None, "", []):
                return d[key]
            seen.add(d["name"])
            d = every.get(d.get("inherits") or "")
        return None

    out = []
    for d in every.values():
        mine = d["name"] in user
        if not mine and d.get("instantiation") != "true":
            continue
        fid = _first(get(d, "filament_id"))
        if not fid or not printers & set(get(d, "compatible_printers") or []):
            continue
        out.append(Filament(d["name"], fid, _first(get(d, "filament_type")), _first(get(d, "filament_vendor")),
                            (d.get("inherits") or "") if mine else "", mine,
                            _num(get(d, "nozzle_temperature")), _num(get(d, "filament_flow_ratio"))))
    return sorted(out, key=lambda f: (not f.user, f.name.lower()))


def printer_model_id(model: str) -> str:
    """Bambu's internal id of a printer model, e.g. 'Bambu Lab H2D' -> 'O1D' ('' when unknown)."""
    for f in (DATA / "system").glob(f"*/machine/{model}.json") if model else ():
        try:
            mid = json.loads(f.read_text(encoding="utf-8")).get("model_id")
        except (OSError, ValueError):
            continue
        if mid:
            return mid
    return ""


def find(name: str, cfg: dict[str, str]) -> Filament | None:
    return next((f for f in available(cfg) if f.name == name), None)


# ----------------------------------------------------------------------------- relabelling
_KEYS = {"filament_settings_id": "name", "filament_ids": "id", "filament_type": "type", "filament_vendor": "vendor"}


def relabel_gcode(gcode: str, chosen: dict[int, Filament]) -> str:
    """Change the filament names in the G-code's settings comment block ('; key = a;b'). Commands are untouched."""
    def fix(m):
        vals = re.findall(r'"[^"]*"|[^;]+', m.group(3))
        for slot, f in chosen.items():
            if slot <= len(vals):
                new = getattr(f, _KEYS[m.group(2)])
                vals[slot - 1] = f'"{new}"' if vals[slot - 1].startswith('"') or re.search(r"[\s;]", new) else new
        return m.group(1) + ";".join(vals)
    return re.sub(rf"^(; ({'|'.join(_KEYS)}) = )([^\r\n]*)", fix, gcode, flags=re.M)


def relabel_project(data: bytes, chosen: dict[int, Filament]) -> bytes:
    """Same for Metadata/project_settings.config."""
    d = json.loads(data)
    for slot, f in chosen.items():
        for key, attr in _KEYS.items():
            if isinstance(d.get(key), list) and slot <= len(d[key]):
                d[key][slot - 1] = getattr(f, attr)
        group = d.get("inherits_group")            # [process, filament 1, filament 2 ..., printer]
        if isinstance(group, list) and slot < len(group) - 1:
            group[slot] = f.inherits
    return json.dumps(d, indent=4, ensure_ascii=False).encode("utf-8")


def relabel_slice_info(attrs: dict, f: Filament) -> None:
    attrs["tray_info_idx"] = f.id
    attrs["type"] = f.type


def sliced_value(cfg: dict[str, str], key: str, slot: int) -> float | None:
    """A per-filament number from the sliced settings (several values per filament on multi-nozzle printers)."""
    vals = [v.strip() for v in cfg.get(key, "").split(",")]
    owner = [v.strip() for v in cfg.get("filament_self_index", "").split(",")]
    i = owner.index(str(slot)) if str(slot) in owner else slot - 1
    return _num(vals[i]) if i < len(vals) else None
