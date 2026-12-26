"""`outfit serve`: a small phone page for adding clothes, on the local network.

The same flow as `outfit add`: send photos and/or a description, review what the model proposes
(and any match to an existing item), then add, update, edit or cancel. Standard library only,
apart from `cryptography` to read the HTTPS certificate's expiry date.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import ipaddress
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import Message
from email.parser import HeaderParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from .db import Closet
from .intake import Proposal, add_item, propose, update_item
from .items import CATEGORIES, Item, ItemError, clean_fields
from .llm import HEIC_HELP, Chain, LLMError
from .theme import TOKENS

MIN_TOKEN = 16
MAX_FORM = 64 * 1024
MAX_UPLOAD = 64 * 1024 * 1024
MAX_DRAIN = 256 * 1024 * 1024  # read off this much of a too-big upload so the phone sees why
MAX_PHOTOS = 8
MAX_PHOTO_BYTES = 20 * 1024 * 1024
MAX_TEXT = 2000
MAX_DRAFTS = 10
DRAFT_SECONDS = 3600
MAX_LOGIN_FAILURES = 5
LOCKOUT_SECONDS = 60
SESSION_SECONDS = 30 * 24 * 3600
COOKIE = "outfit_session"
DRAFT_PATH = re.compile(r"/drafts/([0-9a-f]{32})")
FORM_FIELDS = (
    "name", "category", "kind", "colors", "pattern", "brand", "size", "warmth", "formality",
    "material", "care", "notes",
)  # fmt: skip
EXPIRY_WARNING_DAYS = 14
NETWORK_LOOKUP_TIMEOUT = 5  # seconds; the lookup takes 2-3 on a busy computer
NETWORK_CATEGORIES = {"0": "Public", "1": "Private", "2": "DomainAuthenticated"}
TLS_LOAD_ERROR = (
    "couldn't load OUTFIT_SERVE_CERT and OUTFIT_SERVE_KEY: they must be PEM files, the "
    "key must match the certificate and have no passphrase"
)
HEIC_BRANDS = {
    b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1",
}  # fmt: skip

# Same tokens as `outfit web`, in system fonts: this page's policy allows no font files.
CSS = (
    TOKENS
    + """
* { box-sizing: border-box; }
body { margin: 0; font: var(--t-md)/1.5 var(--sans); color: var(--ink); background: var(--page); }
main { max-width: 34rem; margin: 0 auto; padding: var(--s4); }
h1 { margin: var(--s2) 0 var(--s6); font-size: var(--t-2xl);
  line-height: 1.1; letter-spacing: -.025em; }
a { color: var(--accent); text-underline-offset: .2em; }
label { display: block; margin: var(--s3) 0 var(--s1); font-size: var(--t-sm); font-weight: 600; }
input, select, textarea, button { width: 100%; min-height: var(--tap); font: inherit;
  padding: var(--s2) var(--s3); color: var(--ink); background: var(--surface);
  border: 1px solid var(--field); border-radius: var(--radius); }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
::placeholder { color: var(--muted); opacity: 1; }
input[type=checkbox] { width: 1.25rem; height: 1.25rem; min-height: 0; margin: 0 var(--s3) 0 0;
  accent-color: var(--accent); }
label.check { display: flex; align-items: center; min-height: var(--tap); }
button { margin-top: var(--s3); cursor: pointer; background: transparent; font-weight: 600; }
button:hover { border-color: var(--accent); color: var(--accent); }
button.primary { background: var(--action); border-color: var(--action); color: var(--on-action); }
button.primary:hover { background: var(--action-strong); }
.row { display: grid; grid-template-columns: 1fr 1fr; gap: var(--s3); }
.note { padding: var(--s3) var(--s4); background: var(--surface); border: 1px solid var(--line);
  border-radius: var(--radius); margin: var(--s3) 0; }
.error { border-color: var(--err); }
.muted { color: var(--muted); font-size: var(--t-sm); }
progress { width: 100%; accent-color: var(--accent); }
"""
)
_CSS_HASH = base64.b64encode(hashlib.sha256(CSS.encode()).digest()).decode()
SECURITY_HEADERS = (
    (
        "Content-Security-Policy",
        f"default-src 'none'; style-src 'sha256-{_CSS_HASH}'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'",
    ),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "same-origin"),  # no-referrer would make our own forms send Origin: null
    ("Cache-Control", "no-store"),
)


class ServeError(RuntimeError):
    """The page can't start (missing token, unsafe address, bad certificate, port in use)."""


