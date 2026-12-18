from contextlib import closing, contextmanager
import dataclasses
from datetime import date, datetime, timedelta, timezone
import hashlib
import lzma
from pathlib import Path
import sqlite3
from unittest.mock import patch

import pytest

from build import assemble as asm, fetch, publish as pub
from conftest import Response
import install
from lawcore import bwbxml, schema
from test_assemble import D14, Official


def test_due_without_a_release_or_after_six_days():
    now = datetime(2026, 12, 24, 13, 31, 33, tzinfo=timezone.utc)
    assert pub.due(None, now) is True
    assert pub.due({"built_at": "2026-12-18T13:31:34Z"}, now) is False
    assert pub.due({"built_at": "2026-12-18T13:31:33Z"}, now) is True


@pytest.mark.parametrize("latest", [{}, {"built_at": "2026-12-18 13:31:33"}])
def test_due_requires_a_valid_build_time(latest):
    with pytest.raises(asm.BuildError, match="built_at"):
        pub.due(latest, datetime(2026, 12, 24, tzinfo=timezone.utc))


@pytest.mark.parametrize("zone", [None, timezone(timedelta(hours=1))])
def test_due_requires_utc(zone):
    with pytest.raises(ValueError, match="UTC"):
        pub.due(None, datetime(2026, 12, 24, tzinfo=zone))


class World(Official):
    ended_count = 1

    def fail(self, bwb_id, failure):
        if bwb_id is None:
            self.inventory_failure = failure
        else:
            super().fail(bwb_id, failure)

    def heal(self):
        self.failures.clear()
        self.inventory_failure = None

    def regulation(self, bwb_id, *, versions, **kwargs):
        super().regulation(bwb_id, versions=versions, **kwargs)
        # Task 11's policy rule fixture always describes its 2012 version.
        if bwb_id == "BWBR0031268":
            for label, *_ in versions:
                if label != "2012-01-01_1":
                    from test_assemble import document
                    body = document("BWBR0003045", label).replace(b"BWBR0003045", bwb_id.encode())
                    self.replace_text(bwb_id, label, body)


@pytest.fixture
def official_world(tmp_path, monkeypatch):
    world = World(monkeypatch)
    world.heal()
    world.regulation("BWBR0003045", versions=[("2026-07-01_0", "2026-07-01", "9999-12-31")])
    world.regulation("BWBR0031268", versions=[("2012-01-01_1", "2012-01-01", "9999-12-31")])
    world.regulation("BWBR0005537", versions=[], lapses="2026-01-01")
    world.previous_store = tmp_path / "previous.sqlite"
    with closing(schema.create_store(world.previous_store)) as conn:
        world.summary = asm.assemble(conn, world.inventory(D14), world.fetcher, D14, reuse_texts=False)
        schema.finalize(conn, snapshot_date=str(D14), inventory_date=str(D14),
                        built_at="2026-12-14T03:00:00Z", parser_revision=bwbxml.parser_revision())
    world.fetcher = world.fetcher_keeping(None)
    world.requests.clear()
    world.regulation("BWBR0003045", versions=[("2026-07-01_0", "2026-07-01", "9999-12-31")],
                     entry_changed="2026-12-15T10:00:00+01:00")
    return world


@pytest.fixture
def built_store(official_world):
    return official_world.previous_store


@pytest.fixture
def summary(official_world):
    return official_world.summary


def file_url(path):
    return "https://example.invalid" + path.as_posix()


@contextmanager
def file_transport(install):
    def serve(request, timeout):
        return Response(Path(request.selector).read_bytes())

    with patch.object(install, "_urlopen", serve):
        yield


# tests/test_publish.py
def test_a_package_installs_with_the_plugin_installer(tmp_path, built_store, summary):
    m = pub.package(built_store, tmp_path / "out", lawcore_ref="abc", summary=summary)
    raw = lzma.open(tmp_path / "out/law.sqlite.xz").read()
    assert hashlib.sha256(raw).hexdigest() == m["store_sha256"] and len(raw) == m["store_bytes"]
    assert {"schema_version", "snapshot_date", "built_at", "inventory_date", "store_sha256", "store_bytes", "asset_sha256",
            "asset_bytes", "counts", "lawcore_ref", "parser_revision", "swept", "texts_fetched", "removed", "digest_unchecked",
            "without_text", "disagreements"} == set(m)
    rel = install.Release(tag=pub.release_tag(m), asset_url=file_url(tmp_path / "out/law.sqlite.xz"), asset_sha256=m["asset_sha256"], manifest=m)
    with file_transport(install):                       # helper: serves that one file to install._urlopen
        assert "installed the snapshot of" in install.install_store(rel, tmp_path / "data")
    assert install.installed(tmp_path / "data").built_at == m["built_at"]

def test_a_store_with_a_damaged_index_is_not_packaged(tmp_path, built_store, summary):
    c = sqlite3.connect(built_store)
    c.execute("INSERT INTO unit_fts(unit_fts, rowid, text, heading, unit_label) SELECT 'delete', id, text, heading, unit_label FROM unit WHERE id = 1")
    c.execute("INSERT INTO unit_fts(rowid, text, heading, unit_label) SELECT id, 'heel andere tekst', heading, unit_label FROM unit WHERE id = 1")
    c.commit(); c.close()
    with pytest.raises(asm.BuildError, match="index"):
        pub.package(built_store, tmp_path / "out", lawcore_ref="abc", summary=summary)
    assert not (tmp_path / "out").exists() or not any((tmp_path / "out").iterdir())

