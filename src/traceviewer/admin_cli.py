"""CLI helpers operating directly on the viewer's database (no running server needed)."""

from __future__ import annotations

import getpass
import os
import sys

from .tenancy import Accounts, Conflict


def _password(email: str) -> str:
    pw = os.environ.get("OPENLOGFIRE_ADMIN_PASSWORD")
    if pw:
        return pw
    if not sys.stdin.isatty():
        raise Conflict("no password: set OPENLOGFIRE_ADMIN_PASSWORD or run in a terminal")
    pw = getpass.getpass(f"Password for {email}: ")
    if pw != getpass.getpass("Repeat password: "):
        raise Conflict("passwords do not match")
    return pw


def admin_create(db_path: str, email: str, org: str | None) -> str:
    """Create a user plus an organization they own. An existing user only gains a new organization."""
    acc = Accounts(db_path)
    try:
        user = acc.user_by_email(email)
        uid = user["id"] if user else acc.create_user(email, _password(email))
        o = acc.create_org(org or email.split("@")[0], uid)
        return f"user {email.strip().lower()} owns organization '{o['name']}' (slug {o['slug']})"
    finally:
        acc.close()


def _project(acc: Accounts, ref: str):
    org_slug, _, slug = ref.partition("/")
    o = acc.org_by_slug(org_slug) if slug else None
    p = acc.project(o["id"], slug) if o else None
    if p is None:
        raise Conflict(f"unknown project {ref!r} (expected <org-slug>/<project-slug>)")
    return p


def project_create(db_path: str, org_slug: str, name: str) -> str:
    acc = Accounts(db_path)
    try:
        o = acc.org_by_slug(org_slug)
        if o is None:
            raise Conflict(f"unknown organization {org_slug!r}")
        p = acc.create_project(o["id"], name)
        return f"project {o['slug']}/{p['slug']} created"
    finally:
        acc.close()


def token_create(db_path: str, project: str, read: bool, name: str) -> str:
    acc = Accounts(db_path)
    try:
        _, token = acc.create_token(_project(acc, project)["id"], "read" if read else "write", name)
        return token  # stdout is just the token, so it can be captured in a script
    finally:
        acc.close()
