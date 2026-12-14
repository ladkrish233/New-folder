# LLM-as-judge evals

An **eval** is a judge prompt using `{{input}}` and `{{output}}`, a score type (numeric, boolean, categorical), a
sampling rate and a trace filter (service, tag, user, name contains, errors only). It scores traces and writes the
result as an ordinary score with `source = "eval"` and author `eval:<name>`, so scores filter and chart like any other.

> **Tested only against a local fake OpenAI-compatible server.** It has not been run against OpenAI, Azure, vLLM,
> Ollama or any other real provider. Treat the first real run as a trial.

The `evals` extra (`pip install "openlogfire[evals]"`) pulls in no packages: the judge is called with the standard
library, so nothing else is required. The extra exists so the feature has a stable name to install.

## Configure the judge (environment, not the UI)

| variable | meaning |
|---|---|
| `OPENLOGFIRE_JUDGE_URL` | base URL (`https://host/v1`) or the full `.../chat/completions` URL of any OpenAI-compatible server |
| `OPENLOGFIRE_JUDGE_KEY` | API key, sent as `Authorization: Bearer` (or `OPENLOGFIRE_JUDGE_KEY_FILE`: a path, e.g. a Docker secret) |
| `OPENLOGFIRE_JUDGE_MODEL` | default model; an eval may set its own |
| `<name>__<PROJECT_SLUG>` | the same variable with a suffix overrides it for one project (upper case, `-` as `_`): `OPENLOGFIRE_JUDGE_URL__MY_APP` |

**The key is env-only.** Encrypting it in the database would need a crypto dependency, so it is never stored, never
shown by the API or UI, and never logged (error messages carry the HTTP status, not headers or bodies). Without a URL,
evals can be saved but do not run, and the page says so.

## How it runs

Runs are jobs (`run_eval`, the same runner and `/api/jobs` as exports).

* **New traces**: the scheduler (see [alerts.md](alerts.md)) submits a run for each enabled eval about every 30 s. It
  judges traces that started after the eval's cursor (set to "now" when the eval is created), once they have been
  quiet for 10 s, up to 25 per run, honouring the sampling rate. The cursor advances past each handled trace; if the
  judge fails, the run stops with the cursor on the failed trace and retries after 5 minutes.
* **On demand over a dataset**: UI "Run on dataset", or `POST /api/jobs` with
  `{"kind": "run_eval", "params": {"eval_id": 1, "dataset_id": 2}}`. The item's input and expected output go to the
  judge; the score is attached to the item's `trace_id`, so an item without a live trace is skipped. Re-running adds
  new scores (it does not replace earlier ones). Up to 1000 items per run; three failures in a row stop it.

The result file of a run is `{"scored", "skipped", "errors", "last_error"}`.

The judge gets a short system instruction per score type ("reply with only a number" and so on) and your prompt with
the two variables filled (each cut to 8000 characters). The reply is parsed: first number, first true/false word, or
first line as a label. A reply that does not fit counts as an error, not a score.

## Things to know

* **Trace content leaves the viewer** for the judge endpoint. Point it at a server you trust, and use filters or a low
  sampling rate for sensitive traces. Trace text is untrusted input to the judge (prompt injection can skew a score).
* Outbound calls go through the [SSRF guard](alerts.md#outbound-request-guard).
* Roles: admins create, pause, delete and run evals; everyone who can read the project sees them.
* A backlog of more than 500 unjudged traces skips the oldest ones (it looks at the newest 500 past the cursor).

## API

`GET /api/evals` (also says whether a judge is configured), `POST /api/evals`
`{name, judge_prompt, score_type, sample_rate?, filter?, model?}`, `PATCH /api/evals/{id}` `{enabled}`,
`DELETE /api/evals/{id}`.
