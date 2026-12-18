from datetime import datetime, timezone
import json
import lzma
from pathlib import Path
import re
import sqlite3
from unittest.mock import patch

import pytest

from build import __main__ as build_main, assemble as asm, inventory, publish as pub
from lawcore import bwbxml, schema
from test_inventory import idlist, zipped
from test_publish import official_world

ROOT = Path(__file__).resolve().parents[1]


def cli(args, world, *, started):
    generated = args[args.index("--today") + 1]
    if world.inventory_failure == "list_of_regulations_stale":
        generated = "2026-12-01"
    if world.inventory_failure == "list_of_regulations_500":
        world.failures[inventory.LIST_URL] = "500"
    world.urls[inventory.LIST_URL] = zipped(idlist(world.regs.values(), generated))

    def fetcher(cache=None):
        return world.fetcher if cache is None else world.fetcher_keeping(cache)

    with patch.object(build_main, "Fetcher", fetcher), patch.object(build_main, "CENTRAL", ["BWBR0003045"]):
        return build_main.main(args, started=started)


def unpacked(path):
    store = path.with_suffix("")
    store.write_bytes(lzma.decompress(path.read_bytes()))
    return store


@pytest.fixture
def packaged(tmp_path, official_world):
    out = tmp_path / "out"
    pub.package(official_world.previous_store, out, lawcore_ref="abc", summary=official_world.summary)
    return out, {"built_at": "2026-12-07T03:00:00Z", "snapshot_date": "2026-12-07"}


# tests/test_cli.py   (helper `official_world`: the fake of Task 11 plus a published previous store with snapshot date 2026-12-14; cli(args, world) runs main)
STARTED = datetime(2026, 12, 21, 3, 0, 5, tzinfo=timezone.utc)
def run(tmp_path, world, today, *start, started=STARTED):
    return cli(["snapshot", *start, "--out", str(tmp_path / "out"), "--today", today], world, started=started)

def test_a_weekly_run_writes_two_files(tmp_path, official_world):
    assert run(tmp_path, official_world, "2026-12-21", "--previous", str(official_world.previous_store)) == 0
    assert {p.name for p in (tmp_path / "out").iterdir()} == {"law.sqlite.xz", "manifest.json", "run.json"}
    m = json.loads((tmp_path / "out/manifest.json").read_text())
    assert (m["snapshot_date"], m["built_at"], m["inventory_date"]) == ("2026-12-21", "2026-12-21T03:00:05Z", "2026-12-21")
    assert m["parser_revision"] == bwbxml.parser_revision()

def test_two_runs_for_the_same_day_are_two_releases(tmp_path, official_world):
    later = datetime(2026, 12, 21, 9, 40, 0, tzinfo=timezone.utc); prev = ("--previous", str(official_world.previous_store))
    assert run(tmp_path / "a", official_world, "2026-12-21", *prev) == 0
    assert run(tmp_path / "b", official_world, "2026-12-21", *prev, started=later) == 0
    a, b = (json.loads((tmp_path / d / "out/manifest.json").read_text()) for d in "ab")
    assert (a["snapshot_date"], b["snapshot_date"]) == ("2026-12-21", "2026-12-21")
    assert (a["built_at"], b["built_at"]) == ("2026-12-21T03:00:05Z", "2026-12-21T09:40:00Z") and pub.release_tag(a) != pub.release_tag(b)

def test_a_store_written_by_another_parser_is_read_again_in_full_and_only_once(tmp_path, official_world, monkeypatch):
    monkeypatch.setattr(bwbxml, "parser_revision", lambda: "0123456789abcdef")      # not the revision the previous store carries
    assert run(tmp_path / "a", official_world, "2026-12-21", "--previous", str(official_world.previous_store)) == 0
    m = json.loads((tmp_path / "a/out/manifest.json").read_text())
    assert m["parser_revision"] == "0123456789abcdef" and m["texts_fetched"] == m["counts"]["versions"] > 0
    week_later = datetime(2026, 12, 28, 3, 0, 5, tzinfo=timezone.utc)
    again = run(tmp_path / "b", official_world, "2026-12-28", "--previous", str(unpacked(tmp_path / "a/out/law.sqlite.xz")), started=week_later)
    assert again == 0 and json.loads((tmp_path / "b/out/manifest.json").read_text())["texts_fetched"] == 0

