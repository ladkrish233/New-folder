# Security model

- **Modes.** Local mode (default, loopback only, no login) answers only to `localhost`, `127.0.0.1` and `[::1]`
  Host headers (DNS-rebinding guard). Server mode (`OPENLOGFIRE_AUTH=1`) has accounts, sessions and tokens.
- **Tenancy.** Every route is scoped to an organization and project; anything outside your memberships is a 404.
  Spans live in per-project shard files. Write tokens ingest into one project; read tokens read one project;
  neither can start jobs or change settings.
- **Browsers.** Sessions are `HttpOnly; SameSite=Lax` (set `OPENLOGFIRE_COOKIE_SECURE=1` behind HTTPS). Forms carry a
  CSRF token; cookie-authenticated JSON writes need `X-CSRF-Token` (the page's script sends it). State-changing
  requests with a foreign `Origin` are refused. Responses carry CSP, `X-Frame-Options`, `nosniff` and
  `Referrer-Policy: same-origin`.
- **Passwords and tokens.** scrypt passwords; tokens stored as SHA-256. Failed logins are limited per email+IP, per IP
  and globally. A temporary password only opens the account page until changed.
- **Outbound calls** (webhooks, judge, OIDC, gateway) go through one guard: no link-local/metadata, and in server
  mode no private, loopback, CGNAT, NAT64 or 6to4 addresses unless the host is listed in
  `OPENLOGFIRE_OUTBOUND_ALLOW`. No redirects, no proxies, the checked IP is the one connected to.
- **Known limits.** Webhook signing secrets are stored in plain text (the sender needs them). The judge/gateway
  provider key is env-only. Login limiter state is per process. Not externally audited; no dependency CVE scan
  is run in CI.

Report vulnerabilities privately to the maintainer rather than in a public issue.

## Audit log and roles

Server mode records sensitive changes in an **audit log** (Settings, Audit log, admins and owners): who (email), what (`member.role`, `token.create`,
`gateway.credential.rotate`, `gateway.limits`, `alert.create`, `org.sso`, `project.delete` and so on), a target made of ids and slugs, the client address and
the time. Only successful changes are recorded, and **request bodies never are**, so keys, passwords and tokens cannot appear in it. Events are kept for a year.
The address is the connection's peer (behind a reverse proxy, the proxy). A new sensitive route has to be added to `audit.RULES` to be recorded.
The **Roles** page lists what viewer, member, admin and owner can do; roles are fixed levels, there are no custom roles.
