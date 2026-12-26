"""Web AI provider catalog, model choices, and isolated key checks via `../model-backends`.

When the sibling `../model-backends` checkout and `node` are available, provider definitions
and model examples are loaded directly from `../model-backends`. In environments without the
sibling checkout (such as CI or isolated worktrees), built-in provider metadata is used.

HTTP key verification runs through Python's `urllib` with `http.TLS` (or an injected fake
`http_get`) and never reads host LLM environment variables or invokes host CLI tools. The one
host AI a user can reach is the gateway in `shared_backend`, for people its owner picked.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from . import http
from .config import PACKAGE_ROOT, project_root
from .llm import API_TIMEOUT, ApiBackend, Chain, LLMError, encode_images
from .secrets_box import redact_text

log = logging.getLogger("outfit_agent.web_ai")

ANTHROPIC_VERSION = "2023-06-01"
MODEL_BACKENDS_USER_AGENT = "model-backends"
# Node's cold start on a busy Windows machine (or CI runner) can pass 5 seconds.
CATALOG_TIMEOUT = 30
CHECK_TIMEOUT = 10

_MEDIA_ONLY_RE = re.compile(
    r"(embed|whisper|tts|transcribe|dall-e|moderation|rerank|speech|audio|realtime|"
    r"guard|imagen|veo|lyria|davinci|babbage|aqa|computer-use)",
    re.IGNORECASE,
)
_IMAGE_ONLY_RE = re.compile(r"image", re.IGNORECASE)

HttpGetFn = Callable[[str, dict[str, str], int], tuple[int, bytes]]

PROVIDER_ALIASES = {
    "google": "gemini",
    "claude-api": "anthropic",
}


@dataclass(frozen=True)
class ProviderSpec:
    """A key-based LLM provider supported by `../model-backends`."""

    id: str
    label: str
    env: str
    pattern: re.Pattern[str]
    key_url: str
    check_url: str
    models_url: str
    auth: str  # "x-api-key" | "x-goog-api-key" | "bearer"
    refused: tuple[int, ...]
    placeholder: str
    methods: tuple[str, ...]
    note: str
    default_model: str
    suggested_models: tuple[str, ...] = ()


BUILTIN_PROVIDERS: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        id="anthropic",
        label="Anthropic",
        env="ANTHROPIC_API_KEY",
        pattern=re.compile(r"^sk-ant-(?!oat)[A-Za-z0-9_-]{20,500}$"),
        key_url="https://console.anthropic.com/settings/keys",
        check_url="https://api.anthropic.com/v1/models?limit=1",
        models_url="https://api.anthropic.com/v1/models?limit=1000",
        auth="x-api-key",
        refused=(401, 403),
        placeholder="sk-ant-…",
        methods=("key",),
        note=(
            "Claude models, billed per token. For a Claude Pro or Max plan, sign in to Claude "
            "instead."
        ),
        default_model="claude-sonnet-5-5",
        suggested_models=("claude-sonnet-5-5", "claude-opus-5-5", "claude-sonnet-4-5"),
    ),
    ProviderSpec(
        id="openrouter",
        label="OpenRouter",
        env="OPENROUTER_API_KEY",
        pattern=re.compile(r"^sk-or-[A-Za-z0-9_-]{20,500}$"),
        key_url="https://openrouter.ai/settings/keys",
        check_url="https://openrouter.ai/api/v1/key",
        models_url="https://openrouter.ai/api/v1/models",
        auth="bearer",
        refused=(401, 403),
        placeholder="sk-or-…",
        methods=("oauth", "key"),
        note="One account for Claude, GPT, Gemini and more, billed to your OpenRouter credit.",
        default_model="anthropic/claude-sonnet-5.5",
        suggested_models=(
            "anthropic/claude-sonnet-5.5",
            "anthropic/claude-haiku-5.5",
            "google/gemini-3.8-flash",
        ),
    ),
    ProviderSpec(
        id="copilot",
        label="GitHub Copilot",
        env="COPILOT_GITHUB_TOKEN",
        pattern=re.compile(r"^(?:gho_|ghu_|github_pat_)[A-Za-z0-9_]{20,300}$"),
        key_url="https://github.com/settings/personal-access-tokens/new",
        check_url="https://api.github.com/user",
        models_url="",
        auth="bearer",
        refused=(401, 403),
        placeholder="github_pat_…",
        methods=("device", "key"),
        note=(
            "Your Copilot plan, through GitHub's Copilot CLI. Or paste a fine-grained token with "
            "the Copilot Requests permission."
        ),
        default_model="gpt-6-luna",
        suggested_models=("gpt-6-luna", "gpt-6.1-sol"),
    ),
    ProviderSpec(
        id="openai",
        label="OpenAI",
        env="OPENAI_API_KEY",
        pattern=re.compile(r"^sk-(?!ant-|or-)[A-Za-z0-9_-]{20,500}$"),
        key_url="https://platform.openai.com/api-keys",
        check_url="https://api.openai.com/v1/models",
        models_url="https://api.openai.com/v1/models",
        auth="bearer",
        refused=(401, 403),
        placeholder="sk-…",
        methods=("key",),
        note="GPT models, billed per token.",
        default_model="gpt-6.2-sol",
        suggested_models=("gpt-6.2-sol", "gpt-5-mini"),
    ),
    ProviderSpec(
        id="gemini",
        label="Google Gemini",
        env="GEMINI_API_KEY",
        pattern=re.compile(r"^AIza[A-Za-z0-9_-]{30,100}$"),
        key_url="https://aistudio.google.com/apikey",
        check_url="https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
        models_url="https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000",
        auth="x-goog-api-key",
        refused=(400, 401, 403),
        placeholder="AIza…",
        methods=("key",),
        note="Gemini models. On the free tier Google may use what is sent to improve its products.",
        default_model="gemini-3.8-flash",
        suggested_models=("gemini-3.8-flash", "gemini-2.5-flash"),
    ),
)

_BUILTIN_BY_ID = {p.id: p for p in BUILTIN_PROVIDERS}


class ProviderCatalog:
    """Ordered collection of key-based providers from `../model-backends`."""

    def __init__(self, providers: Sequence[ProviderSpec], source: str = "builtin"):
        self.providers: tuple[ProviderSpec, ...] = tuple(providers)
        self.source = source
        self._by_id = {p.id: p for p in self.providers}

    def normalize(self, provider_id: str) -> str:
        raw = (provider_id or "").strip().lower()
        canonical = PROVIDER_ALIASES.get(raw, raw)
        if canonical not in self._by_id:
            known = ", ".join(self._by_id)
            raise ValueError(f"Unknown provider '{provider_id}' (choose from {known})")
        return canonical

    def get(self, provider_id: str) -> ProviderSpec:
        return self._by_id[self.normalize(provider_id)]

    def all_suggested_models(self) -> list[str]:
        seen: dict[str, None] = {}
        for p in self.providers:
            for model in p.suggested_models:
                seen.setdefault(model, None)
        return list(seen)


def find_model_backends(root: Path | None = None) -> Path | None:
    """Locate the sibling `../model-backends` checkout if present."""
    override = (os.environ.get("OUTFIT_MODEL_BACKENDS") or "").strip()
    candidates = []
    if override:
        candidates.append(Path(override).expanduser())
    base = root or project_root()
    candidates.append(base.parent / "model-backends")
    candidates.append(PACKAGE_ROOT.parent / "model-backends")
    for cand in candidates:
        if (cand / "src" / "catalog.ts").is_file() or (cand / "dist" / "catalog.js").is_file():
            return cand
    return None


def _clean_node_env() -> dict[str, str]:
    """Minimal environment for reading metadata from `../model-backends`, with no secrets."""
    keep = ("PATH", "Path", "PATHEXT", "SYSTEMROOT", "SystemRoot", "COMSPEC", "HOME", "TMP", "TEMP")
    return {k: v for k in keep if (v := os.environ.get(k)) is not None}


_NODE_CATALOG_SCRIPT = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

const dir = process.argv[1];
const candidates = [path.join(dir, "src", "catalog.ts"), path.join(dir, "dist", "catalog.js")];
let mod = null;
for (const c of candidates) {
  try {
    mod = await import(pathToFileURL(c).href);
    break;
  } catch {}
}
if (!mod || !Array.isArray(mod.PROVIDER_CATALOG)) {
  process.exit(1);
}
const out = mod.PROVIDER_CATALOG
  .filter((p) => Array.isArray(p.methods) && p.methods.includes("key"))
  .map((p) => ({
    id: p.id,
    label: p.label,
    env: p.env,
    pattern: p.pattern instanceof RegExp ? p.pattern.source : String(p.pattern),
    key_url: p.keyUrl,
    check_url: p.checkUrl,
    models_url: p.modelsUrl,
    default_model: p.defaultModel,
    suggested_models: p.suggestedModels,
    auth: p.auth,
    refused: p.refused,
    placeholder: p.placeholder,
    methods: p.methods,
    note: p.note,
  }));
console.log(JSON.stringify(out));
"""