class BadRequest(Exception):
    """Something wrong with what the phone sent; the message is shown on the page."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass
class Request:
    method: str
    path: str
    headers: Mapping[str, str]
    body: bytes = b""
    client: str = ""


@dataclass
class Response:
    status: int
    body: bytes = b""
    headers: list[tuple[str, str]] = field(default_factory=list)


def check_host(host: str) -> str:
    """Only private addresses: 0.0.0.0 would also listen on a server's public interface."""
    try:
        addr = ipaddress.IPv4Address(host)
    except ValueError as e:
        raise ServeError(f"--host must be an IPv4 address, got '{host}'") from e
    if addr.is_unspecified or addr.is_global or addr.is_multicast:
        raise ServeError(
            f"won't listen on {host}: pass this computer's private network address with --host"
        )
    return host


def tls_context(cert: Path | None, key: Path | None) -> ssl.SSLContext | None:
    """HTTPS settings from a PEM certificate and its unencrypted key, or None for plain HTTP.

    Errors name the setting, never the files' contents."""
    if cert is None and key is None:
        return None
    if cert is None or key is None:
        raise ServeError("for HTTPS set both OUTFIT_SERVE_CERT and OUTFIT_SERVE_KEY, or neither")
    for setting, path in (("OUTFIT_SERVE_CERT", cert), ("OUTFIT_SERVE_KEY", key)):
        if not path.is_file():
            raise ServeError(f"{setting}: no file at {path}")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:  # a passphrase would make OpenSSL prompt on the console; refuse it instead
        context.load_cert_chain(cert, key, password=lambda: b"")
    except (ssl.SSLError, OSError, ValueError) as err:
        raise ServeError(TLS_LOAD_ERROR) from err
    return context


@dataclass(frozen=True)
class Certificate:
    """What `outfit check` and `outfit serve` show about the HTTPS certificate: its path and
    expiry date. Never the files' contents."""

    path: Path
    key: Path
    expires: datetime  # UTC
    names: tuple[str, ...] = ()

    @property
    def expiry(self) -> str:
        return self.expires.strftime("%Y-%m-%d %H:%M UTC")

    @property
    def tailscale_name(self) -> str | None:
        """The tailnet name (`*.ts.net`) when this is a Tailscale certificate."""
        for name in self.names:
            if name.lower().rstrip(".").endswith(".ts.net"):
                return name.rstrip(".")
        return None

    def expired(self, now: datetime) -> bool:
        return self.expires <= now


def read_certificate(cert: Path, key: Path) -> Certificate:
    """The expiry date and names of the first certificate in OUTFIT_SERVE_CERT (the server's own,
    ahead of any chain). Call it after `tls_context` has accepted the files."""
    from cryptography import x509  # imported here so other commands don't pay for it
    from cryptography.x509.oid import NameOID

    try:
        parsed = x509.load_pem_x509_certificate(cert.read_bytes())
        names = [
            attr.value
            for attr in parsed.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
            if isinstance(attr.value, str)
        ]
        try:
            alt = parsed.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            names += alt.value.get_values_for_type(x509.DNSName)
        except x509.ExtensionNotFound:
            pass
        expires = parsed.not_valid_after_utc
    except (OSError, ValueError) as err:
        raise ServeError(TLS_LOAD_ERROR) from err
    return Certificate(cert, key, expires, tuple(dict.fromkeys(names)))


def load_https(cert: Path | None, key: Path | None) -> tuple[ssl.SSLContext, Certificate] | None:
    """`tls_context` and what the certificate says about its expiry, or None for plain HTTP."""
    context = tls_context(cert, key)
    if context is None or cert is None or key is None:
        return None
    return context, read_certificate(cert, key)


def _command_arg(path: Path) -> str:
    text = str(path)
    return f'"{text}"' if any(ch.isspace() for ch in text) else text


def renew_hint(cert: Certificate) -> str:
    name = cert.tailscale_name
    if name is None:
        return "renew it, then restart outfit serve"
    command = (
        f"tailscale cert --cert-file {_command_arg(cert.path)} "
        f"--key-file {_command_arg(cert.key)} {name}"
    )
    return f"renew it with `{command}`, then restart outfit serve"


