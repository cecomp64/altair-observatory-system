"""The calibration library (SPEC §8): masters Altair built, plus masters
imported from elsewhere: one file (`altair calib import FILE`), or every
master in a folder (`rigs.<rig>.masters_dirs`, scanned by the daemon and
`altair run`; `altair calib scan`; `altair calib import FOLDER`), e.g. a dark
and bias library made before Altair existed. An imported master is matched
like any other and can resolve open issues."""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from altair.catalog.db import Catalog, now_iso
from altair.config import AltairConfig
from altair.hub.reporters import enqueue_calibration_master
from altair.ingest.headers import FITS_SUFFIXES, XISF_SUFFIXES, normalize, read_header
from altair.publish.publisher import Publisher

log = logging.getLogger(__name__)

KINDS = ("BIAS", "DARK", "DARKFLAT", "FLAT")
SUFFIXES = FITS_SUFFIXES | XISF_SUFFIXES

_HEADER_KINDS = {"BIAS": "BIAS", "OFFSET": "BIAS", "DARK": "DARK", "FLAT": "FLAT", "DARKFLAT": "DARKFLAT", "FLATDARK": "DARKFLAT"}
# File and folder names, most specific first ("darkflat" before "dark" and "flat").
_NAME_KINDS = [(re.compile(r"dark[\s_-]?flat|flat[\s_-]?dark", re.I), "DARKFLAT"), (re.compile(r"bias|offset", re.I), "BIAS"),
               (re.compile(r"dark", re.I), "DARK"), (re.compile(r"flat", re.I), "FLAT")]
# WBPP-style name tokens (masterDark_BIN-1_EXPOSURE-300.00s_GAIN-100_OFFSET-50.xisf), used where the header is silent.
_NAME_TOKENS = {"exposure": re.compile(r"(?:^|_)EXPOSURE-([0-9.]+)s?(?=_|$)", re.I), "gain": re.compile(r"(?:^|_)GAIN-(-?[0-9.]+)(?=_|$)", re.I),
                "offset": re.compile(r"(?:^|_)OFFSET-(-?[0-9.]+)(?=_|$)", re.I), "binning": re.compile(r"(?:^|_)BIN-(\d+)(?:x\d+)?(?=_|$)", re.I),
                "filter": re.compile(r"(?:^|_)FILTER-([^_]+)(?=_|$)", re.I)}

_TOKEN = re.compile(r"(?:^|_)(?:BIN|EXPOSURE|EXPTIME|GAIN|OFFSET|FILTER|TEMP|SETTEMP|READOUT|ROTATOR|POSITION)-[^_]*", re.I)


def master_kind(header: dict[str, Any], path: Path, root: Path | None = None) -> str | None:
    """BIAS/DARK/DARKFLAT/FLAT from IMAGETYP (``Master Dark``, ``MASTERFLAT``,
    ``Dark Frame``…), else from the file name, then the folder names below ``root``."""
    raw = str(header.get("IMAGETYP") or header.get("FRAME") or "").upper()
    raw = re.sub(r"[\s_-]+", "", raw).removeprefix("MASTER").removesuffix("FRAME")
    if raw in _HEADER_KINDS:
        return _HEADER_KINDS[raw]
    if raw == "LIGHT":
        return None
    names = [path.stem]
    if root is not None:
        names += [p.name for p in path.parents if root in p.parents or p == root]
    for name in names:
        name = _TOKEN.sub("", name)   # drop KEY-value tokens: OFFSET-50 isn't a bias
        for pattern, kind in _NAME_KINDS:
            if pattern.search(name):
                return kind
    return None


def _name_fields(path: Path) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, pattern in _NAME_TOKENS.items():
        if m := pattern.search(path.stem):
            value = m.group(1)
            out[key] = f"{int(value)}x{int(value)}" if key == "binning" else value if key == "filter" else float(value)
    return out


class ImportError_(Exception):
    pass


