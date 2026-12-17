import io
import zipfile
from datetime import date, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from build import fetch, inventory as inv

FIX = Path(__file__).parent / "fixtures"


def idlist(regs, generated="2026-12-16"):
    root = ET.Element("BWBIdServiceResultaat", xmlns="http://schemas.overheid.nl/bwbidservice")
    ET.SubElement(root, "GegenereerdOp").text = generated
    ET.SubElement(root, "RegelingInfoLijst").extend(regs)
    return ET.tostring(root)


def reg(bwb_id, official="", citations=(), lapses=""):
    node = ET.Element("RegelingInfo")
    ET.SubElement(node, "BWBId").text = bwb_id
    ET.SubElement(node, "OfficieleTitel").text = official
    ET.SubElement(node, "VervalDatum").text = lapses
    titles = ET.SubElement(node, "CiteertitelLijst")
    for title, status, start in citations:
        citation = ET.SubElement(titles, "Citeertitel")
        ET.SubElement(citation, "titel").text = title
        ET.SubElement(citation, "status").text = status
        ET.SubElement(citation, "InwerkingtredingsDatum").text = start
    return node


TODAY = date(2026, 12, 16)
def zipped(xml: bytes, name="BWBIdList.xml") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(name, xml)
    return buf.getvalue()


REAL = zipped((FIX / "idlist_excerpt.xml").read_bytes())

def test_the_real_excerpt():
    v = inv.parse_inventory(REAL, TODAY)
    assert v.generated_on == date(2026, 12, 16) and len(v.regs) == 6
    bw2 = v.regs["BWBR0003045"]
    assert (bw2.title, bw2.kind, bw2.abbreviations, bw2.lapses_on) == ("Burgerlijk Wetboek Boek 2", "wet", ("BW", "BW Boek 2", "BW2"), None)
    assert bw2.other_titles == ("Burgerlijk Wetboek Boek 2, Rechtspersonen", "Nieuw Burgerlijk Wetboek Boek 2")
    assert v.regs["BWBR0031268"].lapses_on == date(2014, 7, 4) and v.regs["BWBR0031268"].kind == "beleidsregel"
    assert "BWBW5113" in v.regs

def test_what_is_swept_and_what_has_ended():
    v = inv.parse_inventory(REAL, TODAY)
    assert "BWBR0003045" in v.to_sweep(TODAY) and "BWBR0031268" in v.ended(TODAY)
    assert set(v.to_sweep(TODAY)) | set(v.ended(TODAY)) == set(v.regs) and not set(v.to_sweep(TODAY)) & set(v.ended(TODAY))
    coming = next(m for m in v.regs.values() if m.lapses_on and m.lapses_on > TODAY)
    assert coming.bwb_id in v.to_sweep(TODAY) and coming.bwb_id in v.to_sweep(coming.lapses_on - timedelta(days=1))
    assert coming.bwb_id not in v.to_sweep(coming.lapses_on)
    assert coming.bwb_id in v.ended(coming.lapses_on)                  # the first day it no longer applies

def test_the_official_citation_title_wins_and_the_latest_of_them():
    v = inv.parse_inventory(zipped(idlist([reg("BWBR0000001", official="Lange officiele titel",
        citations=[("Oude naam", "officieel", "2001-01-01"), ("Nieuwe naam", "officieel", "2014-01-01"), ("Bijnaam", "redactioneel", "2020-01-01")])])), TODAY)
    m = v.regs["BWBR0000001"]
    assert m.title == "Nieuwe naam" and m.other_titles == ("Lange officiele titel", "Oude naam", "Bijnaam")

@pytest.mark.parametrize("data, message", [
    (b"<html>503</html>", "zip"),
    (zipped(b"<x/>", name="other.xml"), "BWBIdList.xml"),
    (zipped(b"<html/>"), "root"),
    (zipped(idlist([reg("BWBR0000001")], generated="2026-12-10")), "older than"),
    (zipped(idlist([reg("BWBR0000001")], generated="")), "GegenereerdOp"),
    (zipped(idlist([reg("BWBR0000001"), reg("BWBR0000001")])), "twice"),
    (zipped(idlist([reg("not an id")])), "identifier"),
    (zipped(idlist([reg("BWBR0000001", lapses="soon")])), "VervalDatum"),
    (zipped(idlist([])), "no regulation"),
    (zipped(idlist([reg("BWBR0000001")])[:-40]), "parse"),
])
def test_a_list_that_is_not_whole_and_fresh_is_refused(data, message):
    with pytest.raises(inv.InventoryError, match=message):
        inv.parse_inventory(data, TODAY)

def test_a_member_larger_than_the_cap_is_refused_before_it_is_read(monkeypatch):
    monkeypatch.setattr(inv, "MAX_XML_BYTES", 100)
    def opened(*a, **k): raise AssertionError("the member was opened")
    monkeypatch.setattr(zipfile.ZipFile, "open", opened); monkeypatch.setattr(zipfile.ZipFile, "read", opened)
    with pytest.raises(inv.InventoryError, match="too large"):
        inv.parse_inventory(REAL, TODAY)                # the size declared in the zip's directory is enough to refuse

def test_a_member_that_holds_more_than_its_entry_declares_is_refused():
    data = bytearray(zipped(idlist([reg("BWBR0000001")])))
    at = data.rindex(b"PK\x01\x02"); data[at + 24:at + 28] = (50).to_bytes(4, "little")      # the zip's directory now declares 50 bytes
    with pytest.raises(inv.InventoryError):             # zipfile reads no further than the declared size and then fails its own check
        inv.parse_inventory(bytes(data), TODAY)

def test_the_list_is_fetched_whole_in_one_request_and_never_from_a_cache(tmp_path, serving_urls):
    f = fetch.Fetcher(cache=tmp_path, per_second=1000); served = serving_urls({inv.LIST_URL: REAL})
    inv.fetch_inventory(f, TODAY); inv.fetch_inventory(f, TODAY)
    assert served.requests == [inv.LIST_URL, inv.LIST_URL]