def _js_regex_to_python(source: str) -> re.Pattern[str]:
    try:
        return re.compile(source)
    except re.error:
        return re.compile(r".+")


def _example_models(target: Path, providers: list[dict]) -> dict[str, list[str]]:
    """Read key-backed examples, including YAML merges, without expanding host variables."""
    path = target / "examples" / "connections.yaml"
    models: dict[str, list[str]] = {p["id"]: [] for p in providers}
    if path.is_file():
        by_env = {p["env"]: p["id"] for p in providers if p.get("env")}
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("connections.yaml root must be a mapping")
        backends = doc.get("backends", [])
        if backends is None:
            backends = []
        if not isinstance(backends, list):
            raise ValueError("connections.yaml backends must be a list")
        for backend in backends:
            if not isinstance(backend, dict):
                raise ValueError("connections.yaml backend entry must be a mapping")
            provider = (
                by_env.get(backend["apiKeyEnv"])
                if backend.get("apiKeyEnv")
                else backend.get("adapter")
            )
            model = backend.get("model")
            if provider in models and isinstance(model, str) and model not in models[provider]:
                models[provider].append(model)
    return models


def load_catalog(
    model_backends_dir: Path | None = None,
    *,
    root: Path | None = None,
) -> ProviderCatalog:
    """Load key-based providers from `../model-backends` when available, else built-in mirror."""
    target = model_backends_dir if model_backends_dir is not None else find_model_backends(root)
    node = shutil.which("node")
    if target is not None and node:
        try:
            proc = subprocess.run(
                [node, "--input-type=module", "-e", _NODE_CATALOG_SCRIPT, str(target)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=CATALOG_TIMEOUT,
                env=_clean_node_env(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raw_items = json.loads(proc.stdout)
                examples = _example_models(target, raw_items)
                specs: list[ProviderSpec] = []
                for entry in raw_items:
                    pid = str(entry["id"])
                    builtin = _BUILTIN_BY_ID.get(pid)
                    choices = [*(entry.get("suggested_models") or []), *examples[pid]]
                    default = entry.get("default_model") or next(iter(choices), "")
                    specs.append(
                        ProviderSpec(
                            id=pid,
                            label=str(entry["label"]),
                            env=str(entry.get("env") or ""),
                            pattern=_js_regex_to_python(str(entry.get("pattern") or "")),
                            key_url=str(entry.get("key_url") or ""),
                            check_url=str(entry.get("check_url") or ""),
                            models_url=entry.get(
                                "models_url", builtin.models_url if builtin else ""
                            ),
                            auth=str(entry.get("auth") or "bearer"),
                            refused=tuple(int(x) for x in (entry.get("refused") or (401, 403))),
                            placeholder=str(entry.get("placeholder") or ""),
                            methods=tuple(str(m) for m in (entry.get("methods") or ("key",))),
                            note=str(entry.get("note") or ""),
                            default_model=default,
                            suggested_models=tuple(
                                dict.fromkeys(filter(None, [default, *choices]))
                            ),
                        )
                    )
                if specs:
                    return ProviderCatalog(specs, source=str(target))
        except (
            OSError,
            subprocess.SubprocessError,
            ValueError,
            KeyError,
            TypeError,
            yaml.YAMLError,
        ) as e:
            log.debug("Falling back to built-in provider catalog (%s)", type(e).__name__)
    return ProviderCatalog(BUILTIN_PROVIDERS, source="builtin")


def key_format_warning(
    provider_id: str, api_key: str, catalog: ProviderCatalog | None = None
) -> str | None:
    """Return a non-blocking format hint if `api_key` looks like another provider's key."""
    cat = catalog or load_catalog()
    wanted = cat.get(provider_id)
    trimmed = (api_key or "").strip()
    if not trimmed or wanted.pattern.match(trimmed):
        return None
    for other in cat.providers:
        if other.id != wanted.id and other.pattern.match(trimmed):
            return (
                f"Note: this key looks like a {other.label} key rather than a {wanted.label} key."
            )
    if wanted.id == "anthropic" and trimmed.startswith("sk-ant-oat"):
        return (
            "Note: Claude subscription sign-in tokens (sk-ant-oat...) are not Anthropic API keys."
        )
    return (
        f"Note: this key does not match the typical {wanted.label} format ({wanted.placeholder})."
    )


def auth_headers(provider: ProviderSpec, api_key: str) -> dict[str, str]:
    """Build outbound request headers using ONLY the provided decrypted user key."""
    headers: dict[str, str] = {
        "User-Agent": MODEL_BACKENDS_USER_AGENT,
        "Accept": "application/json",
    }
    if provider.auth == "bearer":
        headers["Authorization"] = f"Bearer {api_key}"
    elif provider.auth == "x-api-key":
        headers["x-api-key"] = api_key
        headers["anthropic-version"] = ANTHROPIC_VERSION
    elif provider.auth == "x-goog-api-key":
        headers["x-goog-api-key"] = api_key
    else:
        raise ValueError(f"Unsupported auth mode: {provider.auth}")
    return headers


def default_http_get(
    url: str, headers: dict[str, str], timeout: int = CHECK_TIMEOUT
) -> tuple[int, bytes]:
    """Perform a single GET request via `urllib` with OS TLS trust, returning `(status, body)`."""
    if urlsplit(url).scheme != "https":
        raise http.FetchError("provider endpoint requires HTTPS")
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with http.NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as e:
        try:
            return int(e.code), b""
        finally:
            e.close()
    except (ValueError, OSError, HTTPException) as e:
        raise http.FetchError(f"could not reach provider ({type(e).__name__})") from None


def parse_provider_models(provider_id: str, body: bytes) -> list[str]:
    """Parse model IDs from a provider's `/models` JSON response (matching `model-backends`)."""
    if not body:
        return []
    try:
        doc: Any = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return []
    if not isinstance(doc, dict):
        return []

    out: list[str] = []
    if provider_id == "gemini":
        raw_list = doc.get("models")
        if isinstance(raw_list, list):
            for entry in raw_list:
                if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                    continue
                mid = entry["name"].removeprefix("models/")
                methods = entry.get("supportedGenerationMethods")
                if not isinstance(methods, list) or "generateContent" not in methods:
                    continue
                if mid and not _MEDIA_ONLY_RE.search(mid):
                    out.append(mid)
    else:
        raw_data = doc.get("data")
        if isinstance(raw_data, list):
            for entry in raw_data:
                if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                    continue
                mid = entry["id"]
                if not mid:
                    continue
                if provider_id in ("openai", "openrouter"):
                    caps = entry.get("capabilities")
                    if isinstance(caps, dict) and caps.get("completion_chat") is False:
                        continue
                    arch = entry.get("architecture")
                    outputs = arch.get("output_modalities") if isinstance(arch, dict) else None
                    if isinstance(outputs, list):
                        if "text" not in outputs:
                            continue
                    elif not (isinstance(caps, dict) and caps.get("completion_chat") is True):
                        if _MEDIA_ONLY_RE.search(mid) or _IMAGE_ONLY_RE.search(mid):
                            continue
                out.append(mid)
    return list(dict.fromkeys(out))


UNSUPPORTED_PROVIDER = "This provider is no longer supported. Remove the key, or replace it."


@dataclass(frozen=True)
class KeyCheckResult:
    status: str  # "accepted" | "refused" | "unchecked"
    message: str
    models: tuple[str, ...] = ()


def check_provider_key(
    provider_id: str,
    api_key: str,
    *,
    catalog: ProviderCatalog | None = None,
    http_get: HttpGetFn | None = None,
    timeout: int = CHECK_TIMEOUT,
) -> KeyCheckResult:
    """Verify one user's decrypted key with its provider without using host secrets or CLIs."""
    cat = catalog or load_catalog()
    try:
        provider = cat.get(provider_id)
    except ValueError:
        return KeyCheckResult(status="unchecked", message=UNSUPPORTED_PROVIDER)
    cleaned = (api_key or "").strip()
    if not cleaned:
        return KeyCheckResult(status="refused", message=f"{provider.label} key is empty.")
    if not provider.check_url:
        return KeyCheckResult(
            status="unchecked", message=f"{provider.label} has no online check endpoint."
        )

    getter = http_get or default_http_get
    headers = auth_headers(provider, cleaned)
    try:
        status, body = getter(provider.check_url, headers, timeout)
    except (http.FetchError, OSError, TimeoutError) as e:
        msg = redact_text(
            f"Could not reach {provider.label} ({type(e).__name__}).",
            (cleaned,),
        )
        return KeyCheckResult(status="unchecked", message=msg)

    if 200 <= status < 300:
        models_body = b""
        if provider.models_url == provider.check_url:
            models_body = body
        elif provider.models_url:
            check = urlsplit(provider.check_url)
            listing = urlsplit(provider.models_url)
            if listing.scheme == check.scheme == "https" and listing.netloc == check.netloc:
                try:
                    list_status, response = getter(provider.models_url, headers, timeout)
                    if 200 <= list_status < 300:
                        models_body = response
                except (http.FetchError, OSError):
                    pass  # Listing models is optional after the credential has been verified.
        discovered = tuple(
            m for m in parse_provider_models(provider.id, models_body) if cleaned not in m
        )
        return KeyCheckResult(
            status="accepted",
            message=f"{provider.label} accepted this key.",
            models=discovered,
        )

    if status in provider.refused:
        if provider.id == "anthropic":
            msg = (
                "Anthropic refused that key: check it was copied whole, hasn't been revoked, "
                "and belongs to an organization with API access."
            )
        else:
            msg = (
                f"{provider.label} refused that key (HTTP {status}): check it was copied whole "
                "and hasn't been revoked."
            )
        return KeyCheckResult(status="refused", message=msg)

    return KeyCheckResult(
        status="unchecked",
        message=f"{provider.label} returned HTTP {status}; key could not be verified right now.",
    )


# ---- model calls with a user's own keys --------------------------------------------------------

# Saved provider id -> `llm.ApiBackend` name, for providers whose APIs `llm.py` already speaks.
CHAIN_BACKENDS = {"anthropic": "anthropic", "openai": "openai", "gemini": "google"}
OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
SHARED_AI = "shared"
SHARED_CHECK_TIMEOUT = 3

# The server owner's own Claude, ChatGPT and Antigravity plans, run by the `ai-plans` service in
# grffn9/vps-infra. Only an AI profile hands out its key, and only for the owner: a token that
# works for a few hours, which is never saved here.
PLANS = "plans"
PLANS_LABEL = "Your plans"
PLANS_ENV = "AI_PLANS_KEY"
PLANS_KEY = re.compile(r"plans\.[A-Za-z0-9_-]{10,700}\.[0-9a-f]{64}")
PLANS_URL = "http://ai-plans:8092/v1"


def provider_label(provider: str, catalog: ProviderCatalog | None = None) -> str:
    """What to call a provider on a page, including the owner's plans."""
    if provider == PLANS:
        return PLANS_LABEL
    return (catalog or load_catalog()).get(provider).label


def source_text(source: str) -> str:
    """Whose AI answered, after "by": "your plans", "your openai key" and so on."""
    return "your plans" if source == PLANS else f"your {source} key"


MAX_KEY = 4096
# Printable ASCII without spaces: anything else can't be sent as a key in a request header. The
# keys page and the AI profile client both use this.
_KEY_CHARS = re.compile(r"[\x21-\x7e]+")


def usable_key(key: str) -> bool:
    return len(key) <= MAX_KEY and _KEY_CHARS.fullmatch(key) is not None


@dataclass(frozen=True)
class UserCredential:
    """One of a signed-in user's decrypted provider keys, in their fallback order."""

    provider: str
    model: str
    api_key: str = field(repr=False)


@dataclass
class OpenRouterBackend:
    """OpenRouter's OpenAI-compatible chat API, called with the user's own key, or another host
    that speaks it (`shared_backend`). Like `llm.ApiBackend`, errors never include the key or the
    reply body."""

    model: str
    key: str = field(default="", repr=False)
    post: Callable[..., bytes] | None = field(default=None, repr=False)
    timeout: int = API_TIMEOUT
    name: str = "openrouter"
    url: str = OPENROUTER_CHAT_URL
    headers: dict[str, str] = field(default_factory=dict, repr=False)

    def run(self, prompt: str, images: list[Path] | None = None, **_: object) -> str:
        content: list[dict] = [{"type": "text", "text": prompt}]
        content += [
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}
            for mime, data in encode_images(images or [])
        ]
        body = {"model": self.model, "messages": [{"role": "user", "content": content}]}
        try:
            raw = (self.post or http.request)(
                self.url,
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.key}",
                    **self.headers,
                },
                method="POST",
                retries=1,
                timeout=self.timeout,
            )
            reply = json.loads(raw)
            text = "".join(
                str(choice["message"]["content"] or "") for choice in reply["choices"][:1]
            ).strip()
        except http.FetchError as e:
            raise LLMError(str(e)) from None
        except OSError as e:
            raise LLMError(f"request failed ({type(e).__name__})") from None
        except (ValueError, KeyError, TypeError, IndexError):
            raise LLMError("sent a reply that couldn't be read") from None
        if not text:
            raise LLMError("returned nothing")
        return text


