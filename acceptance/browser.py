"""Browser-like HTTP and HTML session for end-to-end user-visible acceptance tests.

Interacts with the running application strictly over HTTP using visible links, form labels,
inputs, selects, buttons, cookies and the `Cf-Access-Jwt-Assertion` header—never importing
internal web application modules.
"""

from __future__ import annotations

import http.client
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser


@dataclass
class Link:
    href: str
    text: str
    aria_label: str = ""


@dataclass
class SelectOption:
    value: str
    text: str
    selected: bool = False


@dataclass
class FormControl:
    tag: str  # input | select | textarea
    type: str
    name: str
    value: str = ""
    id: str = ""
    label: str = ""
    placeholder: str = ""
    aria_label: str = ""
    checked: bool = False
    multiple: bool = False
    options: list[SelectOption] = field(default_factory=list)


@dataclass
class FormButton:
    text: str
    name: str = ""
    value: str = ""
    type: str = "submit"


@dataclass
class ParsedForm:
    method: str
    action: str
    enctype: str
    controls: list[FormControl] = field(default_factory=list)
    buttons: list[FormButton] = field(default_factory=list)
    text: str = ""

    def find_control(self, candidates: str | Sequence[str]) -> FormControl | None:
        names = [candidates] if isinstance(candidates, str) else list(candidates)
        lowered = [n.lower() for n in names]
        non_hidden = [c for c in self.controls if c.type != "hidden" and c.name]
        # 1. Exact name or id
        for needle in lowered:
            for ctrl in non_hidden:
                if ctrl.name.lower() == needle or ctrl.id.lower() == needle:
                    return ctrl
        # 2. Substring in name or id
        for needle in lowered:
            for ctrl in non_hidden:
                if needle in ctrl.name.lower() or (ctrl.id and needle in ctrl.id.lower()):
                    return ctrl
        # 3. Substring in label, aria-label or placeholder
        for needle in lowered:
            for ctrl in non_hidden:
                hay = f"{ctrl.label} {ctrl.aria_label} {ctrl.placeholder}".lower()
                if needle in hay:
                    return ctrl
        return None


@dataclass
class ParsedPage:
    url: str
    status: int
    raw_html: str
    title: str
    text: str
    links: list[Link]
    forms: list[ParsedForm]
    images: list[str]
    assets: list[str]
    meta_refresh: str | None = None
    csrf_meta: str | None = None

    def find_link(self, *keywords: str) -> Link | None:
        needles = [k.lower() for k in keywords]
        for needle in needles:
            for link in self.links:
                hay = f"{link.text} {link.aria_label}".strip().lower()
                if hay == needle:
                    return link
        for needle in needles:
            for link in self.links:
                hay = f"{link.text} {link.aria_label} {link.href}".lower()
                if needle in hay:
                    return link
        return None

    def find_form(
        self,
        *,
        submit_text: str | Sequence[str] | None = None,
        action_hint: str | Sequence[str] | None = None,
        has_fields: Sequence[str | Sequence[str]] = (),
        has_file: bool | None = None,
    ) -> ParsedForm | None:
        submit_terms = (
            [submit_text.lower()]
            if isinstance(submit_text, str)
            else [s.lower() for s in (submit_text or ())]
        )
        action_terms = (
            [action_hint.lower()]
            if isinstance(action_hint, str)
            else [a.lower() for a in (action_hint or ())]
        )
        best: tuple[int, ParsedForm] | None = None
        for form in self.forms:
            if has_file is True and not any(c.type == "file" for c in form.controls):
                continue
            if has_file is False and any(c.type == "file" for c in form.controls):
                continue
            matched_all = True
            score = 0
            for group in has_fields:
                if form.find_control(group) is None:
                    matched_all = False
                    break
                score += 4
            if not matched_all:
                continue
            if action_terms:
                if any(term in form.action.lower() for term in action_terms):
                    score += 6
                elif submit_terms or has_fields:
                    score -= 1
                else:
                    continue
            if submit_terms:
                btn_texts = " ".join(f"{b.text} {b.value} {b.name}" for b in form.buttons).lower()
                if any(term in btn_texts or term in form.text.lower() for term in submit_terms):
                    score += 6
                elif not has_fields and not action_terms:
                    continue
            if best is None or score > best[0]:
                best = (score, form)
        return best[1] if best is not None else None


