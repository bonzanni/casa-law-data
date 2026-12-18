from contextlib import closing
from dataclasses import replace
from datetime import date
from hashlib import sha512
from xml.etree import ElementTree as ET

import pytest

from build import assemble as asm, fetch, inventory
from conftest import Response
from lawcore import bwbxml, official as source, schema
from lawcore.official import manifest_url, version_url
from store import Store
from test_inventory import FIX, idlist, reg, zipped


@pytest.fixture
def conn():
    with closing(schema.create_store(":memory:")) as db:
        yield db


def finalized(conn, tmp_path):
    schema.finalize(conn, snapshot_date=str(D14), inventory_date=str(D14),
                    built_at="2026-12-14T12:00:00Z", parser_revision=bwbxml.parser_revision())
    path = tmp_path / "store.sqlite"
    with closing(schema.create_store(path)) as target:
        conn.backup(target)
    return path


def without_last_unit(parsed):
    return replace(parsed, units=parsed.units[:-1])


def document(bwb_id, label):
    if bwb_id == "BWBR0031268":
        return (FIX / "policy_rule.xml").read_bytes()
    root = ET.fromstring((FIX / "modern_small.xml").read_bytes())
    day, number = label.split("_")
    root.set("bwb-id", bwb_id)
    root.set("inwerkingtreding", day)
    root.set("bwb-ng-vast-deel", f"http://wetten.overheid.nl/id/{bwb_id}/{day}/{number}")
    return ET.tostring(root)


