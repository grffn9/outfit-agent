"""Offline mock internet server and subprocess `sitecustomize.py` shim.

Routes all outbound HTTP/HTTPS requests from the application subprocess to a local loopback
server so Cloudflare Access JWKS, Open-Meteo forecast/archive/geocoding, Google/Microsoft OAuth
and calendar APIs, private ICS feeds, store product pages and LLM APIs run completely offline.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from .jwt_helpers import RSAKeyPair, jwks_bundle

TRIP_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


@dataclass
class RecordedRequest:
    scheme: str
    host: str
    method: str
    path: str
    headers: dict[str, str]
    body: bytes
    timestamp: float = field(default_factory=time.monotonic)


@dataclass
class ProviderCall:
    provider: str
    api_key: str
    model: str
    prompt: str
    has_images: bool
    tools: list
    raw_json: dict


@dataclass
class WeatherPreset:
    temp_low: float = 36.0
    temp_high: float = 42.0
    feels_low: float = 29.0
    feels_high: float = 34.0
    precip_chance: int = 80
    precip: float = 0.30
    snow: float = 0.0
    wind: float = 12.0
    uv: float = 2.0
    code: int = 63  # rain


@dataclass
class MockOAuthEvent:
    title: str
    hour_start: int = 10
    hour_end: int = 11
    location: str = "Conference Room B"
    recurring_weekly: bool = True


def _date_range(start_text: str, end_text: str) -> list[date]:
    start = date.fromisoformat(start_text)
    end = date.fromisoformat(end_text)
    count = max(1, min(60, (end - start).days + 1))
    return [start + timedelta(days=i) for i in range(count)]


class MockInternetServer:
    """In-process HTTP server standing in for external upstream services."""

    def __init__(self, initial_key: RSAKeyPair):
        self._lock = threading.Lock()
        self.keys: list[RSAKeyPair] = [initial_key]
        self.requests: list[RecordedRequest] = []
        self.jwks_fetches: list[float] = []
        self.forecast_requests: list[str] = []
        self.archive_requests: list[str] = []
        self.llm_calls: list[ProviderCall] = []
        self.llm_queue: list[object] = []
        self.llm_fail: bool = False
        self.weather = WeatherPreset()
        self.archive_weather = WeatherPreset(
            temp_low=28.0,
            temp_high=36.0,
            feels_low=22.0,
            feels_high=30.0,
            precip_chance=40,
            precip=0.10,
            snow=0.5,
            code=71,
        )
        self.oauth_token_ttl: float = 3600.0
        self.oauth_tokens: dict[str, tuple[float, str]] = {}
        self.oauth_refresh_tokens: set[str] = set()
        self.oauth_exchanges: int = 0
        self.oauth_refreshes: int = 0
        self.oauth_events: list[MockOAuthEvent] = [
            MockOAuthEvent(
                title="Client Presentation",
                hour_start=10,
                hour_end=11,
                location="Boardroom 4A",
                recurring_weekly=True,
            ),
            MockOAuthEvent(
                title="Evening Gym Workout",
                hour_start=17,
                hour_end=18,
                location="Rec Center",
                recurring_weekly=True,
            ),
        ]
        self.ics_feeds: dict[str, str] = {}
        self.store_pages: dict[str, tuple[int, str]] = {
            "https://www.uniqlo.com/us/en/products/merino-crew-sweater": (
                200,
                "<!doctype html><html><head>"
                "<title>Uniqlo Merino Crew Sweater | UNIQLO US</title>"
                "</head><body><h1>Merino Crew Sweater</h1></body></html>",
            ),
            "https://www.uniqlo.com/us/en/products/selvedge-slim-jeans": (
                200,
                "<!doctype html><html><head>"
                "<title>Uniqlo Selvedge Slim Jeans | UNIQLO US</title>"
                "</head><body><h1>Selvedge Slim Jeans</h1></body></html>",
            ),
            "https://www.uniqlo.com/us/en/products/discontinued-item": (
                404,
                "<!doctype html><html><head><title>404 Not Found</title></head></html>",
            ),
        }

        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args) -> None:
                return

            def do_GET(self) -> None:
                outer._dispatch(self, "GET")

            def do_POST(self) -> None:
                outer._dispatch(self, "POST")

            def do_HEAD(self) -> None:
                outer._dispatch(self, "HEAD")

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port: int = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def set_keys(self, *keys: RSAKeyPair) -> None:
        with self._lock:
            self.keys = list(keys)

    def queue_llm(self, *answers: object) -> None:
        with self._lock:
            self.llm_queue.extend(answers)

    def _send_json(self, handler: BaseHTTPRequestHandler, status: int, payload: object) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._send_raw(handler, status, body, "application/json; charset=utf-8")

    def _send_raw(
        self,
        handler: BaseHTTPRequestHandler,
        status: int,
        body: bytes,
        content_type: str = "text/plain; charset=utf-8",
    ) -> None:
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        if handler.command != "HEAD":
            handler.wfile.write(body)

    def _dispatch(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length > 0 else b""
        hdrs = {k.lower(): v for k, v in handler.headers.items()}
        scheme = hdrs.get("x-mock-scheme") or "https"
        raw_host = hdrs.get("host") or hdrs.get("x-mock-host") or "localhost"
        host = raw_host.split(":", 1)[0].lower()
        parts = urlsplit(handler.path)
        path_only = parts.path
        query = parse_qs(parts.query, keep_blank_values=True)

        with self._lock:
            self.requests.append(
                RecordedRequest(
                    scheme=scheme,
                    host=host,
                    method=method,
                    path=handler.path,
                    headers=hdrs,
                    body=body,
                )
            )

        if path_only.endswith("/cdn-cgi/access/certs"):
            with self._lock:
                self.jwks_fetches.append(time.monotonic())
                bundle = jwks_bundle(*self.keys)
            self._send_json(handler, 200, bundle)
            return

        if "zippopotam.us" in host:
            segs = [unquote(s) for s in path_only.strip("/").split("/") if s]
            code = segs[-1] if segs else "05401"
            places = {
                "05401": ("Burlington", "VT", "44.4759", "-73.2121"),
                "10001": ("New York", "NY", "40.7484", "-73.9967"),
                "90210": ("Beverly Hills", "CA", "34.0901", "-118.4065"),
                "02108": ("Boston", "MA", "42.3583", "-71.0603"),
            }
            city, state, lat, lon = places.get(code, ("Springfield", "MA", "42.1015", "-72.5898"))
            self._send_json(
                handler,
                200,
                {
                    "post code": code,
                    "country": "United States",
                    "country abbreviation": "US",
                    "places": [
                        {
                            "place name": city,
                            "state": state,
                            "state abbreviation": state,
                            "latitude": lat,
                            "longitude": lon,
                        }
                    ],
                },
            )
            return

        if "geocoding-api.open-meteo.com" in host:
            name = (query.get("name") or ["Burlington"])[0].split(",")[0].strip() or "Burlington"
            coords = {
                "burlington": ("Burlington", "Vermont", 44.4759, -73.2121),
                "boston": ("Boston", "Massachusetts", 42.3583, -71.0603),
                "paris": ("Paris", "Ile-de-France", 48.8566, 2.3522),
            }
            city, region, lat, lon = coords.get(
                name.lower(), (name, "Massachusetts", 42.1015, -72.5898)
            )
            self._send_json(
                handler,
                200,
                {
                    "results": [
                        {
                            "name": city,
                            "admin1": region,
                            "country_code": "US",
                            "country": "United States",
                            "latitude": lat,
                            "longitude": lon,
                        }
                    ]
                },
            )
            return

        if "nominatim.openstreetmap.org" in host:
            self._send_json(
                handler,
                200,
                [
                    {
                        "lat": "42.3583",
                        "lon": "-71.0603",
                        "display_name": "Boston, MA, USA",
                        "address": {"city": "Boston", "state": "Massachusetts"},
                    }
                ],
            )
            return

        if "archive-api.open-meteo.com" in host:
            with self._lock:
                self.archive_requests.append(handler.path)
                wx = self.archive_weather
            today_iso = date.today().isoformat()
            start_s = (query.get("start_date") or [today_iso])[0]
            end_s = (query.get("end_date") or [start_s])[0]
            days = _date_range(start_s, end_s)
            self._send_json(
                handler,
                200,
                {
                    "timezone": "America/New_York",
                    "daily": {
                        "time": [d.isoformat() for d in days],
                        "temperature_2m_max": [wx.temp_high] * len(days),
                        "temperature_2m_min": [wx.temp_low] * len(days),
                        "apparent_temperature_max": [wx.feels_high] * len(days),
                        "apparent_temperature_min": [wx.feels_low] * len(days),
                        "precipitation_sum": [wx.precip] * len(days),
                        "snowfall_sum": [wx.snow] * len(days),
                        "wind_speed_10m_max": [wx.wind] * len(days),
                        "weather_code": [wx.code] * len(days),
                    },
                },
            )
            return

        if "api.open-meteo.com" in host:
            with self._lock:
                self.forecast_requests.append(handler.path)
                wx = self.weather
            today_iso = date.today().isoformat()
            start_s = (query.get("start_date") or [today_iso])[0]
            end_s = (query.get("end_date") or [start_s])[0]
            days = _date_range(start_s, end_s)
            times = [f"{d.isoformat()}T{h:02d}:00" for d in days for h in range(24)]
            hours_n = len(times)
            temps = [wx.temp_low if i % 24 < 11 else wx.temp_high for i in range(hours_n)]
            feels = [wx.feels_low if i % 24 < 11 else wx.feels_high for i in range(hours_n)]
            self._send_json(
                handler,
                200,
                {
                    "timezone": "America/New_York",
                    "hourly": {
                        "time": times,
                        "temperature_2m": temps,
                        "apparent_temperature": feels,
                        "precipitation_probability": [wx.precip_chance] * hours_n,
                        "precipitation": [round(wx.precip / 12, 3)] * hours_n,
                        "snowfall": [round(wx.snow / 12, 3)] * hours_n,
                        "weather_code": [wx.code] * hours_n,
                        "wind_speed_10m": [wx.wind] * hours_n,
                        "uv_index": [wx.uv] * hours_n,
                    },
                    "daily": {
                        "time": [d.isoformat() for d in days],
                        "temperature_2m_max": [wx.temp_high] * len(days),
                        "temperature_2m_min": [wx.temp_low] * len(days),
                        "apparent_temperature_max": [wx.feels_high] * len(days),
                        "apparent_temperature_min": [wx.feels_low] * len(days),
                        "precipitation_probability_max": [wx.precip_chance] * len(days),
                        "precipitation_sum": [wx.precip] * len(days),
                        "snowfall_sum": [wx.snow] * len(days),
                        "wind_speed_10m_max": [wx.wind] * len(days),
                        "uv_index_max": [wx.uv] * len(days),
                        "weather_code": [wx.code] * len(days),
                    },
                },
            )
            return

        if (
            ("oauth2.googleapis.com" in host and "token" in path_only)
            or ("googleapis.com" in host and path_only.endswith("/token"))
            or ("login.microsoftonline.com" in host and path_only.endswith("/token"))
        ):
            form = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
            grant = (form.get("grant_type") or [""])[0]
            with self._lock:
                if grant == "authorization_code":
                    code = (form.get("code") or [""])[0]
                    if not code or code.startswith("invalid"):
                        self._send_json(handler, 400, {"error": "invalid_grant"})
                        return
                    self.oauth_exchanges += 1
                    access = f"ya29.mock-access-{self.oauth_exchanges}-{code}"
                    refresh = f"1//mock-refresh-{self.oauth_exchanges}-{code}"
                    self.oauth_tokens[access] = (time.monotonic() + self.oauth_token_ttl, code)
                    self.oauth_refresh_tokens.add(refresh)
                    self._send_json(
                        handler,
                        200,
                        {
                            "access_token": access,
                            "refresh_token": refresh,
                            "expires_in": max(1, int(self.oauth_token_ttl)),
                            "token_type": "Bearer",
                            "scope": (
                                "https://www.googleapis.com/auth/calendar.readonly Calendars.Read"
                            ),
                        },
                    )
                    return
                if grant == "refresh_token":
                    rt = (form.get("refresh_token") or [""])[0]
                    if rt not in self.oauth_refresh_tokens:
                        self._send_json(handler, 400, {"error": "invalid_grant"})
                        return
                    self.oauth_refreshes += 1
                    access = f"ya29.mock-refreshed-{self.oauth_refreshes}"
                    self.oauth_tokens[access] = (time.monotonic() + 3600.0, "refreshed")
                    self._send_json(
                        handler,
                        200,
                        {
                            "access_token": access,
                            "expires_in": 3600,
                            "token_type": "Bearer",
                        },
                    )
                    return
            self._send_json(handler, 400, {"error": "unsupported_grant_type"})
            return

        if "oauth2.googleapis.com" in host and "revoke" in path_only:
            self._send_json(handler, 200, {})
            return

        if ("googleapis.com" in host and "/calendar/v3/" in path_only) or (
            "graph.microsoft.com" in host
        ):
            auth = hdrs.get("authorization") or ""
            token = auth.removeprefix("Bearer ").removeprefix("bearer ").strip()
            with self._lock:
                entry = self.oauth_tokens.get(token)
                events_cfg = list(self.oauth_events)
            if entry is None or time.monotonic() >= entry[0]:
                self._send_json(handler, 401, {"error": {"code": 401, "message": "Token expired"}})
                return
            if path_only.endswith("/calendarList"):
                self._send_json(
                    handler,
                    200,
                    {"items": [{"id": "primary", "summary": "Primary", "primary": True}]},
                )
                return
            if path_only.endswith("/calendars") and "graph.microsoft.com" in host:
                self._send_json(
                    handler,
                    200,
                    {"value": [{"id": "primary", "name": "Calendar", "isDefaultCalendar": True}]},
                )
                return
            days = self._calendar_window_days(query)
            if "graph.microsoft.com" in host:
                value = []
                for d in days:
                    for idx, ev in enumerate(events_cfg):
                        value.append(
                            {
                                "id": f"ms-ev-{d.isoformat()}-{idx}",
                                "subject": ev.title,
                                "isAllDay": False,
                                "isCancelled": False,
                                "location": {"displayName": ev.location},
                                "start": {
                                    "dateTime": f"{d.isoformat()}T{ev.hour_start:02d}:00:00",
                                    "timeZone": "America/New_York",
                                },
                                "end": {
                                    "dateTime": f"{d.isoformat()}T{ev.hour_end:02d}:00:00",
                                    "timeZone": "America/New_York",
                                },
                                "recurrence": {"pattern": {"type": "weekly"}}
                                if ev.recurring_weekly
                                else None,
                            }
                        )
                self._send_json(handler, 200, {"value": value})
                return
            items = []
            for d in days:
                for idx, ev in enumerate(events_cfg):
                    items.append(
                        {
                            "id": f"gcal-ev-{d.isoformat()}-{idx}",
                            "status": "confirmed",
                            "summary": ev.title,
                            "location": ev.location,
                            "start": {
                                "dateTime": f"{d.isoformat()}T{ev.hour_start:02d}:00:00-05:00"
                            },
                            "end": {"dateTime": f"{d.isoformat()}T{ev.hour_end:02d}:00:00-05:00"},
                            "recurrence": ["RRULE:FREQ=WEEKLY"] if ev.recurring_weekly else [],
                        }
                    )
            self._send_json(handler, 200, {"items": items})
            return

        if path_only.endswith(".ics") or host.endswith(".example.test"):
            with self._lock:
                ics = self.ics_feeds.get(path_only) or self._default_ics()
            self._send_raw(handler, 200, ics.encode("utf-8"), "text/calendar; charset=utf-8")
            return

        if any(
            h in host
            for h in ("api.anthropic.com", "api.openai.com", "generativelanguage.googleapis.com")
        ):
            self._handle_llm(handler, method, host, path_only, query, hdrs, body)
            return

        full_url = f"{scheme}://{host}{path_only}"
        with self._lock:
            store_hit = self.store_pages.get(full_url)
        if store_hit is not None:
            status, html_doc = store_hit
            self._send_raw(handler, status, html_doc.encode("utf-8"), "text/html; charset=utf-8")
            return

        self._send_json(handler, 404, {"error": f"unmocked upstream {scheme}://{host}{path_only}"})

    def _calendar_window_days(self, query: dict[str, list[str]]) -> list[date]:
        raw_start = (
            query.get("timeMin")
            or query.get("startDateTime")
            or query.get("startdatetime")
            or [datetime.now(UTC).isoformat()]
        )[0]
        raw_end = (
            query.get("timeMax")
            or query.get("endDateTime")
            or query.get("enddatetime")
            or [(datetime.now(UTC) + timedelta(days=7)).isoformat()]
        )[0]
        try:
            d0 = date.fromisoformat(raw_start[:10])
            d1 = date.fromisoformat(raw_end[:10])
        except ValueError:
            d0 = date.today()
            d1 = d0 + timedelta(days=2)
        count = max(1, min(14, (d1 - d0).days + 1))
        return [d0 + timedelta(days=i) for i in range(count)]

    def _default_ics(self) -> str:
        anchor = (date.today() - timedelta(days=14)).strftime("%Y%m%d")
        return (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//OutfitAcceptance//EN\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:weekly-seminar@example.test\r\n"
            f"DTSTART;TZID=America/New_York:{anchor}T093000\r\n"
            f"DTEND;TZID=America/New_York:{anchor}T104500\r\n"
            "RRULE:FREQ=WEEKLY\r\n"
            "SUMMARY:Design Review Seminar\r\n"
            "LOCATION:Studio 201\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )

    def _handle_llm(
        self,
        handler: BaseHTTPRequestHandler,
        method: str,
        host: str,
        path_only: str,
        query: dict[str, list[str]],
        hdrs: dict[str, str],
        body: bytes,
    ) -> None:
        if "anthropic" in host:
            provider = "anthropic"
            auth = hdrs.get("authorization", "").removeprefix("Bearer ").strip()
            api_key = hdrs.get("x-api-key") or auth
        elif "openai" in host:
            provider = "openai"
            api_key = hdrs.get("authorization", "").removeprefix("Bearer ").strip()
        else:
            provider = "google"
            api_key = hdrs.get("x-goog-api-key") or (query.get("key") or [""])[0]

        if not api_key or api_key.startswith("invalid"):
            self._send_json(handler, 401, {"error": {"message": "Invalid API key"}})
            return

        if method == "GET" and path_only.endswith("/models"):
            self._send_json(
                handler,
                200,
                {
                    "data": [{"id": "mock-model-1"}],
                    "models": [{"name": "models/gemini-3.8-flash"}],
                },
            )
            return

        payload = json.loads(body.decode("utf-8") or "{}") if body else {}
        model = str(payload.get("model") or path_only.rsplit("/", 1)[-1].split(":")[0])
        prompt_text, has_images = _extract_prompt_and_images(payload)
        tools = list(payload.get("tools") or [])

        with self._lock:
            self.llm_calls.append(
                ProviderCall(
                    provider=provider,
                    api_key=api_key,
                    model=model,
                    prompt=prompt_text,
                    has_images=has_images,
                    tools=tools,
                    raw_json=payload,
                )
            )
            if self.llm_fail:
                self._send_json(handler, 503, {"error": {"message": "Provider unavailable"}})
                return
            queued = self.llm_queue.pop(0) if self.llm_queue else None

        if isinstance(queued, Exception):
            self._send_json(handler, 503, {"error": {"message": str(queued)}})
            return

        answer_obj = queued if queued is not None else _default_llm_answer(prompt_text)
        reply_text = answer_obj if isinstance(answer_obj, str) else json.dumps(answer_obj)

        if provider == "anthropic":
            self._send_json(
                handler,
                200,
                {
                    "id": "msg_mock_01",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": reply_text}],
                    "usage": {"input_tokens": 32, "output_tokens": 48},
                },
            )
            return

        if provider == "openai" and "/responses" in path_only:
            self._send_json(
                handler,
                200,
                {
                    "id": "resp_mock_01",
                    "object": "response",
                    "status": "completed",
                    "model": model,
                    "output_text": reply_text,
                    "output": [
                        {
                            "id": "msg_mock_01",
                            "type": "message",
                            "status": "completed",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": reply_text, "annotations": []}
                            ],
                        }
                    ],
                    "usage": {"input_tokens": 32, "output_tokens": 48, "total_tokens": 80},
                },
            )
            return

        if provider == "openai":
            self._send_json(
                handler,
                200,
                {
                    "id": "chatcmpl_mock_01",
                    "object": "chat.completion",
                    "created": 1764000000,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": reply_text},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 32, "completion_tokens": 48, "total_tokens": 80},
                },
            )
            return

        self._send_json(
            handler,
            200,
            {
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": reply_text}]},
                        "finishReason": "STOP",
                        "finish_reason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 32,
                    "candidatesTokenCount": 48,
                    "totalTokenCount": 80,
                },
            },
        )


def _extract_prompt_and_images(payload: dict) -> tuple[str, bool]:
    chunks: list[str] = []
    has_images = False

    def walk(node: object) -> None:
        nonlocal has_images
        if isinstance(node, str):
            chunks.append(node)
        elif isinstance(node, list):
            for elem in node:
                walk(elem)
        elif isinstance(node, dict):
            kind = str(node.get("type") or "")
            if (
                kind in ("image", "input_image", "image_url")
                or "inline_data" in node
                or "inlineData" in node
            ):
                has_images = True
            for key, val in node.items():
                if key in ("data", "image_url") and val:
                    has_images = True
                elif key in (
                    "text",
                    "content",
                    "input",
                    "messages",
                    "parts",
                    "system",
                    "instructions",
                ):
                    walk(val)

    walk(payload)
    return "\n".join(chunks), has_images


def _ids_by_prefix(prompt: str) -> dict[str, list[str]]:
    body = prompt.split("Reply with ONLY", 1)[0]
    grouped: dict[str, list[str]] = {}
    matches = list(re.finditer(r"(?m)^\s*-?\s*((?:TOP|LYR|OUT|BTM|DRS|SHO|ACC)-\d{3})\s*\|", body))
    if not matches:
        matches = list(re.finditer(r"\b((?:TOP|LYR|OUT|BTM|DRS|SHO|ACC)-\d{3})\b", body))
    for match in matches:
        item_id = match.group(1)
        prefix = item_id.split("-", 1)[0]
        grouped.setdefault(prefix, [])
        if item_id not in grouped[prefix]:
            grouped[prefix].append(item_id)
    return grouped


def _pick_shop_category_and_product(lower_prompt: str) -> tuple[str, str, str]:
    if "the user wants:" in lower_prompt:
        wants_line = lower_prompt.split("the user wants:", 1)[1].split("\n", 1)[0]
        if any(w in wants_line for w in ("jean", "pant", "chino", "trouser", "bottom")):
            return (
                "bottom",
                "Uniqlo Selvedge Slim Jeans",
                "https://www.uniqlo.com/us/en/products/selvedge-slim-jeans",
            )
        if any(w in wants_line for w in ("jacket", "coat", "parka", "shell", "outerwear")):
            return (
                "outerwear",
                "Uniqlo Blocktech Parka",
                "https://www.uniqlo.com/us/en/products/merino-crew-sweater",
            )
        if any(w in wants_line for w in ("shirt", "tee", "oxford", "polo", "top")):
            return (
                "top",
                "Uniqlo Oxford Shirt",
                "https://www.uniqlo.com/us/en/products/merino-crew-sweater",
            )
        if any(w in wants_line for w in ("shoe", "boot", "sneaker", "loafer")):
            return (
                "shoes",
                "Uniqlo Canvas Sneakers",
                "https://www.uniqlo.com/us/en/products/merino-crew-sweater",
            )
    return (
        "layer",
        "Uniqlo Merino Crew Sweater",
        "https://www.uniqlo.com/us/en/products/merino-crew-sweater",
    )


def _default_llm_answer(prompt: str) -> dict:
    lower = prompt.lower()
    ids = _ids_by_prefix(prompt)

    if "cataloguing one clothing item" in lower or '"tag_text"' in lower:
        return {
            "name": "Navy Patagonia Fleece",
            "category": "layer",
            "kind": "fleece pullover",
            "colors": ["navy"],
            "pattern": "solid",
            "material": "100% recycled polyester",
            "brand": "Patagonia",
            "size": "M",
            "warmth": 3,
            "formality": 2,
            "waterproof": False,
            "care": "machine wash cold",
            "notes": "",
            "tag_text": "PATAGONIA M 100% POLYESTER",
            "unsure": ["size"],
            "match_id": None,
            "match_reason": "",
        }

    if '"verdict"' in lower and ("standing next to the user" in lower or "they found:" in lower):
        pair = (ids.get("BTM") or ids.get("TOP") or [])[:1]
        return {
            "verdict": "buy",
            "reason": "Fills a practical wardrobe gap within the remaining budget.",
            "pairs_with": pair,
            "similar": [],
        }

    if '"picks"' in lower and "personal shopper" in lower:
        pair = (ids.get("BTM") or ids.get("TOP") or [])[:1]
        online = "shopping online" in lower
        cat, prod_name, prod_url = _pick_shop_category_and_product(lower)
        store_name = "Uniqlo"
        if "uniqlo" not in lower:
            m_store = re.search(r"(?m)^-\s*([^:(,\n]+)", prompt)
            if m_store:
                store_name = m_store.group(1).strip()
        return {
            "picks": [
                {
                    "name": prod_name,
                    "category": cat,
                    "store": store_name,
                    "price": 49.90,
                    "why": "Adds a versatile smart-casual piece that pairs with your closet.",
                    "pairs_with": pair,
                    "url": prod_url if online and store_name.lower() == "uniqlo" else "",
                }
            ],
            "tips": ["Check sleeve length and care label before washing."],
        }

    if '"wear_travel"' in lower or "packing the user's trip" in lower:
        top = (ids.get("TOP") or ["TOP-001"])[0]
        btm = (ids.get("BTM") or ["BTM-001"])[0]
        sho = (ids.get("SHO") or ["SHO-001"])[0]
        out = (ids.get("OUT") or [])[:1]
        trip_dates = sorted(set(TRIP_DATE_RE.findall(prompt)))
        return {
            "pack": [top, btm],
            "wear_travel": [*out, sho],
            "days": [
                {
                    "date": d,
                    "items": [top, btm, *out, sho],
                    "note": "Layered for destination weather",
                }
                for d in trip_dates
            ],
            "missing": ["formal suit: closet has no formalwear for a wedding"]
            if "wedding" in lower
            else [],
            "tips": ["Wear your bulkiest outerwear and shoes in transit."],
        }

    chosen: list[str] = []
    for prefix in ("TOP", "BTM", "LYR", "OUT", "SHO"):
        if prefix in ids:
            chosen.append(
                ids[prefix][-1] if prefix == "TOP" and len(ids[prefix]) > 1 else ids[prefix][0]
            )
    if not chosen and "DRS" in ids:
        chosen.append(ids["DRS"][0])
    return {
        "items": chosen or ["TOP-001", "BTM-001", "SHO-001"],
        "bring": [],
        "summary": "Weather-ready outfit from available closet pieces",
        "why": "Matches today's temperature, precipitation and scheduled events.",
        "tips": ["Take an umbrella for wet weather."],
    }


SHIM_SOURCE = '''"""Acceptance test `sitecustomize`: redirects external HTTP/HTTPS to loopback."""

from __future__ import annotations

import http.client
import os
import socket

_MOCK_PORT = int(os.environ.get("OUTFIT_ACCEPTANCE_MOCK_PORT") or "0")
_LOCAL = {"127.0.0.1", "localhost", "::1", "0.0.0.0", ""}


def _clean_host(host: str) -> str:
    h = (host or "").strip().lower()
    if h.startswith("[") and "]" in h:
        return h[1 : h.index("]")]
    return h.split(":", 1)[0]


if _MOCK_PORT > 0:
    _orig_http_connect = http.client.HTTPConnection.connect
    _orig_https_connect = http.client.HTTPSConnection.connect
    _orig_endheaders = http.client.HTTPConnection.endheaders
    _real_getaddrinfo = socket.getaddrinfo
    _local_names = _LOCAL | {_clean_host(socket.gethostname())}

    def _guarded_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        cleaned = _clean_host(str(host or ""))
        if cleaned in _local_names:
            return _real_getaddrinfo(host, port, family, type, proto, flags)
        raise socket.gaierror(socket.EAI_NONAME, f"Blocked live DNS lookup for {host}")

    socket.getaddrinfo = _guarded_getaddrinfo

    def _http_connect(self):
        if _clean_host(self.host) not in _local_names:
            self._mock_scheme = "http"
            self.sock = socket.create_connection(
                ("127.0.0.1", _MOCK_PORT), self.timeout, self.source_address
            )
        else:
            _orig_http_connect(self)

    def _https_connect(self):
        if _clean_host(self.host) not in _local_names:
            self._mock_scheme = "https"
            self.sock = socket.create_connection(
                ("127.0.0.1", _MOCK_PORT), self.timeout, self.source_address
            )
        else:
            _orig_https_connect(self)

    def _endheaders(self, message_body=None, *, encode_chunked=False):
        if _clean_host(self.host) not in _local_names:
            scheme = getattr(self, "_mock_scheme", None) or (
                "https" if isinstance(self, http.client.HTTPSConnection) else "http"
            )
            default_p = 443 if scheme == "https" else 80
            self.putheader("X-Mock-Scheme", scheme)
            self.putheader("X-Mock-Host", f"{self.host}:{self.port or default_p}")
        _orig_endheaders(self, message_body, encode_chunked=encode_chunked)

    http.client.HTTPConnection.connect = _http_connect
    http.client.HTTPSConnection.connect = _https_connect
    http.client.HTTPConnection.endheaders = _endheaders

    try:
        import urllib3.connection as _u3c

        _orig_u3_http_connect = _u3c.HTTPConnection.connect
        _orig_u3_https_connect = _u3c.HTTPSConnection.connect

        def _u3_http_connect(self):
            if _clean_host(self.host) not in _local_names:
                self._mock_scheme = "http"
                self.sock = socket.create_connection(("127.0.0.1", _MOCK_PORT), self.timeout)
                self._has_connected_to_proxy = False
            else:
                _orig_u3_http_connect(self)

        def _u3_https_connect(self):
            if _clean_host(self.host) not in _local_names:
                self._mock_scheme = "https"
                self.sock = socket.create_connection(("127.0.0.1", _MOCK_PORT), self.timeout)
                self._has_connected_to_proxy = False
            else:
                _orig_u3_https_connect(self)

        _u3c.HTTPConnection.connect = _u3_http_connect
        _u3c.HTTPSConnection.connect = _u3_https_connect
    except Exception:
        pass

    try:
        import httpx as _httpx

        _orig_sync = _httpx.HTTPTransport.handle_request
        _orig_async = _httpx.AsyncHTTPTransport.handle_async_request

        def _sync_handle(self, request):
            host = _clean_host(request.url.host)
            if host not in _local_names:
                body = request.read()
                hdrs = dict(request.headers)
                hdrs["host"] = request.url.host
                hdrs["x-mock-scheme"] = request.url.scheme
                hdrs["x-mock-host"] = f"{request.url.host}:{request.url.port or 443}"
                rewritten = _httpx.Request(
                    method=request.method,
                    url=request.url.copy_with(scheme="http", host="127.0.0.1", port=_MOCK_PORT),
                    headers=hdrs,
                    content=body,
                )
                with _httpx.HTTPTransport() as loop_transport:
                    return _orig_sync(loop_transport, rewritten)
            return _orig_sync(self, request)

        async def _async_handle(self, request):
            host = _clean_host(request.url.host)
            if host not in _local_names:
                body = await request.aread()
                hdrs = dict(request.headers)
                hdrs["host"] = request.url.host
                hdrs["x-mock-scheme"] = request.url.scheme
                hdrs["x-mock-host"] = f"{request.url.host}:{request.url.port or 443}"
                rewritten = _httpx.Request(
                    method=request.method,
                    url=request.url.copy_with(scheme="http", host="127.0.0.1", port=_MOCK_PORT),
                    headers=hdrs,
                    content=body,
                )
                async with _httpx.AsyncHTTPTransport() as loop_transport:
                    return await _orig_async(loop_transport, rewritten)
            return await _orig_async(self, request)

        _httpx.HTTPTransport.handle_request = _sync_handle
        _httpx.AsyncHTTPTransport.handle_async_request = _async_handle
    except Exception:
        pass
'''


def write_sitecustomize(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "sitecustomize.py"
    target.write_text(SHIM_SOURCE, encoding="utf-8")
    return folder
