"""The phone intake page, driven through its handlers: no listening sockets, network or LLM
calls. The HTTPS test talks over a local socket pair."""

import html
import io
import re
import socket
import ssl
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from outfit_agent import serve
from outfit_agent.db import Closet
from outfit_agent.llm import LLMError
from outfit_agent.serve import (
    DRAFT_SECONDS,
    EXPIRY_WARNING_DAYS,
    MAX_DRAFTS,
    MAX_PHOTOS,
    MAX_TEXT,
    MAX_UPLOAD,
    App,
    Handler,
    Request,
    ServeError,
    check_host,
    expiry_warning,
    load_https,
    read_certificate,
    tls_context,
    windows_network_category,
    wrap_connection,
)
from tests.conftest import CLOSET, FakeChain, make_certificate

TOKEN = "correct-horse-battery-staple"
# Real signatures around bytes that would trip a text-based parser.
JPEG = b"\xff\xd8\xff\xe0" + bytes(range(256)) + b"\r\n--not-a-boundary\r\n\r\nFrom x\n\r\xff\xd9"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(255, -1, -1))
HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"
JEANS = {
    "name": "Black Levi's 511",
    "category": "bottom",
    "kind": "jeans",
    "colors": ["black"],
    "brand": "Levi's",
    "size": "32x32",
    "warmth": 2,
    "formality": 2,
    "tag_text": "LEVI'S 511\n32x32",
    "unsure": ["size"],
    "match_id": None,
}
SENT = {  # the review form as a browser submits it
    "name": "Black Levi's 511",
    "category": "bottom",
    "kind": "jeans",
    "colors": "black",
    "pattern": "",
    "brand": "Levi's",
    "size": "32x32",
    "warmth": "2",
    "formality": "2",
    "material": "",
    "care": "",
    "notes": "",
}


class Phone:
    """A browser with a cookie jar. Redirects are left for the test to look at."""

    def __init__(self, app, client="192.168.1.50"):
        self.app = app
        self.client = client
        self.cookie = ""

    def _send(self, method, path, body=b"", headers=None):
        sent = {"Host": "192.168.1.20:8787", **(headers or {})}
        if self.cookie:
            sent["Cookie"] = self.cookie
        res = self.app.handle(Request(method, path, sent, body, self.client))
        for name, value in res.headers:
            if name == "Set-Cookie":
                self.cookie = value.split(";", 1)[0]
        return res

    def get(self, path):
        return self._send("GET", path)

    def post(self, path, fields=None, headers=None):
        body = urlencode(fields or {}).encode()
        return self._send("POST", path, body, headers)

    def sign_in(self):
        res = self.post("/login", {"token": TOKEN})
        assert res.status == 303
        return self

    def upload(self, files=(), description=""):
        boundary = "----phoneBoundary7MA4YWxk"
        body = bytearray()
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="text"\r\n\r\n'.encode()
        body += description.encode() + b"\r\n"
        for name, data in files:
            body += (
                f"--{boundary}\r\nContent-Disposition: form-data; "
                f'name="photos"; filename="{name}"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n"
            ).encode()
            body += data + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        kind = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        return self._send("POST", "/drafts", bytes(body), kind)


def location(res):
    return dict(res.headers)["Location"]


def text(res):
    return res.body.decode("utf-8")


def items(db):
    closet = Closet(db)
    try:
        return closet.items(None)
    finally:
        closet.close()


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "closet.db"
    closet = Closet(path)
    for fields in CLOSET:
        closet.add(fields)
    closet.close()
    return path


@pytest.fixture
def build(db, tmp_path):
    """build(*model_answers) -> an App whose background jobs wait in app.jobs until run."""
    apps = []

    def make(*answers, **kw):
        chain = FakeChain(*answers)
        jobs = []
        app = App(
            TOKEN, lambda: Closet(db), lambda: chain, tmp_path / "photos", spawn=jobs.append, **kw
        )
        app.jobs, app.chain = jobs, chain
        apps.append(app)
        return app

    yield make
    for app in apps:
        app.close()


@pytest.mark.parametrize("token", ["", "short"])
def test_refuses_to_run_without_a_long_token(token, db, tmp_path):
    with pytest.raises(ServeError, match="OUTFIT_SERVE_TOKEN"):
        App(token, lambda: Closet(db), lambda: FakeChain(), tmp_path / "photos")


