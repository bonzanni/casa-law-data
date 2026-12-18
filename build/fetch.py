import hashlib
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import Request
from xml.etree import ElementTree as ET

from lawcore import official
from lawcore.official import Text
from lawcore.versions import Version

HOSTS = ("repository.officiele-overheidspublicaties.nl", "zoekservice.overheid.nl")


class HTTPStatusError(OSError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"HTTP status {status}")


def _read(response, max_bytes: int, until: bytes | None) -> bytes:
    if response.status != 200:
        raise HTTPStatusError(response.status)
    header = response.headers.get("Content-Length")
    try:
        length = int(header) if header is not None else None
    except ValueError as exc:
        raise OSError("invalid Content-Length") from exc
    if length is not None and (length < 0 or (until is None and length > max_bytes)):
        raise OSError("invalid or excessive Content-Length")

    data = bytearray()
    # A whole body needs a one-byte probe for overflow. A head stops at its cap.
    limit = max_bytes + 1 if until is None else max_bytes
    chunk_size = 65536 if until is None else 4096
    while len(data) < limit:
        start = len(data)
        chunk = response.read(min(chunk_size, limit - start))
        if not chunk:
            if length is not None and len(data) != length:
                raise OSError("Content-Length mismatch")
            if until is not None:
                raise OSError("marker missing before end of body")
            return bytes(data)
        data.extend(chunk)
        if len(data) > max_bytes:
            raise OSError("body too large")
        if until is not None:
            pos = data.find(until, max(0, start - len(until) + 1))
            if pos >= 0:
                return bytes(data[:pos + len(until)])
    raise OSError("marker missing within byte limit")


class Fetcher:
    requests: int
    retried: int

    def __init__(self, *, cache: Path | None = None, per_second: float = 5.0,
                 retries: int = 3, user_agent: str = "casa-law-data"):
        self.cache = cache
        self._interval = 1 / per_second
        self._next = 0.0
        self._retries = retries
        self._user_agent = user_agent
        self.requests = self.retried = 0

    def _request(self, url: str, max_bytes: int, timeout: float, until: bytes | None) -> bytes:
        request = Request(url, headers={"User-Agent": self._user_agent})
        if request.type != "https" or request.host not in HOSTS:
            raise ValueError("expected HTTPS on an official host")
        for attempt in range(self._retries):
            delay = self._next - monotonic()
            if delay > 0:
                sleep(delay)
            self._next = monotonic() + self._interval
            self.requests += 1
            if attempt:
                self.retried += 1
            try:
                with official._urlopen(request, timeout=timeout) as response:
                    return _read(response, max_bytes, until)
            except (OSError, HTTPException) as exc:
                if attempt + 1 == self._retries:
                    if isinstance(exc, HTTPError) and exc.code in (301, 302, 303, 307, 308, 404):
                        raise HTTPStatusError(exc.code) from exc
                    if isinstance(exc, HTTPStatusError):
                        raise
                    raise OSError(str(exc)) from exc
        raise ValueError("retries must be positive")

    def get(self, url: str, *, max_bytes: int, timeout: float = 60.0) -> bytes:
        return self._request(url, max_bytes, timeout, None)

    def head_of(self, url: str, until: bytes, *, max_bytes: int = 1024 * 1024) -> bytes:
        return self._request(url, max_bytes, 60.0, until)

    def text(self, bwb_id: str, version: Version) -> Text:
        url = official.version_url(bwb_id, version.label)
        prefix = f"{bwb_id}_{version.label}_{version.fingerprint}_"
        if self.cache is not None:
            for path in self.cache.glob(prefix + "*.xml"):
                data = path.read_bytes()
                if path.name == prefix + hashlib.sha512(data).hexdigest()[:16] + ".xml":
                    return official.accept(data, version)
                path.unlink()

        text = official.accept(self.get(url, max_bytes=official.MAX_VERSION_BYTES), version)
        if self.cache is not None:
            self.cache.mkdir(parents=True, exist_ok=True)
            target = self.cache / (prefix + text.sha512[:16] + ".xml")
            tmp = NamedTemporaryFile(dir=self.cache, delete=False)
            temp = Path(tmp.name)
            try:
                with tmp:
                    tmp.write(text.data)
                temp.replace(target)
            finally:
                temp.unlink(missing_ok=True)
        return text

    def forget(self, bwb_id: str, version: Version) -> None:
        if self.cache is not None:
            official.version_url(bwb_id, version.label)
            for path in self.cache.glob(f"{bwb_id}_{version.label}_{version.fingerprint}_*.xml"):
                path.unlink(missing_ok=True)


def wti_info(wti_head: bytes) -> tuple[str, list[str]]:
    parser = ET.XMLPullParser(events=("end",))
    parser.feed(wti_head)
    for _, node in parser.read_events():
        if node.tag == "algemene-informatie":
            return (node.findtext("eerstverantwoordelijke", ""),
                    [area.text for area in node.findall("rechtsgebieden/rechtsgebied/hoofdgebied") if area.text])
    return "", []
