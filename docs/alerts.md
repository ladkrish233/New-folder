# Alerts and webhooks

A **rule** compares one metric over a trailing window with a threshold and fires to the project's **webhooks**.
Everything is per project, under `/o/<org>/p/<project>/alerts` (UI) and `<base>/api/alerts`, `/webhooks`,
`/webhook-deliveries`. Admins manage rules and webhooks; anyone who can read the project sees them (the signing secret
is shown only once, when the webhook is created).

| metric | value |
|---|---|
| `error_rate` | failed spans / spans (0-1); no spans, no value, no alert |
| `p95_latency_ms` | p95 of root-span latency, as the upper edge of its histogram bucket (the open top bucket reads 60001) |
| `cost` | summed cost |
| `trace_count` | traces (a `<` rule on it is a "no traffic" alert) |

`op` is `>` or `<`. `window_s` is 3600 to 604800 and **hour-aligned**: rules read the hourly rollups, never span rows,
so a 1 h window means "the current hour and the one before it", not an exact sliding hour. `cooldown_s` (0 to 30 days)
is the minimum time between two firings of one rule.

## Scheduler

One daemon thread in the viewer process (`SCHEDULER_INTERVAL_S`, default 30, `0` = off) does three things per tick:
evaluates rules, makes the webhook delivery attempts that are due, and submits eval runs ([evals.md](evals.md)). All
state is in the catalog, so a restart loses nothing; a pending delivery is attempted on the next tick. A failing step
is logged and the others still run. Several viewer processes on one database would each evaluate (and could double
fire); run one.

## Delivery

Body (generic JSON that is also Slack-compatible, because of the top-level `text`):

```json
{"event": "alert.fired", "text": "[openlogfire] Alert 'error spike' fired in acme/app: error_rate = 0.5 (rule: > 0.2 over 1h)",
 "fired_at": 1765000000, "value": 0.5,
 "rule": {"id": 1, "name": "error spike", "metric": "error_rate", "op": ">", "threshold": 0.2, "window_s": 3600},
 "project": {"org": "acme", "slug": "app"}}
```

Headers: `X-OpenLogfire-Event`, `X-OpenLogfire-Delivery`, `X-OpenLogfire-Timestamp`, and
`X-OpenLogfire-Signature: sha256=<hex>` = HMAC-SHA256 of `"<timestamp>.<body>"` with the webhook's secret. A receiver
should recompute it over the raw body and reject old timestamps.

Verify in Python:

```python
import hashlib, hmac
def ok(secret, headers, body: bytes) -> bool:
    want = "sha256=" + hmac.new(secret.encode(), headers["X-OpenLogfire-Timestamp"].encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, headers["X-OpenLogfire-Signature"])
```

**Retries:** a network error, HTTP 5xx, 408, 425 or 429 is retried after 30 s, 2 min and 8 min (4 attempts in all).
Other 4xx and refused targets fail at once. Every attempt updates the delivery log in the UI (status, HTTP code,
attempts, error, next try). **Test webhook** sends one immediate `webhook.test` delivery with no retries and shows it
in the same log.

The signing secret must be known to the sender, so it is stored in the catalog as plain text (same trust level as the
database file) and returned once at creation. Delete and recreate a webhook to rotate it.

## Outbound request guard

Webhooks, the eval judge and OIDC discovery all go through one guard (`traceviewer/netguard.py`):

* only `http(s)`, no credentials in the URL, **redirects are never followed**;
* **always blocked:** link-local (`169.254.0.0/16`, `fe80::/10`, so the cloud metadata address), the Alibaba and AWS-IPv6
  metadata addresses, unspecified and multicast addresses, including IPv4-mapped forms;
* the check runs on every address a host resolves to **at connect time** (and the connection is made to the checked
  address), so DNS rebinding cannot swap one in; no HTTP proxy is used;
* `OPENLOGFIRE_OUTBOUND_ALLOW=host1,*.example.org`: only these hosts may be called;
* `OPENLOGFIRE_OUTBOUND_BLOCK_PRIVATE=1`: also block loopback and private ranges (recommended on a shared server;
  off by default so a self-hosted model server on the LAN works).

A webhook URL is checked when it is created and again on every attempt.

## Notification channels (Slack, Teams, email, org admins)

A channel is where alerts and the gateway health check are sent. Add them on the **Alerts** page (or `POST /api/webhooks` with `"kind"`):

| Type | Target | What is sent |
|---|---|---|
| `webhook` | URL | signed JSON (HMAC), as described above |
| `slack` | incoming-webhook URL | `{"text": "..."}` |
| `teams` | Workflows (or connector) webhook URL | an Adaptive Card message, plus `text` for older connectors |
| `email` | up to 10 addresses | plain-text email through the server's SMTP account |
| `admins` | none | email to every active owner and admin of the project's organization |

Email needs the server's SMTP settings (`OPENLOGFIRE_SMTP_HOST`, `_PORT`, `_SECURITY` = starttls/ssl/none, `_USER`, `_PASSWORD` or `_PASSWORD_FILE`,
`_FROM`); Outlook / Microsoft 365 uses `smtp.office365.com`, port 587, starttls. Without a host, `email` and `admins` channels cannot be created. A failed
send is retried with backoff like any delivery and shown in the delivery log. Tested only against local fake receivers and a fake SMTP server, not against
Slack, Teams, Outlook or a real relay: send a test from the page first (the Teams card format in particular follows Microsoft's documented Workflows
shape, unverified here).

**Health check interval.** On the Gateway page an admin sets how often the models are checked (hours, 0 = off; default 24 or
`OPENLOGFIRE_GATEWAY_HEALTH_HOURS`). Failures and recoveries go to the project's channels.


## SQL alerts

Like Logfire's alerts: a rule can be a **SQL query** that runs on a schedule and fires when it returns **at least one row**. On the Alerts page choose
*New SQL alert*: a name, a look-back window (1h, 6h, 24h, 7d), how often to run (1 to 1440 minutes), a cooldown, and the query over the `records` and
`traces` tables (see the SQL Workbench for the columns). The query is run once when you create the rule, so a typo is reported immediately; a rule whose query
later fails shows the error and does not fire. The notification carries the first five rows (`rows`) and the query. API: `POST /api/alerts` with
`{"name", "sql", "sql_window", "interval_min", "cooldown_s"}`. Same channels, cooldown and delivery log as the metric rules.
