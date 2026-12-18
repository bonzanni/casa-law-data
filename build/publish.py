from contextlib import closing
from datetime import date, datetime, timedelta
import hashlib
import json
import lzma
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from typing import Protocol

from lawcore import bwbxml, official, schema
from lawcore.schema import StoreInfo

from .assemble import BuildError, Summary
from .fetch import Fetcher


def fresh_text_check(store: Path, fetcher: Fetcher, n: int = 20, seed: int | None = None) -> None:
    if fetcher.cache is not None:
        raise ValueError("fresh text check requires a fetcher without a cache")
    try:
        with closing(sqlite3.connect(store)) as conn:
            count = conn.execute("SELECT COUNT(*) FROM unit").fetchone()[0]
            # Sample positions, since deleted versions can leave gaps in the row IDs.
            positions = set(random.Random(seed).sample(range(count), min(count, n)))
            ids = [row[0] for i, row in enumerate(conn.execute("SELECT id FROM unit")) if i in positions]
            for unit_id in ids:
                bwb_id, label, stam_id, text = conn.execute(
                    "SELECT bwb_id, label, stam_id, text FROM unit WHERE id=?", (unit_id,)).fetchone()
                data = fetcher.get(official.version_url(bwb_id, label), max_bytes=official.MAX_VERSION_BYTES)
                parsed = bwbxml.parse_toestand(data, bwb_id=bwb_id, version_date=label[:10], label=label)
                if not any(u.stam_id == stam_id and u.text == text for u in parsed.units):
                    raise BuildError(f"{bwb_id} {label} {stam_id}: text differs")
    except BuildError:
        raise
    except Exception as exc:
        raise BuildError(f"fresh text check failed: {exc}") from exc


def _checked(store, *, index=False):
    try:
        return schema.check_store(store, index=index)
    except (schema.StoreError, schema.StoreNewer, schema.StoreUnreadable) as exc:
        raise BuildError(str(exc)) from exc


def publication_checks(store: Path, previous: StoreInfo | None, central: list[str], today: date) -> StoreInfo:
    info = _checked(store)
    with closing(sqlite3.connect(store)) as conn:
        for bwb_id in central:
            current = conn.execute("""
                SELECT 1 FROM regulation JOIN version USING (bwb_id)
                JOIN unit USING (bwb_id, label)
                WHERE bwb_id=? AND ? BETWEEN valid_from AND valid_to AND unit.text != ''
            """, (bwb_id, str(today))).fetchone()
            if not current:
                raise BuildError(f"{bwb_id} has no current version with text")
    if previous:
        if info.regulations * 100 < previous.regulations * 98:
            raise BuildError("fewer than 98 percent of the previous regulations remain")
        if info.built_at <= previous.built_at:
            raise BuildError("built_at must be later than the previous built_at")
        if info.snapshot_date < previous.snapshot_date:
            raise BuildError("snapshot_date precedes the previous snapshot_date")
    return info


def _sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _require_empty_output(out_dir: Path) -> None:
    existing = [name for name in ("law.sqlite.xz", "manifest.json") if (out_dir / name).exists()]
    if existing:
        raise BuildError(f"output already contains: {', '.join(existing)}")


def package(store: Path, out_dir: Path, *, lawcore_ref: str, summary: Summary) -> dict:
    _require_empty_output(out_dir)
    info = _checked(store, index=True)
    affected = {entry.split()[0] for entry in summary.without_text} | set(summary.disagreements)
    if len(affected) * 100 > summary.swept:
        raise BuildError(f"{len(affected)} regulations without text or in disagreement")
    with closing(sqlite3.connect(store)) as conn:
        inventory_date = conn.execute("SELECT value FROM meta WHERE key='inventory_date'").fetchone()[0]

    out_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out_dir) as staging:
        asset = Path(staging) / "law.sqlite.xz"
        with store.open("rb") as source, lzma.open(asset, "wb") as target:
            shutil.copyfileobj(source, target)
        manifest = dict(
            schema_version=info.schema_version, snapshot_date=info.snapshot_date,
            built_at=info.built_at, inventory_date=inventory_date,
            store_sha256=_sha256(store), store_bytes=store.stat().st_size,
            asset_sha256=_sha256(asset), asset_bytes=asset.stat().st_size,
            counts=dict(regulations=info.regulations, versions=info.versions, units=info.units),
            lawcore_ref=lawcore_ref, parser_revision=info.parser_revision,
            swept=summary.swept, texts_fetched=summary.texts_fetched, removed=summary.removed,
            digest_unchecked=summary.digest_unchecked, without_text=list(summary.without_text),
            disagreements=list(summary.disagreements),
        )
        path = Path(staging) / "manifest.json"
        path.write_text(json.dumps(manifest, indent=2) + "\n")
        asset.replace(out_dir / asset.name)
        try:
            path.replace(out_dir / path.name)
        except OSError:
            (out_dir / asset.name).unlink()
            raise
    return manifest


def due(latest: dict | None, now: datetime, min_age: timedelta = timedelta(days=6)) -> bool:
    if now.utcoffset() != timedelta(0):
        raise ValueError("now must be timezone-aware UTC")
    if latest is None:
        return True
    built_at = latest.get("built_at")
    if not schema.valid_build_time(built_at):
        raise BuildError("latest manifest has missing or invalid built_at")
    return now - datetime.fromisoformat(built_at) >= min_age


def release_tag(manifest: dict) -> str:
    return "snapshot-" + manifest["built_at"].replace("-", "").replace(":", "")


class Releases(Protocol):
    def latest_manifest(self) -> dict | None: ...
    def create(self, tag: str, files: list[Path]) -> None: ...


class GhReleases:
    def latest_manifest(self) -> dict | None:
        result = subprocess.run(["gh", "release", "list", "--exclude-drafts", "--limit", "1",
                                 "--json", "tagName"], check=True, stdout=subprocess.PIPE)
        releases = json.loads(result.stdout)
        if not releases:
            return None
        with TemporaryDirectory() as folder:
            subprocess.run(["gh", "release", "download", releases[0]["tagName"],
                            "--pattern", "manifest.json", "--dir", folder], check=True)
            return json.loads((Path(folder) / "manifest.json").read_text())

    def create(self, tag: str, files: list[Path]) -> None:
        subprocess.run(["gh", "release", "create", tag, *files, "--latest", "--title", tag,
                        "--notes", f"Dutch legislation snapshot {tag}"], check=True)


def release(out: Path, base: dict | None, releases: Releases) -> str:
    if (out / ".snapshot-in-progress").exists():
        raise BuildError(".snapshot-in-progress exists")
    path = out / "manifest.json"
    manifest = json.loads(path.read_text())
    asset = out / "law.sqlite.xz"
    if not asset.exists():
        raise BuildError("law.sqlite.xz is missing")
    if asset.stat().st_size != manifest["asset_bytes"]:
        raise BuildError("law.sqlite.xz size does not match manifest")
    if _sha256(asset) != manifest["asset_sha256"]:
        raise BuildError("law.sqlite.xz sha256 does not match manifest")
    latest = releases.latest_manifest()
    if (latest is None) != (base is None) or (latest is not None and latest["built_at"] != base["built_at"]):
        raise BuildError("another snapshot was published meanwhile")
    if latest is not None:
        if manifest["built_at"] <= latest["built_at"]:
            raise BuildError("built_at must be later than the latest release")
        if manifest["snapshot_date"] < latest["snapshot_date"]:
            raise BuildError("snapshot describes an earlier day than the latest release")
    tag = release_tag(manifest)
    releases.create(tag, [out / "law.sqlite.xz", path])
    return tag