def import_master(catalog: Catalog, config: AltairConfig, path: str | Path, *, kind: str | None, rig: str,
                  overrides: dict[str, Any] | None = None, root: Path | None = None, strict_rig: bool = False) -> dict:
    """Register ``path`` as a master: header fields, then WBPP-style name
    tokens where the header is silent, overridden by ``overrides``; stored
    like a built master (NAS, cache, S3 later). ``kind`` None: from IMAGETYP
    or the name. ``strict_rig``: refuse a master whose header names another
    camera (or, for a flat, another telescope)."""
    path = Path(path)
    if rig not in config.rigs:
        raise ImportError_(f"unknown rig {rig!r}")
    header = read_header(path)
    kind = (kind or master_kind(header, path, root) or "").upper()
    if kind not in KINDS:
        raise ImportError_(f"can't tell the master kind from IMAGETYP or the name: pass --kind ({', '.join(k.lower() for k in KINDS)})")
    rig_cfg = config.rigs[rig]
    fields = normalize(header, config, rig_cfg, path.name)
    for key, value in _name_fields(path).items():
        if fields.get(key) is None:
            fields[key] = value
    if strict_rig:
        if fields.get("camera") and fields["camera"] != rig_cfg.camera:
            raise ImportError_(f"camera {fields['camera']!r} isn't rig {rig}'s camera {rig_cfg.camera!r}")
        if kind == "FLAT" and fields.get("telescope") and fields["telescope"] != rig_cfg.telescope:
            raise ImportError_(f"telescope {fields['telescope']!r} isn't rig {rig}'s telescope {rig_cfg.telescope!r}")
    fields.update({k: v for k, v in (overrides or {}).items() if v is not None})
    night = fields.get("night")
    if not night and kind != "FLAT":
        # Darks and bias don't depend on the optics: the file's date is close enough for their age limit.
        night = datetime.fromtimestamp(path.stat().st_mtime, ZoneInfo(config.site.timezone)).date().isoformat()
    if not night:
        raise ImportError_("no DATE-OBS in the header: pass --night (a flat's date decides which equipment events it spans)")
    night = str(night)
    if kind == "FLAT" and not fields.get("filter"):
        raise ImportError_("a flat needs a filter: pass --filter")
    publisher = Publisher(catalog, config)
    suffix = Path(path).suffix.lower()
    sha, logical, _ = publisher.store(path, lambda s: f"calibration/masters/{kind.lower()}/{rig}/{night}/imported_{s[:8]}{suffix}",
                                      "calibration_master", rig=rig)
    with catalog.transaction() as tx:
        tx.execute(
            "INSERT OR IGNORE INTO calibration_masters(kind, sha256, source_frames_json, camera, telescope, filter, focal_length, exposure, gain, "
            "offset, sensor_temp, binning, readout_mode, width, height, rotator_pos, rotator_units, rig, night, n_frames, taken_at, imported) "
            "VALUES (?, ?, '[]', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (kind, sha, fields.get("camera") or rig_cfg.camera, fields.get("telescope") or rig_cfg.telescope,
             fields.get("filter") if kind == "FLAT" else None, fields.get("focal_length") or rig_cfg.focal_length_mm, fields.get("exposure"),
             _int(fields.get("gain")), _int(fields.get("offset")), fields.get("sensor_temp"), fields.get("binning") or "1x1",
             fields.get("readout_mode"), _int(fields.get("width")), _int(fields.get("height")),
             fields.get("rotator_pos") if kind == "FLAT" else None, rig_cfg.rotator.units if kind == "FLAT" else None, rig, night,
             _int(fields.get("n_frames")) or 1, fields["date_obs"].isoformat() if hasattr(fields.get("date_obs"), "isoformat") else f"{night}T12:00:00Z"))
        master = dict(tx.execute("SELECT * FROM calibration_masters WHERE sha256 = ?", (sha,)).fetchone())
        if config.hub.enabled:
            enqueue_calibration_master(tx, config, master["id"])
        rerun = publisher.auto_resolve(tx, master)
    return {**master, "logical_path": logical, "reruns_queued": rerun}


