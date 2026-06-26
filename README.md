# Mark's Health Hub — Home Assistant add-on

Runs the health hub (workout queue, analytics/readiness, AI coaching, behaviour logger,
daily-averaged HRV/resting-HR) on the HA Green — no Mac involved. Health metrics arrive via
Health Auto Export's native HA sync (`hae.*`); workouts arrive via an HA webhook → `/ingest`.

## Install (no Mac)
1. **Settings → Add-ons → Add-on Store → ⋮ (top right) → Repositories** → add:
   `https://github.com/markreesnz/health-hub-addon`
2. Open **Health Hub** in the store → **Install**.
3. **Configuration** tab → set `anthropic_api_key` (and confirm `notify_service`). **Save**.
4. **Start** the add-on; enable **Start on boot** + **Watchdog**.
5. Open the add-on's web UI (port 8768) for the app; HA access is automatic via the Supervisor token.

## Workouts via HA webhook
Install `workout_relay.yaml` (in this repo) as a package — see its header — then point a
Health Auto Export **REST API export of Workouts** at the `hooks.nabu.casa` URL it creates.

## Backfill history (one-time, no Mac)
History (HRV/sleep/etc.) builds forward automatically. To backfill the past, do a Health Auto
Export **bulk/date-range REST export** (metrics + workouts) at the same webhook → `/ingest`.

## Data
State, history, behaviours, workouts, backups persist on the Green at `/share/health/`.