class Official:
    def __init__(self, patches):
        self.patches = patches
        self.requests = []
        self.regs = {}
        self.urls = {}
        self.failures = {}
        self.fetcher = self.fetcher_keeping(None)

    def fetcher_keeping(self, cache):
        # The parser test undoes its monkeypatch halfway through the run.
        class OfflineFetcher(fetch.Fetcher):
            def _request(inner, *args, **kwargs):
                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(source, "_urlopen", self.open)
                    patch.setattr(fetch, "sleep", lambda delay: None)
                    return super()._request(*args, **kwargs)
        return OfflineFetcher(cache=cache)

    def open(self, request, timeout):
        url = request.full_url
        self.requests.append(url)
        body = self.urls[url]
        failure = self.failures.get(url)
        if failure == "500":
            raise OSError("HTTP status 500")
        if failure == "xml_shorter_than_its_content_length":
            return Response(body, len(body) + 1)
        if failure == "xml_truncated":
            body = body[:-50]
        if failure == "xml_of_the_same_days_other_version":
            body = body.replace(b"/BWBR0031268/2012-01-01/1", b"/BWBR0031268/2012-01-01/0")
        if failure == "xml_digest_differs_on_a_recent_entry":
            body += b" "
        return Response(body)

    def inventory(self, today):
        self.urls[inventory.LIST_URL] = zipped(idlist(self.regs.values(), str(today)))
        return inventory.fetch_inventory(self.fetcher, today)

    def forget(self, bwb_id):
        del self.regs[bwb_id]

    def regulation(self, bwb_id, *, versions, lapses=None, title="Burgerlijk Wetboek Boek 2",
                   xml=True, entry_changed="2026-12-01T10:00:00+01:00", listed_digest=None,
                   withdrawn_in_own_list=..., spent=None, keep_changed_date=False,
                   wti_changed="2026-12-01T05:00:00+01:00", authority="Veiligheid en Justitie"):
        node = reg(bwb_id, official=title, lapses=lapses)
        changed = (self.regs[bwb_id].findtext("DatumLaatsteWijziging") if keep_changed_date
                   else "2026-12-10" if bwb_id in self.regs else "2026-12-01")
        ET.SubElement(node, "DatumLaatsteWijziging").text = changed
        self.regs[bwb_id] = node
        base = manifest_url(bwb_id).removesuffix("manifest.xml")
        self.urls[base + bwb_id + ".WTI"] = (FIX / "wti_head.xml").read_bytes().replace(
            b"Veiligheid en Justitie", authority.encode())
        work = ET.Element("work", label=bwb_id)
        meta = ET.SubElement(work, "metadata")
        ET.SubElement(meta, "tijdstip_laatste_wijziging_wti").text = wti_changed
        withdrawn = lapses if withdrawn_in_own_list is ... else withdrawn_in_own_list
        if withdrawn:
            ET.SubElement(meta, "datum_intrekking").text = withdrawn
        if spent:
            ET.SubElement(meta, "datum_materiele_uitwerking").text = spent
        for label, start, end, *seen in versions:
            entry = ET.SubElement(work, "expression", label=label)
            fields = ET.SubElement(entry, "metadata")
            ET.SubElement(fields, "datum_inwerkingtreding").text = start
            ET.SubElement(fields, "einddatum").text = end
            ET.SubElement(fields, "zichtdatum_start").text = seen[0] if seen else "2012-01-01"
            ET.SubElement(fields, "zichtdatum_eind").text = "9999-12-31"
            ET.SubElement(fields, "tijdstip_laatste_wijziging").text = entry_changed
            if xml:
                body = document(bwb_id, label)
                self.urls[version_url(bwb_id, label)] = body
                manifestation = ET.SubElement(entry, "manifestation", label="xml")
                info = ET.SubElement(manifestation, "metadata")
                ET.SubElement(info, "hashcode").text = listed_digest or sha512(body).hexdigest()
                ET.SubElement(info, "size").text = str(len(body))
                ET.SubElement(manifestation, "item", _deleted="false")
        self.urls[manifest_url(bwb_id)] = ET.tostring(work)

    def replace_text(self, bwb_id, label, body):
        self.urls[version_url(bwb_id, label)] = body
        work = ET.fromstring(self.urls[manifest_url(bwb_id)])
        info = work.find(f"expression[@label='{label}']/manifestation/metadata")
        info.find("hashcode").text = sha512(body).hexdigest()
        info.find("size").text = str(len(body))
        self.urls[manifest_url(bwb_id)] = ET.tostring(work)

    def republish(self, bwb_id, label, marker):
        body = self.urls[version_url(bwb_id, label)]
        self.replace_text(bwb_id, label, body.replace(b"BESLUIT:", marker.encode(), 1))

    def fail(self, bwb_id, failure):
        url = manifest_url(bwb_id)
        entries = ET.fromstring(self.urls[url]).findall("expression")
        label = entries[0].get("label")
        if failure == "manifest_html":
            self.urls[url] = b"<html/>"
        elif failure == "manifest_of_another_regulation":
            self.urls[url] = self.urls[manifest_url("BWBR0031268")]
        elif failure == "manifest_500":
            self.failures[url] = "500"
        elif failure == "wti_500":
            self.failures[url.replace("manifest.xml", bwb_id + ".WTI")] = "500"
        elif failure == "future_version_xml_500":
            self.failures[version_url(bwb_id, entries[1].get("label"))] = "500"
        elif failure == "xml_of_another_version":
            self.replace_text(bwb_id, label, document(bwb_id, "2024-01-01_0"))
        elif failure == "units_written_differ":
            put = schema.put_version
            self.patches.setattr(schema, "put_version", lambda *a, **kw: put(*a, **kw) - (kw["bwb_id"] == bwb_id))
        else:
            self.failures[version_url(bwb_id, label)] = "500" if failure == "xml_500" else failure

    def mend(self, bwb_id):
        self.failures = {url: failure for url, failure in self.failures.items() if bwb_id not in url}


@pytest.fixture
def official(monkeypatch):
    return Official(monkeypatch)


# tests/test_assemble.py   (helper `official`: a fake of the two hosts; official.regulation(id, versions=[...], lapses=None,
#  title=..., xml=True, entry_changed=<stamp>, listed_digest=<hex>, withdrawn_in_own_list=<date, default: lapses>) sets what the
#  list of regulations and that regulation's version list say; official.inventory(today) parses the fake list;
#  official.requests records every URL)
D14, D21, D28 = date(2026, 12, 14), date(2026, 12, 21), date(2026, 12, 28)
def build(conn, official, today, reuse_texts=True, cache=None):
    fetcher = official.fetcher if cache is None else official.fetcher_keeping(cache)   # helper: a Fetcher on the same fake source with this cache folder
    return asm.assemble(conn, official.inventory(today), fetcher, today, reuse_texts=reuse_texts)

