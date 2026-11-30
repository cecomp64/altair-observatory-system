#!/usr/bin/env python3
"""End-to-end check of the rig agent against a running Hub
(docs/archive/2026-09-integration-plan.md §9 P5), with a throwaway Target Scheduler
database instead of NINA:

1. robs roof-open: per-project Target Scheduler projects ("#P<id> ..."),
   targets named "#<id> ...", schedule_count; the Hub sees roof_open
2. robs sync-progress: accepted counts reach the Hub's plans
3. robs end-of-night: no uploads; session_end makes
   the Hub queue night_ready for the node serving the telescope

    cd rig-agent && uv run python ../tools/e2e/worker_hub_e2e.py --hub http://localhost:3055 --hub-dir ../hub --telescope backyard-16in
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

import yaml

# The tables robs touches, as Target Scheduler 5.9.6 creates them (rig-agent/tests/conftest.py).
TS_SCHEMA = """
CREATE TABLE `project` (
    `Id` INTEGER NOT NULL,
    `profileId` TEXT NOT NULL,
    `name` TEXT NOT NULL,
    `description` TEXT,
    `state` INTEGER,
    `priority` INTEGER,
    `createdate` INTEGER,
    `activedate` INTEGER,
    `inactivedate` INTEGER,
    `minimumtime` INTEGER,
    `minimumaltitude` REAL,
    `usecustomhorizon` INTEGER,
    `horizonoffset` REAL,
    `meridianwindow` INTEGER,
    `filterswitchfrequency` INTEGER,
    `ditherevery` INTEGER,
    `enablegrader` INTEGER, isMosaic INTEGER NOT NULL DEFAULT 0, flatsHandling INTEGER NOT NULL DEFAULT 0, maximumAltitude REAL DEFAULT 0, smartexposureorder INTEGER DEFAULT 0, guid TEXT,
    PRIMARY KEY(`id`)
);

CREATE TABLE `ruleweight` (
    `Id` INTEGER NOT NULL,
    `name` TEXT NOT NULL,
    `weight` REAL NOT NULL,
    `projectid` INTEGER,
    FOREIGN KEY(`projectId`) REFERENCES `project`(`Id`),
    PRIMARY KEY(`Id`)
);

CREATE TABLE `target` (
    `Id` INTEGER NOT NULL,
    `name` TEXT NOT NULL,
    `active` INTEGER NOT NULL,
    `ra` REAL,
    `dec` REAL,
    `epochcode` INTEGER NOT NULL,
    `rotation` REAL,
    `roi` REAL,
    `projectid` INTEGER, unusedOEO TEXT, guid TEXT,
    FOREIGN KEY(`projectId`) REFERENCES `project`(`Id`),
    PRIMARY KEY(`id`)
);

CREATE TABLE `exposuretemplate` (
    `Id` INTEGER NOT NULL,
    `profileId` TEXT NOT NULL,
    `name` TEXT NOT NULL,
    `filtername` TEXT NOT NULL,
    `gain` INTEGER,
    `offset` INTEGER,
    `bin` INTEGER,
    `readoutmode` INTEGER,
    `twilightlevel` INTEGER,
    `moonavoidanceenabled` INTEGER,
    `moonavoidanceseparation` REAL,
    `moonavoidancewidth` INTEGER,
    `maximumhumidity` REAL, defaultexposure REAL DEFAULT 60, moonrelaxscale REAL DEFAULT 0, moonrelaxmaxaltitude REAL DEFAULT 5, moonrelaxminaltitude REAL DEFAULT -15, moondownenabled INTEGER DEFAULT 0, ditherevery INTEGER DEFAULT -1, minutesOffset INTEGER DEFAULT 0, guid TEXT,
    PRIMARY KEY(`Id`)
);