def shared_backend(
    email: str, post: Callable[..., bytes] | None = None
) -> OpenRouterBackend | None:
    """The host's shared AI for this verified user, or None when the server has none or its owner
    hasn't given this person access. The AI gateway (`SHARED_AI_URL`, in grffn9/vps-infra) decides
    that and holds the provider keys; this app has only a token that says which app it is."""
    url = (os.environ.get("SHARED_AI_URL") or "").strip().rstrip("/")
    token = (os.environ.get("SHARED_AI_TOKEN") or "").strip()
    if not (url and token and email):
        return None
    who = {"X-Shared-AI-User": email}
    try:
        (post or http.request)(
            f"{url}/models",
            headers={"Authorization": f"Bearer {token}", **who},
            retries=1,
            timeout=SHARED_CHECK_TIMEOUT,
        )
    except (http.FetchError, OSError):
        return None
    return OpenRouterBackend(
        "auto", token, post=post, name=SHARED_AI, url=f"{url}/chat/completions", headers=who
    )


def plans_backend(key: str, post: Callable[..., bytes] | None = None) -> OpenRouterBackend:
    """The owner's plans through ai-plans' OpenAI-compatible API, with the token their AI profile
    gave them. ai-plans tries Claude, then ChatGPT, then Antigravity, and refuses a photo with a
    400 when none of them can read it here, so the chain goes on to the next backend."""
    url = (os.environ.get("AI_PLANS_URL") or "").strip().rstrip("/") or PLANS_URL
    return OpenRouterBackend(PLANS, key, post=post, name=PLANS, url=f"{url}/chat/completions")