def test_a_change_made_after_the_previous_run_read_that_regulation_is_in_the_next_snapshot(tmp_path, official_world):
    # nothing records what changed: the next run reads every version list again
    official_world.regulation("BWBR0031268", keep_changed_date=True,
                              versions=[("2012-01-01_1", "2012-01-01", "2026-12-31"), ("2027-01-01_0", "2027-01-01", "9999-12-31")])
    assert run(tmp_path, official_world, "2026-12-21", "--previous", str(official_world.previous_store)) == 0
    rows = schema.version_rows(sqlite3.connect(unpacked(tmp_path / "out/law.sqlite.xz")), ["BWBR0031268"])
    assert {(r[1], r[3]) for r in rows} == {("2012-01-01_1", "2026-12-31"), ("2027-01-01_0", "9999-12-31")}

def test_one_of_previous_or_fresh_is_required_and_a_damaged_previous_is_refused(tmp_path, official_world):
    assert run(tmp_path, official_world, "2026-12-21") != 0
    bad = tmp_path / "bad.sqlite"; bad.write_bytes(b"<html>")
    assert run(tmp_path, official_world, "2026-12-21", "--previous", str(bad)) == 1

def test_a_fresh_build_from_nothing(tmp_path, official_world):
    assert run(tmp_path, official_world, "2026-12-14", "--fresh", "--cache", str(tmp_path / "cache")) == 0
    m = json.loads((tmp_path / "out/manifest.json").read_text())
    assert m["swept"] == m["counts"]["regulations"] - official_world.ended_count and m["texts_fetched"] == m["counts"]["versions"]

def test_a_fresh_build_started_again_sees_what_changed_while_it_was_stopped(tmp_path, official_world):
    start = ("--fresh", "--cache", str(tmp_path / "cache"))
    official_world.fail("BWBR0031268", "xml_500")
    assert run(tmp_path, official_world, "2026-12-14", *start) == 1
    official_world.heal()
    official_world.regulation("BWBR0003045", versions=[("2026-07-01_0", "2026-07-01", "2026-12-31"), ("2027-01-01_0", "2027-01-01", "9999-12-31")])
    assert run(tmp_path, official_world, "2026-12-16", *start) == 0
    rows = schema.version_rows(sqlite3.connect(unpacked(tmp_path / "out/law.sqlite.xz")), ["BWBR0003045"])
    assert {(r[1], r[3]) for r in rows} == {("2026-07-01_0", "2026-12-31"), ("2027-01-01_0", "9999-12-31")}

@pytest.mark.parametrize("failure", [("BWBR0003045", "xml_500"), ("BWBR0031268", "manifest_500"), (None, "list_of_regulations_stale"),
                                     (None, "list_of_regulations_500")])
def test_a_failed_run_writes_nothing(tmp_path, official_world, failure):
    official_world.fail(*failure)
    assert run(tmp_path, official_world, "2026-12-21", "--previous", str(official_world.previous_store)) == 1
    assert not (tmp_path / "out").exists() or not any((tmp_path / "out").iterdir())

class FakeReleases:
    def __init__(self, latest): self.latest, self.created = latest, []
    def latest_manifest(self): return self.latest
    def create(self, tag, files): self.created.append((tag, sorted(f.name for f in files)))

