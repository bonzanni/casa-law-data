import io
import zipfile
import zlib
from dataclasses import dataclass
from datetime import date
from xml.etree import ElementTree as ET

from lawcore import official

from .fetch import Fetcher

LIST_URL = "https://zoekservice.overheid.nl/BWBIdService/BWBIdList.xml.zip"
MAX_ZIP_BYTES = 64 * 1024 * 1024
MAX_XML_BYTES = 512 * 1024 * 1024
MAX_AGE_DAYS = 3


class InventoryError(Exception):
    pass


@dataclass(frozen=True)
class RegMeta:
    bwb_id: str
    title: str
    kind: str
    abbreviations: tuple[str, ...]
    other_titles: tuple[str, ...]
    changed: str
    lapses_on: date | None


@dataclass(frozen=True)
class Inventory:
    generated_on: date
    regs: dict[str, RegMeta]

    def to_sweep(self, today: date) -> dict[str, RegMeta]:
        return {k: m for k, m in self.regs.items() if m.lapses_on is None or m.lapses_on > today}

    def ended(self, today: date) -> dict[str, RegMeta]:
        return {k: m for k, m in self.regs.items() if m.lapses_on is not None and m.lapses_on <= today}


def _unzip(data: bytes) -> bytes:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            member = archive.getinfo("BWBIdList.xml")
            if member.file_size > MAX_XML_BYTES:
                raise InventoryError("BWBIdList.xml too large")
            xml = archive.read(member)
            if len(xml) != member.file_size:
                raise InventoryError("incomplete BWBIdList.xml")
            return xml
    except KeyError as exc:
        raise InventoryError("missing BWBIdList.xml") from exc
    except (zipfile.BadZipFile, OSError, EOFError, RuntimeError, zlib.error, ValueError) as exc:
        raise InventoryError("cannot read inventory zip") from exc


def _date(node: ET.Element, field: str) -> date:
    try:
        return date.fromisoformat(node.findtext(field, ""))
    except ValueError as exc:
        raise InventoryError(f"invalid {field}") from exc


def _regulation(node: ET.Element) -> RegMeta:
    bwb_id = node.findtext("BWBId", "")
    try:
        official.manifest_url(bwb_id)
    except ValueError as exc:
        raise InventoryError("invalid regulation identifier") from exc

    official_title = node.findtext("OfficieleTitel", "")
    citations = node.findall("CiteertitelLijst/Citeertitel")
    title = official_title
    if citations:
        best = max(citations, key=lambda c: (
            c.findtext("status") == "officieel", c.findtext("InwerkingtredingsDatum", "")
        ))
        title = best.findtext("titel", "")
    others = [official_title]
    others.extend(c.findtext("titel") for c in citations)
    others.extend(t.text for t in node.findall("NietOfficieleTitelLijst/NietOfficieleTitel"))
    return RegMeta(
        bwb_id, title, node.findtext("RegelingSoort", ""),
        tuple(a.text for a in node.findall("AfkortingLijst/Afkorting") if a.text),
        tuple(dict.fromkeys(t for t in others if t and t != title)),
        node.findtext("DatumLaatsteWijziging", ""),
        _date(node, "VervalDatum") if node.findtext("VervalDatum") else None,
    )


def parse_inventory(zip_bytes: bytes, today: date) -> Inventory:
    try:
        root = ET.fromstring(_unzip(zip_bytes))
    except (ET.ParseError, LookupError, ValueError) as exc:
        raise InventoryError("cannot parse inventory XML") from exc
    for node in root.iter():
        node.tag = node.tag.removeprefix("{http://schemas.overheid.nl/bwbidservice}")
    if root.tag != "BWBIdServiceResultaat":
        raise InventoryError("unexpected inventory root")
    generated = _date(root, "GegenereerdOp")
    if (today - generated).days > MAX_AGE_DAYS:
        raise InventoryError(f"inventory older than {MAX_AGE_DAYS} days")
    regs = {}
    for node in root.iter("RegelingInfo"):
        meta = _regulation(node)
        if meta.bwb_id in regs:
            raise InventoryError(f"{meta.bwb_id} appears twice")
        regs[meta.bwb_id] = meta
    if not regs:
        raise InventoryError("no regulation in inventory")
    return Inventory(generated, regs)


def fetch_inventory(fetcher: Fetcher, today: date) -> Inventory:
    return parse_inventory(fetcher.get(LIST_URL, max_bytes=MAX_ZIP_BYTES), today)