def user_chain(
    credentials: Sequence[UserCredential],
    catalog: ProviderCatalog | None = None,
    post: Callable[..., bytes] | None = None,
    *,
    email: str = "",
) -> tuple[Chain | None, list[str]]:
    """A model chain over the user's saved keys in their order, and the labels of saved
    providers that can't be called here (they are skipped, not borrowed from anyone else).
    Never reads host keys or CLIs. With the user's verified `email`, the host's shared AI comes
    last if its owner gave them access. With nothing usable the answer is `(None, skipped)`."""
    cat = catalog or load_catalog()
    backends: list = []
    skipped: list[str] = []
    for cred in credentials:
        if cred.provider == PLANS:  # only ever this person's own token, from their AI profile
            if PLANS_KEY.fullmatch(cred.api_key):
                backends.append(plans_backend(cred.api_key, post))
            continue
        try:
            spec = cat.get(cred.provider)
        except ValueError:
            continue
        model = cred.model or spec.default_model
        if spec.id in CHAIN_BACKENDS:
            backends.append(
                ApiBackend(CHAIN_BACKENDS[spec.id], model or None, cred.api_key, post=post)
            )
        elif spec.id == "openrouter" and model:
            backends.append(OpenRouterBackend(model, cred.api_key, post=post))
        else:
            skipped.append(spec.label)
    if shared := shared_backend(email, post):
        backends.append(shared)
    return (Chain(backends) if backends else None), skipped
