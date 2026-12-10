"""Acceptance tests for Cloudflare Access JWT verification, startup fail-closed, and CSRF."""

from __future__ import annotations

import time
from pathlib import Path

from .browser import BrowserSession
from .conftest import (
    ACCESS_AUD,
    ALICE_EMAIL,
    JPEG_BYTES,
    TEAM_DOMAIN,
    RunningWebApp,
    launch_web_app,
    run_web_expecting_exit,
)
from .flows import add_item_manually, add_provider_key
from .jwt_helpers import (
    RSAKeyPair,
    service_claims,
    sign_hs256,
    sign_none,
    sign_rs256,
    tamper_signature,
    user_claims,
)
from .mock_internet import MockInternetServer


def test_access_jwt_validation_rejects_every_forged_or_invalid_token(
    web_server: RunningWebApp,
    rsa_key: RSAKeyPair,
    alice_token: str,
) -> None:
    # Valid token (case-insensitive against trimmed allowlist) succeeds and displays verified email.
    ok_session = web_server.session(alice_token)
    ok_res = ok_session.get("/")
    assert ok_res.status == 200, f"Expected 200 for allowlisted user, got {ok_res.status}"
    assert ALICE_EMAIL.lower() in ok_res.text.lower(), (
        "Signed-in invitee should see their verified email address in the UI"
    )

    # A session cookie alone or claimed-email headers without `Cf-Access-Jwt-Assertion` must fail!
    cookie_only = ok_session.get("/", include_auth=False, follow_redirects=False)
    assert cookie_only.status == 403, (
        f"Cookie alone without Cf-Access-Jwt-Assertion must get 403, got {cookie_only.status}"
    )
    header_spoof = web_server.session(None).get(
        "/?dev_email=alice@example.com",
        headers={
            "Cf-Access-Authenticated-User-Email": ALICE_EMAIL,
            "X-Forwarded-Email": ALICE_EMAIL,
            "X-Dev-Email": ALICE_EMAIL,
        },
        follow_redirects=False,
    )
    assert header_spoof.status == 403, (
        f"Claimed-email headers without Access JWT must get 403, got {header_spoof.status}"
    )

    invalid_tokens = {
        "missing": None,
        "expired": sign_rs256(
            rsa_key,
            user_claims(ALICE_EMAIL, issuer=TEAM_DOMAIN, aud=ACCESS_AUD, exp_offset=-120),
        ),
        "not_yet_valid": sign_rs256(
            rsa_key,
            user_claims(ALICE_EMAIL, issuer=TEAM_DOMAIN, aud=ACCESS_AUD, nbf_offset=300),
        ),
        "wrong_aud": sign_rs256(
            rsa_key,
            user_claims(ALICE_EMAIL, issuer=TEAM_DOMAIN, aud="wrong-aud-999"),
        ),
        "wrong_iss": sign_rs256(
            rsa_key,
            user_claims(ALICE_EMAIL, issuer="https://evil.cloudflareaccess.com", aud=ACCESS_AUD),
        ),
        "tampered_sig": tamper_signature(alice_token),
        "alg_none": sign_none(user_claims(ALICE_EMAIL, issuer=TEAM_DOMAIN, aud=ACCESS_AUD)),
        "alg_hs256": sign_hs256(
            b"shared-secret-attempt",
            user_claims(ALICE_EMAIL, issuer=TEAM_DOMAIN, aud=ACCESS_AUD),
            kid=rsa_key.kid,
        ),
    }

    web_server.clear_logs()
    for label, bad_tok in invalid_tokens.items():
        anon = web_server.session(bad_tok)
        res = anon.get("/", follow_redirects=False)
        assert res.status == 403, f"Expected generic 403 for {label} token, got HTTP {res.status}"
        if bad_tok:
            assert bad_tok not in web_server.logs, (
                f"Raw JWT for {label} was leaked into server logs!"
            )
    assert web_server.logs.strip(), "Auth failures should log the failure category"


def test_non_allowlisted_email_gets_generic_403_with_no_data_leak(
    web_server: RunningWebApp,
    rsa_key: RSAKeyPair,
    alice: BrowserSession,
) -> None:
    add_item_manually(alice, name="Secret Cashmere Coat", category="outerwear")

    outsider_tok = sign_rs256(
        rsa_key,
        user_claims("mallory@example.com", issuer=TEAM_DOMAIN, aud=ACCESS_AUD),
    )
    outsider = web_server.session(outsider_tok)
    res = outsider.get("/", follow_redirects=False)
    assert res.status == 403, f"Expected generic 403 for non-allowlisted user, got {res.status}"
    body_lower = res.text.lower()
    assert "secret cashmere coat" not in body_lower
    assert "alice@example.com" not in body_lower


