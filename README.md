<div align="center">

# Capy

**Mission control for your Claude Code sessions.**

Monitor every project, understand what Claude is doing, respond to approvals, and keep conversations moving—from one real-time web dashboard.

[Documentation](https://ciknight.github.io/cc-session/) · [English](README.md) · [简体中文](README.zh-CN.md)

[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Managed with uv](https://img.shields.io/badge/managed%20with-uv-6C4CF1)](https://docs.astral.sh/uv/)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen)](#contributing)

</div>

## Why Capy?

Claude Code is great at running tasks. Once several sessions are active, keeping track of them becomes the hard part: Which one is still working? Which one needs approval? What did that agent finish? Where did that long conversation go?

**Capy puts those answers in one place.** It watches your existing Claude Code transcripts, turns them into a live multi-project dashboard, and lets you continue or host conversations directly from your browser.

- **See everything at a glance** — sessions grouped by project, with working, idle, and stale states.
- **Know what is happening** — inspect messages, tool calls, diffs, tasks, subagents, models, Git branches, and token usage.
- **Keep work moving** — send follow-ups, queue messages while Claude is busy, interrupt a turn, or start a new session.
- **Reuse prompts** — save prompt templates on the server and insert them into the composer from any device.
- **Stay in control** — handle permission requests and `AskUserQuestion` prompts in the browser.
- **Use it anywhere on your trusted network** — a responsive interface works on desktop and mobile, with live updates over SSE.
- **Build on top of it** — consume the JSON API, SSE event stream, or optional webhooks in your own tools.

## Highlights

| Capability | What you get |
| --- | --- |
| **Live session dashboard** | Automatic discovery, incremental updates, project grouping, starred projects on top, search, filters, unread replies, session pinning, aliases, and archiving. |
| **Rich conversation view** | Markdown responses, user messages, images, tool results, diffs, task lists, and subagent activity in a readable chat interface. |
| **Persistent hosted sessions** | A long-running `stream-json` Claude process with streaming text, image attachments, queued follow-ups, model selection, effort controls, and interruption. |
| **Flexible approvals** | Choose browser-based approval, Claude CLI permission handling, or automatic approval per hosted session. |
| **Fast on large histories** | Incremental JSONL parsing, persistent scan caching, multi-process backfill on cold start, lazy subagent loading, and paginated message windows. |
| **Self-contained frontend** | Local frontend assets with no external CDN required; the backend uses Python, Jinja2, and psutil. |
| **Alerts and chime** | Alerts for new replies, pending approvals, and failures: in-page toasts while the tab is visible, browser notifications while it is hidden (with short-turn filtering), plus a chime; the tab title shows unread and pending-approval counts. |
| **System panel** | Host CPU and memory, optional sleep/timed sleep/restart, keep-awake while sessions work (Windows), and orphaned-process cleanup. |
| **Configuration** | Manage connections, model profiles, native settings and reversible terminal snapshots independently. Choose a session model without writing project files. Inspect plugins, permission rules and language by scope. |

## Quick start

Python 3.9+ is required; Claude Code is needed only to send messages or host sessions. Monitoring transcripts does not start Claude.

```bash
git clone https://github.com/ciknight/cc-session.git
cd cc-session
python -m venv .venv
# Linux: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install .
capy serve
```

Open http://127.0.0.1:8765. Profile initialization is optional for the dashboard: run `capy init` only when needed. Alternatively install from the checkout with `uv tool install .` or `pipx install .`. Offline distribution needs a locally built wheel and locally available dependencies. This project is not published to PyPI; do not install by package name.

> The API has **no authentication** and can execute tools, change settings and control host power. Never expose it publicly or on an untrusted network. For a trusted LAN explicitly use `capy serve --host 0.0.0.0` and protect the network yourself.

## Choose your workflow

| Mode | Best for | How it works |
| --- | --- | --- |
| **Monitor** | Watching sessions already running in terminals | Incrementally reads Claude Code transcript files without changing them. |
| **One-shot messaging** | Occasional browser follow-ups | Runs one `claude -p --resume` turn per message, with per-session queuing. |
| **Hosted session** | Long-running, interactive work | Keeps a persistent Claude process alive for streaming (including the live tail of a running command's output), queued messages, approvals, and live control; follow-ups sent while busy go straight to the CLI and are absorbed between tool rounds. |

When hosting an existing session, exit its terminal process first so two processes do not write to the same conversation.
Mid-turn absorption of follow-ups relies on a recent Claude Code CLI; older versions fall back to the CLI's own queue and still work.

Hosted sessions default to the **`full`** approval mode, which automatically approves permission requests. Switch to **`ask`** in the session view when you want to review each request, **`auto`** to use Claude Code's own permission mode, **`plan`** for read-only planning (the plan arrives as an approval card), or **`acceptEdits`** to let file edits through automatically. `ask` only shows requests that Claude Code itself would ask for: allow rules or a `bypassPermissions` default in your Claude Code settings mean nothing reaches the approval card.

If the service stops while a hosted turn is still running, the session is marked **interrupted** after the restart and its session view offers **Resume** (re-host the session and send a continue prompt) or **Dismiss**. Nothing is resumed automatically.

## Configuration

The Claude root is `CLAUDE_CONFIG_DIR` (default `~/.claude`). Capy stores profiles and `config.toml` under `<Claude root>/.capy/`, persistent dashboard state in `data/`, scan cache in `cache/`, runtime files in `runtime/`, and Windows logs in `logs/`. Claude transcripts and settings stay in their original locations. Old `~/.cc-switch` and `~/.claude/claude-sessions` data are not automatically migrated or read; retain them and plan a separate offline transfer before switching.

Let `capy serve` create the private directory before editing configuration (Linux: directories `0700`, private files `0600`). `<Claude root>/.capy/config.toml` is optional. Explicit CLI options override the file, then built-in defaults apply. Restart after changes. Invalid TOML, unknown keys or invalid values prevent startup without exposing values.

```toml
[server]
host = "127.0.0.1"
port = 8765
[monitor]
interval = 1.0
refresh = 3.0
stale = 300
scan_subagents = false
[claude]
bin = "claude"
args = []
message_timeout = 600
permission_timeout = 1800
[logging]
max_size_mb = 10
backup_count = 5
```

Relative `CLAUDE_CONFIG_DIR` paths are resolved in Capy’s startup directory, not in each project. On Linux, check permissions after editing: `config.toml`, `base.json`, `private.json`, profiles, backups, and temporary settings must not grant group or other access. Capy does not silently change permissions on existing private files.

Allowed ranges (inclusive, in seconds): `interval` 0.1–3600, `refresh` 1–3600, `stale` 1–604800, `message_timeout` 1–86400, and `permission_timeout` 0–86400 (0 waits indefinitely). Only `interval` and `refresh` accept fractions. Windows log rotation accepts `max_size_mb` of 1–100 MiB and `backup_count` of 1–20.

See `capy serve --help` for options including `--webhook` and `--claude-args`. `capy status` reports model configuration, not service status.

### Choose a model without changing project files

New sessions start with **默认**: Claude Code loads its own settings, with no profile injected. This does not imply a direct connection to Anthropic. Source hints in parentheses (project/global/mixed) only describe where the default comes from; undetermined sources show **默认（未知）**. The model selector defaults to **默认（由 Claude 决定）** or the resolved default model. With a profile selected, it lists Opus, Sonnet, Haiku and Fable options from that profile's `families` mappings (shown as `Family: model-id`; different families with the same ID are listed separately), plus a custom model ID.

Use **全局配置 → 连接** or `capy init` to register a URL and token pair. Under **模型配置**, create or copy a profile per connection. Platforms must expose a Claude Code compatible API. An example using placeholder IDs:

```json
{"version":2,"connection":"gateway","model":"model-a","families":{"opus":"model-a","sonnet":"model-b","haiku":"model-c","fable":"model-d"}}
```

The optional `families` mappings (opus, sonnet, haiku, fable) both write `ANTHROPIC_DEFAULT_<FAMILY>_MODEL` and generate the session model options. Omitted families are not listed; without any mappings the selector only offers Default and Custom. Profiles may also specify `effort` and supported `options`, not arbitrary settings. Existing v2 `models`, `subagentModel` and `options.API_TIMEOUT_MS` are retired: reads leave files untouched and saving removes them.

```bash
capy list                     # List profiles
capy env --print gpt          # Redacted preview, no launch
capy env gpt                  # One terminal launch
```

Sessions remember their own selections. Stop hosting before changing profiles; this clears the session model override. Changing only the model takes effect on the next send. Resolve any credential or model conflicts in native settings, snapshots or extra `--settings` before launching. If the first message ran but binding failed, **do not resend it**; check the transcript and explicitly reselect the intended profile.

**Upgrade:** `capy default` and project/global defaults are retired. Old choices are preserved only to detect changes in destination. Confirm the configuration before continuing affected sessions. Never run old and new writers against the same configuration directory.

### Project settings and terminal snapshots

To turn off a plugin in just one project, disable it in the project's local settings and confirm the preview. Inheriting removes only that scope's entry. The dashboard checks local, shared project, then user settings for each plugin ID; managed policies or explicit flags can still change the runtime result. Check the target path: shared settings may affect the team. Edit permission entries in their own scope. To add or edit executable hooks in a local editor, run `capy environment local --edit`. Substitute `user` or `project` for `local` to edit user or shared settings. `capy template apply` applies the optional `base.json` template to user settings only, independently of model selection.

Use `capy use <profile>` (user) or `capy local <profile>` (project local) only to configure direct `claude` launches. **Both persist credentials in native settings.** Check the preview before confirming. Use `--undo` on the corresponding command to restore original values. Review manual changes before resolving conflicts: `--forget` abandons tracking without removing credentials. Reapply a snapshot after updating its profile or connection.

**Upgrading:** v2 does not load or migrate legacy free-form profiles. Stop the service, privately back up `.capy/` and native settings, move aside the old `private.json`, `profiles/`, `profiles.manifest.json` and `base.json` as indicated, then initialize and reselect profiles. Do not delete the entire `.capy/` directory: it holds dashboard state too. Compare native files against backups for leftover plugins, permissions, hooks and model variables, especially local settings that override shared settings. Protect backups and `snapshots/` as credentials.

Keep `CLAUDE_CONFIG_DIR` outside Git working directories. If it must be inside one, ignore `.capy/` (including backups) and any credential-bearing `settings.json` before use and verify they are not tracked. Ignore the project’s `.claude/settings.local.json` separately. Capy checks the actual staging path before writing sensitive files. If cleanup leaves a `.capy-*` staging directory behind, keep its `.gitignore` until you have safely dealt with the files inside.

If a save or sync returns `409`, refresh and review external edits before retrying. Capy rechecks each file just before replacement, but a small race window remains between the check and the replacement. Initialization and sync can update multiple files; a conflict does not roll back earlier writes.

## Login service and troubleshooting

Installation does not register a service automatically. Stop the foreground dashboard before starting the login service.

```sh
capy doctor
capy service install
capy service start
capy service status
capy service logs
```

`capy service install` registers login startup; `capy service start` starts it now, and `capy service status`, `logs`, `stop`, `restart`, and `uninstall` manage it. `capy doctor` performs read-only diagnostics. Windows uses a current-user scheduled task; Linux requires a working `systemctl --user` bus and uses `journalctl --user` for logs. No sudo or linger is configured. Windows logs are under `.capy/logs/`.

On Linux, a runtime-only enable does not ensure startup on the next login. Run `capy service install` for persistent enablement. On Windows, check the current user’s logon trigger in Task Scheduler if it is disabled or has changed. Capy will not silently overwrite a modified task.

When `server.host` in `config.toml` is not `127.0.0.1` on Windows, `capy doctor` performs a read-only check for an applicable inbound Windows Firewall allow rule for the configured port and prints a `New-NetFirewallRule` command to run manually in an elevated PowerShell when none is found. The background service runs under `pythonw.exe`, so a rule that only allows `python.exe` is not enough; Capy never modifies firewall rules itself.

Stopping or restarting rejects new work and cancels queued one-shot messages. Running one-shot commands get about three seconds to finish before Capy terminates remaining direct child processes. Shutdown has a 30-second budget and reports a timeout. Let long-running work finish before restarting. Background logs retain service status, route categories, task outcomes, and error categories, not raw requests, model errors, or arbitrary output. Existing logs are not scrubbed retroactively.

Login service PATH and proxy settings may differ from your shell. Set `[claude].bin` to an absolute path if needed, and ensure required proxy and Windows Git Bash settings are available. Without the CLI, transcript monitoring still works but hosted messaging does not. If registration or the user bus is unavailable, run `capy serve` in the foreground. Do not share credentials when reporting logs.

Before replacing or removing the Python environment bound to a service, stop and uninstall the service, then reinstall and register again. Upgrading or removing the package does not automatically delete `.capy` data or logs; back them up securely and remove them separately only if desired. Stop the old monitor before switching: old versions do not honor the new single-instance lock.

Upgrade or remove the package in the same virtual environment. Removing the service does not uninstall the Python package:

```sh
capy service uninstall
# Upgrade from the updated checkout
python -m pip install --upgrade .
# Or remove this installation (verify its location with pip show capy first)
# python -m pip uninstall capy
```

## JSON API, SSE, and webhooks

The dashboard is only one client of the service. You can use the same live data in scripts, notification tools, or another UI.

| Endpoint | Purpose |
| --- | --- |
| `GET /sessions` | List session summaries; use `?full=1` for details or `?include_subagents=1` to load subagents. |
| `GET /sessions/<id>` | Get one session, including tasks, subagents, interactions, hosted state, and the live output of running commands (`live_outputs`). |
| `GET /sessions/<id>/messages` | Read paginated conversation messages (`limit`, `before`, `from`). |
| `GET /events` | Subscribe to the SSE stream; `?session=<id>` filters to one session. |
| `GET /interactions` | List pending permission and question interactions. |
| `GET /config/state?cwd=…` | Get configuration and `launch_options` for a registered directory or grouped project root. |
| `POST /sessions/<id>/message` | Queue or send a message with `text`, both versions below, and optional `images`. |
| `POST /new` | Start a new one-shot session in a project directory. |
| `POST /hosted` | Start or resume a persistent hosted session. Concurrent starts for the same session return 409. |
| `GET /hosted/list` | List hosted processes as JSON, including recent exits. `GET /hosted` serves HTML. |
| `GET /usage/stats` | Daily, model, and project totals. `warning` indicates unavailable history or legacy totals that cannot be reconciled exactly. |
| `GET /file?path=…&download=1` | Download original bytes without the text preview limit. |
| `GET /sessions/<id>/jobs` | Inspect running, queued, and recently completed jobs. |
| `POST /sessions/<id>/interrupt` | Interrupt the active hosted turn and clear its queued messages. |
| `POST /sessions/<id>/approval` | Set `ask`, `auto`, `full`, `plan`, or `acceptEdits` approval mode. |
| `POST /sessions/<id>/resume` | Re-host a session whose hosted turn did not finish and send a continue prompt (at most 3 times per session in 5 minutes). |
| `POST /sessions/<id>/dismiss-interrupted` | Dismiss the "interrupted turn" marker of a session. |
| `POST /sessions/<id>/effort` | Set hosted effort to `low`, `medium`, `high`, `xhigh`, `max`, or `default`. |
| `GET /jobs/<id>` | Query a messaging job. |
| `GET /healthz` | Scanner thread health and last successful scan time. |
| `GET /projects/starred` | Read starred projects (with `revision`); `POST` with `{"cwd":"...","starred":true}` to toggle. |
| `GET /system` | Host CPU, memory, sleep-timer, keep-awake, and orphaned-process status. |

Send both `revision` and `launch_revision` with `/new`, `/hosted` and the session endpoints `/message`, `/resume` and `/model`. For an existing session, get both fields from `GET /sessions/<id>`. For a new session, use `revision` from `GET /config/state?cwd=…` and the `launch_revision` of the matching `launch_options` entry (`native` or `profile:<name>`). `POST /config/choice` now accepts only `scope:session`, `sid`, `revision` and `choice` (mode `native` or `profile`). When session details include a non-null `legacy_change`, also send `confirm:true` and the chosen `confirmation_options` entry’s `launch_revision`. Resolve missing versions before sending. On 409, refresh and check the destination rather than retrying automatically.

Use `expected_hosted_id` on `/message` to require a particular process, or `null` to require one-shot execution. A mismatch returns 409. Omit the field for automatic routing. If the approval preferences are unreadable, repair the file and restart before re-hosting. Resume and dismiss accept `started_at` to match a specific interrupted turn; resume is unavailable during backfill.

Reload recent messages when `generation` changes. The optional `reconcile` query takes up to 100 comma-separated tool IDs and returns matching parts in `updates`, even if the message count has not changed.

The composer accepts pasted or selected PNG, JPEG, GIF, and WebP images; new, one-shot, and hosted messages can be image-only.
The API accepts `images: [{"media_type":"image/png","data":"<raw base64>"}]`, up to 8 images,
3.75 MiB of raw data per image, and 20 MiB in total.

For example:

```bash
curl http://127.0.0.1:8765/sessions
curl -N http://127.0.0.1:8765/events
```

## How it works

```text
~/.claude/projects/*/*.jsonl
              │
              ▼
   incremental polling + scan cache
              │
              ▼
         capy serve ──────────► JSON API / SSE / webhooks
              │
              ▼
     responsive web dashboard
              │
              ├──► claude -p --resume       (one-shot)
              └──► persistent stream-json  (hosted)
```

Capy reads the transcript files Claude Code already writes. It maintains per-file offsets, handles partial lines, caches validated scan state across restarts, and parses conversation messages only when requested. Subagent transcripts are lazy-loaded by default.

The monitoring path does not rewrite your transcripts. Session organization and web preferences are stored separately under `<claude_dir>/.capy/data/`.

## Development

Install dependencies and run the service:

```bash
uv sync
uv run capy serve --host 127.0.0.1
```

Run the test suites:

```bash
# Python
uv run python -m unittest discover -s tests -p 'test_*.py' -v

# Frontend controls
node --test tests/test_frontend_controls.js
```

On Windows PowerShell, run the same Python test command:

```powershell
uv run python -m unittest discover -s tests -p 'test_*.py' -v
```

The project intentionally stays lightweight: a Python standard-library HTTP server, Jinja2 templates, psutil system sampling, and a self-contained JavaScript frontend.

The backend is organized as the `capy` package: `core` (scanning, jobs, events), `hosted` (persistent Claude processes), `session` and `transcript` (session state and message parsing), `http_api` (REST/SSE), plus `interactions`, `system`, `orphans`, `commands`, `util`, `config`, `hook`, and `app`.

The bilingual documentation website lives in [`docs/`](docs/). It is deployed to [GitHub Pages](https://ciknight.github.io/cc-session/) by [`.github/workflows/pages.yml`](.github/workflows/pages.yml) on pushes to `main` that change the site. To preview it locally, open `docs/index.html` or serve that directory with any static HTTP server.

## Contributing

Issues, bug reports, documentation improvements, and pull requests are welcome.

1. Open an issue first for substantial changes so the approach can be discussed.
2. Keep changes focused and preserve the lightweight, local-first design.
3. Run the relevant Python and frontend tests.
4. Update both the English and Chinese README when user-facing behavior changes.

## License

Capy is released under the [MIT License](LICENSE). You are free to use, modify, and distribute it, subject to the license terms.

## Security

- There is **no authentication or multi-user isolation**. Run it only on a trusted machine or private network.
- The default is `127.0.0.1`; explicitly setting `0.0.0.0` listens on all interfaces.
- Remote messaging can execute Claude with your local permissions and environment.
- Hosted **`full`** approval automatically allows permission requests. Use **`ask`** when human review is required.
- The system panel can sleep or restart the host. Browser confirmation is not a security boundary.
- Do not place the service behind a public reverse proxy unless you add appropriate authentication, authorization, transport security, and request protections yourself.

---

Capy is an independent community project and is not affiliated with or endorsed by Anthropic.

If it makes your Claude Code workflow easier, consider starring the repository and sharing it with others.