def expiry_warning(cert: Certificate, now: datetime) -> str | None:
    """A warning once the certificate is within EXPIRY_WARNING_DAYS of expiring, or past it."""
    left = cert.expires - now
    if left > timedelta(days=EXPIRY_WARNING_DAYS):
        return None
    if left <= timedelta(0):
        status = f"the certificate expired on {cert.expiry}, so phones will refuse the page"
    else:
        days = left.days
        soon = "in less than a day" if days == 0 else f"in {days} day{'s' * (days != 1)}"
        status = f"the certificate expires on {cert.expiry}, {soon}"
    return f"{status}; {renew_hint(cert)}"


def wrap_connection(conn: socket.socket, tls: ssl.SSLContext) -> ssl.SSLSocket:
    """TLS for one accepted connection. The handshake waits for the request's own thread, so a
    slow or plain-HTTP client can't hold up the others."""
    return tls.wrap_socket(conn, server_side=True, do_handshake_on_connect=False)


def lan_address() -> str:
    """The address this computer uses on its network. Connecting a UDP socket sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("10.255.255.255", 1))
            return probe.getsockname()[0]
        except OSError as err:
            raise ServeError("couldn't find this computer's address; pass --host") from err


def windows_network_category(host: str, run: Callable = subprocess.run) -> str:
    """The Windows network category of the interface that has `host`. Read-only, and needs no
    admin rights. Raises OSError or SubprocessError when it can't tell in time."""
    root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    powershell = root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    # What Get-NetIPAddress and Get-NetConnectionProfile read, without loading their slow modules
    script = (
        "$ErrorActionPreference = 'Stop'; $n = 'root/StandardCimv2'; "
        "$i = (Get-CimInstance -Namespace $n -ClassName MSFT_NetIPAddress "
        f"-Filter 'IPAddress=''{ipaddress.IPv4Address(host)}''').InterfaceIndex; "
        "(Get-CimInstance -Namespace $n -ClassName MSFT_NetConnectionProfile "
        "-Filter ('InterfaceIndex=' + $i)).NetworkCategory"
    )
    # PowerShell 7's module path, inherited from its terminal, can break Windows PowerShell
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    done = run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=NETWORK_LOOKUP_TIMEOUT,
        env=env,
    )
    found = [NETWORK_CATEGORIES[n] for n in done.stdout.split() if n in NETWORK_CATEGORIES]
    if done.returncode != 0 or not found:
        raise OSError(f"no network category for {host}")
    return "Public" if "Public" in found else found[0]


def public_network_hint(host: str, category: Callable[[str], str], platform: str) -> str | None:
    """Why a phone may not connect when Windows has `host`'s network as Public. None on other
    systems, for loopback, and when the lookup fails: it must never stop the server."""
    if platform != "win32" or ipaddress.IPv4Address(host).is_loopback:
        return None
    try:
        if category(host) != "Public":
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    return (
        f"Windows has the network for {host} set to Public, so its firewall may block your phone; "
        'see the firewall steps under "From your phone" in README.md'
    )


def e(value: object) -> str:
    return html.escape(str(value), quote=True)


def page(title: str, body: str, status: int = 200, refresh: bool = False) -> Response:
    meta = '<meta http-equiv="refresh" content="2">' if refresh else ""
    doc = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"{meta}<title>{e(title)}</title><style>{CSS}</style></head>"
        f"<body><main><h1>{e(title)}</h1>{body}</main></body></html>"
    )
    headers = [("Content-Type", "text/html; charset=utf-8"), *SECURITY_HEADERS]
    return Response(status, doc.encode("utf-8"), headers)


def redirect(to: str, cookie: str = "") -> Response:
    headers = [("Location", to), *SECURITY_HEADERS]
    if cookie:
        headers.append(("Set-Cookie", cookie))
    return Response(303, b"", headers)


def notice(title: str, message: str, status: int) -> Response:
    return page(title, f'<p class="note">{e(message)}</p><p><a href="/">Back</a></p>', status)


def parse_form(body: bytes) -> dict[str, str]:
    try:
        return dict(parse_qsl(body.decode("utf-8"), keep_blank_values=True, max_num_fields=40))
    except ValueError as err:
        raise BadRequest("That form didn't arrive intact; try again.") from err


def same_origin(headers: Mapping[str, str]) -> bool:
    """Browsers name the page a POST came from, so another site's form can't act here."""
    origin = headers.get("Origin")
    if not origin:
        return True
    try:
        return urlsplit(origin).netloc.lower() == headers.get("Host", "").lower()
    except ValueError:
        return False