@dataclass
class ScanReport:
    seen: int = 0
    imported: list[dict] = field(default_factory=list)
    unchanged: int = 0
    settling: int = 0
    errors: list[str] = field(default_factory=list)
    reruns_queued: list[int] = field(default_factory=list)


def scan_folder(catalog: Catalog, config: AltairConfig, folder: str | Path, *, rig: str, settle_s: float = 60,
                report: ScanReport | None = None) -> ScanReport:
    """Add every new or changed master under ``folder`` to the library.
    A file seen before with the same size and time is skipped without being
    read, and so is one written in the last ``settle_s`` seconds (still being
    copied). A file that changes in place supersedes its earlier master. The
    files are copied into Altair's store, so later edits or deletions in the
    folder never change a master a night was processed with."""
    report = report or ScanReport()
    root = Path(folder)
    if not root.is_dir():
        report.errors.append(f"{root}: not a readable folder")
        return report
    now = time.time()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in SUFFIXES):
        report.seen += 1
        key = str(path.resolve())
        try:
            st = path.stat()
        except OSError as exc:
            report.errors.append(f"{path}: {exc}")
            continue
        known = catalog.one("SELECT * FROM master_files WHERE path = ?", (key,))
        if known and known["size"] == st.st_size and known["mtime_ns"] == st.st_mtime_ns:
            report.unchanged += 1
            if known["error"]:
                report.errors.append(f"{path}: {known['error']}")
            continue
        if now - st.st_mtime < settle_s:
            report.settling += 1
            continue
        master, error = None, None
        try:
            master = import_master(catalog, config, path, kind=None, rig=rig, root=root, strict_rig=True)
        except Exception as exc:  # noqa: BLE001 - one bad file never stops a scan
            error = str(exc)
            report.errors.append(f"{path}: {error}")
            log.warning("master %s not imported: %s", path, error)
        with catalog.transaction() as tx:
            if master and known and known["master_id"] and known["master_id"] != master["id"]:
                tx.execute("UPDATE calibration_masters SET superseded_by = ? WHERE id = ? AND superseded_by IS NULL",
                           (master["id"], known["master_id"]))
                if config.hub.enabled:
                    enqueue_calibration_master(tx, config, known["master_id"])
            tx.execute("INSERT OR REPLACE INTO master_files(path, rig, size, mtime_ns, sha256, master_id, error, seen_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, rig, st.st_size, st.st_mtime_ns, master["sha256"] if master else None,
                        master["id"] if master else (known["master_id"] if known else None), error, now_iso()))
        if master:
            report.imported.append(master)
            report.reruns_queued += master["reruns_queued"]
            log.info("master %s added to the library: %s %s", path, master["kind"], master["night"])
    return report


def scan_configured(catalog: Catalog, config: AltairConfig, *, rig: str | None = None, settle_s: float = 60) -> dict[str, ScanReport]:
    """Scan every rig's ``masters_dirs`` (or one rig's)."""
    out = {}
    for name, rig_cfg in config.rigs.items():
        if rig and name != rig:
            continue
        for folder in rig_cfg.masters_dirs:
            out[f"{name}:{folder}"] = scan_folder(catalog, config, folder, rig=name, settle_s=settle_s)
    return out


def library(catalog: Catalog, *, kind: str | None = None, rig: str | None = None, include_superseded: bool = False) -> list[dict]:
    clauses, args = ["1 = 1"], []
    if kind:
        clauses.append("kind = ?")
        args.append(kind.upper())
    if rig:
        clauses.append("rig = ?")
        args.append(rig)
    if not include_superseded:
        clauses.append("superseded_by IS NULL")
    rows = catalog.query(f"SELECT * FROM calibration_masters WHERE {' AND '.join(clauses)} ORDER BY rig, kind, night", tuple(args))
    return [{**dict(r), "sources": len(json.loads(r["source_frames_json"] or "[]"))} for r in rows]


def _int(value: Any) -> int | None:
    return None if value is None else int(round(float(value)))
