"""First-boot admin from OPENLOGFIRE_INIT_* (docker compose up is the whole setup)."""

from traceviewer.admin_cli import bootstrap
from traceviewer.tenancy import Accounts


def test_bootstrap_creates_admin_org_project_once(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    monkeypatch.setenv("OPENLOGFIRE_INIT_EMAIL", "Boss@Example.com")
    monkeypatch.setenv("OPENLOGFIRE_INIT_PASSWORD", "a-long-password-1")
    monkeypatch.setenv("OPENLOGFIRE_INIT_ORG", "Acme")
    assert "boss@example.com" in bootstrap(db)
    acc = Accounts(db)
    assert acc.authenticate("boss@example.com", "a-long-password-1")
    o = acc.org_by_slug("acme")
    assert o is not None and acc.project(o["id"], "default") is not None
    acc.close()
    assert bootstrap(db) is None  # users exist: a restart changes nothing


def test_bootstrap_needs_both_variables(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENLOGFIRE_INIT_EMAIL", raising=False)
    monkeypatch.setenv("OPENLOGFIRE_INIT_PASSWORD", "a-long-password-1")
    assert bootstrap(str(tmp_path / "t.db")) is None


def test_bootstrap_rejects_a_short_password(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENLOGFIRE_INIT_EMAIL", "a@b.io")
    monkeypatch.setenv("OPENLOGFIRE_INIT_PASSWORD", "short")
    assert bootstrap(str(tmp_path / "t.db")) is None  # logged, never crashes the server
