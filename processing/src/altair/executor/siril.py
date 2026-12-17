"""The Siril engine (docs/siril.md): ``CALIB_MASTER``, ``PROJECT_REFERENCE``
and ``NIGHT_STACK`` through ``siril-cli``, under the same job.json /
result.json contract as the PJSR runner (docs/pixinsight-cli.md).

A Siril script can't write JSON or choose between frames, so Altair drives
Siril one step at a time. Each step is a short ``.ssf`` script, run as
``siril-cli -d <work>/siril/seq -s <script>``. Between steps, Python places
the files, reads Siril's ``.seq`` files and decides what comes next. After
the last step it stamps the FITS keywords, measures coverage and writes
``result.json``, from its error path too.

The layout under the job's work directory:

    siril/NN_<step>.ssf   the scripts (kept with the work directory for debugging)
    siril/in/<name>/      inputs that need ``convert`` (anything but plain FITS)
    siril/seq/            sequences, calibration masters, calibrated frames
    siril/reg/            the registration sequence ``all_``: the project
                          reference as frame 1, then every calibrated light
    out/                  what result.json lists

Night stacks are registered to the project reference by putting the
reference into the sequence as frame 1 (``setref all_ 1``). Siril's
registered images are then in reference geometry, with uncovered pixels 0,
and the reference itself is left out of the stack (``unselect`` +
``-filter-included``), as SPEC §9.1 and §9.3 require.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np
from astropy.io import fits

from altair.config import Siril as SirilConfig
from altair.executor.pixinsight import RunOutcome

log = logging.getLogger("altair.siril")
RUNNER_VERSION = "siril-1"
FITS_EXTS = (".fits", ".fit", ".fts")
SCRIPT_HEAD = ("requires 1.4.0", "setext fits", "setcompress 0")
IMAGETYP = {"BIAS": "Master Bias", "DARK": "Master Dark", "DARKFLAT": "Master Dark Flat", "FLAT": "Master Flat"}


class SirilFailure(Exception):
    pass


class SirilTimeout(SirilFailure):
    pass


# ── the .seq file ────────────────────────────────────────────────────────
@dataclass
class SeqImage:
    """One image of a Siril sequence, as its ``.seq`` file describes it."""
    number: int                 # the file number: <name>_<number:05d>.fits
    included: bool
    fwhm: float | None = None
    wfwhm: float | None = None
    roundness: float | None = None
    background: float | None = None
    stars: int | None = None

    @property
    def measured(self) -> bool:
        return bool(self.fwhm and self.fwhm > 0 and self.stars)

    @property
    def eccentricity(self) -> float | None:
        if not self.roundness or self.roundness <= 0:
            return None
        return math.sqrt(max(0.0, 1.0 - min(1.0, self.roundness) ** 2))


def parse_seq(path: Path) -> list[SeqImage]:
    """The images of a ``.seq`` file with their registration data.

    ``I <number> <included>`` lists the images. ``R<layer> fwhm wfwhm
    roundness quality background stars H …`` follows for each image, per
    layer with registration data; the first layer that has any is used.
    An image that failed registration has an all-zero R line.
    """
    images: list[SeqImage] = []
    layers: dict[str, list[list[str]]] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if not parts or line.startswith("#"):
            continue
        if parts[0] == "I" and len(parts) >= 3:
            images.append(SeqImage(int(parts[1]), parts[2] != "0"))
        elif re.fullmatch(r"R\d", parts[0]) and len(parts) >= 7:
            layers.setdefault(parts[0], []).append(parts[1:7])
    for key in sorted(layers):
        rows = layers[key]
        if len(rows) != len(images) or not any(float(r[0]) > 0 for r in rows):
            continue
        for image, row in zip(images, rows):
            fwhm, wfwhm, roundness, _quality, background, stars = (float(v) for v in row)
            image.fwhm, image.wfwhm, image.roundness = fwhm or None, wfwhm or None, roundness or None
            image.background, image.stars = background, int(stars)
        break
    return images


# ── files ────────────────────────────────────────────────────────────────
def extension(path: str | Path) -> str:
    name = Path(path).name.lower()
    for ext in (".fits.fz", ".fit.fz", ".fts.fz"):
        if name.endswith(ext):
            return ext
    return Path(name).suffix


def place(src: str | Path, dst: Path, *, hardlink: bool = False) -> Path:
    """Put ``src`` at ``dst`` without copying when possible. Siril only reads
    sequence inputs. Hard links are only made to files of this work
    directory: a hard link to a read-only cache file would share its
    attributes, and deleting the work directory would have to change them."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    makers: list[Callable[[Any, Any], None]] = [os.link] if hardlink else []
    makers.append(os.symlink)
    for make in makers:
        try:
            make(os.path.abspath(src), dst)
            return dst
        except (OSError, NotImplementedError):
            continue
    shutil.copyfile(src, dst)
    return dst