def test_nothing_is_published_when_the_base_moved_during_the_run(packaged):      # fixture: an out folder made by package(), and the base manifest
    out, base = packaged; mine = json.loads((out / "manifest.json").read_text())
    moved = FakeReleases({"built_at": "2026-12-16T11:00:00Z"})
    with pytest.raises(asm.BuildError, match="published meanwhile"):
        pub.release(out, base, moved)
    assert moved.created == []
    same = FakeReleases(dict(base)); assert pub.release(out, base, same) == pub.release_tag(mine)
    assert same.created == [(pub.release_tag(mine), ["law.sqlite.xz", "manifest.json"])]
    first = FakeReleases(None); pub.release(out, None, first); assert len(first.created) == 1
    ahead = {**base, "snapshot_date": "2027-01-04"}; later = FakeReleases(dict(ahead))         # a fresh build for an earlier day than what is published
    with pytest.raises(asm.BuildError, match="earlier day"):
        pub.release(out, ahead, later)
    assert later.created == []
    for base_given, latest in ((None, dict(base)), (base, None)):                # a first build onto a repository that has a release; a base that is gone
        late = FakeReleases(latest)
        with pytest.raises(asm.BuildError, match="published meanwhile"):
            pub.release(out, base_given, late)
        assert late.created == []

@pytest.mark.parametrize("built_at, expected", [
    ("2026-12-15T03:00:05Z", "true"),
    ("2026-12-15T03:00:06Z", "false"),
])
def test_due_command(monkeypatch, capsys, built_at, expected):
    fake = FakeReleases({"built_at": built_at})
    monkeypatch.setattr(pub, "GhReleases", lambda: fake)
    assert build_main.main(["due"], started=STARTED) == 0
    assert capsys.readouterr() == (expected + "\n", "")


def test_due_command_reports_errors(monkeypatch, capsys):
    fake = FakeReleases({})
    monkeypatch.setattr(pub, "GhReleases", lambda: fake)
    assert build_main.main(["due"]) == 1
    output = capsys.readouterr()
    assert output.out == "" and "built_at" in output.err
    with patch.object(fake, "latest_manifest", side_effect=OSError("gh failed")):
        assert build_main.main(["due"]) == 1
    assert capsys.readouterr() == ("", "gh failed\n")


def test_the_command_reads_the_latest_release_itself(packaged, monkeypatch):
    out, base = packaged; fake = FakeReleases({"built_at": "2026-12-16T11:00:00Z"}); monkeypatch.setattr(pub, "GhReleases", lambda: fake)
    (out.parent / "base.json").write_text(json.dumps(base)); args = ["release", "--out", str(out), "--base", str(out.parent / "base.json")]
    assert build_main.main(args) == 1 and fake.created == []
    fake.latest = dict(base); assert build_main.main(args) == 0 and len(fake.created) == 1
    assert build_main.main(["release", "--out", str(out), "--base", str(out.parent / "missing.json")]) == 1 and len(fake.created) == 1

def test_a_run_made_again_for_an_earlier_day_than_its_base_is_refused_before_it_fetches(tmp_path, official_world):
    assert run(tmp_path, official_world, "2026-12-07", "--previous", str(official_world.previous_store)) == 1     # the base is of 2026-12-14
    assert official_world.fetcher.requests == 0 and not (tmp_path / "out/manifest.json").exists()

def test_the_workflow_serialises_runs_and_publishes_only_through_the_command():
    wf = (ROOT / ".github/workflows/weekly.yml").read_text()
    assert re.search(r"^concurrency:\s*snapshot\s*$", wf, re.M) and "LAWCORE_PATH" in wf and "timeout-minutes: 300" in wf
    assert wf.index("build snapshot") < wf.index("build release") and "gh release create" not in wf
    assert 'cron: "0 7 * * *"' in wf
    assert wf.index("id: due") < wf.index("python -m build due") < wf.index("build snapshot")
    steps = wf.split("\n      - ")
    for action in ("build snapshot", "build release", "Record the published manifest"):
        step = next(step for step in steps if action in step)
        assert "if: steps.due.outputs.due == 'true'" in step


def test_build_time_is_utc_to_whole_seconds(tmp_path, official_world):
    started = STARTED.replace(microsecond=500000)
    assert run(tmp_path, official_world, "2026-12-14", "--fresh", started=started) == 0
    m = json.loads((tmp_path / "out/manifest.json").read_text())
    info = schema.check_store(unpacked(tmp_path / "out/law.sqlite.xz"))
    assert schema.valid_build_time(info.built_at) and schema.valid_build_time(m["built_at"])
    assert info.built_at == m["built_at"] == "2026-12-21T03:00:05Z"
    assert pub.release_tag(m) == "snapshot-20261221T030005Z"


