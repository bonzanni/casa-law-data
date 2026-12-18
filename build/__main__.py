import argparse
from contextlib import closing
from dataclasses import asdict, replace
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from lawcore import bwbxml, schema

from . import publish
from .assemble import BuildError, assemble
from .fetch import Fetcher
from .inventory import fetch_inventory

ROOT = Path(__file__).resolve().parents[1]
CENTRAL = (ROOT / "central-laws.txt").read_text().splitlines()


def _snapshot(args, started):
    clock = monotonic()
    args.out.mkdir(parents=True, exist_ok=True)
    staging = args.out / ".snapshot-in-progress"
    try:
        os.mkdir(staging)
    except FileExistsError:
        raise BuildError(
            f"{staging} exists: another snapshot is writing here, or one was killed; "
            "if none is running, remove that folder and any law.sqlite.xz without a manifest.json, or use another --out"
        ) from None
    written = []
    try:
        publish._require_empty_output(args.out)
        if (args.out / "run.json").exists():
            raise BuildError("output already contains: run.json")
        _build_snapshot(args, started, clock, staging, written)
        staging.rmdir()
    except BaseException:
        manifest = args.out / "manifest.json"
        if manifest in written:
            manifest.unlink()
            written.remove(manifest)
        for path in written:
            path.unlink()
        shutil.rmtree(staging)
        raise


def _build_snapshot(args, started, clock, staging, written):
    only_kind = os.environ.get("CASA_LAW_ONLY_KIND") or None
    today = args.today or started.date()
    previous = schema.check_store(args.previous) if args.previous else None
    if previous and str(today) < previous.snapshot_date:
        raise BuildError("--today precedes the previous snapshot_date")
    revision = bwbxml.parser_revision()
    with TemporaryDirectory() as folder:
        store = Path(folder) / "law.sqlite"
        if previous:
            shutil.copyfile(args.previous, store)
            conn = sqlite3.connect(store)
        else:
            conn = schema.create_store(store)
        with closing(conn):
            fetcher = Fetcher(cache=args.cache)
            initial_requests, initial_retries = fetcher.requests, fetcher.retried
            inventory = fetch_inventory(fetcher, today)
            if only_kind:
                inventory = replace(inventory, regs={k: v for k, v in inventory.regs.items() if v.kind == only_kind})
                if not inventory.regs:
                    raise BuildError(f"no regulations of kind {only_kind}")
            summary = assemble(conn, inventory, fetcher, today,
                               reuse_texts=previous is not None and previous.parser_revision == revision)
            schema.finalize(conn, snapshot_date=str(today), inventory_date=str(inventory.generated_on),
                            built_at=started.strftime("%Y-%m-%dT%H:%M:%SZ"), parser_revision=revision)
        checked_previous = replace(previous, regulations=0) if only_kind and previous else previous
        if only_kind:
            print("trial build: skipping 98 percent comparison with previous store", file=sys.stderr)
        central = [bwb_id for bwb_id in CENTRAL if bwb_id in inventory.regs] if only_kind else CENTRAL
        info = publish.publication_checks(store, checked_previous, central, today)
        fresh_fetcher = Fetcher()
        fresh_requests, fresh_retries = fresh_fetcher.requests, fresh_fetcher.retried
        publish.fresh_text_check(store, fresh_fetcher)
        manifest = publish.package(store, staging, lawcore_ref=(ROOT / "LAWCORE_REF").read_text().strip(), summary=summary)
        requests = fetcher.requests - initial_requests
        retries = fetcher.retried - initial_retries
        if fresh_fetcher is not fetcher:
            requests += fresh_fetcher.requests - fresh_requests
            retries += fresh_fetcher.retried - fresh_retries
        numbers = asdict(summary)
        numbers.update(regulations=info.regulations, versions=info.versions, units=info.units,
                       store_bytes=manifest["store_bytes"], asset_bytes=manifest["asset_bytes"],
                       seconds=monotonic() - clock, requests=requests, retries=retries, only_kind=only_kind)
        (staging / "run.json").write_text(json.dumps(numbers, indent=2, default=lambda value: sorted(value) if isinstance(value, (set, frozenset)) else str(value)) + "\n")
        if only_kind:
            (staging / "manifest.json").unlink()
        names = ["law.sqlite.xz", "run.json"]
        if not only_kind:
            names.append("manifest.json")
        for name in names:
            target = args.out / name
            os.replace(staging / name, target)
            written.append(target)
        if only_kind:
            print(f"trial build of kind {only_kind}: no manifest written, not publishable", file=sys.stderr)


def main(argv: list[str], *, started: datetime | None = None) -> int:
    started = datetime.now(timezone.utc) if started is None else started.astimezone(timezone.utc)
    parser = argparse.ArgumentParser(prog="python -m build")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("due")
    snapshot = commands.add_parser("snapshot")
    start = snapshot.add_mutually_exclusive_group(required=True)
    start.add_argument("--previous", type=Path)
    start.add_argument("--fresh", action="store_true")
    snapshot.add_argument("--cache", type=Path)
    snapshot.add_argument("--out", type=Path, required=True)
    snapshot.add_argument("--today", type=date.fromisoformat)
    release = commands.add_parser("release")
    release.add_argument("--out", type=Path, required=True)
    base = release.add_mutually_exclusive_group(required=True)
    base.add_argument("--base", type=Path)
    base.add_argument("--first", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 1 if exc.code else 0
    try:
        if args.command == "due":
            latest = publish.GhReleases().latest_manifest()
            print("true" if publish.due(latest, started) else "false")
        elif args.command == "snapshot":
            _snapshot(args, started)
        else:
            if os.environ.get("CASA_LAW_ONLY_KIND"):
                raise BuildError("cannot release with CASA_LAW_ONLY_KIND set")
            manifest = json.loads(args.base.read_text()) if args.base else None
            print(publish.release(args.out, manifest, publish.GhReleases()))
    except Exception as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
