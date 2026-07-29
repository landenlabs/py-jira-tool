# py-jira-tool

A small PyQt6 desktop tool for the DROP Team (Jira project `DB`) review→QA
handoff:

1. Lists tickets matching a project/status/assignee filter (default: project
   `DB`, status `In Review`, assignee Dennis Lang or Tomas Sousa) in a table.
2. Each row has a checkbox; the header checkbox toggles all rows on/off.
   Double-click a ticket's key to open it in your browser to review before
   deciding. Click **To QA →** to transition every checked ticket to the
   target status (default: `Ready for QA`).

## Setup

```bash
pip install -r requirements.txt
python3 jira-tool.py
```

## Credentials

The app needs a Jira Cloud API token (create one at
`id.atlassian.com/manage-profile/security/api-tokens`). It resolves
credentials in this order:

1. Env vars `JIRA_EMAIL` + `JIRA_API_TOKEN`
2. Env var `JUSER` in `email:token` form (same convention as
   `jira-list.csh`)
3. Saved settings — opened automatically via the **Settings…** dialog on
   first run. The token is stored in the OS keychain via the `keyring`
   package; if `keyring` isn't installed it falls back to a plaintext value
   in local app settings (with a warning shown in the dialog).

## Settings

Click **Settings…** any time to change: Jira base URL, email, API token,
project key, the comma-separated assignee filter, and the from/to status
names.

## Roadmap

Reassigning transitioned tickets (e.g. to Joao Burcio) and stamping a
fix version are planned follow-ups, not yet implemented.

## License

Apache 2.0 © [LanDen Labs](https://github.com/landenlabs) 2026