def set_keywords(path: Path, keywords: dict[str, tuple[Any, str]]) -> None:
    with fits.open(path, mode="update") as hdul:
        header = hdul[0].header
        for key, (value, comment) in keywords.items():
            if value is not None:
                header[key] = (value, comment)


def coverage(path: Path) -> float:
    """The fraction of pixels covered by at least one frame (non-zero in any
    channel), as the PJSR runner's altairCoverage measures it."""
    with fits.open(path, memmap=True) as hdul:
        data = hdul[0].data
        covered = np.any(data != 0, axis=0) if data.ndim == 3 else data != 0
        return float(np.count_nonzero(covered)) / covered.size if covered.size else 0.0


def pixel_scale(path: Path) -> float | None:
    try:
        h = fits.getheader(path)
        pixel, focal = float(h.get("XPIXSZ") or 0), float(h.get("FOCALLEN") or 0)
        binning = float(h.get("XBINNING") or 1)
    except (OSError, ValueError, TypeError):
        return None
    return round(206.265 * pixel * binning / focal, 4) if pixel > 0 and focal > 0 else None


def median(values: list[float | None]) -> float | None:
    vals = sorted(v for v in values if v is not None)
    return float(np.median(vals)) if vals else None


# ── running Siril ────────────────────────────────────────────────────────
class Session:
    """The Siril steps of one job, sharing one timeout and one log."""

    def __init__(self, cfg: SirilConfig, root: Path, run: Callable[..., RunOutcome], log_path: Path, timeout_s: float):
        self.cfg = cfg
        self.root = root
        self.seq = root / "seq"
        self.reg = root / "reg"
        self.run_process = run
        self.log_path = log_path
        self.deadline = time.monotonic() + timeout_s
        self.steps = 0
        self.version: str | None = None
        self.seq.mkdir(parents=True, exist_ok=True)
        self.reg.mkdir(parents=True, exist_ok=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def step(self, name: str, lines: list[str]) -> None:
        self.steps += 1
        script = self.root / f"{self.steps:02d}_{name}.ssf"
        script.write_text("\n".join([*SCRIPT_HEAD, *lines]) + "\n", encoding="utf-8", newline="\n")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise SirilTimeout(f"timed out before step {name}")
        start = self.log_path.stat().st_size if self.log_path.exists() else 0
        outcome = self.run_process([self.cfg.executable, *self.cfg.extra_args, "-d", str(self.seq), "-s", str(script)],
                                   self.log_path, timeout_s=remaining, priority=self.cfg.priority)
        output = self._output(start)
        if self.version is None and (m := re.search(r"siril v?(\d+\.\d+\.\d+\S*)", output, re.IGNORECASE)):
            self.version = m.group(1)
        if outcome.timed_out:
            raise SirilTimeout(f"step {name} timed out")
        if outcome.returncode != 0:
            raise SirilFailure(f"step {name} failed (exit code {outcome.returncode}): {self.error(output)}")

    def _output(self, start: int) -> str:
        try:
            with open(self.log_path, "rb") as f:
                f.seek(start)
                return f.read().decode("utf-8", errors="replace")
        except OSError:
            return ""

    @staticmethod
    def error(output: str) -> str:
        """Siril's own words for a failed script: the line before
        ``Error in line …`` usually says why, the error line says where."""
        lines = [ln[5:].strip() if ln.startswith("log: ") else ln.strip() for ln in output.splitlines()]
        lines = [ln for ln in lines if ln and not ln.endswith("%")]
        for i, line in enumerate(lines):
            if line.startswith("Error in line"):
                return " ".join(lines[max(0, i - 1):i + 1])
        tail = [ln for ln in lines if "error" in ln.lower() or "failed" in ln.lower()]
        return (tail or lines or ["no output"])[-1]

    # ── script fragments ────────────────────────────────────────────────
    def sequence(self, name: str, paths: list[str]) -> list[str]:
        """Make the sequence ``<name>_`` of ``paths``, numbered from 1 in
        order. Plain FITS files are placed straight into seq/ under Siril's
        names; anything else (XISF, compressed FITS) goes through
        ``convert``. Returns the script lines that are needed."""
        if all(extension(p) in FITS_EXTS for p in paths):
            for i, p in enumerate(paths, 1):
                place(p, self.seq / f"{name}_{i:05d}.fits")
            return []
        folder = self.root / "in" / name
        for i, p in enumerate(paths, 1):
            place(p, folder / f"{i:05d}{extension(p)}")
        return [f"cd ../in/{name}", f"convert {name} -out=../../seq", "cd ../../seq"]

    def image(self, name: str, path: str, *, folder: str = "seq") -> list[str]:
        """A single image as ``<folder>/<name>.fits``: Siril calibrates with
        FITS masters only, so anything else is loaded and saved as FITS."""
        target = self.root / folder / f"{name}.fits"
        if extension(path) in FITS_EXTS:
            place(path, target)
            return []
        if target.exists() or target.is_symlink():
            target.unlink()   # never let Siril save through a link onto its target
        source = f"{name}_source{extension(path)}"
        place(path, self.seq / source)
        return [f"load {source}", f"save {'' if folder == 'seq' else '../' + folder + '/'}{name}"]

    def rejection(self, n: int) -> str:
        if n >= 8:
            return f"rej w {self.cfg.sigma_low:g} {self.cfg.sigma_high:g}"
        return "rej p 0.2 0.1"

    def drop_raw(self, name: str) -> None:
        """Raw inputs are no longer needed once calibrated; on Windows they
        may be copies (symlinks need Developer Mode), so free the space."""
        for p in self.seq.glob(f"{name}_[0-9]*.fits"):
            p.unlink(missing_ok=True)
        shutil.rmtree(self.root / "in" / name, ignore_errors=True)


def calibrate(seq_name: str, n: int, args: list[str], prefix: str = "pp_") -> str:
    if n == 1:
        return " ".join(["calibrate_single", f"{seq_name}_00001", *args, f"-prefix={prefix}"])
    return " ".join(["calibrate", f"{seq_name}_", *args, f"-prefix={prefix}"])


def light_calibration_args(cfg: SirilConfig, *, dark: str | None, flat: str | None, osc: bool) -> list[str]:
    args = []
    if dark:
        args.append(f"-dark={dark}")
        if cfg.cosmetic_correction:
            args.append("-cc=dark")
            if osc:
                args.append("-cfa")
    if flat:
        args.append(f"-flat={flat}")
        if osc:
            args.append("-equalize_cfa")
    if osc:
        args.append("-debayer")
    return args


# ── result.json ──────────────────────────────────────────────────────────
@dataclass
class Result:
    work_dir: Path
    status: str = "ok"
    error: str | None = None
    outputs: list[dict[str, Any]] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    frames: list[dict[str, Any]] = field(default_factory=list)
    software: dict[str, Any] = field(default_factory=lambda: {"runner": RUNNER_VERSION})

    def output(self, role: str, path: Path, source_sha256: str | None = None) -> None:
        self.outputs.append({"role": role, "path": str(path), "source_sha256": source_sha256})

    def write(self) -> None:
        doc = {"status": self.status, "error": self.error, "outputs": self.outputs, "metrics": self.metrics,
               "frames": self.frames, "measurements": [], "software": self.software}
        (self.work_dir / "result.json").write_text(json.dumps(doc, indent=1, default=str), encoding="utf-8", newline="\n")


# ── jobs ─────────────────────────────────────────────────────────────────
def calib_master(s: Session, job: dict, result: Result) -> None:
    m = job["master"]
    frames = job["frames"]
    n = len(frames)
    if not n:
        raise SirilFailure("no frames to integrate")
    lines = s.sequence("sub", [f["path"] for f in frames])
    seq = "sub"
    if m["kind"] == "FLAT":
        cal = job.get("calibrate_with") or {}
        dark = cal.get("darkflat") or cal.get("dark")
        bias = None if dark else cal.get("bias")
        if dark:
            lines += s.image("darkflat", dark["path"])
            lines.append(calibrate("sub", n, ["-dark=darkflat"]))
            seq = "pp_sub"
        elif bias:
            lines += s.image("bias", bias["path"])
            lines.append(calibrate("sub", n, ["-bias=bias"]))
            seq = "pp_sub"
    if n == 1:
        lines += [f"load {seq}_00001", "save master"]
    else:
        norm = "-norm=mul" if m["kind"] == "FLAT" else "-nonorm"
        lines.append(f"stack {seq}_ {s.rejection(n)} {norm} -out=master -32b")
    s.step("calib_master", lines)
    out = Path(job["output_dir"]) / f"master_{m['kind'].lower()}.fits"
    os.replace(s.seq / "master.fits", out)
    rotator = m.get("rotator_pos")
    set_keywords(out, {
        "IMAGETYP": (IMAGETYP.get(m["kind"], m["kind"]), "Altair calibration master"),
        "EXPTIME": (m.get("exposure"), "[s]"),
        "GAIN": (m.get("gain"), ""),
        "OFFSET": (m.get("offset"), ""),
        "CCD-TEMP": (m.get("sensor_temp"), "[C] median of the subs"),
        "FILTER": (m.get("filter") or None, ""),
        "FOCALLEN": (m.get("focal_length") or None, "[mm]"),
        "ROTATOR": (rotator, m.get("rotator_units") or ""),
        "ALTNSUBS": (n, "subs integrated"),
    })
    result.output("master", out)
    result.metrics = {"frames": n, "engine": "siril"}


def calibrate_groups(s: Session, job: dict, groups: list[dict], tag: str) -> list[tuple[dict, Path]]:
    """Calibrate each group in a Siril step of its own, with its own masters.
    Returns every light with the calibrated file it should have become
    (missing if Siril couldn't calibrate it)."""
    osc = (job.get("camera") or {}).get("type") == "osc"
    planned: list[tuple[dict, Path]] = []
    for i, group in enumerate(groups):
        name = f"{tag}{i}"
        lights = group["lights"]
        lines = s.sequence(name, [light["path"] for light in lights])
        dark = f"dark_{name}" if group.get("dark") else None
        flat = f"flat_{name}" if group.get("flat") else None
        if dark:
            lines += s.image(dark, group["dark"]["path"])
        if flat:
            lines += s.image(flat, group["flat"]["path"])
        lines.append(calibrate(name, len(lights), light_calibration_args(s.cfg, dark=dark, flat=flat, osc=osc)))
        s.step(f"calibrate_{name}", lines)
        s.drop_raw(name)
        planned += [(light, s.seq / f"pp_{name}_{k:05d}.fits") for k, light in enumerate(lights, 1)]
    return planned


def project_reference(s: Session, job: dict, result: Result) -> None:
    measured_all: list[dict] = []
    for fi, filt in enumerate(job.get("filters") or []):
        groups = [g for g in job["groups"] if g.get("filter") == filt]
        if not groups:
            continue
        planned = [(light, path) for light, path in calibrate_groups(s, job, groups, f"ref{fi}g") if path.exists()]
        if not planned:
            continue
        cand = s.root / f"cand{fi}"
        for k, (_light, path) in enumerate(planned, 1):
            place(path, cand / f"cand_{k:05d}.fits", hardlink=True)
        if len(planned) == 1:
            images = [SeqImage(1, True)]
        else:
            s.step(f"measure_f{fi}", [f"cd ../cand{fi}", "register cand_ -2pass"])
            images = parse_seq(cand / "cand_.seq")
        by_number = {img.number: img for img in images}
        best: tuple[dict, Path, SeqImage] | None = None
        for k, (light, path) in enumerate(planned, 1):
            img = by_number.get(k) or SeqImage(k, False)
            measured_all.append({"sha256": light["sha256"], "measured": img.measured, "fwhm": img.fwhm, "wfwhm": img.wfwhm,
                                 "eccentricity": img.eccentricity, "stars": img.stars})
            score = img.wfwhm or img.fwhm
            if (img.measured or len(planned) == 1) and (best is None or (score or math.inf) < (best[2].wfwhm or best[2].fwhm or math.inf)):
                best = (light, path, img)
        if best is None:
            continue
        light, path, img = best
        out = Path(job["output_dir"]) / f"reference_v{job.get('version')}.fits"
        shutil.copyfile(path, out)
        set_keywords(out, {"ALTREFV": (job.get("version"), "Altair project reference version")})
        result.output("reference", out, light["sha256"])
        result.metrics = {"filter": filt, "fwhm": img.fwhm, "wfwhm": img.wfwhm, "eccentricity": img.eccentricity, "stars": img.stars,
                          "psf_signal_weight": None, "pixel_scale_arcsec": pixel_scale(out), "solved": None, "engine": "siril"}
        result.frames = measured_all
        return
    raise SirilFailure("no measurable light frame for the reference")


def night_stack(s: Session, job: dict, result: Result) -> None:
    osc = (job.get("camera") or {}).get("type") == "osc"
    drizzle = int(job.get("drizzle_scale") or 1)
    if drizzle > 1 and osc:
        raise SirilFailure("Siril drizzles only undebayered CFA frames, which can't be registered to a debayered project "
                           "reference; use drizzle_scale 1 or engines.night_stack: pixinsight for OSC drizzle")
    reference = job.get("reference")
    if not reference or not reference.get("path"):
        raise SirilFailure("the night stack has no project reference")
    planned = calibrate_groups(s, job, job["groups"], "light")
    if lines := s.image("all_00001", reference["path"], folder="reg"):
        s.step("reference", lines)

    final = job.get("stack_kind") == "final" and job.get("keep_calibrated_frames")
    numbered: list[tuple[dict, int | None]] = []
    k = 1
    for light, path in planned:
        if not path.exists():
            numbered.append((light, None))
            continue
        k += 1
        place(path, s.reg / f"all_{k:05d}.fits", hardlink=True)
        numbered.append((light, k))
        if final:
            name = Path(light["path"]).name
            out = Path(job["output_dir"]) / f"{name[:-len(extension(name))]}_c.fits"
            place(path, out, hardlink=True)
            result.output("calibrated_frame", out, light["sha256"])
    if k == 1:
        raise SirilFailure("no light frame could be calibrated")

    register = "register all_ -prefix=r_" + (f" -drizzle -scale={drizzle}" if drizzle > 1 else "")
    s.step("register", ["cd ../reg", "setref all_ 1", register])
    images = {img.number: img for img in parse_seq(s.reg / "all_.seq")}
    frames, used = [], []
    for light, number in numbered:
        img = images.get(number) if number else None
        registered = number is not None and (s.reg / f"r_all_{number:05d}.fits").exists()
        ok = registered and img is not None and img.measured
        weight = 1.0 / img.wfwhm ** 2 if ok and img.wfwhm else None
        reason = None if ok else ("calibration failed" if number is None else
                                  "registration failed" if not registered else "not measurable")
        frames.append({"sha256": light["sha256"], "used": ok, "fwhm": img.fwhm if img else None, "wfwhm": img.wfwhm if img else None,
                       "eccentricity": img.eccentricity if img else None, "stars": img.stars if img else None,
                       "psf_signal_weight": None, "weight": weight, "reason": reason})
        if ok:
            used.append(number)
        elif registered:
            (s.reg / f"r_all_{number:05d}.fits").unlink(missing_ok=True)   # keep it out of the stack
    if not used:
        raise SirilFailure("no frame could be registered to the project reference")

    if len(used) == 1:
        lines = ["cd ../reg", f"load r_all_{used[0]:05d}", "save night_master"]
    else:
        weighting = f" -weight={s.cfg.weighting}" if s.cfg.weighting != "none" else ""
        lines = ["cd ../reg", "unselect r_all_ 1 1",
                 f"stack r_all_ {s.rejection(len(used))} -norm={s.cfg.normalization}{weighting} -rejmaps -filter-included "
                 f"-output_norm -out=night_master -32b"]
    s.step("stack", lines)
    out_dir = Path(job["output_dir"])
    master = out_dir / "night_master.fits"
    os.replace(s.reg / "night_master.fits", master)
    set_keywords(master, {"ALTREFV": (job.get("reference_version"), "registered to project reference version"),
                          "FILTER": (job.get("filter"), "")})
    result.output("master", master)
    for siril_name, role in (("night_master_low_rejmap.fits", "rejection_low"), ("night_master_high_rejmap.fits", "rejection_high")):
        if (s.reg / siril_name).exists():
            os.replace(s.reg / siril_name, out_dir / f"{role}.fits")
            result.output(role, out_dir / f"{role}.fits")
    result.frames = frames
    good = [f for f in frames if f["used"]]
    result.metrics = {"frames": len(used), "rejected": len(frames) - len(used), "overlap_fraction": coverage(master),
                      "fwhm": median([f["fwhm"] for f in good]), "eccentricity": median([f["eccentricity"] for f in good]),
                      "engine": "siril", "drizzle_scale": drizzle}


JOBS = {"CALIB_MASTER": calib_master, "PROJECT_REFERENCE": project_reference, "NIGHT_STACK": night_stack}


def run_job(job_json: Path, cfg: SirilConfig, *, run: Callable[..., RunOutcome], log_path: Path, timeout_s: float) -> RunOutcome:
    """Run one job through Siril. Like the PJSR runner, it always writes
    result.json in the work directory, except on a timeout (which the
    executor handles as one)."""
    started = time.monotonic()
    job = json.loads(job_json.read_text(encoding="utf-8"))
    work = Path(job["work_dir"])
    Path(job["output_dir"]).mkdir(parents=True, exist_ok=True)
    result = Result(work)
    session = Session(cfg, work / "siril", run, log_path, timeout_s)
    try:
        handler = JOBS.get(job["kind"])
        if handler is None:
            raise SirilFailure(f"the Siril engine doesn't run {job['kind']} jobs")
        handler(session, job, result)
    except SirilTimeout as exc:
        _log(log_path, f"siril engine: {exc}")
        return RunOutcome(None, True, time.monotonic() - started)
    except Exception as exc:  # noqa: BLE001 - every failure is reported in result.json
        if not isinstance(exc, SirilFailure):
            _log(log_path, traceback.format_exc())
        result.status, result.error = "error", str(exc)
        result.outputs, result.metrics, result.frames = [], {}, []
    result.software["siril"] = session.version
    result.write()
    return RunOutcome(0, False, time.monotonic() - started)


def _log(log_path: Path, text: str) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(text.rstrip() + "\n")