def test_snapshot_rejects_central_current_version_without_units(tmp_path, official_world, capsys):
    from test_publish import empty_central_text
    empty_central_text(official_world)
    assert run(tmp_path, official_world, "2026-12-14", "--fresh") == 1
    assert "BWBR0003045" in capsys.readouterr().err
    assert not (tmp_path / "out/law.sqlite.xz").exists()
    assert not (tmp_path / "out/manifest.json").exists()


@pytest.mark.parametrize("names", [("law.sqlite.xz",), ("manifest.json",), ("law.sqlite.xz", "manifest.json")])
def test_snapshot_refuses_existing_output_before_fetch(tmp_path, official_world, capsys, names):
    out = tmp_path / "out"
    out.mkdir()
    for name in names:
        (out / name).write_bytes(("old " + name).encode())
    original = {p.name: p.read_bytes() for p in out.iterdir()}
    assert run(tmp_path, official_world, "2026-12-14", "--fresh") == 1
    error = capsys.readouterr().err
    assert all(name in error for name in names)
    assert not official_world.requests
    assert {p.name: p.read_bytes() for p in out.iterdir()} == original


def test_second_snapshot_refuses_existing_pair(tmp_path, official_world, capsys):
    assert run(tmp_path, official_world, "2026-12-14", "--fresh") == 0
    out = tmp_path / "out"
    original = {p.name: p.read_bytes() for p in out.iterdir()}
    official_world.requests.clear()
    assert run(tmp_path, official_world, "2026-12-14", "--fresh") == 1
    error = capsys.readouterr().err
    assert "law.sqlite.xz" in error and "manifest.json" in error
    assert not official_world.requests
    assert {p.name: p.read_bytes() for p in out.iterdir()} == original


def test_run_numbers_match_store_and_requests(tmp_path, official_world, monkeypatch):
    monkeypatch.delenv("CASA_LAW_ONLY_KIND", raising=False)
    assert run(tmp_path, official_world, "2026-12-14", "--fresh") == 0
    out = tmp_path / "out"
    numbers = json.loads((out / "run.json").read_text())
    store = unpacked(out / "law.sqlite.xz")
    info = schema.check_store(store)
    assert [numbers[k] for k in ("regulations", "versions", "units")] == [info.regulations, info.versions, info.units]
    assert numbers["store_bytes"] == store.stat().st_size
    assert numbers["asset_bytes"] == (out / "law.sqlite.xz").stat().st_size
    assert numbers["requests"] == len(official_world.requests) and numbers["retries"] == 0
    assert numbers["only_kind"] is None and numbers["seconds"] >= 0
    assert {"list_fields", "field_examples", "overlapping", "without_text", "disagreements", "results"} <= numbers.keys()


def test_trial_filters_and_cannot_release(tmp_path, official_world, monkeypatch, capsys):
    from xml.etree import ElementTree as ET
    for bwb_id, node in official_world.regs.items():
        ET.SubElement(node, "RegelingSoort").text = "wet" if bwb_id == "BWBR0003045" else "other"
    monkeypatch.setenv("CASA_LAW_ONLY_KIND", "wet")
    assert run(tmp_path, official_world, "2026-12-21", "--previous", str(official_world.previous_store)) == 0
    out = tmp_path / "out"
    assert {p.name for p in out.iterdir()} == {"law.sqlite.xz", "run.json"}
    with sqlite3.connect(unpacked(out / "law.sqlite.xz")) as conn:
        assert conn.execute("SELECT bwb_id, kind FROM regulation").fetchall() == [("BWBR0003045", "wet")]
    numbers = json.loads((out / "run.json").read_text())
    assert numbers["only_kind"] == "wet" and numbers["regulations"] == 1
    error = capsys.readouterr().err
    assert "98 percent" in error and "trial build of kind wet: no manifest written, not publishable" in error
    fake = FakeReleases(None)
    monkeypatch.setattr(pub, "GhReleases", lambda: fake)
    assert build_main.main(["release", "--out", str(out), "--first"]) == 1 and fake.created == []


