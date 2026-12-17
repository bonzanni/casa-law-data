import argparse
from contextlib import closing
from datetime import date, datetime, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory

from lawcore import bwbxml, schema

from . import publish
from .assemble import BuildError, assemble
from .fetch import Fetcher
from .inventory import fetch_inventory

ROOT = Path(__file__).resolve().parents[1]
CENTRAL = (ROOT / "central-laws.txt").read_text().splitlines()


def _snapshot(args, started):
    publish._require_empty_output(args.out)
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
            inventory = fetch_inventory(fetcher, today)
            summary = assemble(conn, inventory, fetcher, today,
                               reuse_texts=previous is not None and previous.parser_revision == revision)
            schema.finalize(conn, snapshot_date=str(today), inventory_date=str(inventory.generated_on),
                            built_at=started.strftime("%Y-%m-%dT%H:%M:%SZ"), parser_revision=revision)
        publish.publication_checks(store, previous, CENTRAL, today)
        publish.fresh_text_check(store, Fetcher())
        publish.package(store, args.out, lawcore_ref=(ROOT / "LAWCORE_REF").read_text().strip(), summary=summary)


def main(argv: list[str], *, started: datetime | None = None) -> int:
    started = datetime.now(timezone.utc) if started is None else started.astimezone(timezone.utc)
    parser = argparse.ArgumentParser(prog="python -m build")
    commands = parser.add_subparsers(dest="command", required=True)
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
        if args.command == "snapshot":
            _snapshot(args, started)
        else:
            manifest = json.loads(args.base.read_text()) if args.base else None
            print(publish.release(args.out, manifest, publish.GhReleases()))
    except Exception as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