def parse_multipart(
    content_type: str, body: bytes
) -> tuple[dict[str, str], list[tuple[str, bytes]]]:
    """(text fields, [(file name, bytes)]). Splits on the boundary directly so photo bytes come
    through exactly; the email parser works line by line and is slow on large binary parts."""
    header = Message()
    header["Content-Type"] = content_type
    boundary = header.get_boundary()
    broken = BadRequest("That upload didn't arrive intact; try again.")
    if header.get_content_type() != "multipart/form-data" or not boundary:
        raise broken
    delimiter = b"--" + boundary.encode("latin-1", "replace")
    marker = b"\r\n" + delimiter
    if body.startswith(delimiter):
        start = len(delimiter)
    else:
        found = body.find(marker)
        start = found + len(marker) if found != -1 else -1
    fields: dict[str, str] = {}
    files: list[tuple[str, bytes]] = []
    while start != -1:
        if body[start : start + 2] == b"--":
            return fields, files
        line_end = body.find(b"\r\n", start)
        head_end = body.find(b"\r\n\r\n", line_end) if line_end != -1 else -1
        end = body.find(marker, head_end + 4) if head_end != -1 else -1
        if end == -1:
            break
        head = HeaderParser().parsestr(body[line_end + 2 : head_end].decode("utf-8", "replace"))
        name = head.get_param("name", header="content-disposition")
        filename = head.get_filename()
        data = body[head_end + 4 : end]
        if filename is not None:
            files.append((filename, data))
        elif isinstance(name, str):
            fields[name] = data.decode("utf-8", "replace")
        start = end + len(marker)
    raise broken


def sniff_image(data: bytes) -> str | None:
    """The file type from its first bytes; names and declared types from phones aren't reliable."""
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[4:8] == b"ftyp" and data[8:12] in HEIC_BRANDS:
        return ".heic"
    return None


