"""Container files: the Dockerfile, compose.yaml, .dockerignore and .env.example agree with each
other and with the charter, and the health check counts any HTTP answer as healthy. Static
checks only: no Docker daemon, sockets or network."""

from __future__ import annotations

import http.client
import re
from pathlib import Path

import pytest
import yaml

from outfit_agent import healthcheck

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile"
COMPOSE = ROOT / "compose.yaml"
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")


def dockerfile_text() -> str:
    return DOCKERFILE.read_text(encoding="utf-8")


def compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def env_example_names() -> set[str]:
    names = set()
    for raw in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        line = raw.strip().lstrip("#").strip()
        if m := re.match(r"([A-Z][A-Z0-9_]+)=", line):
            names.add(m.group(1))
    return names


# ---- health check ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [200, 302, 403, 404, 500])
def test_healthcheck_accepts_any_http_status(status):
    seen = []

    def probe(host, port):
        seen.append((host, port))
        return status

    assert healthcheck.main({"APP_PORT": "8123"}, probe_fn=probe) == 0
    assert seen == [("127.0.0.1", 8123)]


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError("refused"),
        TimeoutError("timed out"),
        http.client.BadStatusLine("not http"),
    ],
)
def test_healthcheck_fails_without_an_http_answer(error, capsys):
    def probe(host, port):
        raise error

    assert healthcheck.main({}, probe_fn=probe) == 1
    assert "unhealthy" in capsys.readouterr().err


def test_healthcheck_uses_app_port_with_8000_default():
    ports = []
    healthcheck.main({}, probe_fn=lambda h, p: ports.append(p) or 403)
    healthcheck.main({"APP_PORT": " 9000 "}, probe_fn=lambda h, p: ports.append(p) or 403)
    assert ports == [8000, 9000]
    assert healthcheck.main({"APP_PORT": "http"}, probe_fn=lambda h, p: 200) == 1


# ---- Dockerfile -----------------------------------------------------------------------------


def test_dockerfile_pins_every_base_image_by_version_and_digest():
    text = dockerfile_text()
    images = dict(re.findall(r"^ARG (\w+_IMAGE)=(\S+)$", text, re.MULTILINE))
    assert set(images) == {"PYTHON_IMAGE", "NODE_IMAGE", "UV_IMAGE"}
    for name, ref in images.items():
        assert DIGEST.search(ref), f"{name} is not pinned by digest: {ref}"
        assert ":latest" not in ref
    froms = re.findall(r"^FROM (\S+)", text, re.MULTILINE)
    assert all(f.startswith("${") or f == "scratch" for f in froms), froms


def test_dockerfile_is_multi_stage_and_runtime_only():
    text = dockerfile_text()
    stages = re.findall(r"^FROM \S+ AS (\S+)$", text, re.MULTILINE)
    assert stages[-1] == "runtime" and "build" in stages
    runtime = text.split("AS runtime", 1)[1]
    # The final stage copies the built venv and the node binary; it installs nothing itself.
    assert "COPY --from=build /app/.venv /app/.venv" in runtime
    assert "uv " not in runtime and "pip " not in runtime and "apt-get" not in runtime
    assert "--no-dev" in text and "--locked" in text


def test_dockerfile_runs_as_non_root_on_all_interfaces_with_health_check():
    text = dockerfile_text()
    users = re.findall(r"^USER (\S+)$", text, re.MULTILINE)
    assert users and all(not u.startswith(("root", "0")) for u in users)
    assert "APP_HOST=0.0.0.0" in text
    assert "APP_PORT=8000" in text
    assert re.search(r'CMD \["python", "-m", "outfit_agent.healthcheck"\]', text)
    assert 'CMD ["outfit", "web"]' in text


def test_dockerfile_includes_model_backends_catalog():
    text = dockerfile_text()
    assert "COPY --from=model-backends src /src" in text
    assert "COPY --from=model-backends examples /examples" in text
    assert "OUTFIT_MODEL_BACKENDS=/opt/model-backends" in text
    assert "COPY --from=node /usr/local/bin/node /usr/local/bin/node" in text


def test_dockerignore_keeps_secrets_and_data_out_of_the_build():
    ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    for pattern in (".env", ".env.*", "data/", ".git", ".venv", "*.pem", "*.key"):
        assert pattern in ignored, pattern
    assert "!.env.example" not in ignored


# ---- compose.yaml ---------------------------------------------------------------------------


def test_no_compose_override_file_is_committed():
    for name in (
        "compose.override.yaml",
        "compose.override.yml",
        "docker-compose.override.yaml",
        "docker-compose.override.yml",
    ):
        assert not (ROOT / name).exists(), name


def test_compose_app_is_private_production_and_keeps_data_on_a_named_volume():
    doc = compose()
    app = doc["services"]["app"]
    assert app["environment"]["APP_ENV"] == "production"
    assert app["environment"]["APP_HOST"] == "0.0.0.0"
    assert app["environment"]["OUTFIT_WEB_DATA"] == "/data/web"
    assert "DEV_AUTH_EMAIL" not in app["environment"]
    assert app["build"]["additional_contexts"]["model-backends"].endswith("../model-backends}")
    assert app["volumes"] == ["outfit-data:/data"]
    assert "outfit-data" in doc["volumes"]
    assert app["networks"] == ["private"]
    assert app["healthcheck"]["test"] == ["CMD", "python", "-m", "outfit_agent.healthcheck"]
    assert app["restart"] == "unless-stopped"
    assert "env_file" not in app


def test_compose_passes_the_ai_profile_settings_and_leaves_them_off_by_default():
    env = compose()["services"]["app"]["environment"]
    for name in ("AI_PROFILE_URL", "AI_PROFILE_TOKEN", "AI_PROFILE_PAGE", "AI_PLANS_URL"):
        assert env[name] == f"${{{name}:-}}", name


def test_compose_publishes_no_ports_and_uses_a_private_bridge():
    doc = compose()
    assert doc["networks"]["private"]["driver"] == "bridge"
    for name, service in doc["services"].items():
        assert "ports" not in service, name
        assert service.get("network_mode") is None, name
        assert service["networks"] == ["private"], name


def test_compose_runs_pinned_cloudflared_after_app_is_healthy():
    tunnel = compose()["services"]["cloudflared"]
    image = tunnel["image"]
    assert image.startswith("cloudflare/cloudflared:") and DIGEST.search(image)
    assert ":latest" not in image
    assert tunnel["command"] == "tunnel --no-autoupdate run"
    assert tunnel["environment"] == {"TUNNEL_TOKEN": "${TUNNEL_TOKEN:-}"}
    assert tunnel["depends_on"] == {"app": {"condition": "service_healthy"}}
    assert tunnel["restart"] == "unless-stopped"


def test_env_example_has_a_placeholder_for_every_compose_variable():
    used = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", COMPOSE.read_text(encoding="utf-8")))
    assert {"APP_PORT", "TUNNEL_TOKEN", "APP_SECRET_KEY"} <= used
    missing = used - env_example_names()
    assert not missing, f".env.example lacks {sorted(missing)}"


def test_env_example_placeholders_are_empty_for_container_secrets():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in (
        "TUNNEL_TOKEN",
        "APP_SECRET_KEY",
        "CF_ACCESS_AUD",
        "GOOGLE_CLIENT_SECRET",
        "AI_PROFILE_TOKEN",
    ):
        assert re.search(rf"^{name}=$", text, re.MULTILINE), name