def test_current_and_future_versions_are_written(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "2026-12-31"), ("2027-01-01_0", "2027-01-01", "9999-12-31")])
    s = build(conn, official, D14)
    assert {(r[1], r[2], r[3]) for r in s.results[0].rows} == {("2025-01-01_0", "2025-01-01", "2026-12-31"), ("2027-01-01_0", "2027-01-01", "9999-12-31")}
    assert schema.version_rows(conn) == set(s.results[0].rows) and (s.swept, s.texts_fetched, s.digest_unchecked) == (1, 2, 0)
    assert (s.without_text, s.disagreements) == ((), ())

def test_every_regulation_in_force_is_asked_for_its_version_list_on_every_run(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    official.regulation("BWBR0031268", versions=[("2012-01-01_1", "2012-01-01", "9999-12-31")])
    build(conn, official, D14); official.requests.clear()
    s = build(conn, official, D21)
    assert sorted(u for u in official.requests if u.endswith("manifest.xml")) == [manifest_url("BWBR0003045"), manifest_url("BWBR0031268")]
    assert s.texts_fetched == 0 and not any(u.endswith(".xml") and "manifest" not in u for u in official.requests)

def test_a_change_the_list_of_regulations_does_not_announce_is_still_seen(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    build(conn, official, D14)
    official.regulation("BWBR0003045", keep_changed_date=True,          # DatumLaatsteWijziging does not move
                        versions=[("2025-01-01_0", "2025-01-01", "2026-12-31"), ("2027-01-01_0", "2027-01-01", "9999-12-31")])
    s = build(conn, official, D21)
    assert s.texts_fetched == 1                                          # only the new version's text
    assert {(r[1], r[3]) for r in schema.version_rows(conn)} == {("2025-01-01_0", "2026-12-31"), ("2027-01-01_0", "9999-12-31")}

def test_a_successor_is_taken_back_and_the_unchanged_text_is_open_again(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "2026-12-31"), ("2027-01-01_0", "2027-01-01", "9999-12-31")])
    build(conn, official, D14)
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    build(conn, official, D21)
    assert {(r[1], r[3]) for r in schema.version_rows(conn)} == {("2025-01-01_0", "9999-12-31")}

def test_a_republished_version_is_replaced(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    build(conn, official, D14)
    official.republish("BWBR0003045", "2025-01-01_0", marker="NIEUWE TEKST")       # a new text and a new list entry
    build(conn, official, D21)
    assert conn.execute("SELECT COUNT(*) FROM unit WHERE text LIKE '%NIEUWE TEKST%'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM version").fetchone()[0] == 1

def test_an_ended_regulation_is_recorded_from_the_list_without_a_request(conn, official):
    official.regulation("BWBR0000009", versions=[("2001-01-01_0", "2001-01-01", "2014-07-03")], lapses="2014-07-04")
    official.requests.clear(); s = build(conn, official, D14)
    assert conn.execute("SELECT ended_on FROM regulation WHERE bwb_id='BWBR0000009'").fetchone()[0] == "2014-07-03"
    assert (s.ended, s.swept) == (1, 0) and [u for u in official.requests if "BWBR0000009" in u] == []

def test_a_regulation_that_ends_between_two_runs_loses_its_text_and_keeps_its_row(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    build(conn, official, D14)
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "2026-12-17")], lapses="2026-12-18")
    build(conn, official, D21)
    assert conn.execute("SELECT ended_on, authority FROM regulation").fetchone() == ("2026-12-17", "Veiligheid en Justitie")
    assert conn.execute("SELECT COUNT(*) FROM unit").fetchone()[0] == 0 and schema.version_rows(conn) == set()

