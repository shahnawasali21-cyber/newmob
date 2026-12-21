# NewMob Admin Dashboard (starter)

A private, self-hosted admin dashboard for account inventory, configuration, and content/job visibility. It is intentionally separate from the Android emulator workflows while the existing automation is stabilized.

## Features

- SQLite-backed account inventory with pagination and search (suitable for thousands of rows)
- CSV import/export for account metadata
- Editable app settings
- Content/job records and status tracking
- Dashboard summary counts
- Admin access protected by a single password (`DASHBOARD_PASSWORD`)
- Passwords, Bluesky app passwords, session archives, and rclone credentials are not stored in this dashboard database or shown in its UI

## Run locally

```bash
cd dashboard
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
export DASHBOARD_PASSWORD='use-a-long-unique-password'
export DASHBOARD_SECRET='generate-a-long-random-secret'
uvicorn app:app --host 127.0.0.1 --port 8000
```

Open http://127.0.0.1:8000. Keep it bound to localhost unless deployed behind HTTPS and a trusted access layer. Do not expose the dashboard directly to the public internet.

## CSV account metadata columns

`username,status,device,assigned_album,session_backup_remote,default_media_remote,notes`

Import only account metadata. Do not put passwords, app passwords, session tokens, or recovery codes in CSV exports.

## Current integration boundary

This dashboard is a new management interface and SQLite data store. It does not yet replace the Google Sheets reads/writes in `ops.py`, nor does it launch bulk account posting or automate around platform limits. Migrate only after validating account data and testing the current workflows separately. Existing workflows remain unchanged.