class _DOMParser(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title_parts: list[str] = []
        self.in_title = False
        self.skip_depth = 0
        self.text_parts: list[str] = []
        self.links: list[Link] = []
        self._cur_link_href: str | None = None
        self._cur_link_aria: str = ""
        self._cur_link_text: list[str] = []
        self.images: list[str] = []
        self.assets: list[str] = []
        self.meta_refresh: str | None = None
        self.csrf_meta: str | None = None

        self.forms: list[ParsedForm] = []
        self._cur_form: ParsedForm | None = None
        self._cur_form_text: list[str] = []
        self._labels_by_for: dict[str, str] = {}
        self._in_label = False
        self._cur_label_for: str = ""
        self._cur_label_text: list[str] = []
        self._cur_label_controls: list[FormControl] = []

        self._cur_select: FormControl | None = None
        self._cur_option: SelectOption | None = None
        self._cur_option_text: list[str] = []

        self._cur_textarea: FormControl | None = None
        self._cur_textarea_text: list[str] = []

        self._cur_button: FormButton | None = None
        self._cur_button_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr = {k.lower(): (v if v is not None else "") for k, v in attrs}

        if tag in ("script", "style"):
            self.skip_depth += 1
            if tag == "script" and attr.get("src"):
                self.assets.append(urllib.parse.urljoin(self.base_url, attr["src"]))
            return

        if tag == "title":
            self.in_title = True
            return

        if tag == "meta":
            equiv = attr.get("http-equiv", "").lower()
            name = attr.get("name", "").lower()
            content = attr.get("content", "")
            if equiv == "refresh" and content:
                self.meta_refresh = content
            if "csrf" in name and content:
                self.csrf_meta = content
            return

        if tag == "link":
            rel = attr.get("rel", "").lower()
            href = attr.get("href", "")
            if href and ("stylesheet" in rel or "icon" in rel):
                self.assets.append(urllib.parse.urljoin(self.base_url, href))
            return

        if tag == "img":
            src = attr.get("src", "")
            if src:
                self.images.append(urllib.parse.urljoin(self.base_url, src))
            return

        if tag == "a" and "href" in attr:
            self._cur_link_href = urllib.parse.urljoin(self.base_url, attr["href"])
            self._cur_link_aria = attr.get("aria-label", "") or attr.get("title", "")
            self._cur_link_text = []
            return

        if tag == "form":
            method = (attr.get("method") or "GET").upper()
            action = urllib.parse.urljoin(self.base_url, attr.get("action") or self.base_url)
            enctype = (attr.get("enctype") or "application/x-www-form-urlencoded").lower()
            self._cur_form = ParsedForm(method=method, action=action, enctype=enctype)
            self._cur_form_text = []
            self.forms.append(self._cur_form)
            return

        if tag == "label":
            self._in_label = True
            self._cur_label_for = attr.get("for", "")
            self._cur_label_text = []
            self._cur_label_controls = []
            return

        if tag == "input" and self._cur_form is not None:
            itype = (attr.get("type") or "text").lower()
            if itype in ("submit", "button"):
                self._cur_form.buttons.append(
                    FormButton(
                        text=attr.get("value", ""),
                        name=attr.get("name", ""),
                        value=attr.get("value", ""),
                        type=itype,
                    )
                )
            else:
                ctrl = FormControl(
                    tag="input",
                    type=itype,
                    name=attr.get("name", ""),
                    value=attr.get("value", ""),
                    id=attr.get("id", ""),
                    placeholder=attr.get("placeholder", ""),
                    aria_label=attr.get("aria-label", ""),
                    checked="checked" in attr,
                    multiple="multiple" in attr,
                )
                self._cur_form.controls.append(ctrl)
                if self._in_label:
                    self._cur_label_controls.append(ctrl)
            return

        if tag == "select" and self._cur_form is not None:
            ctrl = FormControl(
                tag="select",
                type="select",
                name=attr.get("name", ""),
                id=attr.get("id", ""),
                aria_label=attr.get("aria-label", ""),
                multiple="multiple" in attr,
            )
            self._cur_form.controls.append(ctrl)
            self._cur_select = ctrl
            if self._in_label:
                self._cur_label_controls.append(ctrl)
            return

        if tag == "option" and self._cur_select is not None:
            self._cur_option = SelectOption(
                value=attr.get("value", ""),
                text="",
                selected="selected" in attr,
            )
            self._cur_option_text = []
            return

        if tag == "textarea" and self._cur_form is not None:
            ctrl = FormControl(
                tag="textarea",
                type="textarea",
                name=attr.get("name", ""),
                id=attr.get("id", ""),
                placeholder=attr.get("placeholder", ""),
                aria_label=attr.get("aria-label", ""),
            )
            self._cur_form.controls.append(ctrl)
            self._cur_textarea = ctrl
            self._cur_textarea_text = []
            if self._in_label:
                self._cur_label_controls.append(ctrl)
            return

        if tag == "button" and self._cur_form is not None:
            self._cur_button = FormButton(
                text="",
                name=attr.get("name", ""),
                value=attr.get("value", ""),
                type=(attr.get("type") or "submit").lower(),
            )
            self._cur_button_text = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style") and self.skip_depth > 0:
            self.skip_depth -= 1
            return
        if tag == "title":
            self.in_title = False
            return
        if tag == "a" and self._cur_link_href is not None:
            self.links.append(
                Link(
                    href=self._cur_link_href,
                    text=" ".join("".join(self._cur_link_text).split()),
                    aria_label=self._cur_link_aria,
                )
            )
            self._cur_link_href = None
            return
        if tag == "label" and self._in_label:
            label_str = " ".join("".join(self._cur_label_text).split())
            if self._cur_label_for:
                self._labels_by_for[self._cur_label_for] = label_str
            for ctrl in self._cur_label_controls:
                if not ctrl.label:
                    ctrl.label = label_str
            self._in_label = False
            return
        if tag == "option" and self._cur_select is not None and self._cur_option is not None:
            txt = " ".join("".join(self._cur_option_text).split())
            self._cur_option.text = txt
            if not self._cur_option.value and txt:
                self._cur_option.value = txt
            self._cur_select.options.append(self._cur_option)
            self._cur_option = None
            return
        if tag == "select" and self._cur_select is not None:
            chosen = next((o for o in self._cur_select.options if o.selected), None)
            if chosen is None and self._cur_select.options:
                chosen = self._cur_select.options[0]
            if chosen is not None:
                self._cur_select.value = chosen.value
            self._cur_select = None
            return
        if tag == "textarea" and self._cur_textarea is not None:
            self._cur_textarea.value = "".join(self._cur_textarea_text)
            self._cur_textarea = None
            return
        if tag == "button" and self._cur_button is not None and self._cur_form is not None:
            self._cur_button.text = " ".join("".join(self._cur_button_text).split())
            self._cur_form.buttons.append(self._cur_button)
            self._cur_button = None
            return
        if tag == "form" and self._cur_form is not None:
            self._cur_form.text = " ".join("".join(self._cur_form_text).split())
            self._cur_form = None

    def handle_data(self, data: str) -> None:
        if self.skip_depth > 0:
            return
        if self.in_title:
            self.title_parts.append(data)
            return
        self.text_parts.append(data)
        if self._cur_link_href is not None:
            self._cur_link_text.append(data)
        if self._in_label:
            self._cur_label_text.append(data)
        if self._cur_option is not None:
            self._cur_option_text.append(data)
        if self._cur_textarea is not None:
            self._cur_textarea_text.append(data)
        if self._cur_button is not None:
            self._cur_button_text.append(data)
        if self._cur_form is not None:
            self._cur_form_text.append(data)

    def finalize(self, status: int, raw_html: str) -> ParsedPage:
        for form in self.forms:
            for ctrl in form.controls:
                if ctrl.id and not ctrl.label and ctrl.id in self._labels_by_for:
                    ctrl.label = self._labels_by_for[ctrl.id]
        return ParsedPage(
            url=self.base_url,
            status=status,
            raw_html=raw_html,
            title=" ".join("".join(self.title_parts).split()),
            text=" ".join("".join(self.text_parts).split()),
            links=self.links,
            forms=self.forms,
            images=self.images,
            assets=self.assets,
            meta_refresh=self.meta_refresh,
            csrf_meta=self.csrf_meta,
        )


def parse_html(url: str, status: int, body: bytes) -> ParsedPage:
    raw = body.decode("utf-8", errors="replace")
    parser = _DOMParser(url)
    parser.feed(raw)
    return parser.finalize(status, raw)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirectHandler)