def test_a_build_with_many_regulations_the_source_has_no_text_for_is_not_packaged(tmp_path, built_store, summary):
    many = dataclasses.replace(summary, swept=100, without_text=("BWBR0000001",), disagreements=("BWBR0000002",))
    with pytest.raises(asm.BuildError, match="without text or in disagreement"):
        pub.package(built_store, tmp_path / "out", lawcore_ref="abc", summary=many)
    one = dataclasses.replace(summary, swept=100, without_text=("BWBR0000001 2025-01-01_0",))
    m = pub.package(built_store, tmp_path / "out", lawcore_ref="abc", summary=one)
    assert (m["without_text"], m["disagreements"]) == (["BWBR0000001 2025-01-01_0"], [])

def test_every_run_has_its_own_release_tag():
    assert pub.release_tag({"built_at": "2026-12-14T03:05:12Z"}) == "snapshot-20261214T030512Z"
    assert pub.release_tag({"built_at": "2026-12-14T09:40:00Z"}) != pub.release_tag({"built_at": "2026-12-14T03:05:12Z"})

def test_a_central_law_without_a_current_version_blocks_publication(built_store):
    with pytest.raises(asm.BuildError, match="BWBR0005537"):
        pub.publication_checks(built_store, None, ["BWBR0003045", "BWBR0005537"], date(2026, 12, 14))

def test_a_store_that_shrank_or_is_not_later_than_its_base_blocks_publication(built_store):
    info = schema.check_store(built_store)
    with pytest.raises(asm.BuildError, match="regulations"):
        pub.publication_checks(built_store, dataclasses.replace(info, regulations=1000, built_at="2026-12-07T03:00:00Z"), ["BWBR0003045"], date(2026, 12, 14))
    with pytest.raises(asm.BuildError, match="built_at"):
        pub.publication_checks(built_store, info, ["BWBR0003045"], date(2026, 12, 14))          # the same time as its base
    later_day = dataclasses.replace(info, snapshot_date="2026-12-21", built_at="2026-12-07T03:00:00Z")
    with pytest.raises(asm.BuildError, match="snapshot_date"):
        pub.publication_checks(built_store, later_day, ["BWBR0003045"], date(2026, 12, 14))    # built later, but for an earlier day than its base

def test_fresh_text_check_catches_a_stored_text_that_differs_and_never_reads_a_cache(tmp_path, built_store, official_world):
    pub.fresh_text_check(built_store, official_world.fetcher, n=5, seed=1)
    c = sqlite3.connect(built_store); c.execute("UPDATE unit SET text = text || ' x'"); c.commit(); c.close()
    with pytest.raises(asm.BuildError, match="text differs"):
        pub.fresh_text_check(built_store, official_world.fetcher, n=5, seed=1)
    with pytest.raises(ValueError, match="cache"):
        pub.fresh_text_check(built_store, fetch.Fetcher(cache=tmp_path), n=5, seed=1)


def empty_central_text(world):
    from xml.etree import ElementTree as ET
    from test_assemble import document
    bwb_id, label = "BWBR0003045", "2026-07-01_0"
    root = ET.fromstring(document(bwb_id, label))
    wetgeving = root.find("wetgeving")
    wetgeving[:] = []
    wetgeving.text = None
    world.replace_text(bwb_id, label, ET.tostring(root))


def test_central_current_version_without_units_blocks_publication(tmp_path, official_world):
    empty_central_text(official_world)
    store = tmp_path / "empty.sqlite"
    with closing(schema.create_store(store)) as conn:
        asm.assemble(conn, official_world.inventory(D14), official_world.fetcher, D14, reuse_texts=False)
        schema.finalize(conn, snapshot_date=str(D14), inventory_date=str(D14),
                        built_at="2026-12-14T03:00:00Z", parser_revision=bwbxml.parser_revision())
    with pytest.raises(asm.BuildError, match="BWBR0003045"):
        pub.publication_checks(store, None, ["BWBR0003045"], D14)


def test_package_refuses_existing_pair_before_rename(tmp_path, built_store, summary, monkeypatch):
    out = tmp_path / "out"
    pub.package(built_store, out, lawcore_ref="abc", summary=summary)
    original = {p.name: p.read_bytes() for p in out.iterdir()}
    replace = Path.replace
    def fail_manifest(self, target):
        if self.name == "manifest.json":
            raise OSError("manifest rename failed")
        return replace(self, target)
    monkeypatch.setattr(Path, "replace", fail_manifest)
    with pytest.raises(asm.BuildError, match="law.sqlite.xz.*manifest.json"):
        pub.package(built_store, out, lawcore_ref="abc", summary=summary)
    assert {p.name: p.read_bytes() for p in out.iterdir()} == original


def test_central_law_with_redirected_version_list_blocks_publication(tmp_path, official_world):
    from urllib.error import HTTPError
    from lawcore.official import manifest_url

    bwb_id = "BWBR0003045"
    original_open = official_world.open
    def open_with_redirect(request, timeout):
        if request.full_url == manifest_url(bwb_id):
            raise HTTPError(request.full_url, 301, "moved", {"Location": "https://repository.officiele-overheidspublicaties.nl/manifest.xml"}, None)
        return original_open(request, timeout)
    official_world.open = open_with_redirect
    store = tmp_path / "missing.sqlite"
    with closing(schema.create_store(store)) as conn:
        result = asm.assemble(conn, official_world.inventory(D14), official_world.fetcher, D14, reuse_texts=False)
        assert result.without_text == (f"{bwb_id} not held",)
        schema.finalize(conn, snapshot_date=str(D14), inventory_date=str(D14),
                        built_at="2026-12-14T03:00:00Z", parser_revision=bwbxml.parser_revision())
    with pytest.raises(asm.BuildError, match=bwb_id):
        pub.publication_checks(store, None, [bwb_id], D14)
