import io
from types import SimpleNamespace

import pytest

import build  # Set up LAWCORE_PATH before tests import lawcore.


class Response(io.BytesIO):
    status = 200

    def __init__(self, body, length=None):
        super().__init__(body)
        self.headers = {"Content-Length": str(len(body) if length is None else length)}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    from build import fetch
    from lawcore import official

    def unexpected(request, timeout):
        raise AssertionError(request.full_url)

    now = 0.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(fetch, "monotonic", lambda: now)
    monkeypatch.setattr(fetch, "sleep", sleep)
    monkeypatch.setattr(official, "_urlopen", unexpected)
    return lambda handler: monkeypatch.setattr(official, "_urlopen", handler)


@pytest.fixture
def serving_urls(offline):
    def serve(urls):
        served = SimpleNamespace(requests=[])

        def open_url(request, timeout):
            served.requests.append(request.full_url)
            return Response(urls[request.full_url])

        offline(open_url)
        return served
    return serve


URL = "https://zoekservice.overheid.nl/x"


@pytest.fixture
def counting(offline):
    def serve(body):
        serve.requests = 0

        def open_url(request, timeout):
            serve.requests += 1
            return Response(body)

        offline(open_url)
        return URL
    return serve


@pytest.fixture
def flaky(offline):
    def serve(fail_times):
        def open_url(request, timeout):
            nonlocal fail_times
            if fail_times:
                fail_times -= 1
                raise OSError("unavailable")
            return Response(b"ok")

        offline(open_url)
        return URL
    return serve


@pytest.fixture
def short_then_whole(offline):
    def serve(body):
        responses = iter([body[:-1], body])

        def open_url(request, timeout):
            return Response(next(responses), len(body))

        offline(open_url)
        return URL
    return serve