def test_the_first_day_out_of_force_is_today_and_its_last_version_is_still_open(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")], lapses="2026-12-14")
    for today in (D14, D21):                                             # this run and the next give the same end
        s = build(conn, official, today)
        assert (s.swept, s.ended) == (0, 1) and schema.version_rows(conn) == set()
        assert conn.execute("SELECT ended_on FROM regulation").fetchone()[0] == "2026-12-13"

def test_a_withdrawal_still_to_come_keeps_the_text_until_its_last_day(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")], lapses="2026-12-20")
    s = build(conn, official, D14)
    assert s.swept == 1 and len(schema.version_rows(conn)) == 1 and conn.execute("SELECT ended_on FROM regulation").fetchone()[0] == "2026-12-19"
    s = build(conn, official, D21)
    assert s.ended == 1 and schema.version_rows(conn) == set() and conn.execute("SELECT ended_on FROM regulation").fetchone()[0] == "2026-12-19"

def test_when_the_two_official_sources_disagree_its_own_list_decides_its_versions_and_it_is_reported(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")], lapses=None, withdrawn_in_own_list="2026-12-01")
    s = build(conn, official, D14)
    assert schema.version_rows(conn) == set() and (s.disagreements, s.without_text) == (("BWBR0003045",), ("BWBR0003045",))
    assert conn.execute("SELECT ended_on FROM regulation").fetchone()[0] == "2026-11-30"

def test_a_withdrawal_only_its_own_list_knows_still_ends_what_search_shows(conn, official, tmp_path):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")], lapses=None, withdrawn_in_own_list="2026-12-20")
    s = build(conn, official, D14)
    assert len(schema.version_rows(conn)) == 1 and s.disagreements == ("BWBR0003045",)
    assert conn.execute("SELECT ended_on FROM regulation").fetchone()[0] == "2026-12-19"
    st = Store(finalized(conn, tmp_path))                      # helper: finalize and return the file's path
    assert st.version_on("BWBR0003045", D14).valid_to == date(2026, 12, 19) and st.version_on("BWBR0003045", D21) is None
    assert st.search("de", on=D21) == []

def test_a_version_the_source_offers_no_text_for_is_stored_as_that(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")], xml=False)
    s = build(conn, official, D14)
    assert (s.without_text, s.texts_fetched) == (("BWBR0003045 2025-01-01_0",), 0)
    assert len(schema.version_rows(conn)) == 1 and conn.execute("SELECT COUNT(*) FROM unit").fetchone()[0] == 0

def test_the_store_claims_no_day_that_two_versions_cover(conn, official, tmp_path):    # a fourth value in a version is its seen_from
    official.regulation("BWBR0003045", versions=[("2026-01-01_0", "2026-01-01", "9999-12-31", "2025-11-01"),
                                                 ("2026-02-01_0", "2026-02-01", "2026-03-31", "2025-12-01")])     # two months, now past
    summary = build(conn, official, D14)
    assert {(r[1], r[2], r[3]) for r in schema.version_rows(conn)} == {("2026-01-01_0", "2026-04-01", "9999-12-31")}
    assert summary.overlapping == ("BWBR0003045",) and [r.bwb_id for r in summary.results if r.overlaps] == ["BWBR0003045"]
    st = Store(finalized(conn, tmp_path))
    assert st.version_on("BWBR0003045", date(2026, 2, 15)) is None and st.search("de", on=date(2026, 2, 15)) == []
    assert [(x.label, x.valid_from) for x in st.versions("BWBR0003045")] == [("2026-01-01_0", date(2026, 4, 1))]

def test_a_contested_stretch_still_to_come_ends_what_the_store_holds(conn, official):
    official.regulation("BWBR0003045", versions=[("2026-01-01_0", "2026-01-01", "9999-12-31", "2025-11-01"),
                                                 ("2027-02-01_0", "2027-02-01", "2027-02-28", "2026-12-01")])
    build(conn, official, D14)
    assert {(r[1], r[2], r[3]) for r in schema.version_rows(conn)} == {("2026-01-01_0", "2026-01-01", "2027-01-31")}

def test_a_regulation_whose_versions_all_compete_has_no_version_in_the_store(conn, official):
    official.regulation("BWBR0003045", versions=[("2026-01-01_0", "2026-01-01", "9999-12-31", "2025-11-01"),
                                                 ("2026-01-10_0", "2026-01-10", "9999-12-31", "2025-10-01")])     # both open-ended
    summary = build(conn, official, D14)
    assert schema.version_rows(conn, ["BWBR0003045"]) == set() and summary.overlapping == ("BWBR0003045",)
    assert not any("BWBR0003045" in w for w in summary.without_text)

def test_the_day_a_regulation_is_spent_is_stored_and_follows_the_list(conn, official):      # official.regulation(..., spent=<date>) puts datum_materiele_uitwerking in its list
    one = [("2025-01-01_0", "2025-01-01", "9999-12-31")]
    official.regulation("BWBR0003045", versions=one, spent="2026-01-01"); s = build(conn, official, D14)
    assert conn.execute("SELECT spent_on, ended_on FROM regulation").fetchone() == ("2026-01-01", None) and len(schema.version_rows(conn)) == 1
    assert s.list_fields["datum_materiele_uitwerking"] == 1 and s.field_examples["datum_materiele_uitwerking"] == ("BWBR0003045",)
    assert s.results[0].fields and set(s.results[0].fields) == set(s.list_fields)
    official.regulation("BWBR0003045", versions=one); build(conn, official, D21)
    assert conn.execute("SELECT spent_on FROM regulation").fetchone()[0] == ""

def test_a_text_that_appears_or_goes_is_never_reused_as_unchanged(conn, official):
    one = [("2025-01-01_0", "2025-01-01", "9999-12-31")]
    official.regulation("BWBR0003045", versions=one, xml=False); build(conn, official, D14)
    official.regulation("BWBR0003045", versions=one); s = build(conn, official, D21)          # the same entry now offers a text
    assert s.texts_fetched == 1 and conn.execute("SELECT COUNT(*) FROM unit").fetchone()[0] > 0
    official.regulation("BWBR0003045", versions=one, xml=False); s = build(conn, official, D28)
    assert s.without_text == ("BWBR0003045 2025-01-01_0",) and conn.execute("SELECT COUNT(*) FROM unit").fetchone()[0] == 0
    assert len(schema.version_rows(conn)) == 1 and conn.execute("SELECT text_sha512 FROM version").fetchone()[0] == ""

def test_a_text_without_a_usable_digest_is_accepted_and_counted(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")],
                        entry_changed="2017-10-20T10:00:00+02:00", listed_digest="00" * 64)
    s = build(conn, official, D14)
    assert (s.texts_fetched, s.digest_unchecked) == (1, 1) and conn.execute("SELECT COUNT(*) FROM unit").fetchone()[0] > 0

def test_a_corrected_parser_reaches_texts_whose_source_did_not_change(conn, official, monkeypatch):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    real = bwbxml.parse_toestand
    monkeypatch.setattr(bwbxml, "parse_toestand", lambda data, **kw: without_last_unit(real(data, **kw)))   # helper: a faulty parser
    build(conn, official, D14); n = conn.execute("SELECT COUNT(*) FROM unit").fetchone()[0]
    monkeypatch.undo()
    assert build(conn, official, D21).texts_fetched == 0                 # same source, texts kept: the fault is still there
    assert conn.execute("SELECT COUNT(*) FROM unit").fetchone()[0] == n
    s = build(conn, official, D21, reuse_texts=False)                    # what a build with another parser revision does
    assert s.texts_fetched == 1 and conn.execute("SELECT COUNT(*) FROM unit").fetchone()[0] == n + 1

def test_a_regulation_that_left_the_list_is_removed(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    official.regulation("BWBR0031268", versions=[("2012-01-01_1", "2012-01-01", "9999-12-31")])
    build(conn, official, D14); official.forget("BWBR0031268")
    s = build(conn, official, D21)
    assert s.removed == 1 and [r[0] for r in conn.execute("SELECT bwb_id FROM regulation")] == ["BWBR0003045"]
    assert {r[0] for r in schema.version_rows(conn)} == {"BWBR0003045"}

def test_the_issuing_body_is_read_again_when_its_file_changed_and_only_then(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    build(conn, official, D14); assert sum(u.endswith(".WTI") for u in official.requests) == 1
    official.requests.clear(); build(conn, official, D21)
    assert sum(u.endswith(".WTI") for u in official.requests) == 0
    assert conn.execute("SELECT authority FROM regulation").fetchone()[0] == "Veiligheid en Justitie"
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")],
                        wti_changed="2026-12-22T05:00:00+01:00", authority="Financiën")       # the ministry changed; no text did
    official.requests.clear(); s = build(conn, official, date(2026, 12, 28))
    assert sum(u.endswith(".WTI") for u in official.requests) == 1 and s.texts_fetched == 0
    assert conn.execute("SELECT authority, wti_changed FROM regulation").fetchone() == ("Financiën", "2026-12-22T05:00:00+01:00")
    official.requests.clear(); build(conn, official, date(2027, 1, 4)); assert sum(u.endswith(".WTI") for u in official.requests) == 0

def test_names_follow_the_list_of_regulations(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    build(conn, official, D14)
    official.regulation("BWBR0003045", title="Burgerlijk Wetboek Boek 2 (nieuw)", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    build(conn, official, D21)
    assert conn.execute("SELECT title FROM regulation").fetchone()[0] == "Burgerlijk Wetboek Boek 2 (nieuw)"

@pytest.mark.parametrize("failure", ["manifest_500", "manifest_html", "xml_500", "xml_digest_differs_on_a_recent_entry", "xml_truncated",
                                     "xml_shorter_than_its_content_length", "xml_of_another_version", "future_version_xml_500",
                                     "manifest_of_another_regulation",
                                     "units_written_differ", "wti_500"])
def test_any_failure_fails_the_whole_build_and_names_it(conn, official, failure):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "2026-12-31"), ("2027-01-01_0", "2027-01-01", "9999-12-31")])
    official.regulation("BWBR0031268", versions=[("2012-01-01_1", "2012-01-01", "9999-12-31")])
    official.fail("BWBR0003045", failure)
    with pytest.raises(asm.BuildError, match="BWBR0003045"):
        build(conn, official, D14)

def test_the_same_days_other_version_served_for_the_one_asked_fails_the_build(conn, official):
    official.regulation("BWBR0031268", versions=[("2012-01-01_1", "2012-01-01", "9999-12-31")],
                        entry_changed="2017-10-20T10:00:00+02:00", listed_digest="00" * 64)    # no digest to tell: only the document's own identity can
    official.fail("BWBR0031268", "xml_of_the_same_days_other_version")       # the whole text, its root saying .../BWBR0031268/2012-01-01/0
    with pytest.raises(asm.BuildError, match="BWBR0031268"):
        build(conn, official, D14)
    assert conn.execute("SELECT COUNT(*) FROM version WHERE bwb_id='BWBR0031268'").fetchone()[0] == 0

def test_a_text_that_cannot_be_used_does_not_stay_in_the_cache(conn, official, tmp_path):
    official.regulation("BWBR0031268", versions=[("2012-01-01_1", "2012-01-01", "9999-12-31")],
                        entry_changed="2017-10-20T10:00:00+02:00", listed_digest="00" * 64)    # too old for its digest to be checked: the body reaches the cache
    official.fail("BWBR0031268", "xml_truncated")
    with pytest.raises(asm.BuildError, match="BWBR0031268"):
        build(conn, official, D14, cache=tmp_path)                         # helper: the Fetcher of this build keeps its texts in this folder
    assert list(tmp_path.iterdir()) == []
    official.mend("BWBR0031268")                                           # helper: the source serves the whole text again
    assert build(conn, official, D21, cache=tmp_path).texts_fetched == 1

@pytest.mark.parametrize("damage, message", [
    ("UPDATE version SET valid_to='2026-12-31' WHERE bwb_id='BWBR0003045'", "2025-01-01_0"),
    ("DELETE FROM version WHERE bwb_id='BWBR0003045'", "BWBR0003045"),
    ("DELETE FROM regulation WHERE bwb_id='BWBR0000009'", "BWBR0000009"),
    ("INSERT INTO regulation(bwb_id, title) VALUES ('BWBR0000777', 'x')", "BWBR0000777"),
    ("INSERT INTO version(bwb_id, label, valid_from, valid_to, seen_from, fingerprint, text_sha512) "
     "VALUES ('BWBR0000009', '2001-01-01_0', '2001-01-01', '9999-12-31', '2001-01-01', 'ab', '')", "BWBR0000009"),
    ("UPDATE regulation SET ended_on='2014-07-01' WHERE bwb_id='BWBR0000009'", "BWBR0000009"),
    ("UPDATE regulation SET ended_on='2026-12-01' WHERE bwb_id='BWBR0003045'", "BWBR0003045"),
])
def test_reconcile_names_what_does_not_match(conn, official, damage, message):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    official.regulation("BWBR0000009", versions=[("2001-01-01_0", "2001-01-01", "2014-07-03")], lapses="2014-07-04")
    s = build(conn, official, D14); conn.execute(damage)
    with pytest.raises(asm.BuildError, match=message):
        asm.reconcile(conn, official.inventory(D14), D14, s.results)

def test_reconcile_wants_a_result_for_every_regulation_to_sweep(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    official.regulation("BWBR0031268", versions=[("2012-01-01_1", "2012-01-01", "9999-12-31")])
    s = build(conn, official, D14)
    with pytest.raises(asm.BuildError, match="BWBR0031268"):
        asm.reconcile(conn, official.inventory(D14), D14, [r for r in s.results if r.bwb_id != "BWBR0031268"])


def test_wrong_manifest_identity_stops_before_text_request(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    official.regulation("BWBR0031268", versions=[("2012-01-01_1", "2012-01-01", "9999-12-31")])
    official.fail("BWBR0003045", "manifest_of_another_regulation")
    meta = official.inventory(D14).regs["BWBR0003045"]
    official.requests.clear()
    with pytest.raises(asm.BuildError) as error:
        asm.update_regulation(conn, meta, official.fetcher, D14, reuse_texts=True)
    assert str(error.value) == "BWBR0003045: the version list served is that of BWBR0031268"
    assert official.requests == [manifest_url("BWBR0003045")]
    assert schema.version_rows(conn) == set()


def test_unit_count_mismatch_evicts_cache_before_retry(conn, official, tmp_path, monkeypatch):
    bwb_id, label = "BWBR0003045", "2025-01-01_0"
    official.regulation(bwb_id, versions=[(label, "2025-01-01", "9999-12-31")])
    put = schema.put_version
    with monkeypatch.context() as patch:
        patch.setattr(schema, "put_version", lambda *a, **kw: put(*a, **kw) - 1)
        with pytest.raises(asm.BuildError) as error:
            build(conn, official, D14, cache=tmp_path)
    assert str(error.value) == f"{bwb_id} {label}: wrote 2 units, parsed 3"
    assert official.requests.count(version_url(bwb_id, label)) == 1
    assert list(tmp_path.iterdir()) == []
    result = build(conn, official, D21, reuse_texts=False, cache=tmp_path)
    assert result.texts_fetched == 1
    assert official.requests.count(version_url(bwb_id, label)) == 2
    assert len(list(tmp_path.glob(f"{bwb_id}_{label}_*.xml"))) == 1


def test_assemble_reconciles_written_version_rows(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    conn.execute("""CREATE TRIGGER damage_version AFTER INSERT ON version BEGIN
        UPDATE version SET valid_from='2025-01-02', fingerprint='damaged'
        WHERE bwb_id=NEW.bwb_id AND label=NEW.label;
    END""")
    with pytest.raises(asm.BuildError) as error:
        build(conn, official, D14)
    assert "BWBR0003045: version rows differ:" in str(error.value)
    assert "2025-01-02" in str(error.value) and "damaged" in str(error.value)
    assert official.requests.count(version_url("BWBR0003045", "2025-01-01_0")) == 1


@pytest.mark.parametrize("column, value", [("fingerprint", "damaged"), ("valid_from", "2025-01-02")])
def test_reconcile_detects_changed_version_fields(conn, official, column, value):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    result = build(conn, official, D14)
    conn.execute(f"UPDATE version SET {column}=? WHERE bwb_id=?", (value, "BWBR0003045"))
    with pytest.raises(asm.BuildError) as error:
        asm.reconcile(conn, official.inventory(D14), D14, result.results)
    assert "BWBR0003045: version rows differ:" in str(error.value)
    assert value in str(error.value) and "2025-01-01_0" in str(error.value)


def test_reconcile_rejects_duplicate_and_unexpected_results(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    result = build(conn, official, D14).results[0]
    inv = official.inventory(D14)
    with pytest.raises(asm.BuildError) as error:
        asm.reconcile(conn, inv, D14, [result, result])
    assert str(error.value) == "sweep results differ from inventory: ['BWBR0003045']"
    with pytest.raises(asm.BuildError) as error:
        asm.reconcile(conn, inv, D14, [result, replace(result, bwb_id="BWBR0000777")])
    assert str(error.value) == "sweep results differ from inventory: ['BWBR0000777']"


def test_reconcile_detects_changed_version_label(conn, official):
    official.regulation("BWBR0003045", versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")], xml=False)
    result = build(conn, official, D14)
    conn.execute("UPDATE version SET label='2025-01-01_1' WHERE bwb_id='BWBR0003045'")
    with pytest.raises(asm.BuildError) as error:
        asm.reconcile(conn, official.inventory(D14), D14, result.results)
    assert "BWBR0003045: version rows differ:" in str(error.value)
    assert "2025-01-01_0" in str(error.value) and "2025-01-01_1" in str(error.value)


def test_reconcile_rejects_extra_version_for_swept_regulation(conn, official):
    bwb_id = "BWBR0003045"
    official.regulation(bwb_id, versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    result = build(conn, official, D14)
    conn.execute("INSERT INTO version(bwb_id, label, valid_from, valid_to, seen_from, fingerprint, text_sha512) "
                 "VALUES (?, '2027-01-01_0', '2027-01-01', '9999-12-31', '2027-01-01', 'ab', '')", (bwb_id,))
    with pytest.raises(asm.BuildError, match="BWBR0003045: version rows differ"):
        asm.reconcile(conn, official.inventory(D14), D14, result.results)


def test_reconcile_rejects_mismatched_result_row_identifier(conn, official):
    bwb_id = "BWBR0003045"
    official.regulation(bwb_id, versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    result = build(conn, official, D14).results[0]
    row = next(iter(result.rows))
    damaged = replace(result, rows=frozenset({("BWBR0000777", *row[1:])}))
    with pytest.raises(asm.BuildError, match="BWBR0003045: version rows differ"):
        asm.reconcile(conn, official.inventory(D14), D14, [damaged])


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308, 404])
def test_missing_version_list_is_recorded_and_build_continues(conn, official, status):
    from urllib.error import HTTPError

    missing, other = "BWBR0015091", "BWBR0003045"
    for bwb_id in (missing, other):
        official.regulation(bwb_id, versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    build(conn, official, D14)
    original_open = official.open
    def open_with_missing(request, timeout):
        if request.full_url == manifest_url(missing):
            raise HTTPError(request.full_url, status, "missing", {"Location": "https://repository.officiele-overheidspublicaties.nl/manifest.xml"}, None)
        return original_open(request, timeout)
    official.open = open_with_missing
    result = build(conn, official, D21)
    assert result.without_text == (f"{missing} not held",)
    assert result.swept == 2
    assert not conn.execute("SELECT 1 FROM version WHERE bwb_id=?", (missing,)).fetchone()
    assert conn.execute("SELECT 1 FROM version WHERE bwb_id=?", (other,)).fetchone()


@pytest.mark.parametrize("failure", ["500", "timeout"])
def test_other_version_list_transport_failures_stop_build(conn, official, failure):
    from urllib.error import HTTPError

    redirected, bwb_id = "BWBR0003045", "BWBR0015091"
    for regulation in (redirected, bwb_id):
        official.regulation(regulation, versions=[("2025-01-01_0", "2025-01-01", "9999-12-31")])
    original_open = official.open
    def open_with_failure(request, timeout):
        if request.full_url == manifest_url(redirected):
            raise HTTPError(request.full_url, 301, "redirect", {"Location": "https://repository.officiele-overheidspublicaties.nl/manifest.xml"}, None)
        if request.full_url == manifest_url(bwb_id):
            if failure == "500":
                raise HTTPError(request.full_url, 500, "server error", {}, None)
            raise TimeoutError("timed out")
        return original_open(request, timeout)
    official.open = open_with_failure
    with pytest.raises(asm.BuildError) as error:
        build(conn, official, D14)
    assert f"{bwb_id}: version list" in str(error.value)
    assert ("500" if failure == "500" else "timed out") in str(error.value)
    assert redirected not in str(error.value)
