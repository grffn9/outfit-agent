"""Acceptance tests for Docker/Compose deployment artifacts, persistence, docs, and CI."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from .conftest import (
    ALICE_EMAIL,
    JPEG_BYTES,
    REPO_ROOT,
    disk_contains_plaintext,
    env_example_placeholders,
    launch_web_app,
)
from .flows import add_item_manually, add_provider_key, open_keys_page, save_preferences
from .jwt_helpers import RSAKeyPair, sign_rs256, user_claims
from .mock_internet import MockInternetServer


def _find_compose_file() -> Path | None:
    for candidate in ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml"):
        p = REPO_ROOT / candidate
        if p.is_file():
            return p
    return None


def test_dockerfile_compose_tunnel_sidecar_and_env_example_are_present_and_safe() -> None:
    dockerfile = REPO_ROOT / "Dockerfile"
    assert dockerfile.is_file(), "Expected a `Dockerfile` at the repository root"
    docker_text = dockerfile.read_text(encoding="utf-8")
    assert "FROM " in docker_text
    assert ":latest" not in docker_text.lower(), (
        "Dockerfile base images must be pinned, not :latest"
    )
    assert "USER " in docker_text, "Dockerfile must run the application as a non-root USER"
    assert "0.0.0.0" in docker_text or "app_host" in docker_text.lower(), (
        "Dockerfile should configure the container app to listen on 0.0.0.0"
    )

    for override_name in (
        "compose.override.yaml",
        "compose.override.yml",
        "docker-compose.override.yml",
    ):
        assert not (REPO_ROOT / override_name).exists(), (
            f"Do not commit an automatic Compose override file ({override_name})"
        )

    compose_path = _find_compose_file()
    assert compose_path is not None, (
        "Expected a Docker Compose file (`compose.yaml` or `docker-compose.yml`) at repo root"
    )
    compose_text = compose_path.read_text(encoding="utf-8")
    compose_lower = compose_text.lower()
    assert "cloudflared" in compose_lower, (
        "Compose file must include the `cloudflared` Cloudflare Tunnel sidecar service"
    )
    assert "cloudflared:latest" not in compose_lower, "Pin the `cloudflared` image version"
    assert "--no-autoupdate" in compose_lower and "tunnel" in compose_lower, (
        "`cloudflared` must run `tunnel --no-autoupdate run`"
    )
    assert "tunnel_token" in compose_lower, "`cloudflared` must read `TUNNEL_TOKEN` from env"
    assert "unless-stopped" in compose_lower, "`cloudflared` must set `restart: unless-stopped`"
    assert "healthcheck" in compose_lower, "Compose file must define an internal app healthcheck"
    assert "app_env" in compose_lower and "production" in compose_lower, (
        "Default Compose must set `APP_ENV=production` directly"
    )
    assert "volumes" in compose_lower, "Compose file must mount a persistent volume for user data"
    assert "\n    ports:" not in compose_lower and "\n  ports:" not in compose_lower, (
        "Default Compose must use a private bridge network with no published host ports"
    )

    # Validate syntax with `docker compose config` if the Docker Compose CLI is installed.
    if shutil.which("docker"):
        ver = subprocess.run(
            ["docker", "compose", "version"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if ver.returncode == 0:
            cfg_check = subprocess.run(
                ["docker", "compose", "-f", str(compose_path), "config", "--quiet"],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=20,
            )
            assert cfg_check.returncode == 0, (
                f"`docker compose config` failed:\n{cfg_check.stderr}\n{cfg_check.stdout}"
            )

    # Verify `.gitignore` keeps `.env` and `data/` out of git.
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".env" in gitignore
    assert "data/" in gitignore

    # Verify `.env.example` documents operator variables with safe placeholders (no real secrets).
    placeholders = env_example_placeholders()
    for required_var in (
        "CF_ACCESS_TEAM_DOMAIN",
        "CF_ACCESS_AUD",
        "ALLOWED_EMAILS",
    ):
        assert required_var in placeholders, (
            f"`.env.example` must document `{required_var}` placeholder"
        )
    assert any("SECRET" in k or "ENCRYPT" in k for k in placeholders), (
        "`.env.example` must document the encryption secret key variable"
    )
    assert any("TUNNEL" in k for k in placeholders), (
        "`.env.example` must document the Cloudflare Tunnel token variable"
    )


def test_recreating_server_retains_closets_photos_encrypted_keys_and_preferences(
    tmp_path: Path,
    shim_dir: Path,
    rsa_key: RSAKeyPair,
    mock_internet: MockInternetServer,
) -> None:
    persistent_data = tmp_path / "persistent-volume"
    tok = sign_rs256(
        rsa_key,
        user_claims(
            ALICE_EMAIL,
            issuer="https://testteam.cloudflareaccess.com",
            aud="test-access-aud-12345",
        ),
    )
    secret_key = "sk-openai-persisted-across-recreate-12345"

    # First lifecycle: create closet item, photo, encrypted key, and preferences.
    app1 = launch_web_app(
        shim_dir=shim_dir,
        mock_port=mock_internet.port,
        data_dir=persistent_data,
    )
    photo_urls: list[str] = []
    try:
        s1 = app1.session(tok)
        save_preferences(s1, location="05401", profile="Persisted across container recreate")
        add_provider_key(s1, provider="openai", api_key=secret_key)
        add_item_manually(s1, name="Persisted Waxed Barbour Jacket", category="outerwear", warmth=4)

        add_page = s1.open_section("add", "photo", "closet", fallback_paths=("/closet/add", "/add"))
        photo_form = add_page.find_form(has_file=True)
        if photo_form is not None:
            up = s1.submit_form(
                photo_form,
                files=[
                    (("photo", "photos", "image", "file"), "waxed.jpg", JPEG_BYTES, "image/jpeg")
                ],
            )
            save_prop = up.page().find_form(
                submit_text=("save", "confirm", "accept", "add"),
                has_fields=[("name", "title")],
            )
            if save_prop is not None:
                s1.submit_form(
                    save_prop,
                    {("name", "title"): "Persisted Photo Beanie", ("category",): "accessory"},
                    button=("save", "confirm", "accept", "add"),
                )
        closet1 = s1.open_section("closet", "items", fallback_paths=("/closet", "/items"))
        photo_urls = [
            img.removeprefix(app1.base_url)
            for img in closet1.images
            if img.startswith(app1.base_url)
        ]
    finally:
        app1.stop()

    assert not disk_contains_plaintext(persistent_data, secret_key)

    # Second lifecycle: fresh server process bound to the same persistent data volume!
    app2 = launch_web_app(
        shim_dir=shim_dir,
        mock_port=mock_internet.port,
        data_dir=persistent_data,
    )
    try:
        s2 = app2.session(tok)
        closet2 = s2.open_section("closet", "items", fallback_paths=("/closet", "/items"))
        assert "persisted waxed barbour jacket" in closet2.text.lower()

        prefs2 = s2.open_section("settings", "preferences", fallback_paths=("/settings",))
        assert "05401" in prefs2.raw_html or "burlington" in prefs2.text.lower()
        assert "persisted across container recreate" in prefs2.raw_html.lower()

        keys2 = open_keys_page(s2)
        assert secret_key not in keys2.raw_html

        for rel_photo in photo_urls:
            img_res = s2.get(rel_photo)
            assert img_res.status == 200 and len(img_res.body) > 20
    finally:
        app2.stop()


def test_setup_docs_cover_cloudflare_tunnel_access_mfa_allowlist_oauth_and_backups() -> None:
    doc_texts = []
    for root_md in sorted(REPO_ROOT.glob("*.md")):
        if root_md.name.upper() not in ("CHARTER.MD", "AGENTS.MD", "CLAUDE.MD", "GEMINI.MD"):
            doc_texts.append(root_md.read_text(encoding="utf-8"))
    docs_dir = REPO_ROOT / "docs"
    if docs_dir.is_dir():
        for md in sorted(docs_dir.rglob("*.md")):
            doc_texts.append(md.read_text(encoding="utf-8"))

    combined = "\n".join(doc_texts).lower()
    required_topics = {
        "Cloudflare Tunnel (`http://app:<port>`)": ("http://app:",),
        "Access hostname placeholder (`app.example.com`)": ("app.example.com",),
        "Access team placeholder (`<team>`)": ("<team>",),
        "Cloudflare Access AUD": ("cf_access_aud",),
        "TOTP MFA enrollment & recovery codes": ("totp",),
        "Recovery codes": ("recovery",),
        "One-time PIN": ("pin",),
        "Email allowlist": ("allowed_emails",),
        "Google read-only OAuth": ("calendar.readonly",),
        "Microsoft/Outlook read-only OAuth": ("calendars.read",),
    }
    for topic, needles in required_topics.items():
        assert any(n in combined for n in needles), (
            f"Setup documentation is missing instructions for {topic}"
        )


def test_ci_workflow_runs_tests_and_ruff_on_windows_macos_and_linux_without_secrets() -> None:
    ci_file = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    assert ci_file.is_file()
    ci = ci_file.read_text(encoding="utf-8")
    for runner_os in ("ubuntu-latest", "macos-latest", "windows-latest"):
        assert runner_os in ci, f"CI matrix must include {runner_os}"
    assert "pytest" in ci
    assert "ruff check" in ci
    assert "ruff format --check" in ci
    assert "secrets." not in ci, "CI must stay free of secrets and live network calls"