def check_photos(files: list[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    """[(suffix, bytes)] for the chosen files, or a message the phone can act on."""
    chosen = [(name, data) for name, data in files if name or data]  # no file: an empty part
    if len(chosen) > MAX_PHOTOS:
        raise BadRequest(f"Send at most {MAX_PHOTOS} photos at a time.", 413)
    photos = []
    for name, data in chosen:
        if len(data) > MAX_PHOTO_BYTES:
            raise BadRequest(f"{name} is over {MAX_PHOTO_BYTES // 1024 // 1024} MB.", 413)
        kind = sniff_image(data)
        if kind == ".heic":
            raise BadRequest(f"{name} is HEIC; {HEIC_HELP}", 415)
        if kind is None:
            raise BadRequest(f"{name}: use a .jpg, .png, .webp or .gif image.", 415)
        photos.append((kind, data))
    return photos


@dataclass
class Draft:
    """An upload waiting for the model and then for the owner's decision."""

    id: str
    folder: Path
    images: list[Path]
    text: str
    created: float
    reading: bool = True
    fields: dict = field(default_factory=dict)
    proposal: Proposal | None = None
    match_id: str | None = None
    error: str = ""


def _input(name: str, label: str, values: dict) -> str:
    value = values.get(name, "")
    value = ", ".join(value) if isinstance(value, list) else value
    return (
        f'<div><label for="{name}">{e(label)}</label>'
        f'<input id="{name}" name="{name}" value="{e(value)}"></div>'
    )


def _select(name: str, label: str, options: list[str], values: dict) -> str:
    chosen = str(values.get(name, ""))
    rows = "".join(
        f'<option value="{e(o)}"{" selected" if o == chosen else ""}>{e(o) or "Choose"}</option>'
        for o in options
    )
    return (
        f'<div><label for="{name}">{e(label)}</label>'
        f'<select id="{name}" name="{name}">{rows}</select></div>'
    )


def _item_form(values: dict) -> str:
    values = {"warmth": 2, "formality": 2} | values
    categories = list(CATEGORIES) if values.get("category") else ["", *CATEGORIES]
    levels = ["1", "2", "3", "4", "5"]
    checked = " checked" if values.get("waterproof") else ""
    return (
        _input("name", "Name", values)
        + '<div class="row">'
        + _select("category", "Category", categories, values)
        + _input("kind", "Kind", values)
        + _input("colors", "Colors", values)
        + _input("pattern", "Pattern", values)
        + _input("brand", "Brand", values)
        + _input("size", "Size", values)
        + _select("warmth", "Warmth (1-5)", levels, values)
        + _select("formality", "Formality (1-5)", levels, values)
        + "</div>"
        + _input("material", "Material", values)
        + _input("care", "Care", values)
        + _input("notes", "Notes", values)
        + f'<label class="check"><input type="checkbox" name="waterproof"{checked}>'
        "Waterproof</label>"
    )


def _user_edits(proposed: dict, sent: dict) -> dict:
    """The sent fields that differ from what the form first showed. It sends every field, so one
    left as it was is still the model's guess; a field the model left out showed as blank."""
    edits = {k: v for k, v in sent.items() if (v or None) != (proposed.get(k) or None)}
    if not edits.get("notes"):  # the form shows only the note to add, not the item's own notes
        edits.pop("notes", None)
    return edits


class App:
    """The page's request handling, separate from the socket so it can be tested directly."""

    def __init__(
        self,
        token: str,
        open_closet: Callable[[], Closet],
        make_chain: Callable[[], Chain],
        photos_dir: Path,
        spawn: Callable[[Callable[[], None]], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        secure: bool = False,
    ):
        if len(token) < MIN_TOKEN:
            raise ServeError(
                f"set OUTFIT_SERVE_TOKEN in .env to a random value of at least {MIN_TOKEN} "
                'characters. Make one with: uv run python -c "import secrets; '
                'print(secrets.token_urlsafe(24))"'
            )
        self.token = token.encode()
        self.session = hmac.new(self.token, b"outfit-serve-session", hashlib.sha256).hexdigest()
        self.open_closet = open_closet
        self.make_chain = make_chain
        self.photos_dir = photos_dir
        self.spawn = spawn or (lambda job: threading.Thread(target=job, daemon=True).start())
        self.clock = clock
        self.secure = secure  # served over HTTPS: the cookie is only ever sent back over it
        self.root = Path(tempfile.mkdtemp(prefix="outfit-serve-"))
        self._lock = threading.Lock()  # guards drafts, failures and saving to the closet
        self._llm = threading.Lock()  # one model call at a time
        self._failures: dict[str, list[float]] = {}
        self._drafts: dict[str, Draft] = {}

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def body_limit(self, path: str, headers: Mapping[str, str]) -> int:
        """How much of a POST to read: only a signed-in phone may send photos."""
        uploading = path.partition("?")[0] == "/drafts" and self.signed_in(headers)
        return MAX_UPLOAD if uploading else MAX_FORM

    def signed_in(self, headers: Mapping[str, str]) -> bool:
        for part in headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE and hmac.compare_digest(value.encode(), self.session.encode()):
                return True
        return False

    def handle(self, req: Request) -> Response:
        try:
            return self._route(req)
        except BadRequest as err:
            return notice("That didn't work", err.message, err.status)
        except Exception as err:  # the type only: messages could quote what was sent
            print(f"outfit serve: {req.method} failed: {type(err).__name__}", file=sys.stderr)
            return notice(
                "Something went wrong",
                "That didn't finish. Check your closet before trying again.",
                500,
            )

    def _route(self, req: Request) -> Response:
        path, _, query = req.path.partition("?")
        if req.method == "POST" and not same_origin(req.headers):
            return notice("Blocked", "That request came from another site.", 403)
        if path == "/login":
            return self._login(req) if req.method == "POST" else self._login_page(req)
        if not self.signed_in(req.headers):
            return redirect("/login")
        if path == "/" and req.method == "GET":
            return self._home(query)
        if path == "/drafts" and req.method == "POST":
            return self._upload(req)
        found = DRAFT_PATH.fullmatch(path)
        if found and req.method == "GET":
            return self._show_draft(found.group(1))
        if found and req.method == "POST":
            return self._decide(req, found.group(1))
        return notice("Not found", "There's no such page.", 404)

    # ---- uploading -----------------------------------------------------------------------

    def _home(self, query: str = "", error: str = "", text: str = "", status: int = 200):
        message = f'<p class="note error">{e(error)}</p>' if error else self._outcome(query)
        return page(
            "Add clothes",
            f'{message}<form method="post" action="/drafts" enctype="multipart/form-data">'
            '<label for="photos">Photos of the item and/or its tags</label>'
            '<input id="photos" name="photos" type="file" multiple '
            'accept="image/jpeg,image/png,image/webp,image/gif">'
            '<label for="text">Anything you know (optional)</label>'
            f'<textarea id="text" name="text" rows="3" maxlength="{MAX_TEXT}" '
            f'placeholder="black Levi\'s 511, runs a bit large">{e(text)}</textarea>'
            '<button class="primary">Read it</button></form>',
            status,
        )

    def _outcome(self, query: str) -> str:
        """The line on the home page after a save or cancel."""
        params = parse_form(query.encode())
        if "cancelled" in params:
            return '<p class="note">Nothing saved.</p>'
        for key, verb in (("added", "Added"), ("updated", "Updated")):
            if params.get(key):
                with closing(self.open_closet()) as closet:
                    try:
                        return f'<p class="note">{verb} {e(closet.get(params[key]).label())}.</p>'
                    except ItemError:
                        return ""
        return ""

    def _upload(self, req: Request) -> Response:
        fields, files = parse_multipart(req.headers.get("Content-Type", ""), req.body)
        # Forms send a line break as CRLF, but the page's maxlength counts it as one character.
        text = fields.get("text", "").replace("\r\n", "\n").strip()
        try:
            photos = check_photos(files)
            if len(text) > MAX_TEXT:
                raise BadRequest(f"Keep the description under {MAX_TEXT} characters.", 413)
            if not photos and not text:
                raise BadRequest("Add a photo or a description.")
        except BadRequest as err:
            return self._home(error=err.message, text=text, status=err.status)
        with self._lock:
            self._prune()
            if len(self._drafts) >= MAX_DRAFTS:
                return self._home(
                    error="Too many items waiting; finish or cancel one first.",
                    text=text,
                    status=429,
                )
            draft_id = secrets.token_hex(16)
            folder = self.root / draft_id
            folder.mkdir()
            images = []
            for n, (suffix, data) in enumerate(photos, 1):
                path = folder / f"photo{n}{suffix}"
                path.write_bytes(data)
                images.append(path)
            draft = Draft(draft_id, folder, images, text, self.clock())
            self._drafts[draft_id] = draft
        self.spawn(lambda: self._read(draft))
        return redirect(f"/drafts/{draft_id}")

    def _prune(self) -> None:
        """Drop drafts nobody came back to. Call with the lock held."""
        cutoff = self.clock() - DRAFT_SECONDS
        for draft in [d for d in self._drafts.values() if not d.reading and d.created < cutoff]:
            self._forget(draft)

    def _forget(self, draft: Draft) -> None:
        self._drafts.pop(draft.id, None)
        shutil.rmtree(draft.folder, ignore_errors=True)

    def _read(self, draft: Draft) -> None:
        """Background job: ask the model. Any failure leaves a form to fill in by hand."""
        proposal, error = None, ""
        try:
            with self._llm:
                if draft.id not in self._drafts:  # cancelled while waiting its turn
                    return
                with closing(self.open_closet()) as closet:
                    existing = closet.items(None)
                proposal = propose(draft.images, draft.text, existing, self.make_chain())
        except (LLMError, ItemError) as err:
            error = str(err)
        except Exception as err:
            print(f"outfit serve: reading failed: {type(err).__name__}", file=sys.stderr)
            error = "Couldn't read that."
        with self._lock:
            if proposal:
                draft.proposal = proposal
                draft.fields = dict(proposal.fields)
                draft.match_id = proposal.match_id
            draft.error = error
            draft.reading = False

    # ---- reviewing -----------------------------------------------------------------------

    def _show_draft(self, draft_id: str) -> Response:
        with self._lock:
            self._prune()
            draft = self._drafts.get(draft_id)
        if not draft:
            return notice("Already finished", "That item was saved, cancelled or expired.", 404)
        if draft.reading:
            return self._progress(draft)
        return self._review(draft)

    def _progress(self, draft: Draft) -> Response:
        seconds = int(self.clock() - draft.created)
        what = f"{len(draft.images)} photo(s)" if draft.images else "your description"
        return page(
            "Reading…",
            f"<p>Reading {what}. This usually takes 30-40 seconds.</p>"
            f'<progress></progress><p class="muted">{seconds} s so far</p>'
            f'<form method="post" action="/drafts/{draft.id}">'
            '<button name="action" value="cancel">Cancel</button></form>',
            refresh=True,
        )

    def _match(self, draft: Draft) -> Item | None:
        if not draft.match_id:
            return None
        with closing(self.open_closet()) as closet:
            try:
                return closet.get(draft.match_id)
            except ItemError:
                return None

    def _review(
        self, draft: Draft, values: dict | None = None, error: str = "", status: int = 200
    ) -> Response:
        values = draft.fields if values is None else values
        proposal = draft.proposal
        notes = []
        if error or draft.error:
            notes.append(f'<p class="note error">{e(error or draft.error)}</p>')
            if not proposal:
                notes.append("<p>Type in what you know instead.</p>")
        if proposal:
            notes.append(f'<p class="muted">Proposed from {e(proposal.source)}.</p>')
            if proposal.unsure:
                notes.append(f'<p class="muted">Guessed: {e(", ".join(proposal.unsure))}</p>')
            if proposal.tag_text:
                lines = [ln.strip() for ln in proposal.tag_text.splitlines() if ln.strip()]
                notes.append(f'<p class="muted">Tags read: {e(" / ".join(lines)[:300])}</p>')
        match = self._match(draft)
        if match:
            # The form always sends these, so start from the item's own: an answer that left
            # them out must not reset them to the defaults on update.
            values = {"warmth": match.warmth, "formality": match.formality} | values
            why = f" ({proposal.match_reason})" if proposal and proposal.match_reason else ""
            notes.append(f'<p class="note">This looks like {e(match.label())}{e(why)}.</p>')
            buttons = (
                f'<button class="primary" name="action" value="update">Update {e(match.id)}'
                '</button><button name="action" value="add">Add as new</button>'
            )
        else:
            buttons = '<button class="primary" name="action" value="add">Add to closet</button>'
        return page(
            "Check this item",
            "".join(notes) + f'<form method="post" action="/drafts/{draft.id}">'
            # A disabled first button stops the phone's Go key from saving the form.
            '<button type="submit" disabled hidden></button>'
            + _item_form(values)
            + buttons
            + '<button name="action" value="cancel">Cancel</button></form>',
            status,
        )

    def _decide(self, req: Request, draft_id: str) -> Response:
        form = parse_form(req.body)
        action = form.get("action", "")
        with self._lock:  # one save at a time: IDs are numbered from what's in the closet
            draft = self._drafts.get(draft_id)
            if not draft:
                return notice("Already finished", "That item was saved, cancelled or expired.", 404)
            if action == "cancel":
                self._forget(draft)
                return redirect("/?cancelled=1")
            if draft.reading:
                return redirect(f"/drafts/{draft_id}")
            values = {key: form.get(key, "") for key in FORM_FIELDS}
            values["waterproof"] = "waterproof" in form
            try:
                item, outcome = self._save(draft, values, action)
            except (ItemError, OSError) as err:
                return self._review(
                    draft, values, str(err), 500 if isinstance(err, OSError) else 400
                )
            self._forget(draft)
        return redirect(f"/?{outcome}={item.id}")

    def _save(self, draft: Draft, values: dict, action: str) -> tuple[Item, str]:
        """Everything saved has passed clean_fields, whether the model or the owner wrote it."""
        fields = clean_fields(values)
        with closing(self.open_closet()) as closet:
            if action == "add":
                return add_item(closet, fields, draft.images, self.photos_dir), "added"
            if action == "update" and draft.match_id:
                match = closet.get(draft.match_id)
                edits = _user_edits(draft.fields, fields)
                item = update_item(closet, match, fields, draft.images, self.photos_dir, edits)
                return item, "updated"
        raise ItemError("choose add, update or cancel")

    # ---- signing in ----------------------------------------------------------------------

    def _login_page(self, req: Request, error: str = "", status: int = 200) -> Response:
        if status == 200 and self.signed_in(req.headers):
            return redirect("/")
        message = f'<p class="note error">{e(error)}</p>' if error else ""
        return page(
            "Sign in",
            f'{message}<form method="post" action="/login">'
            '<label for="token">Access token</label>'
            '<input id="token" name="token" type="password" autocomplete="current-password" '
            'autofocus><button class="primary">Sign in</button></form>'
            '<p class="muted">It\'s OUTFIT_SERVE_TOKEN in your .env file.</p>',
            status,
        )

    def _login(self, req: Request) -> Response:
        now = self.clock()
        with self._lock:
            self._failures = {
                ip: kept
                for ip, times in self._failures.items()
                if (kept := [t for t in times if now - t < LOCKOUT_SECONDS])
            }
            if len(self._failures.get(req.client, [])) >= MAX_LOGIN_FAILURES:
                return self._login_page(req, "Too many tries. Wait a minute.", 429)
        given = parse_form(req.body).get("token", "")
        if hmac.compare_digest(given.encode(), self.token):
            with self._lock:
                self._failures.pop(req.client, None)
            cookie = (
                f"{COOKIE}={self.session}; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; "
                "SameSite=Strict" + ("; Secure" if self.secure else "")
            )
            return redirect("/", cookie)
        with self._lock:
            self._failures.setdefault(req.client, []).append(now)
        return self._login_page(req, "That token didn't match.", 401)


class Handler(BaseHTTPRequestHandler):
    """Moves bytes between the socket and App. Logs nothing: paths and bodies can hold secrets."""

    timeout = 60

    def version_string(self) -> str:
        return "outfit"

    def log_message(self, format: str, *args) -> None:
        pass

    def setup(self) -> None:
        super().setup()  # sets the timeout, which then covers the TLS handshake too
        if isinstance(self.connection, ssl.SSLSocket):
            self.connection.do_handshake()

    def _request(self, body: bytes = b"") -> Request:
        return Request(self.command, self.path, self.headers, body, self.client_address[0])

    def _reply(self, res: Response) -> None:
        try:
            self.send_response(res.status)
            for name, value in res.headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(res.body)))
            self.end_headers()
            self.wfile.write(res.body)
        except (TimeoutError, ConnectionError):
            self.close_connection = True

    def _discard(self, length: int) -> None:
        left = length
        while left > 0:
            chunk = self.rfile.read(min(left, 64 * 1024))
            if not chunk:
                return
            left -= len(chunk)

    def do_GET(self) -> None:
        self._reply(self.server.app.handle(self._request()))  # type: ignore[attr-defined]

    def do_POST(self) -> None:
        app: App = self.server.app  # type: ignore[attr-defined]
        raw = self.headers.get("Content-Length", "").strip()
        if not (raw.isascii() and raw.isdigit()):
            self._reply(notice("Upload failed", "The request didn't say how long it was.", 411))
            return
        length = int(raw)
        try:
            if length > app.body_limit(self.path, self.headers):
                if app.signed_in(self.headers) and length <= MAX_DRAIN:
                    self._discard(length)
                self._reply(notice("Too large", "Send fewer or smaller photos.", 413))
                return
            body = self.rfile.read(length)
        except (TimeoutError, ConnectionError):
            self.close_connection = True
            return
        if len(body) == length:
            self._reply(app.handle(self._request(body)))


class _Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"  # on Windows it would let two servers share a port
    tls: ssl.SSLContext | None = None

    def get_request(self):
        conn, addr = super().get_request()
        if self.tls is not None:
            conn = wrap_connection(conn, self.tls)
        return conn, addr

    def handle_error(self, request, client_address) -> None:
        print(f"outfit serve: connection failed: {sys.exc_info()[0]}", file=sys.stderr)


def run(
    app: App,
    host: str,
    port: int,
    tls: ssl.SSLContext | None = None,
    network_category: Callable[[str], str] = windows_network_category,
    platform: str = sys.platform,
) -> None:
    """Serve until Ctrl+C, over HTTPS when given a TLS context. No secret is ever printed."""
    check_host(host)
    try:
        server = _Server((host, port), Handler)
    except (OSError, OverflowError) as err:
        raise ServeError(f"couldn't listen on {host}:{port}: {err}") from err
    server.app = app  # type: ignore[attr-defined]
    server.tls = tls
    port = server.server_port
    if tls is None:
        where = f"http://{host}:{port} on your phone (same network)"
    else:  # a certificate for a name, such as a Tailscale one, only matches that name
        where = f"https://{host}:{port} on your phone, or the name your certificate is for"
    print(f"Open {where}, and sign in with OUTFIT_SERVE_TOKEN. Ctrl+C stops it.", flush=True)
    try:  # the port is already open, so a phone that connects during the lookup just waits
        hint = public_network_hint(host, network_category, platform)
        if hint:
            print(f"outfit serve: warning: {hint}", file=sys.stderr, flush=True)
        server.serve_forever()
    finally:
        server.server_close()