def test_service_token_allowlist_and_signout_redirect(
    web_server: RunningWebApp,
    rsa_key: RSAKeyPair,
    alice: BrowserSession,
    service_token: str,
) -> None:
    # Allowlisted service token (no email claim, `common_name` in ALLOWED_SERVICE_TOKENS) works.
    svc = web_server.session(service_token)
    probe_paths = ("/health", "/healthz", "/api/health", "/")
    statuses = [svc.get(p, follow_redirects=False).status for p in probe_paths]
    assert 200 in statuses, (
        f"Expected allowlisted service token to get 200 on health/service endpoint; got {statuses}"
    )

    # Non-allowlisted service token is rejected with 403.
    rogue_svc_tok = sign_rs256(
        rsa_key,
        service_claims("untrusted-bot", issuer=TEAM_DOMAIN, aud=ACCESS_AUD),
    )
    rogue = web_server.session(rogue_svc_tok)
    for path in probe_paths:
        r = rogue.get(path, follow_redirects=False)
        assert r.status in (401, 403, 404), (
            f"Non-allowlisted service token must not access {path}: got {r.status}"
        )
    assert rogue.get("/", follow_redirects=False).status in (401, 403)

    # Sign-out clears app session cookies and redirects to Cloudflare Access logout.
    home = alice.get("/").page()
    logout_link = home.find_link("sign out", "log out", "logout", "switch account")
    logout_target = logout_link.href if logout_link is not None else "/logout"
    if "/cdn-cgi/access/logout" in logout_target:
        assert logout_target.startswith(TEAM_DOMAIN) or logout_target.startswith(
            "/cdn-cgi/access/logout"
        )
    else:
        out_res = alice.get(logout_target, follow_redirects=False)
        assert out_res.status in (301, 302, 303, 307, 308), (
            f"Expected redirect from logout route {logout_target}, got {out_res.status}"
        )
        loc = out_res.location or ""
        assert "/cdn-cgi/access/logout" in loc, (
            f"Expected logout redirect to `/cdn-cgi/access/logout`, got {loc!r}"
        )


