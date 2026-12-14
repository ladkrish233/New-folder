"""Static checks for the shipping artifacts (no Docker required)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(name: str) -> str:
    path = ROOT / name
    assert path.is_file(), f"{name} should exist"
    return path.read_text(encoding="utf-8")


def test_dockerfile_uses_python_312_slim():
    dockerfile = _read("Dockerfile")
    assert re.search(r"^FROM python:3\.12\.\d+-slim$", dockerfile, re.M)


def test_dockerfile_installs_requirements():
    dockerfile = _read("Dockerfile")
    assert "requirements.txt" in dockerfile


def test_dockerfile_runs_as_non_root():
    dockerfile = _read("Dockerfile")
    user_lines = [
        line for line in dockerfile.splitlines()
        if line.strip().upper().startswith("USER ")
    ]
    assert user_lines, "Dockerfile must switch to a non-root USER"
    assert user_lines[-1].split()[-1].lower() not in {"root", "0"}


def test_dockerfile_exposes_both_ports():
    dockerfile = _read("Dockerfile")
    expose = " ".join(
        line for line in dockerfile.splitlines() if line.upper().startswith("EXPOSE")
    )
    assert "4318" in expose
    assert "8080" in expose


def test_dockerfile_healthcheck_uses_python_not_curl():
    dockerfile = _read("Dockerfile")
    assert "HEALTHCHECK" in dockerfile
    assert "/healthz" in dockerfile
    health = "\n".join(
        line for line in dockerfile.splitlines() if "HEALTHCHECK" in line or "healthz" in line
    )
    assert "curl" not in health.lower()
    assert "python" in health.lower()


def test_compose_mounts_data_volume_with_env_defaults():
    compose = _read("docker-compose.yml")
    assert "/data" in compose
    assert "DB_PATH" in compose
    assert "OTLP_LISTEN_ADDR" in compose
    assert "UI_LISTEN_ADDR" in compose


def test_readme_has_quickstart():
    readme = _read("README.md")
    assert "docker run" in readme
    assert "docker compose" in readme or "docker-compose" in readme
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" in readme
    assert "http://localhost:4318" in readme


def test_readme_states_framework_agnostic_and_traces_only():
    readme = _read("README.md").lower()
    assert "framework-agnostic" in readme or "any opentelemetry" in readme
    assert "traces-only" in readme or "traces only" in readme
    assert "audio" in readme


def test_publish_workflow_targets_ghcr_on_tags():
    workflow = _read(".github/workflows/publish.yml")
    assert "tags:" in workflow
    assert "ghcr.io" in workflow
    assert "linux/amd64" in workflow


def test_dockerignore_exists():
    assert (ROOT / ".dockerignore").is_file()


def test_gitignore_covers_local_artifacts():
    gitignore = _read(".gitignore")
    for pattern in (".venv", "__pycache__", "*.pyc"):
        assert pattern in gitignore
    assert ".pytest_cache" in gitignore or ".pytest_cache/" in gitignore


def test_ui_assets_are_packaged():
    pyproject = _read("pyproject.toml")
    assert "package-data" in pyproject and "templates" in pyproject and "static" in pyproject


def test_runtime_requirements_are_pinned_and_exclude_test_tools():
    runtime = _read("requirements.txt").splitlines()
    assert all("==" in line for line in runtime if line.strip())
    assert not any(line.startswith(("pytest", "httpx")) for line in runtime)
    dev = _read("requirements-dev.txt")
    assert "-r requirements.txt" in dev and "pytest==" in dev and "httpx==" in dev


def test_client_package_is_tiny_and_separate():
    client = _read("client/pyproject.toml")
    assert 'name = "openlogfire"' in client
    deps = client.split("dependencies = [", 1)[1].split("]", 1)[0]
    assert "opentelemetry-sdk" in deps and "opentelemetry-exporter-otlp-proto-http" in deps
    for heavy in ("fastapi", "uvicorn", "jinja2", "opentelemetry-proto", "pydantic-ai"):
        assert heavy not in deps
    assert "pydantic-ai" not in client.split("[project.optional-dependencies]", 1)[1]
    assert (ROOT / "client/src/openlogfire/__init__.py").is_file()
    assert 'name = "openlogfire-viewer"' in _read("pyproject.toml")


def test_names_use_openlogfire():
    assert "ghcr.io/ladkrish233/openlogfire" in _read("docker-compose.yml")
    assert "pip install openlogfire" in _read("README.md")
    assert "Not affiliated with Pydantic or Logfire." in _read("README.md")