def test_unknown_trial_kind_writes_nothing(tmp_path, official_world, monkeypatch):
    monkeypatch.setenv("CASA_LAW_ONLY_KIND", "unknown")
    assert run(tmp_path, official_world, "2026-12-14", "--fresh") == 1
    assert not (tmp_path / "out").exists() or not any((tmp_path / "out").iterdir())


def test_empty_kind_matches_unset(tmp_path, official_world, monkeypatch):
    monkeypatch.delenv("CASA_LAW_ONLY_KIND", raising=False)
    assert run(tmp_path / "a", official_world, "2026-12-14", "--fresh") == 0
    monkeypatch.setenv("CASA_LAW_ONLY_KIND", "")
    assert run(tmp_path / "b", official_world, "2026-12-14", "--fresh") == 0
    for name in ("law.sqlite.xz", "manifest.json"):
        assert (tmp_path / "a/out" / name).read_bytes() == (tmp_path / "b/out" / name).read_bytes()


@pytest.mark.parametrize("installed_asset", [False, True])
def test_snapshot_refuses_reserved_output_before_fetch(tmp_path, official_world, capsys, installed_asset):
    out = tmp_path / "out"
    staging = out / ".snapshot-in-progress"
    staging.mkdir(parents=True)
    (staging / "law.sqlite.xz").write_bytes(b"first run")
    if installed_asset:
        (out / "law.sqlite.xz").write_bytes(b"installed")
    assert run(tmp_path, official_world, "2026-12-14", "--fresh") == 1
    assert capsys.readouterr().err == (
        f"{staging} exists: another snapshot is writing here, or one was killed; "
        "if none is running, remove that folder and any law.sqlite.xz without a manifest.json, or use another --out\n"
    )
    assert not official_world.requests
    assert (staging / "law.sqlite.xz").read_bytes() == b"first run"
    assert {p.name for p in out.iterdir()} == ({staging.name, "law.sqlite.xz"} if installed_asset else {staging.name})


def test_snapshot_cleans_up_compression_failure(tmp_path, official_world, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    (out / "other").write_bytes(b"existing")
    def fail_copy(source, target, *args, **kwargs):
        target.write(b"partial")
        raise OSError("disk full")
    monkeypatch.setattr(pub.shutil, "copyfileobj", fail_copy)
    assert run(tmp_path, official_world, "2026-12-14", "--fresh") == 1
    assert {p.name: p.read_bytes() for p in out.iterdir()} == {"other": b"existing"}


@pytest.mark.parametrize("name", ["law.sqlite.xz", "run.json", "manifest.json"])
def test_snapshot_cleans_up_replace_failure(tmp_path, official_world, monkeypatch, name):
    out = tmp_path / "out"
    out.mkdir()
    (out / "other").write_bytes(b"existing")
    original_replace = build_main.os.replace
    def fail_replace(source, target):
        if Path(target) == out / name:
            raise OSError("replace failed")
        return original_replace(source, target)
    monkeypatch.setattr(build_main.os, "replace", fail_replace)
    assert run(tmp_path, official_world, "2026-12-14", "--fresh") == 1
    assert {p.name: p.read_bytes() for p in out.iterdir()} == {"other": b"existing"}


@pytest.mark.parametrize("kind", ["wet", " "])
@pytest.mark.parametrize("first", [True, False])
def test_release_refuses_filtered_environment(packaged, monkeypatch, capsys, kind, first):
    out, base = packaged
    fake = FakeReleases(None if first else base)
    monkeypatch.setattr(pub, "GhReleases", lambda: fake)
    monkeypatch.setenv("CASA_LAW_ONLY_KIND", kind)
    base_path = out.parent / "base.json"
    base_path.write_text(json.dumps(base))
    option = ["--first"] if first else ["--base", str(base_path)]
    assert build_main.main(["release", "--out", str(out), *option]) == 1
    assert "CASA_LAW_ONLY_KIND" in capsys.readouterr().err
    assert fake.created == []
    if not first:
        base_path.unlink()
        assert build_main.main(["release", "--out", str(out), *option]) == 1
        assert "CASA_LAW_ONLY_KIND" in capsys.readouterr().err
        assert fake.created == []


def test_run_seconds_include_compression(tmp_path, official_world, monkeypatch):
    now = [0]
    original_copy = pub.shutil.copyfileobj
    def delayed_copy(source, target, *args, **kwargs):
        now[0] += 15
        return original_copy(source, target, *args, **kwargs)
    monkeypatch.setattr(build_main, "monotonic", lambda: now[0])
    monkeypatch.setattr(pub.shutil, "copyfileobj", delayed_copy)
    assert run(tmp_path, official_world, "2026-12-14", "--fresh") == 0
    assert json.loads((tmp_path / "out/run.json").read_text())["seconds"] == 15


@pytest.mark.parametrize("stage", ["compression", "manifest"])
def test_snapshot_cleans_up_keyboard_interrupt(tmp_path, official_world, monkeypatch, stage):
    out = tmp_path / "out"
    out.mkdir()
    (out / "other").write_bytes(b"existing")
    if stage == "compression":
        def interrupt_copy(source, target, *args, **kwargs):
            target.write(b"partial")
            raise KeyboardInterrupt
        monkeypatch.setattr(pub.shutil, "copyfileobj", interrupt_copy)
    else:
        original_replace = build_main.os.replace
        def interrupt_replace(source, target):
            if Path(target) == out / "manifest.json":
                assert (out / "law.sqlite.xz").exists()
                raise KeyboardInterrupt
            return original_replace(source, target)
        monkeypatch.setattr(build_main.os, "replace", interrupt_replace)
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, official_world, "2026-12-14", "--fresh")
    assert {p.name: p.read_bytes() for p in out.iterdir()} == {"other": b"existing"}