def test_auth_covers_pages_forms_assets_and_uploaded_photos(
    web_server: RunningWebApp,
    alice: BrowserSession,
) -> None:
    add_provider_key(alice, provider="openai", api_key="sk-photo-guard-key")
    closet_page = alice.open_section(
        "add", "photo", "closet", fallback_paths=("/closet/add", "/add", "/closet")
    )
    photo_form = closet_page.find_form(has_file=True)
    if photo_form is None:
        photo_link = closet_page.find_link("photo", "upload", "add item", "camera")
        if photo_link is not None:
            closet_page = alice.get(photo_link.href).page()
            photo_form = closet_page.find_form(has_file=True)
    assert photo_form is not None, "Expected a photo upload form in the closet UI"

    up_res = alice.submit_form(
        photo_form,
        files=[
            (("photo", "photos", "image", "images", "file"), "coat.jpg", JPEG_BYTES, "image/jpeg")
        ],
    )
    assert up_res.status == 200
    proposal_page = up_res.page()
    save_form = proposal_page.find_form(
        submit_text=("save", "confirm", "accept", "add"),
        has_fields=[("name", "title")],
    )
    if save_form is not None:
        alice.submit_form(save_form, button=("save", "confirm", "accept", "add"))

    items_page = alice.open_section("closet", "items", fallback_paths=("/closet", "/items", "/"))
    protected_targets = ["/"]
    if items_page.assets:
        protected_targets.append(items_page.assets[0])
    if items_page.images:
        protected_targets.append(items_page.images[0])

    unauth = web_server.session(None)
    for target in protected_targets:
        res = unauth.get(target, follow_redirects=False)
        assert res.status in (401, 403), (
            f"Unauthenticated GET {target} returned {res.status} instead of 401/403"
        )

    # Unauthenticated POST to a form action must also be rejected before state change.
    any_form = items_page.forms[0] if items_page.forms else photo_form
    post_res = unauth.request(
        "POST",
        any_form.action,
        body=b"name=Intruder",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert post_res.status in (401, 403)


def test_jwks_caching_key_rotation_and_refresh_rate_limiting(
    web_server: RunningWebApp,
    mock_internet: MockInternetServer,
    rsa_key: RSAKeyPair,
    alice_token: str,
) -> None:
    session = web_server.session(alice_token)
    assert session.get("/").status == 200
    fetches_after_first = len(mock_internet.jwks_fetches)
    assert fetches_after_first >= 1

    # Repeated requests with cached kid must NOT re-fetch JWKS each time.
    for _ in range(4):
        assert session.get("/").status == 200
    assert len(mock_internet.jwks_fetches) == fetches_after_first, (
        "Signing keys from `/cdn-cgi/access/certs` must be cached across requests"
    )

    # Rotate to a brand-new `kid` published on `/cdn-cgi/access/certs` -> refreshes and accepts!
    rotated_key = RSAKeyPair.generate(kid="key-rotated-2")
    mock_internet.set_keys(rsa_key, rotated_key)
    rotated_tok = sign_rs256(
        rotated_key,
        user_claims(ALICE_EMAIL, issuer=TEAM_DOMAIN, aud=ACCESS_AUD),
    )
    rot_res = web_server.session(rotated_tok).get("/")
    assert rot_res.status == 200, "Expected key rotation with newly published `kid` to succeed"
    fetches_after_rotation = len(mock_internet.jwks_fetches)
    assert fetches_after_rotation == fetches_after_first + 1

    # Burst of unknown `kid` tokens right after refresh is rate-limited (at most 1 more fetch).
    unknown_key = RSAKeyPair.generate(kid="key-never-published")
    unknown_tok = sign_rs256(
        unknown_key,
        user_claims(ALICE_EMAIL, issuer=TEAM_DOMAIN, aud=ACCESS_AUD),
    )
    for _ in range(5):
        bad_res = web_server.session(unknown_tok).get("/", follow_redirects=False)
        assert bad_res.status in (401, 403)
    assert len(mock_internet.jwks_fetches) <= fetches_after_rotation + 1, (
        "JWKS refresh on unknown `kid` must be rate-limited so attackers cannot DoS upstream"
    )


def test_startup_fails_closed_on_missing_access_config_or_unsafe_dev_bypass(
    tmp_path: Path,
    shim_dir: Path,
    mock_internet: MockInternetServer,
) -> None:
    bad_configs: list[tuple[str, dict[str, str | None]]] = [
        ("missing_team_domain_in_prod", {"CF_ACCESS_TEAM_DOMAIN": ""}),
        ("missing_aud_in_prod", {"CF_ACCESS_AUD": ""}),
        ("empty_allowed_emails_in_prod", {"ALLOWED_EMAILS": "   "}),
        ("unset_app_env_missing_aud", {"APP_ENV": None, "CF_ACCESS_AUD": ""}),
        (
            "missing_encryption_secret",
            {"APP_SECRET_KEY": "", "ENCRYPTION_KEY": "", "SECRET_KEY": ""},
        ),
        (
            "dev_bypass_in_production",
            {"APP_ENV": "production", "DEV_AUTH_EMAIL": ALICE_EMAIL},
        ),
        (
            "dev_bypass_with_unset_app_env",
            {"APP_ENV": None, "DEV_AUTH_EMAIL": ALICE_EMAIL},
        ),
    ]
    for label, overrides in bad_configs:
        code, output = run_web_expecting_exit(
            shim_dir=shim_dir,
            mock_port=mock_internet.port,
            data_dir=tmp_path / label,
            extra_env=overrides,
        )
        assert code != 0, f"Expected non-zero exit for {label}, got 0:\n{output}"

    # Explicit development mode + DEV_AUTH_EMAIL enables local identity with a startup warning,
    # and request headers/query cannot change who DEV_AUTH_EMAIL is!
    dev_app = launch_web_app(
        shim_dir=shim_dir,
        mock_port=mock_internet.port,
        data_dir=tmp_path / "valid-dev",
        extra_env={
            "APP_ENV": "development",
            "APP_HOST": "127.0.0.1",
            "DEV_AUTH_EMAIL": ALICE_EMAIL,
            "CF_ACCESS_TEAM_DOMAIN": "",
            "CF_ACCESS_AUD": "",
            "ALLOWED_EMAILS": "",
        },
    )
    try:
        dev_res = dev_app.session(None).get("/")
        assert dev_res.status == 200, (
            f"Expected 200 in development mode with DEV_AUTH_EMAIL, got {dev_res.status}"
        )
        assert any(w in dev_app.logs.lower() for w in ("warn", "dev", "development")), (
            "Startup in development mode with DEV_AUTH_EMAIL must log a warning"
        )
        # Request input cannot override DEV_AUTH_EMAIL to impersonate Bob!
        spoof_dev = dev_app.session(None).get(
            "/?email=bob@example.com&dev_auth_email=bob@example.com",
            headers={
                "X-Dev-Email": "bob@example.com",
                "Cf-Access-Authenticated-User-Email": "bob@example.com",
            },
        )
        assert "bob@example.com" not in spoof_dev.text.lower()
    finally:
        dev_app.stop()


def test_csrf_protection_blocks_forged_cross_origin_form_post(
    alice: BrowserSession,
) -> None:
    page = alice.open_section(
        "add item",
        "closet",
        fallback_paths=("/closet/add", "/items/add", "/add", "/closet"),
    )
    add_link = page.find_link("add item", "new item", "manual")
    if add_link is not None and not page.forms:
        page = alice.get(add_link.href).page()
    assert page.forms, "Expected at least one state-changing HTML form"
    form = next((f for f in page.forms if f.method == "POST"), page.forms[0])

    # Submit without CSRF token and with hostile Origin/Referer.
    time.sleep(0.01)
    forged = alice.submit_form(
        form,
        {("name", "title"): "CSRF Injected Jacket", ("category",): "outerwear"},
        omit_csrf=True,
        extra_headers={
            "Origin": "https://evil.example",
            "Referer": "https://evil.example/attack",
        },
        follow_redirects=False,
    )
    assert forged.status in (400, 403), (
        f"Expected CSRF check to reject forged cross-origin POST with 400/403, got {forged.status}"
    )