@dataclass
class HttpResponse:
    status: int
    url: str
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> str | None:
        target = name.lower()
        for k, v in self.headers:
            if k.lower() == target:
                return v
        return None

    @property
    def location(self) -> str | None:
        return self.header("Location")

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def page(self) -> ParsedPage:
        return parse_html(self.url, self.status, self.body)


def encode_multipart(
    fields: Sequence[tuple[str, str]],
    files: Sequence[tuple[str, str, bytes, str]],
) -> tuple[str, bytes]:
    boundary = "----AcceptanceFormBoundary9a8b7c6d5e"
    out = bytearray()
    for name, value in fields:
        out += f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        out += value.encode("utf-8") + b"\r\n"
    for field_name, filename, content, mime in files:
        out += (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field_name}"; '
            f'filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n'
        ).encode()
        out += content + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return f"multipart/form-data; boundary={boundary}", bytes(out)


class BrowserSession:
    """Stateful HTTP client with cookies, Access JWT header and HTML form/link helpers."""

    def __init__(self, base_url: str, access_jwt: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.access_jwt = access_jwt
        self.cookies: dict[str, str] = {}
        self.last_url: str = f"{self.base_url}/"
        self.last_page: ParsedPage | None = None

    def _is_app_url(self, url: str) -> bool:
        parts = urllib.parse.urlsplit(url)
        base_parts = urllib.parse.urlsplit(self.base_url)
        if parts.path.startswith("/cdn-cgi/access/logout"):
            return False
        return (parts.scheme, parts.netloc) == (base_parts.scheme, base_parts.netloc)

    def request(
        self,
        method: str,
        path_or_url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        follow_redirects: bool = True,
        include_auth: bool = True,
        include_origin: bool = True,
        wait_ready: bool = True,
    ) -> HttpResponse:
        url = urllib.parse.urljoin(f"{self.base_url}/", path_or_url)
        current_method = method.upper()
        current_body = body

        for _ in range(10):
            hdrs: dict[str, str] = {}
            if include_auth and self.access_jwt:
                hdrs["Cf-Access-Jwt-Assertion"] = self.access_jwt
            if self.cookies:
                hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
            if include_origin and current_method in ("POST", "PUT", "PATCH", "DELETE"):
                hdrs.setdefault("Origin", self.base_url)
                hdrs.setdefault("Referer", self.last_url)
            if headers:
                hdrs.update(headers)

            req = urllib.request.Request(
                url, data=current_body, headers=hdrs, method=current_method
            )
            try:
                with _OPENER.open(req, timeout=15) as resp:
                    status = resp.status
                    raw_headers = list(resp.headers.items())
                    resp_body = resp.read()
            except urllib.error.HTTPError as err:
                status = err.code
                raw_headers = list(err.headers.items()) if err.headers else []
                resp_body = err.read() if err.fp else b""
                err.close()
            except http.client.HTTPException as err:
                raise AssertionError(f"HTTP error talking to {url}: {err}") from err

            for k, v in raw_headers:
                if k.lower() == "set-cookie":
                    pair = v.split(";", 1)[0].strip()
                    if "=" in pair:
                        ck_name, _, ck_val = pair.partition("=")
                        if ck_val == "" or "max-age=0" in v.lower():
                            self.cookies.pop(ck_name.strip(), None)
                        else:
                            self.cookies[ck_name.strip()] = ck_val.strip()

            res = HttpResponse(status=status, url=url, headers=raw_headers, body=resp_body)
            if follow_redirects and status in (301, 302, 303, 307, 308) and res.location:
                next_url = urllib.parse.urljoin(url, res.location)
                if not self._is_app_url(next_url):
                    return res
                url = next_url
                if status in (301, 302, 303):
                    current_method = "GET"
                    current_body = None
                continue

            if "html" in (
                res.header("Content-Type") or ""
            ).lower() or resp_body.lstrip().startswith((b"<!", b"<html", b"<HTML")):
                page = res.page()
                if wait_ready and page.meta_refresh:
                    res, page = self._poll_refresh(res, page)
                self.last_url = res.url
                self.last_page = page
            return res

        raise AssertionError(f"Too many redirects starting at {path_or_url}")

    def _poll_refresh(
        self, res: HttpResponse, page: ParsedPage, timeout: float = 10.0
    ) -> tuple[HttpResponse, ParsedPage]:
        deadline = time.monotonic() + timeout
        while page.meta_refresh and time.monotonic() < deadline:
            target = res.url
            if "url=" in page.meta_refresh.lower():
                after = page.meta_refresh.split(";", 1)[-1]
                _, _, raw_u = after.partition("=")
                target = urllib.parse.urljoin(res.url, raw_u.strip(" '\"\t"))
            time.sleep(0.15)
            res = self.request("GET", target, wait_ready=False)
            page = res.page()
        return res, page

    def get(self, path_or_url: str = "/", **kwargs) -> HttpResponse:
        return self.request("GET", path_or_url, **kwargs)

    def open_section(
        self,
        *keywords: str,
        fallback_paths: Iterable[str] = (),
        via_settings: bool = False,
    ) -> ParsedPage:
        home = self.get("/").page()
        link = home.find_link(*keywords)
        if link is not None:
            return self.get(link.href).page()
        if via_settings:
            settings_link = home.find_link("settings", "preferences", "account")
            if settings_link is not None:
                spage = self.get(settings_link.href).page()
                sub = spage.find_link(*keywords)
                if sub is not None:
                    return self.get(sub.href).page()
                return spage
        for path in fallback_paths:
            res = self.get(path)
            if res.status == 200:
                return res.page()
        return home

    def submit_form(
        self,
        form: ParsedForm,
        values: dict[str | tuple[str, ...], object] | None = None,
        *,
        files: Sequence[tuple[str | tuple[str, ...], str, bytes, str]] = (),
        button: str | Sequence[str] | None = None,
        follow_redirects: bool = True,
        extra_headers: dict[str, str] | None = None,
        omit_csrf: bool = False,
    ) -> HttpResponse:
        values = values or {}
        assigned: dict[int, object] = {}
        extra_pairs: list[tuple[str, str]] = []

        for key_spec, val in values.items():
            ctrl = form.find_control(key_spec)
            if ctrl is not None:
                assigned[id(ctrl)] = val
            else:
                raw_name = key_spec if isinstance(key_spec, str) else key_spec[0]
                if val is not None and val is not False:
                    extra_pairs.append((raw_name, str(val)))

        pairs: list[tuple[str, str]] = []
        for ctrl in form.controls:
            if not ctrl.name or ctrl.type == "file":
                continue
            if omit_csrf and "csrf" in ctrl.name.lower():
                continue
            if id(ctrl) in assigned:
                given = assigned[id(ctrl)]
                if ctrl.type == "checkbox":
                    if given:
                        pairs.append((ctrl.name, ctrl.value or "on"))
                elif ctrl.tag == "select":
                    chosen = _match_select_value(ctrl, given)
                    if isinstance(chosen, list):
                        for item in chosen:
                            pairs.append((ctrl.name, item))
                    else:
                        pairs.append((ctrl.name, chosen))
                elif isinstance(given, list | tuple):
                    for item in given:
                        pairs.append((ctrl.name, str(item)))
                elif given is not None:
                    pairs.append((ctrl.name, str(given)))
            else:
                if ctrl.type == "checkbox":
                    if ctrl.checked:
                        pairs.append((ctrl.name, ctrl.value or "on"))
                elif ctrl.type == "radio":
                    if ctrl.checked:
                        pairs.append((ctrl.name, ctrl.value))
                else:
                    pairs.append((ctrl.name, ctrl.value))

        pairs.extend(extra_pairs)

        chosen_btn = _pick_button(form, button)
        if chosen_btn is not None and chosen_btn.name:
            pairs.append((chosen_btn.name, chosen_btn.value))

        hdrs: dict[str, str] = {}
        if not omit_csrf and self.last_page and self.last_page.csrf_meta:
            hdrs["X-CSRF-Token"] = self.last_page.csrf_meta
        if extra_headers:
            hdrs.update(extra_headers)

        resolved_files: list[tuple[str, str, bytes, str]] = []
        for field_spec, fname, content, mime in files:
            fctrl = form.find_control(field_spec)
            fname_key = (
                fctrl.name
                if fctrl is not None and fctrl.name
                else (field_spec if isinstance(field_spec, str) else field_spec[0])
            )
            resolved_files.append((fname_key, fname, content, mime))

        method = form.method.upper()
        if method == "GET":
            sep = "&" if "?" in form.action else "?"
            url = f"{form.action}{sep}{urllib.parse.urlencode(pairs)}" if pairs else form.action
            return self.request("GET", url, headers=hdrs, follow_redirects=follow_redirects)

        if resolved_files or "multipart/form-data" in form.enctype:
            ctype, body = encode_multipart(pairs, resolved_files)
            hdrs["Content-Type"] = ctype
        else:
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
            body = urllib.parse.urlencode(pairs).encode("utf-8")

        return self.request(
            method,
            form.action,
            body=body,
            headers=hdrs,
            follow_redirects=follow_redirects,
        )


def _match_select_value(ctrl: FormControl, given: object) -> str | list[str]:
    if isinstance(given, list | tuple):
        return [str(_match_select_value(ctrl, g)) for g in given]
    text = str(given)
    lower = text.lower()
    for opt in ctrl.options:
        if opt.value.lower() == lower or opt.text.lower() == lower:
            return opt.value
    for opt in ctrl.options:
        if lower in opt.value.lower() or lower in opt.text.lower():
            return opt.value
    return text


def _pick_button(form: ParsedForm, button: str | Sequence[str] | None) -> FormButton | None:
    if not form.buttons:
        return None
    if button is None:
        return next((b for b in form.buttons if b.type == "submit"), form.buttons[0])
    terms = [button.lower()] if isinstance(button, str) else [b.lower() for b in button]
    for term in terms:
        for btn in form.buttons:
            hay = f"{btn.text} {btn.value} {btn.name}".lower()
            if term in hay:
                return btn
    return form.buttons[0]