@pytest.mark.parametrize("host", ["0.0.0.0", "8.8.8.8", "224.0.0.1", "my-laptop"])
def test_refuses_addresses_that_are_not_private(host):
    with pytest.raises(ServeError):
        check_host(host)


@pytest.mark.parametrize("host", ["192.168.1.20", "10.0.0.4", "127.0.0.1", "100.101.102.103"])
def test_accepts_lan_loopback_and_tailnet_addresses(host):
    assert check_host(host) == host


def test_pages_need_signing_in(build):
    app = build()
    phone = Phone(app)
    assert location(phone.get("/")) == "/login"
    assert location(phone.post("/drafts")) == "/login"
    assert location(phone.get("/drafts/" + "a" * 32)) == "/login"
    assert app.jobs == []


def test_sign_in_sets_a_private_cookie_that_is_not_the_token(build):
    phone = Phone(build())
    res = phone.post("/login", {"token": TOKEN})
    assert res.status == 303 and location(res) == "/"
    cookie = dict(res.headers)["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and TOKEN not in cookie
    assert "Secure" not in cookie  # a Secure cookie would never come back over plain HTTP
    assert phone.get("/").status == 200


def test_the_cookie_is_secure_over_https(build):
    res = Phone(build(secure=True)).post("/login", {"token": TOKEN})
    assert res.status == 303
    assert "; Secure" in dict(res.headers)["Set-Cookie"]


def test_a_wrong_token_is_refused_and_repeats_are_locked_out(build):
    now = [1000.0]
    phone = Phone(build(clock=lambda: now[0]))
    for _ in range(5):
        assert phone.post("/login", {"token": "wrong"}).status == 401
    assert phone.post("/login", {"token": TOKEN}).status == 429  # even the right one, for now
    assert Phone(phone.app, client="192.168.1.51").post("/login", {"token": TOKEN}).status == 303
    now[0] += 61
    assert phone.post("/login", {"token": TOKEN}).status == 303


def test_posts_from_another_site_are_refused(build):
    phone = Phone(build()).sign_in()
    res = phone.post("/drafts", headers={"Origin": "https://evil.example"})
    assert res.status == 403
    res = phone.post("/login", {"token": TOKEN}, headers={"Origin": "http://192.168.1.20:8787"})
    assert res.status == 303


def test_every_page_sets_protective_headers(build):
    headers = dict(Phone(build()).get("/login").headers)
    assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Cache-Control"] == "no-store"
    # Not no-referrer: that makes browsers send "Origin: null" on their own forms, which the
    # cross-site check has to refuse. same-origin still keeps draft URLs from other sites.
    assert headers["Referrer-Policy"] == "same-origin"


def test_a_null_origin_is_refused(build):
    phone = Phone(build()).sign_in()
    assert phone.post("/drafts", headers={"Origin": "null"}).status == 403


# ---- uploading ---------------------------------------------------------------------------


def test_upload_shows_progress_then_the_proposal(build):
    app = build(JEANS)
    phone = Phone(app).sign_in()
    res = phone.upload([("jeans.jpg", JPEG), ("tag.png", PNG)], "runs a bit large")
    assert res.status == 303
    draft = location(res)
    waiting = phone.get(draft)
    assert 'http-equiv="refresh"' in text(waiting) and "<progress" in text(waiting)
    assert app.chain.prompts == []  # the model runs in the background, not in the request
    app.jobs.pop()()
    ready = text(phone.get(draft))
    assert 'http-equiv="refresh"' not in ready
    assert 'value="Black Levi&#x27;s 511"' in ready and "guessed: size" in ready.lower()
    assert "LEVI" in ready and "from fake" in ready
    assert "runs a bit large" in app.chain.prompts[0]
    assert [p.suffix for p in app.chain.images[0]] == [".jpg", ".png"]


def test_a_description_alone_is_enough(build):
    app = build(JEANS)
    phone = Phone(app).sign_in()
    res = phone.upload([("", b"")], "black jeans")  # browsers send an empty part for no file
    assert res.status == 303
    app.jobs.pop()()
    assert app.chain.images == [[]]


def test_nothing_to_read_is_refused(build):
    app = build()
    res = Phone(app).sign_in().upload([], "   ")
    assert res.status == 400 and "photo or a description" in text(res) and app.jobs == []


@pytest.mark.parametrize("name", ["IMG_0001.HEIC", "renamed.jpg"])
def test_heic_is_rejected_with_directions(build, name):
    app = build()
    res = Phone(app).sign_in().upload([(name, HEIC)], "keep this text")
    body = text(res)
    assert res.status == 415 and "HEIC" in body and "Most Compatible" in body
    assert "Android" in body  # Android camera apps can save HEIF too, and Chrome sends it as-is
    assert "keep this text" in body and app.jobs == []


def test_files_that_are_not_images_are_rejected(build):
    app = build()
    res = Phone(app).sign_in().upload([("<b>notes</b>.jpg", b"just text")])
    assert res.status == 415 and "&lt;b&gt;notes" in text(res) and app.jobs == []


def test_a_line_break_in_the_description_counts_once(build):
    """Browsers count a line break as one character for maxlength but send CRLF."""
    app = build(JEANS)
    phone = Phone(app).sign_in()
    full = "a\r\n" * (MAX_TEXT // 2 - 1) + "bc"
    assert phone.upload([], full).status == 303
    app.jobs.pop()()
    assert "a\na\n" in app.chain.prompts[0] and "\r" not in app.chain.prompts[0]
    res = phone.upload([], full + "d")
    assert res.status == 413 and app.jobs == []


def test_too_many_photos_are_refused(build):
    app = build()
    res = Phone(app).sign_in().upload([("a.jpg", JPEG)] * (MAX_PHOTOS + 1))
    assert res.status == 413 and app.jobs == []


def test_a_too_long_description_is_refused(build):
    app = build()
    res = Phone(app).sign_in().upload([], "x" * (MAX_TEXT + 1))
    assert res.status == 413 and app.jobs == []


def test_drafts_are_capped_and_old_ones_expire(build):
    now = [1000.0]
    app = build(*[JEANS] * MAX_DRAFTS, clock=lambda: now[0])
    phone = Phone(app).sign_in()
    for _ in range(MAX_DRAFTS):
        assert phone.upload([], "jeans").status == 303
        app.jobs.pop()()
    assert phone.upload([], "one more").status == 429
    now[0] += DRAFT_SECONDS + 1
    assert phone.upload([], "one more").status == 303


def test_model_text_is_escaped(build):
    answer = JEANS | {
        "name": '"><script>alert(1)</script>',
        "tag_text": "<img src=x>",
        "unsure": ["<i>size</i>"],
    }
    app = build(answer)
    phone = Phone(app).sign_in()
    draft = location(phone.upload([], "jeans"))
    app.jobs.pop()()
    body = text(phone.get(draft))
    assert "<script>" not in body and "<img" not in body and "<i>size" not in body


def test_a_failed_read_keeps_the_draft_for_typing_it_in(build):
    app = build(LLMError("all LLM backends failed"))
    phone = Phone(app).sign_in()
    draft = location(phone.upload([("a.jpg", JPEG)], "jeans"))
    app.jobs.pop()()
    body = text(phone.get(draft))
    assert "all LLM backends failed" in body and 'name="name"' in body


def test_a_model_answer_that_never_validates_saves_nothing(build, db):
    app = build({"name": "no category"}, {"name": "still none"})
    phone = Phone(app).sign_in()
    draft = location(phone.upload([], "jeans"))
    app.jobs.pop()()
    assert "didn&#x27;t validate" in text(phone.get(draft))
    assert len(items(db)) == len(CLOSET)


# ---- accept, edit, cancel ----------------------------------------------------------------


def reviewed(build, answer=JEANS, files=(("jeans.jpg", JPEG),)):
    app = build(answer)
    phone = Phone(app).sign_in()
    draft = location(phone.upload(list(files), "my jeans"))
    app.jobs.pop()()
    return app, phone, draft


def test_accepting_adds_the_item_with_its_exact_photos(build, db, tmp_path):
    _, phone, draft = reviewed(build, files=(("jeans.jpg", JPEG), ("tag.png", PNG)))
    res = phone.post(draft, SENT | {"action": "add"})
    assert res.status == 303 and location(res) == "/?added=BTM-004"
    assert "Added BTM-004 Black Levi" in text(phone.get(location(res)))
    item = next(i for i in items(db) if i.id == "BTM-004")
    assert item.brand == "Levi's" and item.photos == ["BTM-004-1.jpg", "BTM-004-2.png"]
    assert (tmp_path / "photos" / "BTM-004-1.jpg").read_bytes() == JPEG
    assert (tmp_path / "photos" / "BTM-004-2.png").read_bytes() == PNG


def test_edited_fields_are_what_gets_saved(build, db):
    _, phone, draft = reviewed(build)
    edits = {"size": "33x32", "colors": "Black, grey", "warmth": "4", "waterproof": "on"}
    phone.post(draft, SENT | edits | {"action": "add"})
    item = next(i for i in items(db) if i.id == "BTM-004")
    assert (item.size, item.colors, item.warmth, item.waterproof) == (
        "33x32",
        ["black", "grey"],
        4,
        True,
    )


def test_a_bad_edit_is_explained_and_keeps_what_was_typed(build, db):
    _, phone, draft = reviewed(build)
    res = phone.post(draft, SENT | {"category": "spaceship", "size": "33x32", "action": "add"})
    assert res.status == 400 and "unknown category" in text(res) and 'value="33x32"' in text(res)
    assert len(items(db)) == len(CLOSET)
    assert phone.post(draft, SENT | {"size": "33x32", "action": "add"}).status == 303
    assert next(i for i in items(db) if i.id == "BTM-004").size == "33x32"


def test_a_match_can_be_updated_with_new_details_and_photos(build, db, tmp_path):
    answer = JEANS | {
        "name": "Green Uniqlo merino",
        "category": "layer",
        "brand": "Uniqlo",
        "notes": "itchy",
        "match_id": "LYR-001",
        "match_reason": "same green sweater",
    }
    _, phone, draft = reviewed(build, answer)
    body = text(phone.get(draft))
    assert "LYR-001 Green merino sweater" in body and "same green sweater" in body
    sent = SENT | {"name": answer["name"], "category": "layer", "brand": "Uniqlo", "notes": "itchy"}
    res = phone.post(draft, sent | {"action": "update"})
    assert location(res) == "/?updated=LYR-001"
    assert "Updated LYR-001" in text(phone.get(location(res)))
    assert len(items(db)) == len(CLOSET)
    item = next(i for i in items(db) if i.id == "LYR-001")
    assert item.brand == "Uniqlo" and item.notes == "runs a bit large; itchy"
    assert item.photos == ["LYR-001-1.jpg"]
    assert (tmp_path / "photos" / "LYR-001-1.jpg").read_bytes() == JPEG


def test_a_match_can_be_added_as_new_instead(build, db):
    _, phone, draft = reviewed(build, JEANS | {"match_id": "BTM-001"})
    assert location(phone.post(draft, SENT | {"action": "add"})) == "/?added=BTM-004"
    assert next(i for i in items(db) if i.id == "BTM-001").name == "Dark jeans"


def test_updating_a_match_keeps_levels_the_model_left_out(build, db):
    answer = {k: v for k, v in JEANS.items() if k not in ("warmth", "formality")}
    _, phone, draft = reviewed(build, answer | {"category": "layer", "match_id": "LYR-001"})
    body = text(phone.get(draft))
    shown = {
        name: re.search(rf'id="{name}".*?value="(\d)" selected', body, re.S).group(1)
        for name in ("warmth", "formality")
    }
    assert shown == {"warmth": "3", "formality": "3"}  # the item's own, not the defaults
    phone.post(draft, SENT | shown | {"category": "layer", "action": "update"})
    item = next(i for i in items(db) if i.id == "LYR-001")
    assert (item.warmth, item.formality) == (3, 3)


SHELL = {
    "name": "Navy rain shell",
    "category": "outerwear",
    "kind": "shell",
    "colors": ["navy"],
    "brand": "REI",
    "size": "L",
    "material": "nylon",
    "waterproof": True,
    "notes": "runs large",
    "match_id": "OUT-001",
}


@pytest.fixture
def update_shell(build, db):
    """Update OUT-001 from the review form as a browser sends it, with `edits` typed over what
    it showed (None unticks a box); returns the response and the item as saved afterwards."""

    def update(edits, before=None, sends=1, **model):
        closet = Closet(db)
        closet.update("OUT-001", {"size": "M", "notes": "tight hood"} | (before or {}))
        closet.close()
        _, phone, draft = reviewed(build, SHELL | model)
        body = text(phone.get(draft))
        sent = {n: html.unescape(v) for n, v in re.findall(r'name="(\w+)" value="([^"]*)"', body)}
        for name, options in re.findall(r'<select id="(\w+)".*?>(.*?)</select>', body):
            sent[name] = re.search(r'value="([^"]*)" selected', options).group(1)
        if 'name="waterproof" checked' in body:
            sent["waterproof"] = "on"
        sent = {k: v for k, v in (sent | edits).items() if v is not None} | {"action": "update"}
        for _ in range(sends):
            res = phone.post(draft, sent)
        return res, next(i for i in items(db) if i.id == "OUT-001")

    return update


def test_updating_a_match_applies_unticked_emptied_and_changed_fields(update_shell):
    edits = {"waterproof": None, "size": "", "colors": "", "brand": "Rab", "notes": "new zip"}
    res, item = update_shell(edits, before={"colors": ["navy"]})
    assert location(res) == "/?updated=OUT-001"
    assert (item.waterproof, item.size, item.colors, item.brand) == (False, "", [], "Rab")
    assert item.material == "nylon"  # left as shown: the model's value still fills it in
    assert item.notes == "tight hood; new zip"


def test_updating_a_match_ignores_false_and_empty_guesses_left_as_shown(update_shell):
    before = {"colors": ["navy"], "waterproof": True}
    guesses = {"waterproof": False, "size": "", "colors": [], "category": "top"}
    res, item = update_shell({}, before, **guesses)
    assert location(res) == "/?updated=OUT-001"
    assert (item.waterproof, item.size, item.colors) == (True, "M", ["navy"])
    assert item.category == "outerwear" and item.notes == "tight hood; runs large"


def test_emptying_the_proposed_note_keeps_the_notes_the_form_never_showed(update_shell):
    _, item = update_shell({"notes": ""})
    assert item.notes == "tight hood"


def test_updating_a_match_refuses_a_changed_category_each_time(update_shell):
    res, item = update_shell({"category": "top", "waterproof": None}, sends=2)
    assert res.status == 400 and "changing an item's category" in html.unescape(text(res))
    assert (item.category, item.waterproof, item.brand) == ("outerwear", True, "")


def test_a_failed_save_keeps_the_draft_for_a_retry(build, db, tmp_path):
    (tmp_path / "photos").write_text("a file where the folder should be", encoding="utf-8")
    _, phone, draft = reviewed(build)
    res = phone.post(draft, SENT | {"action": "add"})
    assert res.status == 500 and "Check this item" in text(res)
    assert len(items(db)) == len(CLOSET)
    (tmp_path / "photos").unlink()
    res = phone.post(draft, SENT | {"action": "add"})
    assert location(res) == "/?added=BTM-004"
    assert [item.id for item in items(db) if item.name == "Black Levi's 511"] == ["BTM-004"]


def test_update_needs_a_match(build, db):
    _, phone, draft = reviewed(build)
    assert phone.post(draft, SENT | {"action": "update"}).status == 400
    assert phone.post(draft, SENT | {"action": "nonsense"}).status == 400
    assert len(items(db)) == len(CLOSET)


def test_cancel_saves_nothing_and_removes_the_upload(build, db, tmp_path):
    app, phone, draft = reviewed(build)
    assert any(app.root.rglob("*.jpg"))
    res = phone.post(draft, {"action": "cancel"})
    assert location(res) == "/?cancelled=1"
    assert "Nothing saved" in text(phone.get(location(res)))
    assert not any(app.root.rglob("*.jpg")) and not (tmp_path / "photos").exists()
    assert len(items(db)) == len(CLOSET)
    assert phone.get(draft).status == 404


def test_cancelling_while_waiting_skips_the_model(build):
    app = build(JEANS)
    phone = Phone(app).sign_in()
    draft = location(phone.upload([], "jeans"))
    phone.post(draft, {"action": "cancel"})
    app.jobs.pop()()
    assert app.chain.prompts == []


def test_saving_is_blocked_until_the_model_has_answered(build, db):
    app = build(JEANS)
    phone = Phone(app).sign_in()
    draft = location(phone.upload([], "jeans"))
    assert location(phone.post(draft, SENT | {"action": "add"})) == draft
    assert len(items(db)) == len(CLOSET)


def test_a_double_tap_saves_once(build, db):
    _, phone, draft = reviewed(build)
    assert phone.post(draft, SENT | {"action": "add"}).status == 303
    assert phone.post(draft, SENT | {"action": "add"}).status == 404
    assert len(items(db)) == len(CLOSET) + 1


def test_a_typed_in_item_saves_after_the_model_fails(build, db):
    app, phone, draft = reviewed(build, LLMError("no model"))
    sent = SENT | {"name": "Typed jeans", "action": "add"}
    assert location(phone.post(draft, sent)) == "/?added=BTM-004"
    assert next(i for i in items(db) if i.id == "BTM-004").photos == ["BTM-004-1.jpg"]


# ---- the HTTP layer ----------------------------------------------------------------------


class KeptOpen(io.BytesIO):
    def close(self):  # the handler closes its streams; tests still look at the position
        pass


class FakeConnection:
    """Enough of a socket for the request handler, with no network involved."""

    def __init__(self, raw: bytes):
        self.input = KeptOpen(raw)
        self.sent = bytearray()

    def makefile(self, *args, **kwargs):
        return self.input

    def settimeout(self, value):
        pass

    def sendall(self, data):
        self.sent += data


def drive(app, raw: bytes) -> tuple[int, bytes, FakeConnection]:
    conn = FakeConnection(raw)
    Handler(conn, ("192.168.1.50", 50000), SimpleNamespace(app=app))
    words = bytes(conn.sent).split(b"\r\n", 1)[0].split()
    return int(words[1]) if words else 0, bytes(conn.sent), conn


def test_http_sign_in_works_and_logs_no_secret(build, capfd):
    app = build()
    body = f"token={TOKEN}".encode()
    raw = (
        b"POST /login?token=" + TOKEN.encode() + b" HTTP/1.1\r\nHost: 192.168.1.20:8787\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    )
    status, sent, _ = drive(app, raw)
    assert status == 303 and b"Set-Cookie: outfit_session=" in sent
    assert TOKEN.encode() not in sent
    out, err = capfd.readouterr()
    assert TOKEN not in out and TOKEN not in err and "login" not in err


def test_http_rejects_an_oversized_post_without_reading_it(build):
    head = b"POST /drafts HTTP/1.1\r\nHost: x\r\nContent-Length: 999999999\r\n\r\n"
    status, _, conn = drive(build(), head + b"body that must stay unread")
    assert status == 413 and conn.input.tell() == len(head)


def test_http_tells_a_signed_in_phone_when_its_upload_is_too_big(build):
    app = build()
    size = MAX_UPLOAD + 1
    head = (
        f"POST /drafts HTTP/1.1\r\nHost: x\r\nCookie: outfit_session={app.session}\r\n"
        f"Content-Length: {size}\r\n\r\n"
    ).encode()
    status, sent, conn = drive(app, head + b"x" * size)
    assert status == 413 and b"Too large" in sent
    assert conn.input.tell() == len(head) + size  # read off so the phone sees the message


def test_http_needs_a_content_length(build):
    status, _, _ = drive(build(), b"POST /login HTTP/1.1\r\nHost: x\r\n\r\n")
    assert status == 411


def test_http_ignores_a_body_cut_short(build):
    app = build()
    raw = b"POST /login HTTP/1.1\r\nHost: x\r\nContent-Length: 500\r\n\r\ntoken="
    _, sent, _ = drive(app, raw)
    assert sent == b"" and app._failures == {}


# ---- HTTPS -------------------------------------------------------------------------------


def test_https_is_off_without_a_certificate():
    assert tls_context(None, None) is None


@pytest.mark.parametrize("missing", ["cert", "key"])
def test_https_needs_both_a_certificate_and_a_key(missing, tmp_path):
    cert, key = make_certificate(tmp_path)
    with pytest.raises(ServeError, match="both OUTFIT_SERVE_CERT and OUTFIT_SERVE_KEY"):
        tls_context(None if missing == "cert" else cert, None if missing == "key" else key)


def test_https_names_the_setting_whose_file_is_missing(tmp_path):
    cert, _ = make_certificate(tmp_path)
    with pytest.raises(ServeError, match="OUTFIT_SERVE_KEY"):
        tls_context(cert, tmp_path / "nowhere.pem")


def test_https_refuses_a_key_that_does_not_load_without_quoting_it(tmp_path):
    cert, _ = make_certificate(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    _, wrong_key = make_certificate(other)  # a real key, but not this certificate's
    junk = tmp_path / "junk.pem"
    junk.write_text("-----BEGIN PRIVATE KEY-----\nc2VjcmV0\n-----END PRIVATE KEY-----\n")
    for key in (wrong_key, junk):
        with pytest.raises(ServeError) as err:
            tls_context(cert, key)
        assert "c2VjcmV0" not in str(err.value) and "BEGIN" not in str(err.value)


def test_https_sign_in_works_end_to_end_and_logs_no_secret(build, tmp_path, capfd):
    """A real TLS handshake and request over a socket pair: no network involved."""
    cert, key = make_certificate(tmp_path)
    app = build(secure=True)
    server_side, client_side = socket.socketpair()
    server_tls = wrap_connection(server_side, tls_context(cert, key))

    def serve_one():
        try:
            Handler(server_tls, ("192.168.1.50", 50000), SimpleNamespace(app=app))
        finally:
            server_tls.close()

    worker = threading.Thread(target=serve_one)
    worker.start()
    phone_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # trusts only this test certificate
    phone_tls.load_verify_locations(cert)
    body = f"token={TOKEN}".encode()
    client_side.settimeout(20)
    with phone_tls.wrap_socket(client_side, server_hostname="localhost") as conn:
        conn.sendall(
            b"POST /login HTTP/1.1\r\nHost: localhost:8787\r\nOrigin: https://localhost:8787\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )
        received = bytearray()  # a 303 has no body: stop at the end of the headers, since
        while b"\r\n\r\n" not in received:  # reading past the server's close fails on Linux
            chunk = conn.recv(4096)
            if not chunk:
                break
            received += chunk
    worker.join(5)
    head = bytes(received).split(b"\r\n\r\n", 1)[0].decode()
    assert head.startswith("HTTP/1.0 303") and "Location: /" in head
    assert re.search(r"Set-Cookie: outfit_session=\w+;.*; Secure", head)
    out, err = capfd.readouterr()
    for secret in (TOKEN, key.read_text(), cert.read_text()):
        assert secret not in out + err + head


# ---- certificate expiry ------------------------------------------------------------------


def test_https_reads_the_certificate_expiry_and_names(tmp_path):
    cert_path, key_path = make_certificate(tmp_path)
    tls, cert = load_https(cert_path, key_path)
    assert isinstance(tls, ssl.SSLContext)
    assert cert.path == cert_path and cert.key == key_path and "localhost" in cert.names
    left = cert.expires - datetime.now(UTC)
    assert timedelta(hours=23) < left <= timedelta(days=1)  # make_certificate's lifetime
    assert cert.expiry == cert.expires.strftime("%Y-%m-%d %H:%M UTC")
    assert cert.tailscale_name is None


def test_https_is_plain_http_for_load_https_without_files():
    assert load_https(None, None) is None


def test_no_expiry_warning_with_time_to_spare(tmp_path):
    cert = read_certificate(*make_certificate(tmp_path))
    now = cert.expires - timedelta(days=EXPIRY_WARNING_DAYS, minutes=1)
    assert expiry_warning(cert, now) is None and not cert.expired(now)


@pytest.mark.parametrize(
    ("left", "when"),
    [
        (timedelta(days=EXPIRY_WARNING_DAYS), "in 14 days"),
        (timedelta(days=5, hours=3), "in 5 days"),
        (timedelta(days=1, hours=1), "in 1 day;"),
        (timedelta(hours=2), "in less than a day"),
    ],
)
def test_expiry_warning_names_the_date_within_two_weeks(tmp_path, left, when):
    cert = read_certificate(*make_certificate(tmp_path))
    now = cert.expires - left
    warning = expiry_warning(cert, now)
    assert warning is not None and not cert.expired(now)
    assert f"expires on {cert.expiry}" in warning and when in warning
    assert "tailscale" not in warning and "restart outfit serve" in warning


def test_expiry_warning_says_an_expired_certificate_has_expired(tmp_path):
    cert = read_certificate(*make_certificate(tmp_path))
    for now in (cert.expires, cert.expires + timedelta(days=3)):
        warning = expiry_warning(cert, now)
        assert cert.expired(now) and warning is not None
        assert f"expired on {cert.expiry}" in warning and "expires on" not in warning


def test_expiry_warning_gives_the_tailscale_renew_command(tmp_path):
    folder = tmp_path / "tls dir"  # a space: the paths are quoted in the command
    folder.mkdir()
    cert_path, key_path = make_certificate(folder, name="laptop.tail1234.ts.net")
    cert = read_certificate(cert_path, key_path)
    assert cert.tailscale_name == "laptop.tail1234.ts.net"
    warning = expiry_warning(cert, cert.expires - timedelta(days=3))
    assert (
        f'`tailscale cert --cert-file "{cert_path}" --key-file "{key_path}" '
        "laptop.tail1234.ts.net`" in warning
    )
    expired = expiry_warning(cert, cert.expires + timedelta(days=1))
    assert "expired on" in expired and "tailscale cert" in expired


def test_expiry_warning_never_quotes_the_files(tmp_path):
    cert_path, key_path = make_certificate(tmp_path, name="laptop.tail1234.ts.net")
    cert = read_certificate(cert_path, key_path)
    warning = expiry_warning(cert, cert.expires)
    pem = cert_path.read_text() + key_path.read_text()
    assert "BEGIN" not in warning
    for line in pem.splitlines():
        if line and not line.startswith("-----"):
            assert line not in warning


def test_reading_a_certificate_that_is_not_one_names_no_contents(tmp_path):
    _, key = make_certificate(tmp_path)
    junk = tmp_path / "junk.pem"
    junk.write_text("-----BEGIN CERTIFICATE-----\nc2VjcmV0\n-----END CERTIFICATE-----\n")
    with pytest.raises(ServeError) as err:
        read_certificate(junk, key)
    assert "c2VjcmV0" not in str(err.value) and "OUTFIT_SERVE_CERT" in str(err.value)


# ---- Public Windows networks -------------------------------------------------------------


@pytest.fixture
def start(build, monkeypatch, capsys):
    """`run()` with a server that binds nothing: what was printed by the time it serves."""

    def go(category, host="192.168.1.20", platform="win32"):
        printed = []

        class FakeServer:
            server_port = 8787

            def __init__(self, address, handler):
                pass

            def serve_forever(self):
                printed.append(capsys.readouterr())

            def server_close(self):
                pass

        monkeypatch.setattr(serve, "_Server", FakeServer)
        serve.run(build(), host, 8787, network_category=category, platform=platform)
        [before_serving] = printed
        assert f"Open http://{host}:8787" in before_serving.out
        return before_serving.err

    return go


def test_a_public_windows_network_prints_a_hint_before_serving(start):
    asked = []
    err = start(lambda host: asked.append(host) or "Public")
    assert asked == ["192.168.1.20"]
    assert err.count("\n") == 1 and err.startswith("outfit serve: warning:")
    assert "Public" in err and "README.md" in err and "firewall" in err


@pytest.mark.parametrize("category", ["Private", "DomainAuthenticated", ""])
def test_other_windows_networks_print_no_hint(start, category):
    assert start(lambda host: category) == ""


@pytest.mark.parametrize(
    "error", [OSError("no powershell"), subprocess.TimeoutExpired("powershell", 5)]
)
def test_a_failed_or_slow_network_lookup_still_serves_without_a_hint(start, error):
    def fail(host):
        raise error

    assert start(fail) == ""


@pytest.mark.parametrize(
    "where", [{"platform": "darwin"}, {"platform": "linux"}, {"host": "127.0.0.1"}]
)
def test_other_systems_and_loopback_skip_the_network_lookup(start, where):
    asked = []
    assert start(lambda host: asked.append(host) or "Public", **where) == ""
    assert asked == []


@pytest.mark.parametrize(
    "output, category",
    [("0\n", "Public"), ("1\n", "Private"), ("2\n", "DomainAuthenticated"), ("1\n0\n", "Public")],
)
def test_the_windows_lookup_reads_the_category_for_the_host(output, category):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout=output, stderr="")

    assert windows_network_category("192.168.1.20", run=fake_run) == category
    [(cmd, kwargs)] = calls
    assert "192.168.1.20" in cmd[-1] and 0 < kwargs["timeout"] <= 10


@pytest.mark.parametrize("code, output", [(1, ""), (0, ""), (0, "nonsense\n")])
def test_the_windows_lookup_fails_when_it_finds_no_category(code, output):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, code, stdout=output, stderr="")

    with pytest.raises(OSError):
        windows_network_category("192.168.1.20", run=fake_run)
