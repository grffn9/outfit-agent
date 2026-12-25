"""`http.request` retries and error wrapping, with a scripted urlopen: no sleeps, no network."""

import errno
import http.client
import io
import ssl
import urllib.error

import pytest

from outfit_agent import http as web

URL = "https://me:hunter2@cal.example.com/private-abc/basic.ics?token=t0ps3cret"
UNREACHABLE = OSError(errno.EHOSTUNREACH, "No route to host")


class Reply(io.BytesIO):
    """A 200 whose read() raises `error`, if there is one."""

    def __init__(self, body: bytes = b"", error: Exception | None = None):
        super().__init__(body)
        self.error = error

    def __enter__(self):
        return self  # even once closed: a scripted reply can be served again

    def read(self, *args):
        if self.error:
            raise self.error
        return super().read(*args)


def status(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(URL, code, "private-abc", {}, io.BytesIO())


class Server:
    """Plays one outcome per attempt (an exception to raise or a reply), repeating the last."""

    def __init__(self):
        self.outcomes: list = []
        self.attempts = 0
        self.sleeps: list[float] = []

    def urlopen(self, req, timeout, context):
        outcome = self.outcomes[min(self.attempts, len(self.outcomes) - 1)]
        self.attempts += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def server(monkeypatch):
    fake = Server()
    monkeypatch.setattr(web.urllib.request, "urlopen", fake.urlopen)
    monkeypatch.setattr(web.time, "sleep", fake.sleeps.append)
    return fake


def fail(**kwargs) -> str:
    """The FetchError text for a request that must fail, checked to name only the host."""
    with pytest.raises(web.FetchError) as e:
        web.request(URL, **kwargs)
    text = str(e.value)
    assert "cal.example.com" in text
    for secret in ("hunter2", "private-abc", "basic.ics", "t0ps3cret"):
        assert secret not in text
    return text


NETWORK_ERRORS = [
    pytest.param(UNREACHABLE, "OSError", id="host-unreachable"),
    pytest.param(ssl.SSLError(1, "bad record mac"), "SSLError", id="ssl"),
    # Also a ValueError, so it must not be reported as a bad URL.
    pytest.param(
        ssl.SSLCertVerificationError(1, "certificate verify failed"),
        "SSLCertVerificationError",
        id="ssl-certificate",
    ),
    pytest.param(TimeoutError("timed out"), "TimeoutError", id="timeout"),
    pytest.param(ConnectionResetError("reset"), "ConnectionResetError", id="reset"),
    pytest.param(http.client.IncompleteRead(b"par", 9), "IncompleteRead", id="incomplete-read"),
    pytest.param(urllib.error.URLError("name not resolved"), "name not resolved", id="url-error"),
]


@pytest.mark.parametrize("during_read", [False, True], ids=["opening", "reading"])
@pytest.mark.parametrize(("error", "reason"), NETWORK_ERRORS)
def test_network_errors_are_retried_then_become_a_fetch_error(server, error, reason, during_read):
    server.outcomes = [Reply(error=error) if during_read else error]
    assert fail() == f"could not reach cal.example.com: {reason}"
    assert server.attempts == 3 and server.sleeps == [2, 4]


@pytest.mark.parametrize("error", [UNREACHABLE, http.client.IncompleteRead(b"par", 9)])
def test_a_dropped_download_recovers_on_the_next_attempt(server, error):
    server.outcomes = [Reply(error=error), Reply(b"whole")]
    assert web.request(URL) == b"whole"
    assert server.attempts == 2 and server.sleeps == [2]


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
def test_busy_statuses_are_retried(server, code):
    server.outcomes = [status(code), Reply(b"ok")]
    assert web.request(URL) == b"ok"
    assert server.attempts == 2 and server.sleeps == [2]


def test_a_status_that_stays_busy_fails_after_every_attempt(server):
    server.outcomes = [status(503)]
    assert fail() == "HTTP 503 from cal.example.com"
    assert server.attempts == 3 and server.sleeps == [2, 4]


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_other_client_errors_fail_at_once(server, code):
    server.outcomes = [status(code)]
    assert fail() == f"HTTP {code} from cal.example.com"
    assert server.attempts == 1 and server.sleeps == []


@pytest.mark.parametrize(
    "outcome",
    [
        status(429),
        status(503),
        urllib.error.URLError("down"),
        UNREACHABLE,
        Reply(error=UNREACHABLE),
    ],
    ids=["429", "503", "url-error", "opening", "reading"],
)
def test_one_retry_means_a_single_attempt(server, outcome):
    """Model calls use retries=1 because each attempt is billed."""
    server.outcomes = [outcome]
    fail(retries=1)
    assert server.attempts == 1 and server.sleeps == []


@pytest.mark.parametrize(
    "error", [ValueError("private-abc"), http.client.InvalidURL("private-abc")]
)
def test_a_bad_url_fails_at_once(server, error):
    server.outcomes = [error]
    assert "not a valid URL" in fail()
    assert server.attempts == 1 and server.sleeps == []


def test_get_json_reads_json(server):
    server.outcomes = [Reply(b'{"a": 1}')]
    assert web.get_json(URL) == {"a": 1}


@pytest.mark.parametrize("body", [b"<html>sign in</html>", b"", b"\xff\xfe\xfa"])
def test_a_body_that_is_not_json_is_a_fetch_error(server, body):
    server.outcomes = [Reply(body)]
    with pytest.raises(web.FetchError) as e:
        web.get_json(URL)
    assert str(e.value) == "cal.example.com sent something that isn't JSON"
    assert server.attempts == 1