@pytest.mark.parametrize("problem", ["reservation", "missing", "size", "sha256"])
def test_release_refuses_unfinished_or_mismatched_snapshot(packaged, problem):
    out, _ = packaged
    asset = out / "law.sqlite.xz"
    if problem == "reservation":
        (out / ".snapshot-in-progress").mkdir()
    elif problem == "missing":
        asset.unlink()
    elif problem == "size":
        asset.write_bytes(asset.read_bytes() + b"x")
    else:
        data = asset.read_bytes()
        asset.write_bytes(bytes([data[0] ^ 1]) + data[1:])

    class UncalledReleases:
        def latest_manifest(self):
            pytest.fail("latest_manifest called")
        def create(self, tag, files):
            pytest.fail("create called")

    with pytest.raises(asm.BuildError, match="snapshot-in-progress|law.sqlite.xz"):
        pub.release(out, None, UncalledReleases())


def test_snapshot_rollback_removes_manifest_first(tmp_path, official_world, monkeypatch):
    out = tmp_path / "out"
    original_rmdir = Path.rmdir
    original_unlink = Path.unlink
    removed = []
    def fail_staging_removal(path):
        if path == out / ".snapshot-in-progress":
            raise KeyboardInterrupt
        return original_rmdir(path)
    def record_unlink(path, *args, **kwargs):
        if path.parent == out:
            removed.append(path.name)
        return original_unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "rmdir", fail_staging_removal)
    monkeypatch.setattr(Path, "unlink", record_unlink)
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, official_world, "2026-12-14", "--fresh")
    assert removed[0] == "manifest.json"


def test_run_reports_status_conflicts_in_parsed_texts(tmp_path, official_world):
    bwb_id = "BWBR0005108"
    label = "2026-01-01_0"
    official_world.regulation(bwb_id, versions=[(label, "2026-01-01", "9999-12-31")])
    official_world.replace_text(bwb_id, label, (ROOT / "tests/fixtures/waterschapswet_excerpt.xml").read_bytes())
    assert run(tmp_path, official_world, "2026-12-14", "--fresh") == 0
    numbers = json.loads((tmp_path / "out/run.json").read_text())
    assert numbers["status_conflicts"] == 5
    assert numbers["texts_with_status_conflicts"] == 1