CREATE TABLE `exposureplan` (
    `Id` INTEGER NOT NULL,
    `profileId` TEXT NOT NULL,
    `exposure` REAL NOT NULL,
    `desired` INTEGER,
    `acquired` INTEGER,
    `accepted` INTEGER,
    `targetid` INTEGER,
    `exposureTemplateId` INTEGER, enabled INTEGER DEFAULT 1, guid TEXT,
    FOREIGN KEY(`targetId`) REFERENCES `target`(`Id`),
    FOREIGN KEY(`exposureTemplateId`) REFERENCES `exposuretemplate`(`Id`),
    PRIMARY KEY(`Id`)
);
"""


def rails(hub_dir: str, code: str) -> str:
    out = subprocess.run(["bin/rails", "runner", code], cwd=hub_dir, capture_output=True, text=True, check=True)
    return out.stdout.strip().splitlines()[-1] if out.stdout.strip() else ""


PROFILE_ID = "11111111-1111-1111-1111-111111111111"


def nina_profile_xml(filters: list[str]) -> str:
    """A NINA profile file reduced to what robs reads: its filter wheel."""
    entries = "".join(f"<a:FilterInfo><a:_name>{escape(name)}</a:_name><a:_position>{i}</a:_position></a:FilterInfo>"
                      for i, name in enumerate(filters))
    return ('<Profile xmlns="http://schemas.datacontract.org/2004/07/NINA.Profile"><FilterWheelSettings>'
            '<FilterWheelFilters xmlns:a="http://schemas.datacontract.org/2004/07/NINA.Core.Model.Equipment">'
            f"{entries}</FilterWheelFilters></FilterWheelSettings><Id>{PROFILE_ID}</Id><Name>e2e rig</Name></Profile>")


def robs(*args: str) -> str:
    out = subprocess.run(["robs", *args], capture_output=True, text=True)
    if out.returncode:
        raise SystemExit(f"robs {' '.join(args)} failed:\n{out.stdout}\n{out.stderr}")
    return out.stdout.strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hub", required=True)
    ap.add_argument("--hub-dir", required=True)
    ap.add_argument("--telescope", required=True)
    args = ap.parse_args()
    ok = True

    def check(label: str, passed: bool, detail: object = "") -> None:
        nonlocal ok
        ok &= bool(passed)
        print(f"[{'ok' if passed else 'FAIL'}] {label} {detail}")

    info = json.loads(rails(args.hub_dir, f"""
      t = Telescope.find_by!(slug: {args.telescope!r})
      k = t.api_keys.new(name: "e2e worker #{{Time.now.to_i}}"); k.generate_token!; k.save!
      node = ProcessingNode.find_or_create_by!(name: "altair-proc-01"); node.telescopes << t unless node.telescopes.include?(t)
      target = t.targets.schedulable.first or abort "no schedulable target on the telescope"
      print({{ key: k.plaintext_token, target: target.id, nina: target.nina_name, project: target.project.ts_project_name,
               plan: target.exposure_plans.first.id, tz: t.timezone, node: node.id,
               filters: ExposurePlan.where(target: t.targets).distinct.pluck(:filter),
               before: node.processing_commands.where(kind: "night_ready").count }}.to_json)"""))

    # Laid out like NINA's folder: Target Scheduler's database beside the
    # Profiles folder, whose profile's filter wheel has the Hub's filters.
    work = Path(tempfile.mkdtemp(prefix="robs-e2e-"))
    (work / "SchedulerPlugin").mkdir()
    db = work / "SchedulerPlugin" / "schedulerdb.sqlite"
    sqlite3.connect(db).executescript(TS_SCHEMA)
    (work / "Profiles").mkdir()
    (work / "Profiles" / f"{PROFILE_ID}.profile").write_text(nina_profile_xml(info["filters"]), encoding="utf-8")
    (work / "subs").mkdir()
    config = work / "telescope.yml"
    config.write_text(yaml.safe_dump({
        "slug": args.telescope, "api_base_url": args.hub, "api_key": info["key"], "scheduler_db_path": str(db),
        "subs_dir": str(work / "subs"), "nina_profile_id": PROFILE_ID,
        "timezone": info["tz"],
    }))

    print(robs("roof-open", "--config", str(config)))
    conn = sqlite3.connect(db)
    projects = [r[0] for r in conn.execute("SELECT name FROM project")]
    targets = [r[0] for r in conn.execute("SELECT name FROM target")]
    check("Target Scheduler project per Hub project", info["project"] in projects, projects)
    check("target carries the Hub's NINA name", info["nina"] in targets, targets)
    roof = rails(args.hub_dir, f"print ObservingNight.where(telescope: Telescope.find_by!(slug: {args.telescope!r})).where.not(roof_open_at: nil).exists?")
    check("Hub saw roof_open", roof == "true")

    conn.execute("UPDATE exposureplan SET accepted = 7")
    conn.commit()
    print(robs("sync-progress", "--config", str(config)))
    completed = rails(args.hub_dir, f"print ExposurePlan.find({info['plan']}).completed_count")
    check("accepted counts reached the Hub", completed == "7", completed)

    print(robs("end-of-night", "--config", str(config)))
    after = int(rails(args.hub_dir, f"print ProcessingNode.find({info['node']}).processing_commands.where(kind: 'night_ready').count"))
    check("session_end became night_ready for the node", after > info["before"], f"{info['before']} -> {after}")
    check("nothing uploaded", rails(args.hub_dir, "print DataProduct.where(processing_node_id: nil).where('created_at > ?', 5.minutes.ago).count") == "0")
    heartbeat = rails(args.hub_dir, f"print Telescope.find_by!(slug: {args.telescope!r}).worker_last_heartbeat_at.present?")
    check("worker heartbeat recorded", heartbeat == "true")
    print(robs("check-config", "--config", str(config)))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
