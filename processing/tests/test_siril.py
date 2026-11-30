"""The Siril engine (docs/siril.md).

The unit tests run everywhere. The pipeline tests drive a real ``siril-cli``
on synthetic star fields and are skipped when no working Siril is found
(``ALTAIR_SIRIL`` names one explicitly)."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits

from altair.catalog.db import Catalog
from altair.config import Engines, Siril
from altair.executor import siril
from altair.executor.executor import Executor
from altair.executor.pixinsight import RunOutcome
from altair.planner.plan import Planner

from helpers import add_frame, fake_pixinsight, pipeline_config

SEQ = """#Siril sequence file. Contains list of images, selection, registration data and statistics
#S 'sequence_name' start_index nb_images nb_selected fixed_len reference_image version variable_size fz_flag drizzle
S 'all_' 1 4 3 5 0 6 0 0 0
L 1
I 1 1
I 2 1
I 3 0
I 5 1
R0 1.80034 1.80034 0.886163 0 0.000245818 392 H 1 0 0 0 1 0 0 0 1
R0 1.78833 2.08943 0.916743 0 0.000358597 374 H -0.99 -0.015 4639.92 0.015 -1.0 3521.31 5.3e-08 -7.1e-08 1
R0 0 0 0 0 0 0 H 0 0 0 0 0 0 0 0 0
R0 1.74679 2.01416 0.926893 0 0.000361072 378 H 1 0 0.7 0 1 -0.5 0 0 1
M0-0 16389120 16252475 -2.16342e-05 -5.70789e-05 0.00182628 -999999 -999999 -999999 -999999 -999999 -0.111589 0.917227 1 0.000348605
"""


# ── unit ─────────────────────────────────────────────────────────────────
def test_parse_seq_reads_images_and_registration_data(tmp_path):
    path = tmp_path / "all_.seq"
    path.write_text(SEQ)
    images = siril.parse_seq(path)
    assert [(i.number, i.included) for i in images] == [(1, True), (2, True), (3, False), (5, True)]
    assert images[1].fwhm == pytest.approx(1.78833) and images[1].wfwhm == pytest.approx(2.08943) and images[1].stars == 374
    assert images[1].eccentricity == pytest.approx((1 - 0.916743 ** 2) ** 0.5)
    assert not images[2].measured and images[2].fwhm is None and images[2].eccentricity is None
    assert images[3].measured


def test_parse_seq_uses_the_layer_that_has_registration_data(tmp_path):
    """Colour sequences register on green (R1); R0 may be all zeros."""
    path = tmp_path / "rgb_.seq"
    path.write_text("S 'rgb_' 1 2 2 5 0 6 0 0 0\nL 3\nI 1 1\nI 2 1\n"
                    "R0 0 0 0 0 0 0 H 0 0 0 0 0 0 0 0 0\nR0 0 0 0 0 0 0 H 0 0 0 0 0 0 0 0 0\n"
                    "R1 2.5 2.6 0.9 0 0.001 120 H 1 0 0 0 1 0 0 0 1\nR1 2.4 2.5 0.8 0 0.001 130 H 1 0 0 0 1 0 0 0 1\n")
    assert [i.stars for i in siril.parse_seq(path)] == [120, 130]


def test_siril_errors_are_reported_in_its_own_words():
    output = ("log: Running command: calibrate\nlog: 10%\n"
              "log: The file dark.xisf is not a FITS file or doesn't exists with FITS extensions.\n"
              "log: Error in line 13 ('calibrate'): invalid arguments.\nlog: Exiting batch processing.\n")
    assert siril.Session.error(output) == ("The file dark.xisf is not a FITS file or doesn't exists with FITS extensions. "
                                           "Error in line 13 ('calibrate'): invalid arguments.")
    assert siril.Session.error("") == "no output"


def test_calibration_commands():
    cfg = Siril()
    assert siril.calibrate("light0", 3, ["-dark=d"]) == "calibrate light0_ -dark=d -prefix=pp_"
    assert siril.calibrate("light0", 1, ["-dark=d"]) == "calibrate_single light0_00001 -dark=d -prefix=pp_"
    assert siril.light_calibration_args(cfg, dark="d", flat="f", osc=False) == ["-dark=d", "-cc=dark", "-flat=f"]
    assert siril.light_calibration_args(cfg, dark="d", flat="f", osc=True) == ["-dark=d", "-cc=dark", "-cfa", "-flat=f", "-equalize_cfa",
                                                                               "-debayer"]
    assert siril.light_calibration_args(Siril(cosmetic_correction=False), dark="d", flat=None, osc=False) == ["-dark=d"]
    assert siril.light_calibration_args(cfg, dark=None, flat=None, osc=False) == []


def test_extensions_and_placing(tmp_path):
    assert siril.extension("a/Light_0001.FITS") == ".fits"
    assert siril.extension("a/light.fits.fz") == ".fits.fz"
    assert siril.extension("m.xisf") == ".xisf"
    src = tmp_path / "src.fits"
    src.write_bytes(b"x")
    dst = siril.place(src, tmp_path / "seq" / "a_00001.fits")
    assert dst.read_bytes() == b"x"
    siril.place(src, dst, hardlink=True)   # replaces what is there
    assert dst.read_bytes() == b"x"


def test_sequences_place_fits_directly_and_convert_the_rest(tmp_path):
    s = siril.Session(Siril(), tmp_path / "siril", lambda *a, **k: RunOutcome(0, False, 0), tmp_path / "log", 60)
    lights = []
    for i in range(2):
        (tmp_path / f"l{i}.fits").write_bytes(b"f")
        (tmp_path / f"l{i}.xisf").write_bytes(b"x")
        lights.append(str(tmp_path / f"l{i}"))
    assert s.sequence("a", [p + ".fits" for p in lights]) == []
    assert sorted(p.name for p in s.seq.iterdir()) == ["a_00001.fits", "a_00002.fits"]
    assert s.sequence("b", [p + ".xisf" for p in lights]) == ["cd ../in/b", "convert b -out=../../seq", "cd ../../seq"]
    assert sorted(p.name for p in (s.root / "in" / "b").iterdir()) == ["00001.xisf", "00002.xisf"]
    assert s.image("dark_a", str(tmp_path / "l0.xisf")) == ["load dark_a_source.xisf", "save dark_a"]
    assert s.image("all_00001", str(tmp_path / "l0.xisf"), folder="reg") == ["load all_00001_source.xisf", "save ../reg/all_00001"]
    assert s.rejection(8).startswith("rej w") and s.rejection(7) == "rej p 0.2 0.1"


def test_engines_by_kind():
    e = Engines(night_stack="siril", calib_master="siril")
    assert [e.for_kind(k) for k in ("CALIB_MASTER", "PROJECT_REFERENCE", "NIGHT_STACK", "MERGE")] == ["siril", "pixinsight", "siril", "pixinsight"]
    assert e.uses("siril") and not Engines().uses("siril")
    with pytest.raises(ValueError):
        Engines(merge="siril")


def test_a_failed_siril_step_fails_the_job_with_sirils_message(tmp_path):
    def failing_siril(cmd, log_path, *, timeout_s, priority="below_normal", cwd=None):
        assert cmd[1:3] == ["-d", str(Path(cmd[2]))] and cmd[3] == "-s" and Path(cmd[4]).read_text().startswith("requires 1.4.0")
        with open(log_path, "a") as f:
            f.write("log: Loading sequence `sub_' failed.\nlog: Error in line 4 ('stack'): invalid input sequence.\n")
        return RunOutcome(1, False, 0.1)

    config = pipeline_config(tmp_path, engines={"calib_master": "siril"}, siril={"executable": "siril-cli", "timeout_minutes": 1},
                             pixinsight={"max_attempts": 1})
    catalog = Catalog(config.catalog_path)
    for i in range(3):
        add_frame(catalog, "dark", date_obs=f"2026-09-25T12:0{i}:00Z", nas_root=config.storage.nas.root)
    Planner(catalog, config).plan_night("esprit", "2026-09-24")
    report = Executor(catalog, config, run=failing_siril).run_once()
    assert report.kind == "CALIB_MASTER" and report.status == "failed"
    assert report.detail == "Siril: step calib_master failed (exit code 1): Loading sequence `sub_' failed. Error in line 4 ('stack'): invalid input sequence."
    job = catalog.one("SELECT * FROM jobs WHERE id = ?", (report.job_id,))
    assert json.loads((Path(config.paths.work_dir) / str(job["id"]) / "job.json").read_text())["engine"] == "siril"


def test_a_siril_timeout_is_a_timeout(tmp_path):
    config = pipeline_config(tmp_path, engines={"calib_master": "siril"}, siril={"executable": "siril-cli", "timeout_minutes": 1})
    catalog = Catalog(config.catalog_path)
    for i in range(3):
        add_frame(catalog, "dark", date_obs=f"2026-09-25T12:0{i}:00Z", nas_root=config.storage.nas.root)
    Planner(catalog, config).plan_night("esprit", "2026-09-24")
    report = Executor(catalog, config, run=lambda *a, **k: RunOutcome(None, True, 60)).run_once()
    assert report.status == "queued" and report.detail == "Siril timed out after 1 min"


# ── a real Siril ─────────────────────────────────────────────────────────
def _working_siril() -> str | None:
    """A siril-cli that answers ``--version``. A broken install can leave the
    probe unkillable, so it's never waited on past its timeout."""
    if os.environ.get("ALTAIR_SIRIL") == "":
        return None
    candidates = [os.environ.get("ALTAIR_SIRIL"), "/Applications/Siril.app/Contents/MacOS/siril-cli",
                  "C:/Program Files/Siril/bin/siril-cli.exe", shutil.which("siril-cli")]
    for exe in dict.fromkeys(filter(None, candidates)):
        if not Path(exe).exists():
            continue
        try:
            proc = subprocess.Popen([exe, "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True)
            out, _ = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            continue
        except OSError:
            continue
        if proc.returncode == 0 and "siril 1." in out.lower():
            return exe
    return None


SIRIL = _working_siril()
needs_siril = pytest.mark.skipif(SIRIL is None, reason="no working siril-cli (set ALTAIR_SIRIL)")
W, H = 480, 360
STARS = np.random.default_rng(7).uniform([10, 10, 300], [W - 10, H - 10, 6000], (140, 3))


def _fits_bytes(data: np.ndarray, imagetyp: str, exposure: float) -> bytes:
    header = fits.Header({"IMAGETYP": imagetyp, "EXPTIME": exposure, "FILTER": "Ha", "XPIXSZ": 3.76, "FOCALLEN": 550.0,
                          "XBINNING": 1, "GAIN": 100, "OFFSET": 50, "CCD-TEMP": -10.0})
    buf = io.BytesIO()
    fits.PrimaryHDU(np.clip(data, 0, 65535).astype(np.uint16), header).writeto(buf)
    return buf.getvalue()


def _vignetting() -> np.ndarray:
    y, x = np.mgrid[0:H, 0:W]
    return 1 - 0.25 * (((x - W / 2) / W) ** 2 + ((y - H / 2) / H) ** 2) * 4


def light(i: int, *, rng) -> bytes:
    dx, dy = rng.uniform(-6, 6, 2)
    y, x = np.mgrid[0:H, 0:W]
    sky = np.full((H, W), 400.0)
    for sx, sy, flux in STARS:
        sky += flux * np.exp(-(((x - sx - dx) ** 2 + (y - sy - dy) ** 2) / (2 * 1.3 ** 2)))
    return _fits_bytes(rng.poisson(sky * _vignetting()) + 150 + rng.normal(0, 3, (H, W)), "LIGHT", 300.0)


def calibration(kind: str, *, rng) -> bytes:
    if kind == "flat":
        return _fits_bytes(rng.normal(20000, 120, (H, W)) * _vignetting() + 150, "FLAT", 2.5)
    return _fits_bytes(rng.normal(150, 3, (H, W)), kind.upper(), 300.0 if kind == "dark" else 2.5)


def synthetic_night(catalog, config, night="2026-09-24", lights=6):
    rng = np.random.default_rng(11)
    nas = config.storage.nas.root
    shas = []
    for i in range(lights):
        shas.append(add_frame(catalog, night=night, date_obs=f"2026-09-25T06:{i:02d}:00Z", nas_root=nas, width=W, height=H,
                              content=light(i, rng=rng))[1])
    for i in range(3):
        add_frame(catalog, "dark", night=night, date_obs=f"2026-09-25T12:0{i}:00Z", nas_root=nas, width=W, height=H,
                  content=calibration("dark", rng=rng))
        add_frame(catalog, "darkflat", night=night, exposure=2.5, date_obs=f"2026-09-25T12:1{i}:00Z", nas_root=nas, width=W, height=H,
                  content=calibration("darkflat", rng=rng))
        add_frame(catalog, "flat", night=night, exposure=2.5, date_obs=f"2026-09-25T12:2{i}:00Z", nas_root=nas, width=W, height=H,
                  content=calibration("flat", rng=rng))
    return shas


@pytest.fixture
def siril_setup(tmp_path):
    config = pipeline_config(tmp_path, pixinsight=fake_pixinsight(tmp_path), paths={"published": str(tmp_path / "published")},
                             siril={"executable": SIRIL, "timeout_minutes": 10},
                             engines={"calib_master": "siril", "project_reference": "siril", "night_stack": "siril"})
    return config, Catalog(config.catalog_path)


@needs_siril
def test_a_night_through_siril_end_to_end(siril_setup, tmp_path):
    config, catalog = siril_setup
    lights = synthetic_night(catalog, config)
    Planner(catalog, config).plan_night("esprit", "2026-09-24")
    reports = Executor(catalog, config, keep_work_dirs=True).run_all()
    assert [(r.kind, r.status, r.detail) for r in reports] == [
        ("CALIB_MASTER", "succeeded", None), ("CALIB_MASTER", "succeeded", None), ("CALIB_MASTER", "succeeded", None),
        ("PROJECT_REFERENCE", "succeeded", None), ("NIGHT_STACK", "succeeded", None), ("MERGE", "succeeded", None)]

    # Calibration masters: FITS, stamped like the PJSR runner's.
    for m in catalog.query("SELECT * FROM calibration_masters"):
        blob = catalog.one("SELECT * FROM blobs WHERE sha256 = ?", (m["sha256"],))
        assert blob["logical_path"].endswith(".fits")
        uri = catalog.one("SELECT uri FROM replicas WHERE sha256 = ? AND location = 'nas'", (m["sha256"],))["uri"]
        header = fits.getheader(uri)
        assert header["IMAGETYP"] == siril.IMAGETYP[m["kind"]] and header["ALTNSUBS"] == 3
    flat = catalog.one("SELECT * FROM calibration_masters WHERE kind = 'FLAT'")
    data = fits.getdata(catalog.one("SELECT uri FROM replicas WHERE sha256 = ? AND location = 'nas'", (flat["sha256"],))["uri"])
    assert data[H // 2, W // 2] > data[5, 5] * 1.15   # the vignetting survived dark-flat calibration and integration

    project = catalog.one("SELECT * FROM projects")
    ref = catalog.one("SELECT * FROM reference_frames")
    assert project["reference_sha256"] == ref["sha256"] and ref["source_sha256"] in lights
    assert json.loads(ref["metrics_json"])["engine"] == "siril" and json.loads(ref["metrics_json"])["pixel_scale_arcsec"] == pytest.approx(1.41, abs=0.01)

    nm = catalog.one("SELECT * FROM night_masters")
    metrics = json.loads(nm["metrics_json"])
    assert nm["kind"] == "final" and nm["n_frames"] == 6 and json.loads(nm["input_frames_json"]) == sorted(lights)
    assert metrics["engine"] == "siril" and 0.9 < metrics["overlap_fraction"] < 1.0 and 1.5 < metrics["fwhm"] < 5
    assert len(json.loads(nm["calib_json"])["calibrated"]) == 6
    master = Path(catalog.one("SELECT uri FROM replicas WHERE sha256 = ? AND location = 'nas'", (nm["sha256"],))["uri"])
    header = fits.getheader(master)
    assert header["ALTREFV"] == 1 and header["FILTER"] == "Ha" and fits.getdata(master).shape == (H, W)
    quality = [json.loads(r["quality_json"]) for r in catalog.query("SELECT quality_json FROM frames WHERE image_type = 'light'")]
    assert all(q["fwhm"] > 0 and q["weight"] > 0 and q["stars"] > 20 for q in quality)
    job = catalog.one("SELECT * FROM jobs WHERE kind = 'NIGHT_STACK'")
    assert json.loads(job["result_json"])["software"]["siril"].startswith("1.")
    # The merge ran on (fake) PixInsight with the Siril night master.
    assert catalog.one("SELECT * FROM multi_night_masters")["n_nights"] == 1


@needs_siril
def test_siril_drops_a_frame_it_cannot_register(siril_setup):
    config, catalog = siril_setup
    lights = synthetic_night(catalog, config, lights=7)
    blank = add_frame(catalog, night="2026-09-24", date_obs="2026-09-25T06:30:00Z", nas_root=config.storage.nas.root, width=W, height=H,
                      content=_fits_bytes(np.random.default_rng(3).normal(550, 5, (H, W)), "LIGHT", 300.0))[1]
    Planner(catalog, config).plan_night("esprit", "2026-09-24")
    reports = Executor(catalog, config).run_all()
    assert {r.status for r in reports} == {"succeeded"}
    nm = catalog.one("SELECT * FROM night_masters")
    assert nm["n_frames"] == 7 and nm["n_rejected"] == 1 and blank not in json.loads(nm["input_frames_json"])
    row = catalog.one("SELECT status, status_reason FROM frames WHERE sha256 = ?", (blank,))
    assert (row["status"], row["status_reason"]) == ("rejected", "registration failed")
    assert set(json.loads(nm["input_frames_json"])) == set(lights)


@needs_siril
@pytest.mark.skipif(sys.platform == "win32", reason="the drizzled master is large for CI disks")
def test_siril_drizzles_into_project_geometry(siril_setup, tmp_path):
    config, catalog = siril_setup
    synthetic_night(catalog, config, lights=6)
    Planner(catalog, config).plan_night("esprit", "2026-09-24")
    with catalog.transaction() as tx:
        for job in tx.execute("SELECT id, plan_json FROM jobs WHERE kind = 'NIGHT_STACK'").fetchall():
            plan = json.loads(job["plan_json"])
            plan["drizzle_scale"] = 2
            tx.execute("UPDATE jobs SET plan_json = ? WHERE id = ?", (json.dumps(plan), job["id"]))
    reports = Executor(catalog, config).run_all()
    assert [r.status for r in reports if r.kind == "NIGHT_STACK"] == ["succeeded"]
    nm = catalog.one("SELECT * FROM night_masters")
    master = catalog.one("SELECT uri FROM replicas WHERE sha256 = ? AND location = 'nas'", (nm["sha256"],))["uri"]
    assert fits.getdata(master).shape == (2 * H, 2 * W)
