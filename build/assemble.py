from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
import json
from typing import Iterable
from xml.etree import ElementTree as ET

from lawcore import bwbxml, official, schema, versions
from lawcore.schema import VersionRow

from .fetch import Fetcher, HTTPStatusError, wti_info
from .inventory import Inventory, RegMeta


class BuildError(Exception):
    pass


@dataclass(frozen=True)
class RegResult:
    bwb_id: str
    rows: frozenset[VersionRow]
    units: int
    fetched: int
    unchecked: int
    without_text: tuple[str, ...]
    disagrees: bool
    ended_on: str | None
    fields: tuple[str, ...] = ()
    overlaps: bool = False
    status_conflicts: int = 0
    texts_with_status_conflicts: int = 0


@dataclass(frozen=True)
class Summary:
    swept: int
    texts_fetched: int
    ended: int
    removed: int
    digest_unchecked: int
    without_text: tuple[str, ...]
    disagreements: tuple[str, ...]
    results: tuple[RegResult, ...]
    list_fields: dict[str, int]
    field_examples: dict[str, tuple[str, ...]]
    overlapping: tuple[str, ...] = ()
    status_conflicts: int = 0
    texts_with_status_conflicts: int = 0


def _ended_on(meta, own_end=None):
    first = min((d for d in (meta.lapses_on, own_end) if d is not None), default=None)
    return str(first - timedelta(days=1)) if first else None


def _stored_wti(conn, bwb_id):
    row = conn.execute("SELECT authority, areas, wti_changed FROM regulation WHERE bwb_id=?",
                       (bwb_id,)).fetchone()
    if row is None:
        return "", [], None
    return row[0], json.loads(row[1]), row[2]


def _put_regulation(conn, meta, authority, areas, ended_on, wti_changed, spent_on=""):
    schema.put_regulation(conn, bwb_id=meta.bwb_id, title=meta.title, kind=meta.kind,
                          abbreviations=list(meta.abbreviations), other_titles=list(meta.other_titles),
                          authority=authority, areas=areas, ended_on=ended_on,
                          wti_changed=wti_changed, spent_on=spent_on)


def record_ended(conn, meta: RegMeta) -> None:
    authority, areas, changed = _stored_wti(conn, meta.bwb_id)
    schema.drop_versions(conn, meta.bwb_id, set())
    _put_regulation(conn, meta, authority, areas, _ended_on(meta), changed or "")


def _overlaps(listed, today):
    spans = sorted((v.valid_from, v.valid_to) for v in listed
                   if not v.deleted and v.seen_from <= today <= v.seen_to)
    return any(right[0] <= left[1] for left, right in zip(spans, spans[1:]))


def _write_text(conn, fetcher, bwb_id, version):
    text = fetcher.text(bwb_id, version)
    try:
        parsed = bwbxml.parse_toestand(text.data, bwb_id=bwb_id,
                                       version_date=version.label[:10], label=version.label)
    except Exception:
        fetcher.forget(bwb_id, version)
        raise
    written = schema.put_version(conn, bwb_id=bwb_id, version=version,
                                 parsed=parsed, text_sha512=text.sha512)
    if written != len(parsed.units):
        fetcher.forget(bwb_id, version)
        raise BuildError(f"wrote {written} units, parsed {len(parsed.units)}")
    return written, text.digest_checked, parsed.status_conflicts


def update_regulation(conn, meta: RegMeta, fetcher: Fetcher, today: date, *, reuse_texts: bool) -> RegResult:
    bwb_id = meta.bwb_id
    try:
        url = official.manifest_url(bwb_id)
        work, listed = versions.parse_manifest(fetcher.get(url, max_bytes=official.MAX_MANIFEST_BYTES))
    except HTTPStatusError as exc:
        if exc.status not in (301, 302, 303, 307, 308, 404):
            raise BuildError(f"{bwb_id}: version list: {exc}") from exc
        schema.drop_versions(conn, bwb_id, set())
        authority, areas, changed = _stored_wti(conn, bwb_id)
        ended_on = _ended_on(meta)
        _put_regulation(conn, meta, authority, areas, ended_on, changed or "")
        return RegResult(bwb_id, frozenset(), 0, 0, 0, (f"{bwb_id} not held",), False, ended_on)
    except (OSError, ValueError, LookupError, official.OfficialError, versions.ManifestError) as exc:
        raise BuildError(f"{bwb_id}: version list: {exc}") from exc
    if work.bwb_id != bwb_id:
        raise BuildError(f"{bwb_id}: the version list served is that of {work.bwb_id}")

    candidates = versions.current_and_future(work, listed, today)
    without_text = [] if candidates else [bwb_id]
    stored = dict(conn.execute("SELECT label, fingerprint FROM version WHERE bwb_id=?", (bwb_id,)))
    rows = set()
    units = fetched = unchecked = 0
    status_conflicts = texts_with_status_conflicts = 0
    for candidate in candidates:
        span = versions.stored_span(candidate, listed, today)
        if span is None:
            continue
        version = replace(candidate, valid_from=span[0], valid_to=span[1])
        label = version.label
        if not version.has_xml:
            without_text.append(f"{bwb_id} {label}")
        try:
            if reuse_texts and stored.get(label) == version.fingerprint:
                units += schema.refresh_version(conn, bwb_id=bwb_id, version=version)
            elif not version.has_xml:
                schema.put_version(conn, bwb_id=bwb_id, version=version, parsed=None, text_sha512="")
            else:
                written, checked, conflicts = _write_text(conn, fetcher, bwb_id, version)
                units += written
                fetched += 1
                unchecked += not checked
                status_conflicts += conflicts
                texts_with_status_conflicts += conflicts > 0
        except Exception as exc:
            raise BuildError(f"{bwb_id} {label}: {exc}") from exc
        rows.add((bwb_id, label, str(version.valid_from), str(version.valid_to), version.fingerprint))

    schema.drop_versions(conn, bwb_id, {row[1] for row in rows})
    authority, areas, changed = _stored_wti(conn, bwb_id)
    if changed != work.wti_changed:
        wti_url = url.removesuffix("manifest.xml") + bwb_id + ".WTI"
        try:
            authority, areas = wti_info(fetcher.head_of(wti_url, b"</algemene-informatie>"))
        except (OSError, ValueError, LookupError, ET.ParseError, official.OfficialError) as exc:
            raise BuildError(f"{bwb_id}: WTI: {exc}") from exc
    ended_on = _ended_on(meta, work.ends)
    _put_regulation(conn, meta, authority, areas, ended_on, work.wti_changed,
                    str(work.spent) if work.spent else "")
    return RegResult(bwb_id, frozenset(rows), units, fetched, unchecked, tuple(without_text),
                     work.withdrawn != meta.lapses_on, ended_on, work.fields, _overlaps(listed, today),
                     status_conflicts, texts_with_status_conflicts)


