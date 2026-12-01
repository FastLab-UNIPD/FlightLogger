"""Per-drone memory for the tuning assistant (pure Python, no Qt).

A vehicle profile is a folder ``<slug>/`` in ``config_dir()/vehicles`` with ``profile.json``
(machine data) and ``notes.md`` (free markdown that the assistant maintains and the pilot may
edit by hand).
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
from datetime import datetime
from pathlib import Path

NOTES_MAX = 8000
SUMMARY_MAX = 300
HISTORY_MAX = 50

TUNING_PATTERNS = ["MC_*", "MPC_*", "IMU_*", "SENS_IMU*", "CA_*", "PWM_MAIN_*", "PWM_AUX_*",
                   "DSHOT_*", "THR_MDL_FAC", "MOT_*", "EKF2_*", "ATT_*", "SDLOG_PROFILE"]


def _today() -> str:
    return datetime.now().date().isoformat()


def identity(log) -> dict:
    """Who is this vehicle? Uses the flight controller's unique ID (``sys_uuid``) when logged.

    Fallback key when there is no board id: ``"<hardware>|<SYS_AUTOSTART>|<MAV_SYS_ID>"``.
    """
    info = log.ulog.msg_info_dict
    params = log.params
    board_id = info.get("sys_uuid") or None
    hw = " ".join(str(x) for x in (info.get("ver_hw"), info.get("ver_hw_subtype")) if x) or None
    sw = info.get("ver_sw")
    ident = {
        "board_id": board_id,
        "hardware": hw,
        "firmware": {"branch": info.get("ver_sw_branch"),
                     "commit": str(sw)[:8] if sw else None},
        "airframe": {k: params.get(k) for k in
                     ("SYS_AUTOSTART", "CA_AIRFRAME", "CA_ROTOR_COUNT", "MAV_TYPE")},
        "mav_sys_id": params.get("MAV_SYS_ID"),
    }
    ident["fallback_key"] = f"{hw}|{params.get('SYS_AUTOSTART')}|{params.get('MAV_SYS_ID')}"
    return ident


def tuning_params(log) -> dict:
    out = {}
    for name, val in log.params.items():
        if any(fnmatch.fnmatchcase(name, p) for p in TUNING_PATTERNS):
            out[name] = val
    return dict(sorted(out.items()))


def _same(a, b) -> bool:
    if a == b:
        return True
    try:
        fa, fb = float(a), float(b)
    except (TypeError, ValueError):
        return False
    return abs(fa - fb) <= 1e-6 * max(abs(fa), abs(fb))


def param_diff(profile: dict, current: dict) -> dict:
    snap = profile.get("param_snapshot") or {}
    changed = [{"name": k, "before": snap[k], "after": current[k]}
               for k in sorted(snap.keys() & current.keys()) if not _same(snap[k], current[k])]
    return {"changed": changed,
            "added": [{"name": k, "value": current[k]} for k in sorted(current.keys() - snap.keys())],
            "removed": [{"name": k, "value": snap[k]} for k in sorted(snap.keys() - current.keys())]}


def _slugify(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", name.strip()).strip("-.").lower()
    return s or "drone"


class VehicleStore:
    def __init__(self, root: Path | None = None):
        if root is None:
            from ..project import config_dir
            root = Path(config_dir()) / "vehicles"
        self.root = Path(root)

    # --- reading ---
    def folder(self, slug: str) -> Path:
        return self.root / slug

    def load(self, slug: str) -> dict:
        p = self.folder(slug) / "profile.json"
        if not re.fullmatch(r"[A-Za-z0-9._-]+", slug or "") or not p.is_file():
            raise ValueError(f"No vehicle profile '{slug}'")
        return json.loads(p.read_text(encoding="utf-8"))

    def notes(self, slug: str) -> str:
        p = self.folder(slug) / "notes.md"
        return p.read_text(encoding="utf-8") if p.is_file() else ""

    def list(self) -> list[dict]:
        out = []
        if self.root.is_dir():
            for d in sorted(self.root.iterdir()):
                if (d / "profile.json").is_file():
                    try:
                        out.append(json.loads((d / "profile.json").read_text(encoding="utf-8")))
                    except (OSError, ValueError):
                        continue
        return out

    def match(self, ident: dict) -> tuple[dict | None, list[dict]]:
        profiles = self.list()
        bid, fb = ident.get("board_id"), ident.get("fallback_key")
        for p in profiles:
            if bid and bid in p.get("board_ids", []):
                return p, []
            if not bid and fb and fb in p.get("fallback_keys", []):
                return p, []
        air = ident.get("airframe") or {}
        cands = []
        for p in profiles:
            pa = p.get("airframe") or {}
            if (p.get("hardware") == ident.get("hardware")
                    and pa.get("SYS_AUTOSTART") == air.get("SYS_AUTOSTART")
                    and pa.get("CA_AIRFRAME") == air.get("CA_AIRFRAME")):
                cands.append(p)
        return None, cands

    # --- writing ---
    def _unique_slug(self, name: str) -> str:
        base = _slugify(name)
        slug, i = base, 2
        while (self.root / slug).exists():
            slug, i = f"{base}-{i}", i + 1
        return slug

    @staticmethod
    def _write(path: Path, text: str) -> None:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)

    def save(self, ident: dict, log_file: str, tuning: dict, notes: str | None = None,
             name: str | None = None, history_summary: str | None = None,
             link_to: str | None = None, today: str | None = None) -> dict:
        today = today or _today()
        if notes is not None and len(notes) > NOTES_MAX:
            raise ValueError(f"Notes are {len(notes)} characters; the limit is {NOTES_MAX}. "
                             "Shorten them (drop stale info) and save again.")
        if history_summary is not None:
            history_summary = " ".join(history_summary.split())
            if len(history_summary) > SUMMARY_MAX:
                raise ValueError(f"history_summary is {len(history_summary)} characters; "
                                 f"keep it to one line of at most {SUMMARY_MAX}.")
        if link_to:
            profile = self.load(link_to)
        else:
            profile, _ = self.match(ident)
        if profile is None:
            if not (name and name.strip()):
                raise ValueError("This vehicle is new: give it a name (the `name` argument).")
            slug = self._unique_slug(name)
            profile = {"name": name.strip(), "slug": slug, "board_ids": [], "fallback_keys": [],
                       "created": today, "history": []}
        elif name and name.strip():
            profile["name"] = name.strip()
        slug = profile["slug"]
        bid, fb = ident.get("board_id"), ident.get("fallback_key")
        if bid and bid not in profile["board_ids"]:
            profile["board_ids"].append(bid)
        if not bid and fb and fb not in profile["fallback_keys"]:
            profile["fallback_keys"].append(fb)
        profile["hardware"] = ident.get("hardware")
        profile["airframe"] = ident.get("airframe") or {}
        profile["firmware"] = ident.get("firmware")
        profile["updated"] = today
        profile["param_snapshot"] = dict(tuning)
        profile["snapshot_log"] = log_file
        if history_summary:
            profile["history"].append({"date": today, "log_file": log_file,
                                       "summary": history_summary})
            profile["history"] = profile["history"][-HISTORY_MAX:]
        folder = self.folder(slug)
        folder.mkdir(parents=True, exist_ok=True)
        if notes is not None:
            self._write(folder / "notes.md", notes)
        elif not (folder / "notes.md").exists():
            self._write(folder / "notes.md", "")
        self._write(folder / "profile.json", json.dumps(profile, indent=2, sort_keys=True))
        return profile
