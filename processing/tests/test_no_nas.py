"""No-NAS mode (docs/SPEC.md §7.12): without a `nas` location, frames are
collected and processed where NINA wrote them (or where `altair index`
found them). Nothing raw is copied; outputs go to the cache."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from altair import nights
from altair.catalog.db import Catalog
from altair.collector.rig_worker import RigCollector
from altair.executor.executor import Executor
from altair.index.indexer import index
from altair.planner.plan import Planner
from altair.storage import blobs
from altair.storage.cleanup import Cleaner
from altair.storage.stager import Stager

from conftest import write_fits
from helpers import Clock, fake_pixinsight, pipeline_config

NIGHT = "2026-09-24"


def no_nas_config(tmp_path, **overrides):
    config = pipeline_config(tmp_path, pixinsight=fake_pixinsight(tmp_path), paths={"published": str(tmp_path / "published")}, **overrides)
    config.storage.locations = [loc for loc in config.storage.locations if loc.name != "nas"]
    assert config.storage.nas is None
    return config


@pytest.fixture
def site(tmp_path):
    config = no_nas_config(tmp_path)
    catalog = Catalog(config.catalog_path)
    clock = Clock()

    class Site:
        pass

    s = Site()
    s.tmp, s.config, s.catalog, s.clock, s.rig = tmp_path, config, catalog, clock, tmp_path / "rig"
    s.collector = RigCollector(catalog, config, "esprit", clock=clock, exclusive_open=lambda p: True)
    yield s
    catalog.close()


def a_night(rig: Path, lights=6) -> list[Path]:
    files = [write_fits(rig / NIGHT / "M31" / "LIGHT" / f"L_{i:04d}.fits", date_obs=f"2026-09-25T06:{i:02d}:02", seed=i)
             for i in range(lights)]
    for i in range(3):
        files.append(write_fits(rig / NIGHT / "DARK" / f"D_{i}.fits", imagetyp="DARK", object_=None, filter_=None,
                                date_obs=f"2026-09-25T12:0{i}:00", seed=100 + i))
        files.append(write_fits(rig / NIGHT / "FLAT" / f"F_{i}.fits", imagetyp="FLAT", object_="FlatWizard", exposure=2.5,
                                date_obs=f"2026-09-25T12:1{i}:00", seed=200 + i))
        files.append(write_fits(rig / NIGHT / "DARKFLAT" / f"DF_{i}.fits", imagetyp="DARKFLAT", object_=None, filter_=None, exposure=2.5,
                                date_obs=f"2026-09-25T12:2{i}:00", seed=300 + i))
    return files


def collect(site) -> None:
    site.collector.poll()
    site.clock.advance(61)
    site.collector.poll()


def test_frames_are_collected_in_place_without_a_copy(site):
    files = a_night(site.rig, lights=2)
    collect(site)

    assert site.catalog.one("SELECT count(*) AS n FROM frames")["n"] == len(files)
    locations = {r["location"] for r in site.catalog.query("SELECT location FROM replicas")}
    assert locations == {"rig:esprit"}
    for row in site.catalog.query("SELECT r.uri, b.sha256 FROM replicas r JOIN blobs b USING (sha256)"):
        assert Path(row["uri"]).is_file() and str(row["uri"]).startswith(str(site.rig))
    assert site.catalog.one("SELECT count(*) AS n FROM spool_files")["n"] == 0
    assert not (site.tmp / "spool").exists() or not any((site.tmp / "spool").rglob("*.fits"))


def test_closing_a_night_keeps_its_manifest_in_the_cache(site):
    a_night(site.rig, lights=1)
    collect(site)
    nights.request_close(site.catalog, site.config, rig="esprit", night=NIGHT, closed_by="session_end", at="2026-09-25T12:40:00Z")
    assert site.collector.poll().closed == [NIGHT]

    night = site.catalog.one("SELECT * FROM collections WHERE rig = 'esprit' AND night = ?", (NIGHT,))
    replica = site.catalog.one("SELECT location, uri FROM replicas WHERE sha256 = ?", (night["manifest_sha256"],))
    assert replica["location"] == "cache"
    assert json.loads(Path(replica["uri"]).read_text())["night"] == NIGHT


def test_a_whole_night_runs_on_the_originals(site, monkeypatch):
    a_night(site.rig)
    collect(site)
    staged: list[dict[str, str]] = []
    handoff = Stager.handoff
    monkeypatch.setattr(Stager, "handoff", lambda self, work, paths, names: staged.append(dict(paths)) or handoff(self, work, paths, names))

    Planner(site.catalog, site.config).plan_night("esprit", NIGHT)
    reports = Executor(site.catalog, site.config).run_all()

    assert [r.status for r in reports] and all(r.status == "succeeded" for r in reports)
    assert site.catalog.one("SELECT count(*) AS n FROM night_masters")["n"] == 1
    raw = {r["sha256"] for r in site.catalog.query("SELECT sha256 FROM blobs WHERE data_class IN ('raw_light', 'raw_calibration')")}
    read = {sha: path for paths in staged for sha, path in paths.items() if sha in raw}
    assert read and all(path.startswith(str(site.rig)) for path in read.values())   # read in place, never copied
    assert not site.catalog.query("SELECT 1 FROM replicas WHERE location = 'cache' AND sha256 IN (SELECT sha256 FROM blobs "
                                  "WHERE data_class IN ('raw_light', 'raw_calibration'))")
    master = site.catalog.one("SELECT r.location FROM night_masters n JOIN replicas r ON r.sha256 = n.sha256")
    assert master["location"] == "cache"   # outputs live outside the NINA folder


def test_indexed_folders_are_read_in_place_too(tmp_path):
    config = no_nas_config(tmp_path)
    catalog = Catalog(config.catalog_path)
    path = write_fits(tmp_path / "archive" / "L_0001.fits")
    index(catalog, config, tmp_path / "archive", rig="esprit", hub_config=None)
    sha = catalog.one("SELECT sha256 FROM frames")["sha256"]

    result = Stager(catalog, config).stage(1, [sha])

    assert result.ready and result.paths[sha] == str(path.resolve())


def test_an_original_that_changed_is_not_used(site):
    path = a_night(site.rig, lights=1)[0]
    collect(site)
    sha = site.catalog.one("SELECT sha256 FROM frames WHERE file_name = ?", (path.name,))["sha256"]
    path.chmod(0o644)
    path.write_bytes(path.read_bytes() + b"\0" * 2880)

    result = Stager(site.catalog, site.config).stage(1, [sha])

    assert not result.ready
    assert site.catalog.one("SELECT state FROM replicas WHERE sha256 = ?", (sha,))["state"] == "corrupt"
    assert site.catalog.one("SELECT status FROM issues WHERE kind = 'INTEGRITY_MISMATCH'")["status"] == "open"


def test_read_verify_all_catches_a_same_size_change(tmp_path):
    config = no_nas_config(tmp_path, storage={"originals": {"read_verify": "all"}})
    catalog = Catalog(config.catalog_path)
    path = write_fits(tmp_path / "archive" / "L_0001.fits")
    index(catalog, config, tmp_path / "archive", rig="esprit", hub_config=None)
    sha = catalog.one("SELECT sha256 FROM frames")["sha256"]
    data = bytearray(path.read_bytes())
    data[-1] ^= 0xFF
    path.write_bytes(bytes(data))

    assert not Stager(catalog, config).stage(1, [sha]).ready


def test_originals_can_still_be_copied_into_the_cache(tmp_path):
    config = no_nas_config(tmp_path, storage={"originals": {"read_in_place": False}})
    catalog = Catalog(config.catalog_path)
    write_fits(tmp_path / "archive" / "L_0001.fits")
    index(catalog, config, tmp_path / "archive", rig="esprit", hub_config=None)
    sha = catalog.one("SELECT sha256 FROM frames")["sha256"]

    result = Stager(catalog, config).stage(1, [sha])

    assert result.ready and result.paths[sha].startswith(str(config.cache_dir))
    assert blobs.verified(blobs.replicas(catalog.conn, sha)["cache"])


def test_rig_cleanup_never_deletes_an_original_without_a_nas(site):
    files = a_night(site.rig, lights=2)
    collect(site)
    site.clock.advance(400 * 86400)   # far past every age rule

    Cleaner(site.catalog, site.config, clock=site.clock).run(dry_run=False)

    assert all(f.exists() for f in files)


def test_raw_lights_are_backed_up_to_s3_straight_from_the_rig(tmp_path, s3_client):
    from altair.storage.locations import s3_location
    from altair.storage.replicator import Replicator

    config = no_nas_config(tmp_path, s3={})
    catalog = Catalog(config.catalog_path)
    clock = Clock()
    collector = RigCollector(catalog, config, "esprit", clock=clock, exclusive_open=lambda p: True)
    write_fits(tmp_path / "rig" / NIGHT / "M31" / "LIGHT" / "L_0001.fits")
    collector.poll()
    clock.advance(61)
    collector.poll()
    sha = catalog.one("SELECT sha256 FROM frames")["sha256"]

    report = Replicator(catalog, config, s3_location(config, s3_client), clock=clock).run_once()

    assert report.uploaded >= 1
    assert blobs.verified(blobs.replicas(catalog.conn, sha).get("s3"))