def reconcile(conn, inventory: Inventory, today: date, results: Iterable[RegResult]) -> None:
    ends = dict(conn.execute("SELECT bwb_id, ended_on FROM regulation"))
    difference = ends.keys() ^ inventory.regs.keys()
    if difference:
        raise BuildError(f"regulations differ from inventory: {sorted(difference)}")

    results = tuple(results)
    counts = Counter(r.bwb_id for r in results)
    expected = inventory.to_sweep(today)
    wrong = (counts.keys() ^ expected.keys()) | {key for key, n in counts.items() if n != 1}
    if wrong:
        raise BuildError(f"sweep results differ from inventory: {sorted(wrong)}")

    # version_rows scans the table even when filtered. Group it once for the whole sweep.
    rows = defaultdict(set)
    for row in schema.version_rows(conn):
        rows[row[0]].add(row)
    for result in results:
        bwb_id = result.bwb_id
        mismatch = rows[bwb_id] ^ result.rows
        if mismatch:
            raise BuildError(f"{bwb_id}: version rows differ: {sorted(mismatch, key=repr)}")
        if ends[bwb_id] != result.ended_on:
            raise BuildError(f"{bwb_id}: ended_on differs from the sweep result")
    for bwb_id, meta in inventory.ended(today).items():
        if rows[bwb_id]:
            raise BuildError(f"{bwb_id}: ended regulation still has versions")
        if ends[bwb_id] != _ended_on(meta):
            raise BuildError(f"{bwb_id}: ended_on differs from the inventory")


def assemble(conn, inventory: Inventory, fetcher: Fetcher, today: date, *, reuse_texts: bool,
             workers: int = 4) -> Summary:
    ended = inventory.ended(today)
    for meta in ended.values():
        record_ended(conn, meta)

    results = []
    failures = []
    # Keep the SQLite connection and the fetcher's request clock on the calling thread.
    for meta in inventory.to_sweep(today).values():
        try:
            results.append(update_regulation(conn, meta, fetcher, today, reuse_texts=reuse_texts))
        except BuildError as exc:
            failures.append(str(exc))
        except Exception as exc:
            failures.append(f"{meta.bwb_id}: {exc}")
    if failures:
        raise BuildError("\n".join(failures))

    removed = {row[0] for row in conn.execute("SELECT bwb_id FROM regulation")} - inventory.regs.keys()
    for bwb_id in removed:
        schema.drop_versions(conn, bwb_id, set())
        conn.execute("DELETE FROM regulation WHERE bwb_id=?", (bwb_id,))
    reconcile(conn, inventory, today, results)

    fields = defaultdict(list)
    for result in results:
        for field in dict.fromkeys(result.fields):
            fields[field].append(result.bwb_id)
    return Summary(
        swept=len(results), texts_fetched=sum(r.fetched for r in results),
        ended=len(ended), removed=len(removed), digest_unchecked=sum(r.unchecked for r in results),
        without_text=tuple(item for r in results for item in r.without_text),
        disagreements=tuple(r.bwb_id for r in results if r.disagrees), results=tuple(results),
        list_fields={key: len(ids) for key, ids in fields.items()},
        field_examples={key: tuple(sorted(ids)[:3]) for key, ids in fields.items()},
        overlapping=tuple(sorted(r.bwb_id for r in results if r.overlaps)),
        status_conflicts=sum(r.status_conflicts for r in results),
        texts_with_status_conflicts=sum(r.texts_with_status_conflicts for r in results),
    )
