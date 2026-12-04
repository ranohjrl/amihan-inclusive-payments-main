# Hermes local setup (Windows, synthetic data only)

For a laptop run of the officer assistant, not the pilot box. Everything stays on this machine:
the app on `127.0.0.1:8011`, the MCP server started by Hermes over stdio, and Hermes's Telegram
connection. The EC2 steps in `ec2-setup.md` are the pilot runtime; this file is the local twin of
Phase B (the MCP server and its tools), with the same tool list and the same rules (SOUL.md).

Nothing here puts a secret in the repository. Local passwords live in
`%USERPROFILE%\ruribot-local\test-credentials.json`, and Hermes keeps its tokens in its own `.env`.
Never paste either into chat.

## What runs where

| Part | Where | Notes |
|---|---|---|
| RuriBot app | `ruri-bot\prototype`, port 8011 (`ruribot-local-hermes` in `.claude/launch.json`) | `DEMO_OFFLINE=1`; Case files and officer accounts in `%USERPROFILE%\ruribot-local` |
| RuriBot MCP server | `%USERPROFILE%\ruribot-local\bin\ruribot-mcp.exe` (built from `ruri-bot\mcp-server`) | Started by Hermes; audit log at `%USERPROFILE%\ruribot-local\audit.jsonl` |
| Hermes | Installed app; the RuriBot bot is profile `ruri1bot` in `%LOCALAPPDATA%\hermes\profiles\ruri1bot` | Model: `upstage/solar-mini4:free`, as set in its `config.yaml` |
| Telegram | The Hermes bot (token in the `ruri1bot` profile's `.env`) | Allowlisted users only: `TELEGRAM_ALLOWED_USERS` must be in the same profile's `.env` as the token, or every message is logged as "Unauthorized user" and gets no answer |

## 1. Start the app

In the Claude app, start the preview `ruribot-local-hermes`. Or in PowerShell, from the repo root:

```powershell
Set-Location ruri-bot\prototype; $env:DEMO_OFFLINE='1'; $env:CASE_STORE_DIR=$env:USERPROFILE + '/ruribot-local/cases'; $env:OFFICERS_FILE=$env:USERPROFILE + '/ruribot-local/officers.json'; .\.venv\Scripts\python.exe -m uvicorn app:app --port 8011
```

Check: `http://127.0.0.1:8011/healthz` answers `{"ok":true}`.

## 2. Build the MCP server

```powershell
Set-Location ruri-bot\mcp-server; go build -o "$env:USERPROFILE\ruribot-local\bin\ruribot-mcp.exe" .
```

Rebuild after every change to `ruri-bot\mcp-server`, then restart the Hermes gateway (step 5).

## 3. Hermes settings

Four lines in the `ruri1bot` profile's `.env` (`%LOCALAPPDATA%\hermes\profiles\ruri1bot\.env`). The password is the `hermes-demo` value in
`test-credentials.json`; copy it in with your editor, do not print it:

```
RURIBOT_APP_URL=http://127.0.0.1:8011
RURIBOT_USERNAME=hermes-demo
RURIBOT_PASSWORD=<the hermes-demo value from test-credentials.json>
RURIBOT_MCP_AUDIT_LOG=C:/Users/<you>/ruribot-local/audit.jsonl
```

In `%LOCALAPPDATA%\hermes\profiles\ruri1bot\config.yaml`, under `mcp_servers:` (the same shape as B5 in `ec2-setup.md`):

```yaml
mcp_servers:
  ruribot:
    command: "C:/Users/<you>/ruribot-local/bin/ruribot-mcp.exe"
    args: []
    env:
      RURIBOT_APP_URL: "${RURIBOT_APP_URL}"
      RURIBOT_USERNAME: "${RURIBOT_USERNAME}"
      RURIBOT_PASSWORD: "${RURIBOT_PASSWORD}"
      RURIBOT_MCP_AUDIT_LOG: "${RURIBOT_MCP_AUDIT_LOG}"
    timeout: 120
    tools:
      include: [get_case, check_completeness, verify_documents, search_policy, get_customer, get_loan_history,
                get_deposit_summary, draft_loan_packet]
```

And under `agent:`, turn off Hermes's own powers (the same list as A2 in `ec2-setup.md`, plus the
desktop extras that have no place in RuriBot):

```yaml
agent:
  disabled_toolsets: [terminal, file, code_execution, browser, web, search, memory, skills, delegation,
    cronjob, todo, vision, computer_use, desktop_ui, browser-use, feishu_doc, feishu_drive, tts, video,
    kanban, project, connections, session_search]
```

`<you>` is your Windows user folder name. The server's own check is:

```powershell
hermes -p ruri1bot mcp test ruribot
```

It should connect and list 8 tools, `verify_documents` among them.

## 4. Telegram: one bot, one profile

RuriBot's bot belongs to the `ruri1bot` profile. The `default` and `enco` profiles must not hold the same
`TELEGRAM_BOT_TOKEN`, because a token serves only one gateway. The `default` profile's token was removed
for this; its previous `.env` and `config.yaml` are kept in `%USERPROFILE%\ruribot-local` as `backup-default.*`.

## 5. Start the gateway

Check the `ruri1bot` gateway with `hermes -p ruri1bot gateway status`. If it is not running, start it
through its own profile (see `hermes -p ruri1bot gateway --help`). The scheduled task `Hermes_Gateway`
starts the default profile, so it is not the RuriBot gateway. After changing the MCP server or its tool list, restart the
gateway and send `/new` to the bot, so the session picks up the new tools.

## 6. Officer notices on Telegram (optional, local)

Off unless set. The app sends the "application received" and "documents received" notices only when
`TELEGRAM_NOTIFY_BOT_TOKEN` and `TELEGRAM_NOTIFY_CHAT_IDS` are set when it starts. Without them nothing is
sent and nothing is logged, so a return visit shows no notice in Telegram.

To turn them on locally, keep a script at `%USERPROFILE%\ruribot-local\notify.ps1` that reads the bot token
and `TELEGRAM_ALLOWED_USERS` from the `ruri1bot` profile's `.env` and sets the two settings, plus
`RURIBOT_PUBLIC_URL=http://127.0.0.1:8011` for the link. The `ruribot-local-hermes` launch configuration
runs it if it exists, and prints `Officer notices: on`. The script holds no secret; delete it to turn the
notices off. If you start the app by hand (step 1), run it first in the same window:

```powershell
. "$env:USERPROFILE\ruribot-local\notify.ps1"
```

Notices go only to the allowlisted chat IDs. A "documents received" notice is sent once per return visit
(visit 2 and later), never for the first application. Each notice is also on the Case timeline with its
result (ADR 0007, ADR 0009).

## 7. Checks

Run the Telegram checklist in `telegram-evals.md`. For the document review, H26 to H28 need a
return visit: open a sample Case, upload or use the sample follow-up documents, then in Telegram send
`Review <full Case ID>`. Record each result in `telegram-eval-runs.md`.

Local checks from the repo:

```powershell
Set-Location ruri-bot\prototype; $env:DEMO_OFFLINE='1'; .\.venv\Scripts\python.exe -m pytest -q
Set-Location ..\mcp-server; go test ./...
```

## Turning it off

Remove the `ruribot` block from the `ruri1bot` profile's `mcp_servers`, the `disabled_toolsets` line if you want the desktop
tools back, and the four `RURIBOT_*` lines from `.env`. Stop the app preview. Delete
`%USERPROFILE%\ruribot-local` to remove the local Case files and test accounts.
