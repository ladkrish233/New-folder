# Single sign-on (OpenID Connect)

Authorization-code flow with PKCE (S256) against one configured issuer. Server mode only (`OPENLOGFIRE_AUTH=1`);
password login keeps working. The `sso` extra (`pip install "openlogfire[sso]"`) pulls in no packages: discovery,
the token call and the ID-token signature check use the standard library.

> **Tested only against a local fake IdP** (`tests/fake_idp.py`). It has not been run against Okta, Entra ID, Google,
> Keycloak, Auth0 or any real provider. Try it with a test tenant first.

## Configure

| variable | meaning |
|---|---|
| `OIDC_ISSUER` | issuer URL; `<issuer>/.well-known/openid-configuration` must exist. Must be `https` (plain `http` only for `localhost`) |
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | the client you registered (secret may come from `OIDC_CLIENT_SECRET_FILE`; none = public client, PKCE only) |
| `OPENLOGFIRE_PUBLIC_URL` | external base URL of the UI, e.g. `https://traces.example.com`. Register `<it>/auth/oidc/callback` as the redirect URI |
| `OIDC_SCOPES` | default `openid email` |
| `OIDC_DEFAULT_ORG`, `OIDC_DEFAULT_ROLE` | org slug that **new** SSO users join, and their role (`viewer` default; `admin`, `member` or `viewer`, never `owner`). Empty org = no auto-provisioning |
| `OIDC_ALLOWED_DOMAINS` | comma list; only these email domains may sign in |

The login page then shows **Sign in with SSO** (`/auth/oidc/login`, optional `?next=` local path).

## What is verified

* a signed, short-lived cookie ties the callback to the browser that started the flow; `state` must match it;
* the code is exchanged with the PKCE verifier (`client_secret_post` when a secret is set);
* ID token: **RS256 only** (`none`, `HS*` and EC are refused), signature checked against the issuer's JWKS (a key
  under 2048 bits is refused; an unknown `kid` refetches the JWKS once, at most every 30 s), `iss`, `aud` (and `azp` when
  `aud` has several entries), `exp` and `nbf` with 60 s leeway, `nonce`, non-empty `sub`.
  The RSA check is a public-key operation done with plain integers and compares the whole padded block, so it needs no
  crypto package. Providers that sign only with ES256 are not supported.
* discovery and token calls use the [outbound guard](alerts.md#outbound-request-guard); the IdP's error body is never
  shown to the user.

## Mapping to users

1. a known `(issuer, sub)` signs in as its user;
2. otherwise the **verified** email (`email_verified: true` is required) is matched to an existing user, and the
   identity is linked. An unverified or missing flag is refused, so an IdP user cannot take over a local account by
   claiming its address;
3. otherwise, if `OIDC_DEFAULT_ORG` is set, a user is created and added to that org with `OIDC_DEFAULT_ROLE`.
   Its password is unusable until one is set; otherwise sign-in is refused with "ask an administrator".

Disabled users are refused. Roles of existing users are never changed by SSO (no group mapping).

## Requiring SSO

**Settings, Organization, Single sign-on** (owner): "Require SSO for members of this organization". While on, members
who are not owners cannot sign in with a password (HTTP 403 with a message). **Owners keep their password as a
break-glass login**, so a broken IdP cannot lock an organization out. Sessions that already exist are not ended. The
switch cannot be turned on while OIDC is not configured on the server.

## Limits

One issuer per server. No logout at the IdP (sign-out ends only the viewer session), no refresh tokens, no group or
role claims, no SCIM.
