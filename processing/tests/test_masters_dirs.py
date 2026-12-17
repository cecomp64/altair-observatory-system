"""Masters folders (SPEC §8.5): `rigs.<rig>.masters_dirs` name folders of
master darks, bias, dark-flats and flats made outside Altair. New and changed
masters join the calibration library and are matched like built ones."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from altair.calibration import master_kind, scan_configured, scan_folder
from altair.catalog.db import Catalog
from altair.cli import main
from altair.executor.executor import Executor
from altair.index.indexer import index
from altair.planner.plan import Planner

from conftest import write_fits
from helpers import fake_pixinsight, pipeline_config

NIGHT = "2026-09-24"


def masters_config(tmp_path, **overrides):
    config = pipeline_config(tmp_path, pixinsight=fake_pixinsight(tmp_path), paths={"published": str(tmp_path / "published")}, **overrides)
    config.rigs["esprit"].masters_dirs = [str(tmp_path / "Masters")]
    return config


def master_dark(folder: Path, name="Master Dark 300s.fits", **kw) -> Path:
    kw = {"imagetyp": "Master Dark", "object_": None, "filter_": None, "date_obs": "2026-09-20T12:00:00", "seed": 900, **kw}
    return write_fits(folder / name, **kw)


@pytest.mark.parametrize("imagetyp, name, expected", [
    ("Master Dark", "x.xisf", "DARK"),
    ("MASTERFLAT", "x.xisf", "FLAT"),
    ("Master Bias", "x.xisf", "BIAS"),
    ("Master Offset", "x.xisf", "BIAS"),
    ("Master Dark Flat", "x.xisf", "DARKFLAT"),
    ("Master Flat Dark", "x.xisf", "DARKFLAT"),
    ("Dark Frame", "x.xisf", "DARK"),
    ("", "masterDark_BIN-1_6248x4176_EXPOSURE-300.00s_GAIN-100_OFFSET-50.xisf", "DARK"),   # OFFSET-50 isn't a bias
    ("", "masterFlat_BIN-1_FILTER-Ha.xisf", "FLAT"),
    ("", "master_bias_gain100.fits", "BIAS"),
    ("", "flat-dark_2.5s.fits", "DARKFLAT"),
    ("", "stacked.fits", None),
    ("Master Light", "masterDark.xisf", None),   # the header says light: never guessed from the name
])
def test_master_kind(imagetyp, name, expected):
    assert master_kind({"IMAGETYP": imagetyp}, Path(name)) == expected


def test_master_kind_from_the_folder_name():
    root = Path("/lib")
    assert master_kind({}, Path("/lib/Darks/300s_g100.fits"), root) == "DARK"
    assert master_kind({}, Path("/lib/300s_g100.fits"), root) is None


def test_a_folder_of_masters_joins_the_library(tmp_path):
    config = masters_config(tmp_path)
    catalog = Catalog(config.catalog_path)
    lib = tmp_path / "Masters"
    master_dark(lib)
    write_fits(lib / "Bias" / "bias_g100.fits", imagetyp="", object_=None, filter_=None, exposure=0.0, seed=901)
    # WBPP names carry what the header lacks.
    write_fits(lib / "masterDark_BIN-1_EXPOSURE-120.00s_GAIN-139_OFFSET-21.fits", imagetyp="Master Dark", object_=None, filter_=None,
               exposure=None, GAIN=None, OFFSET=None, date_obs="2026-09-20T12:00:00", seed=902)
    write_fits(lib / "Master Flat Ha.fits", imagetyp="Master Flat", object_=None, exposure=2.5, date_obs="2026-09-23T04:00:00", seed=903)
    write_fits(lib / "Master Flat OIII.fits", imagetyp="Master Flat", object_=None, filter_="OIII", date_obs=None, seed=904)   # no date
    write_fits(lib / "Master Dark other cam.fits", imagetyp="Master Dark", object_=None, filter_=None, instrume="QHY268M", seed=905)
    write_fits(lib / "notes.fits", imagetyp="", object_=None, seed=906)

    report = scan_folder(catalog, config, lib, rig="esprit", settle_s=0)

    got = {(m["kind"], m["exposure"], m["gain"], m["offset"], m["filter"]) for m in report.imported}
    assert got == {("DARK", 300.0, 100, 50, None), ("BIAS", 0.0, 100, 50, None), ("DARK", 120.0, 139, 21, None), ("FLAT", 2.5, 100, 50, "Ha")}
    assert all(m["imported"] == 1 and m["rig"] == "esprit" for m in report.imported)
    errors = "\n".join(report.errors)
    assert "OIII" in errors and "DATE-OBS" in errors          # a flat's date decides which equipment events it spans
    assert "QHY268M" in errors and "notes.fits" in errors
    assert len(report.errors) == 3
    # Copied into Altair's store: the folder can change without changing a master already used.
    for m in report.imported:
        assert catalog.one("SELECT 1 FROM replicas WHERE sha256 = ? AND location = 'nas'", (m["sha256"],))

    again = scan_folder(catalog, config, lib, rig="esprit", settle_s=0)
    assert again.imported == [] and again.unchanged == 7 and len(again.errors) == 3   # not read again


def test_a_dark_without_a_date_takes_the_files_date(tmp_path):
    config = masters_config(tmp_path)
    catalog = Catalog(config.catalog_path)
    path = master_dark(tmp_path / "Masters", date_obs=None)
    os.utime(path, (1790000000, 1790000000))   # 2026-09-21 local

    [master] = scan_folder(catalog, config, tmp_path / "Masters", rig="esprit", settle_s=0).imported

    assert master["night"] == "2026-09-21"


def test_a_file_still_being_written_waits(tmp_path):
    config = masters_config(tmp_path)
    catalog = Catalog(config.catalog_path)
    master_dark(tmp_path / "Masters")

    report = scan_folder(catalog, config, tmp_path / "Masters", rig="esprit", settle_s=3600)

    assert report.settling == 1 and report.imported == []


def test_a_master_replaced_in_place_supersedes_the_old_one(tmp_path):
    config = masters_config(tmp_path)
    catalog = Catalog(config.catalog_path)
    path = master_dark(tmp_path / "Masters")
    [old] = scan_folder(catalog, config, tmp_path / "Masters", rig="esprit", settle_s=0).imported
    path.chmod(0o644)
    master_dark(tmp_path / "Masters", seed=999)

    [new] = scan_folder(catalog, config, tmp_path / "Masters", rig="esprit", settle_s=0).imported

    assert new["sha256"] != old["sha256"]
    assert catalog.one("SELECT superseded_by FROM calibration_masters WHERE id = ?", (old["id"],))["superseded_by"] == new["id"]


def test_a_new_master_dark_unblocks_a_night(tmp_path):
    """No darks taken that night: DARK_MISSING. A master dark dropped into the
    masters folder resolves it, and the night runs with it."""
    config = masters_config(tmp_path)
    catalog = Catalog(config.catalog_path)
    nina = tmp_path / "nina"
    for i in range(6):
        write_fits(nina / "LIGHT" / f"L_{i}.fits", date_obs=f"2026-09-25T06:{i:02d}:02", seed=i)
    for i in range(3):
        write_fits(nina / "FLAT" / f"F_{i}.fits", imagetyp="FLAT", object_="FlatWizard", exposure=2.5, date_obs=f"2026-09-25T12:1{i}:00",
                   seed=200 + i)
        write_fits(nina / "DARKFLAT" / f"DF_{i}.fits", imagetyp="DARKFLAT", object_=None, filter_=None, exposure=2.5,
                   date_obs=f"2026-09-25T12:2{i}:00", seed=300 + i)
    index(catalog, config, nina, rig="esprit", hub_config=None)
    planner = Planner(catalog, config)
    planner.plan_night("esprit", NIGHT)
    Executor(catalog, config).run_all()
    issue = catalog.one("SELECT id FROM issues WHERE kind = 'DARK_MISSING' AND status = 'open'")
    assert issue is not None

    master_dark(tmp_path / "Masters")
    [(where, report)] = scan_configured(catalog, config, settle_s=0).items()
    assert where == f"esprit:{tmp_path / 'Masters'}" and report.reruns_queued == [issue["id"]]

    planner.process_requests()
    reports = Executor(catalog, config).run_all()
    assert reports and all(r.status == "succeeded" for r in reports), [(r.kind, r.status, r.detail) for r in reports]
    assert catalog.one("SELECT count(*) AS n FROM night_masters WHERE kind = 'final'")["n"] == 1
    assert catalog.one("SELECT status FROM issues WHERE id = ?", (issue["id"],))["status"] != "open"


def test_index_puts_masters_it_finds_in_the_library(tmp_path):
    config = masters_config(tmp_path)
    catalog = Catalog(config.catalog_path)
    write_fits(tmp_path / "nina" / "L_0001.fits")
    master_dark(tmp_path / "nina" / "Masters")

    report = index(catalog, config, tmp_path / "nina", rig="esprit", hub_config=None)

    assert (report.indexed, report.masters, report.errors) == (1, 1, [])
    assert catalog.one("SELECT kind, imported FROM calibration_masters")["kind"] == "DARK"


def test_cli_scan_import_folder_and_run(tmp_path):
    config = masters_config(tmp_path)
    path = tmp_path / "altair.yaml"
    path.write_text(yaml.safe_dump(config.model_dump(mode="json")))
    run = lambda *args: CliRunner().invoke(main, ["--config", str(path), *args], catch_exceptions=False)
    master_dark(tmp_path / "Masters")
    write_fits(tmp_path / "elsewhere" / "Master Bias.fits", imagetyp="Master Bias", object_=None, filter_=None, exposure=0.0, seed=7)

    out = run("calib", "scan").output
    assert "added DARK 2026-09-19" in out and "1 file(s), 1 added" in out
    assert "0 added, 1 unchanged" in run("calib", "scan").output
    assert "added BIAS" in run("calib", "import", str(tmp_path / "elsewhere"), "--rig", "esprit").output
    master_dark(tmp_path / "Masters", name="Master Dark 120s.fits", exposure=120.0, seed=8)
    os.utime(tmp_path / "Masters" / "Master Dark 120s.fits", (1790000000, 1790000000))
    assert "added DARK" in run("run").output   # `altair run` picks up new masters first
    listing = run("calib", "list", "--kind", "dark").output
    assert listing.count("imported") == 2

    doctor = run("doctor").output
    assert "2 master(s) in the library" in doctor


def test_the_daemon_scans_masters_folders(tmp_path):
    from altair.daemon import Daemon

    config = masters_config(tmp_path)
    catalog = Catalog(config.catalog_path)
    assert "masters" in [w.name for w in Daemon(catalog, config).workers]
    config.rigs["esprit"].masters_dirs = []
    assert "masters" not in [w.name for w in Daemon(catalog, config).workers]
