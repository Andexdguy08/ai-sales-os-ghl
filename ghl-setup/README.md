# ghl-setup: connect the AI Sales OS to the TEST GHL sub-account

Credentials are read from files only and never printed:
- `~/.ghl/test.token` (Private Integration token)
- `~/.ghl/location_id`
- `~/.ghl/os_webhook_secret`

Run these in order:
1. `python3 ghl-setup/probe.py`: read-only. Checks the token, which endpoints the token's scopes allow, and whether the Workflows API (private beta) is enabled.
2. `python3 ghl-setup/provision.py --dry-run`, then run it again without `--dry-run`. This creates the custom fields, tags, the "AI Sales OS" pipeline, closer calendars and 20 fake contacts (DND on, tagged ai-os-mock).
3. Start the tunnel with `~/bin/cloudflared tunnel --url http://127.0.0.1:8090` and copy the https URL it prints.
4. `OS_PUBLIC_URL=<tunnel> OS_WEBHOOK_SECRET=$(cat ~/.ghl/os_webhook_secret) python3 ghl-setup/import_workflows.py --dry-run`, then run it without `--dry-run`.
   - If it exits with "NOT enabled", use `BUILD-SHEET.md` (browser agent) instead.
5. Test: submit the "AI OS - Application" form with fake data, then check the app's events page and the GHL execution logs.
6. Clean up afterwards: `python3 ghl-setup/cleanup.py`

`WEBHOOK-CONTRACT.md` is the payload contract between the GHL workflows and the app.
