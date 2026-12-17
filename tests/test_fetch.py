import dataclasses
from pathlib import Path

import pytest

from build import fetch
from lawcore import official, versions

FIX = Path(__file__).parent / "fixtures"


def test_fetcher_refuses_other_hosts_and_plain_http():
    f = fetch.Fetcher()
    for url in ["http://repository.officiele-overheidspublicaties.nl/x", "https://example.org/x", "https://zoekservice.overheid.nl.example.org/x"]:
        with pytest.raises(ValueError):
            f.get(url, max_bytes=10)

def test_fetcher_retries_then_gives_up_and_counts(flaky):
    f = fetch.Fetcher(retries=3, per_second=1000)
    assert f.get(flaky(fail_times=2), max_bytes=100) == b"ok" and (f.requests, f.retried) == (3, 2)
    with pytest.raises(OSError):
        fetch.Fetcher(retries=3, per_second=1000).get(flaky(fail_times=3), max_bytes=100)

BODY = (FIX / "modern_small.xml").read_bytes()
def small(**kw):                                       # the real list entry of that text, with fields replaced
    _, (v,) = versions.parse_manifest((FIX / "manifest_modern_small.xml").read_bytes()); return dataclasses.replace(v, **kw)

def test_only_version_texts_are_cached_and_under_their_list_entry(tmp_path, counting):
    f = fetch.Fetcher(cache=tmp_path, per_second=1000); url = counting(BODY)               # helper: serves BODY at any URL, counts requests
    f.get(url, max_bytes=10**6); f.get(url, max_bytes=10**6); assert counting.requests == 2          # a plain get is never cached
    assert f.text("BWBR0046971", small()).digest_checked is True and f.text("BWBR0046971", small()).data == BODY
    assert counting.requests == 3 and len(list(tmp_path.iterdir())) == 1
    f.text("BWBR0046971", small(changed="2026-12-15T06:00:00+01:00", listed_sha512=small().listed_sha512))
    assert counting.requests == 4                                                                    # the entry changed: read again

def test_a_cached_body_that_no_longer_hashes_to_its_name_is_fetched_again(tmp_path, counting):
    f = fetch.Fetcher(cache=tmp_path, per_second=1000); counting(BODY)
    f.text("BWBR0046971", small()); (cached,) = tmp_path.iterdir(); cached.write_bytes(b"damaged")
    assert f.text("BWBR0046971", small()).data == BODY and counting.requests == 2

def test_a_forgotten_body_is_fetched_again(tmp_path, counting):
    f = fetch.Fetcher(cache=tmp_path, per_second=1000); counting(BODY)
    f.text("BWBR0046971", small()); f.forget("BWBR0046971", small()); assert list(tmp_path.iterdir()) == []
    f.forget("BWBR0046971", small())                                       # nothing to remove is fine
    assert f.text("BWBR0046971", small()).data == BODY and counting.requests == 2

def test_a_refused_digest_is_not_tried_again_and_an_old_entry_is_accepted_unchecked(counting):
    f = fetch.Fetcher(per_second=1000); counting(BODY)
    with pytest.raises(official.OfficialError, match="digest"):
        f.text("BWBR0046971", small(listed_sha512="00" * 64))
    assert counting.requests == 1
    assert f.text("BWBR0046971", small(listed_sha512="00" * 64, changed="2017-10-20T10:00:00+02:00")).digest_checked is False

def test_a_body_shorter_than_its_content_length_is_tried_again(short_then_whole):
    f = fetch.Fetcher(retries=3, per_second=1000)
    assert f.get(short_then_whole(BODY), max_bytes=10**6) == BODY and (f.requests, f.retried) == (2, 1)

def test_the_issuing_body_and_areas_from_the_head_of_a_wti():
    assert fetch.wti_info((FIX / "wti_head.xml").read_bytes()) == ("Veiligheid en Justitie", ["Ondernemingspraktijk"])
    assert fetch.wti_info(b"<wetstechnische-informatie><algemene-informatie/>") == ("", [])

@pytest.mark.parametrize("body", [b"", b"<html>error</html>", b"<wetstechnische-informatie><algemene-informatie>"])
def test_incomplete_wti_heads_are_retried_and_refused(body, counting):
    f = fetch.Fetcher(retries=3, per_second=1000)
    url = counting(body)
    with pytest.raises(OSError):
        fetch.wti_info(f.head_of(url, b"</algemene-informatie>"))
    assert counting.requests == 3 and (f.requests, f.retried) == (3, 2)

def test_wti_fixture_preserves_original_byte_length_and_line_endings():
    body = (FIX / "wti_head.xml").read_bytes()
    assert len(body) == 3000 and b"\r\n" in body
