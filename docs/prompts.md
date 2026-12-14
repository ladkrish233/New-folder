# Prompt management

Named prompts with **immutable numbered versions** and movable **labels** (for example `production`). A version is a
text template or a chat (a list of `{role, content}`); `{{variable}}` placeholders are listed with it. Stored in the
catalog (small, project-wide, outlives trace retention). Routes live under `/o/<org>/p/<project>/`.

| | who |
|---|---|
| read (UI, API, client helper) | viewer, or the project's **read token** |
| create a version, move or remove a label | member |
| delete a prompt | admin |

`latest` always means the newest version and cannot be assigned as a label. Versions are never edited: saving makes
the next number, and labels given at that moment move to it. Names are `A-Za-z0-9._-` (up to 100), labels `a-z0-9._-`
(up to 50). A template is limited to 100,000 characters.

## API

All under `<base>/api` (`base` = `/o/<org>/p/<project>`; the bare `/api/...` path also works with a read token).
Writes send `application/json`.

| call | |
|---|---|
| `GET /prompts` | name, latest version, labels |
| `POST /prompts` `{name, type: "text"\|"chat", template, message?, labels?}` | new version (the prompt is created with its first) |
| `GET /prompts/{name}?label=\|version=` | one version; with neither, the latest |
| `GET /prompts/{name}/versions` | every version with its labels |
| `GET /prompts/{name}/diff?a=1&b=2` | unified diff (chat compared message by message) |
| `PUT /prompts/{name}/labels/{label}` `{version}` / `DELETE` | move / remove a label |
| `DELETE /prompts/{name}` | admin |

## UI

**Prompts** in the top bar: list, create, and a prompt page with the version table (labels, variables, note, author),
a label form per version, a diff picker, the latest template, and a "new version" form prefilled with the latest.

## Client

```python
import openlogfire

p = openlogfire.get_prompt("support-agent", label="production")   # cached for 60 s
text = p.compile(customer="Ann")                                   # str, or a list of messages for a chat prompt
```

Settings: `ui_url=` or `OPENLOGFIRE_UI_URL` (default: the auto-started local viewer), `token=` or
`OPENLOGFIRE_READ_TOKEN` (the project's **read** token, not the write token), `project=` or `OPENLOGFIRE_PROJECT` for
a local-mode project, `ttl=` seconds. If the viewer is unreachable (or answers 5xx) after the cache expires, the stale
copy is served; with nothing cached, `openlogfire.PromptError` is raised. A missing variable raises `KeyError`; extra
variables are ignored; substituted values are not expanded again.

`compile()` inside an active span sets `openlogfire.prompt.name` and `openlogfire.prompt.version` on it, so the span's
**Arguments** panel shows which version produced a call.

Stdlib only (`urllib`); no new dependency.
