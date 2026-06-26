#!/usr/bin/env python3
"""
Health app service — the always-on hub for Mark's health dashboard.

Designed to run on the HA Green (anything-always-on lives there), but it is
pure-stdlib so it also runs locally on the Mac for development.

Responsibilities:
  * Serve index.html (the single-file browser app).
  * Receive Apple Health + Oura data pushed by Health Auto Export  (POST /ingest).
  * Expose the day's metrics, split by source            (GET  /metrics?date=).
  * Compute today's / any day's training session from the
    Living Program block                                 (GET  /workout?date=).
  * Persist entry history + the rolling AI summary        (GET/POST /state).
  * Accept daily localStorage backups                     (POST /backup).
  * Push the day's workout to the iPhone via Home Assistant.

CLI:
  python3 server.py            # run the HTTP server
  python3 server.py notify     # send today's workout to the iPhone (for cron)
  python3 server.py workout    # print today's workout (debug)
"""

import glob
import json
import math
import os
import re
import statistics
import sys
import threading
import time
import urllib.request
import urllib.error
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
BACKUPS = os.path.join(HERE, "backups")
STATE_FILE = os.path.join(DATA, "state.json")
METRICS_FILE = os.path.join(DATA, "metrics.json")   # latest ingested Health Auto Export payload(s)
os.makedirs(DATA, exist_ok=True)
os.makedirs(BACKUPS, exist_ok=True)


def load_config():
    with open(os.path.join(HERE, "config.json")) as f:
        cfg = json.load(f)  # tolerate the _comment_* keys; they're ignored
    # When running as a Home Assistant add-on, overlay the add-on options.
    opts = "/data/options.json"
    if os.path.exists(opts):
        with open(opts) as f:
            cfg.update({k: v for k, v in json.load(f).items() if v not in ("", None)})
    return cfg


CONFIG = load_config()

# Secrets are read at runtime, never written to disk.
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "") or CONFIG.get("anthropic_api_key", "")
DEFAULT_MODEL = CONFIG.get("default_model", "claude-sonnet-4-6")


def ha_token() -> str:
    """HA token. As an add-on, the Supervisor injects SUPERVISOR_TOKEN (preferred).
    Otherwise: inline config, then the shared token file."""
    sup = os.environ.get("SUPERVISOR_TOKEN")
    if sup:
        return sup
    if CONFIG.get("ha_token"):
        return CONFIG["ha_token"]
    path = os.path.expanduser(CONFIG.get("ha_token_file", ""))
    if path and os.path.exists(path):
        with open(path) as f:
            return f.read().strip()
    return ""


def ha_bases() -> list:
    """HA API base URLs. As an add-on, reach core via the Supervisor proxy;
    otherwise try the remote (Nabu Casa) URL then the LAN URL."""
    if os.environ.get("SUPERVISOR_TOKEN"):
        return ["http://supervisor/core"]
    return [u.rstrip("/") for u in (CONFIG.get("ha_url"), CONFIG.get("ha_url_local")) if u]


# --------------------------------------------------------------------------- #
#  Training program — the "Living Program" Block 1 (mirrors the Notion page).
#  Schedule is deterministic: weekday + week-in-block fully determine the day.
# --------------------------------------------------------------------------- #
PROGRAM = {
    # weekday() -> session template. Strings with {reps},{wcap},{tue},{sat} get
    # filled from the per-week table below.
    0: {  # Monday
        "focus": "Strength A — Hinge + Push",
        "type": "strength",
        "summary": "Hinge Lift + Incline Bench @ {reps} reps + chassis finisher",
        "detail": (
            "Warm-up ~8-10 min (general cardio + WGS, band pull-aparts; "
            "specific: Hinge Lift + Scotty Bob).\n"
            "Strength 1 — 5 rounds: Hinge Lift @ {reps} reps "
            "(Wk1 build to Hard-But-Doable; later R1 50% / R2 75% / R3 85% / R4-5 finishing) "
            "+ 3-6 Chin-Ups + Toe-Touch Complex.\n"
            "Strength 2 — 5 rounds: Incline Bench @ {reps} reps + 2-5 Pull-Ups + hip-flexor stretch.\n"
            "Finisher — 5 rounds: 8 Sandbag Get-Up @ 18/27kg + 10 Hanging Leg Raise.\n"
            "Cool-down: foam roll back + 30s dead hang."
        ),
    },
    1: {  # Tuesday
        "focus": "Endurance — Z2",
        "type": "endurance",
        "summary": "Zone 2 {tue} min · HR 125-135",
        "detail": (
            "Zone 2 — run / row / bike / spin / ruck @ 20kg / hike. Conversational, HR 125-135.\n"
            "Duration: {tue} min.\n"
            "Optional finisher: 4-6 x 20s strides / hill bursts, full recovery.\n"
            "Cool-down: 5 min easy + calf/hip stretch."
        ),
    },
    2: {  # Wednesday
        "focus": "REST",
        "type": "rest",
        "summary": "REST — walk / mobility only (non-negotiable)",
        "detail": "Full rest day. Walk and mobility only. Wed rest is non-negotiable.",
    },
    3: {  # Thursday
        "focus": "Strength B — Squat + Pull",
        "type": "strength",
        "summary": "Box Squat 6x4 (+load) + Pull-Ups + sandbag grind",
        "detail": (
            "Warm-up ~8-10 min (general cardio + WGS, Cossack, Spiderman, band pull-aparts; "
            "specific: Box Squat light + Scotty Bob).\n"
            "Strength — 6 rounds: 4 Box Squat (build fast to Hard-But-Doable by round 4; hold 4-6) "
            "+ 3-5 Strict Pull-Up + 3rd-World Squat stretch. Add LOAD each week, not reps.\n"
            "Finisher — 4-round sandbag grind: 10 Sit-Up + 10 Good Morning + 5 Cross-Clean/side @ 18/27kg.\n"
            "Carry burnout: 2 x 40m Farmer Carry + 20m Bear-Hug Walk.\n"
            "Cool-down: foam roll legs+back + Pigeon 60s/side."
        ),
    },
    4: {  # Friday
        "focus": "Work Capacity — grind",
        "type": "conditioning",
        "summary": "{wcap}-min grind + 9-min KB finisher",
        "detail": (
            "Warm-up — 3 rounds: 10 Air Squat + 10 Push-Up + 5 Prone-to-Sprint + stretch.\n"
            "Main grind — for time, {wcap} min steady (not frantic): "
            "4 Sandbag Cross-Clean + 4 Clean & Press + 20 Step-Ups @ 12-20in, all @ 18/27kg.\n"
            "Finisher — 9-min grind: 15 KB Swing @ 12/16kg + 3 Prone-to-Sprint + walk back.\n"
            "Cool-down: hip-flexor stretch + foam roll legs."
        ),
    },
    5: {  # Saturday
        "focus": "Endurance — long",
        "type": "endurance",
        "summary": "Long Zone 2 / ruck {sat} min · HR 125-135",
        "detail": (
            "Zone 2 long — run / row / bike / ruck @ 20kg / hike. Conversational, HR 125-135.\n"
            "Duration: {sat} min. Saturday = longer or ruck.\n"
            "Cool-down: 5 min easy + calf/hip stretch."
        ),
    },
    6: {  # Sunday
        "focus": "REST",
        "type": "rest",
        "summary": "REST",
        "detail": "Full rest day. Sun rest is non-negotiable.",
    },
}

# Per-week progression (Block 1). Week clamped to 1..4.
WEEK_PARAMS = {
    1: {"reps": 5, "wcap": 20, "tue": 45, "sat": 60},
    2: {"reps": 6, "wcap": 24, "tue": 45, "sat": 60},
    3: {"reps": 7, "wcap": 28, "tue": 50, "sat": 70},
    4: {"reps": 8, "wcap": 30, "tue": 50, "sat": 70},
}


# Order of *training* sessions within a week (skip Wed/Sun rest — they aren't cards
# you tick "done" on). Set INCLUDE_REST=True to make rest days part of the queue.
TRAINING_WEEKDAYS = [0, 1, 3, 4, 5]   # Mon, Tue, Thu, Fri, Sat
INCLUDE_REST = False
WD_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

# The dicts above are a built-in fallback; program.json (if present) is the source
# of truth — the full plan plus the data needed to regenerate a block.
BLOCK_NAME = CONFIG.get("block_name", "")
BLOCK_START = CONFIG.get("block_start", "")
NOTION_URL = CONFIG.get("notion_program_url", "")
BLOCK_WEEKS = 4
PROGRAM_DATA = {}


def load_program():
    global PROGRAM, WEEK_PARAMS, TRAINING_WEEKDAYS, INCLUDE_REST
    global BLOCK_NAME, BLOCK_START, NOTION_URL, BLOCK_WEEKS, PROGRAM_DATA
    path = os.path.join(HERE, "program.json")
    if not os.path.exists(path):
        return
    with open(path) as f:
        PROGRAM_DATA = json.load(f)
    d, b = PROGRAM_DATA.get("design", {}), PROGRAM_DATA.get("block", {})
    PROGRAM = {WD_NAMES.index(k): v for k, v in b.get("sessions", {}).items()}
    WEEK_PARAMS = {int(k): v for k, v in b.get("week_params", {}).items()}
    TRAINING_WEEKDAYS = [WD_NAMES.index(x) for x in d.get("training_weekdays", TRAINING_WEEKDAYS)]
    INCLUDE_REST = d.get("include_rest_in_queue", INCLUDE_REST)
    BLOCK_WEEKS = d.get("block_weeks", 4)
    BLOCK_NAME = b.get("name", BLOCK_NAME)
    BLOCK_START = b.get("start", BLOCK_START)
    NOTION_URL = b.get("notion_url") or PROGRAM_DATA.get("notion_url", NOTION_URL)


load_program()


def build_sequence() -> list:
    """Flatten the block into an ordered list of sessions (the workout queue)."""
    weekdays = list(range(7)) if INCLUDE_REST else TRAINING_WEEKDAYS
    seq = []
    for week in range(1, BLOCK_WEEKS + 1):
        params = WEEK_PARAMS[week]
        for wd in weekdays:
            tmpl = PROGRAM[wd]
            seq.append({
                "index": len(seq),
                "week": week,
                "weekday": WD_NAMES[wd],
                "block": BLOCK_NAME,
                "focus": tmpl["focus"],
                "type": tmpl["type"],
                "summary": tmpl["summary"].format(**params),
                "detail": tmpl["detail"].format(**params),
                "notion_url": NOTION_URL,
            })
    return seq


SEQUENCE = build_sequence()


def current_session() -> dict:
    """The session the queue is currently pointing at (advances only on 'done')."""
    st = load_state()
    i = st.get("cursor", 0)
    total = len(SEQUENCE)
    if i >= total:
        return {
            "done_block": True, "index": i, "position": total, "total": total,
            "week": BLOCK_WEEKS, "weekday": "", "block": BLOCK_NAME,
            "focus": "Block complete 🎉", "type": "rest",
            "summary": "Block complete — re-plan the next block, then reset the cursor.",
            "detail": "", "notion_url": NOTION_URL,
        }
    s = dict(SEQUENCE[i])
    s.update({"position": i + 1, "total": total, "done_block": False})
    return s


def advance_session(notes=None, workout=None) -> dict:
    """Mark the current session done, move the cursor to the next, refresh the card.
    `workout` (if from a recorded Apple workout) is stored so the plan shows what matched it."""
    st = load_state()
    i = st.get("cursor", 0)
    if i < len(SEQUENCE):
        s = SEQUENCE[i]
        st.setdefault("log", []).append({
            "index": i, "focus": s["focus"], "week": s["week"],
            "completed_at": datetime.now().isoformat(timespec="seconds"),
            "notes": notes,
            "workout": workout,   # {type, date} when matched from a recorded workout
        })
        st["cursor"] = i + 1
        save_state(st)
    push_ha_card()
    return current_session()


# --------------------------------------------------------------------------- #
#  Recorded workouts (Health Auto Export AutoSync) → auto-advance the plan.
#  The .hae files are binary, but the filename = <type>_<YYYYMMDD>_<uuid>.hae,
#  which gives type + date — enough to match to the plan by category.
# --------------------------------------------------------------------------- #
WORKOUT_DIR = os.path.expanduser(
    "~/Library/Mobile Documents/iCloud~com~ifunography~HealthExport/Documents/AutoSync/Workouts")
WORKOUTS_FILE = os.path.join(DATA, "workouts.json")
def workout_category(name: str) -> str:
    """Map a workout type/name (snake_case OR human 'Functional Strength Training') to a plan category."""
    n = (name or "").lower()
    if "strength" in n or "core_training" in n or "core training" in n:
        return "strength"
    if any(w in n for w in ("interval", "hiit")):
        return "conditioning"
    if any(w in n for w in ("cycl", "walk", "run", "hik", "row", "elliptical", "swim", "ruck")):
        return "endurance"
    return "other"


def _load_workouts_file() -> dict:
    if os.path.exists(WORKOUTS_FILE):
        with open(WORKOUTS_FILE) as f:
            return json.load(f)
    return {}


def _save_workouts_file(store: dict):
    tmp = WORKOUTS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(store, f, indent=2)
    os.replace(tmp, WORKOUTS_FILE)


def ingest_workouts(workouts: list) -> int:
    """Merge workouts from a Health Auto Export REST payload (data.workouts[]) into the store."""
    store = _load_workouts_file()
    added = 0
    for w in workouts or []:
        name = (w.get("name") or w.get("workoutActivityType") or w.get("type") or "").strip()
        day = _day_of(w.get("start") or w.get("startDate") or w.get("date") or "")
        if not (name and day):
            continue
        wid = w.get("id") or f"{day}_{name.lower().replace(' ', '_')}"
        if wid not in store:
            added += 1
        store[wid] = {"id": wid, "date": day, "type": name, "category": workout_category(name)}
    if added:
        _save_workouts_file(store)
    return added


def import_workouts() -> dict:
    """Workout log: scan the local AutoSync folder (Mac) if present, else the stored file
    (Green — populated by ingest_workouts via the HA webhook)."""
    if os.path.isdir(WORKOUT_DIR):
        out = {}
        for fp in glob.glob(os.path.join(WORKOUT_DIR, "*.hae")):
            m = re.match(r"(.+)_(\d{8})_([0-9A-Fa-f-]+)\.hae$", os.path.basename(fp))
            if not m:
                continue
            typ, ymd, uid = m.group(1), m.group(2), m.group(3)
            out[uid] = {"id": uid, "date": f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}",
                        "type": typ, "category": workout_category(typ)}
        if out:
            # merge with any webhook-ingested workouts rather than clobbering
            merged = _load_workouts_file(); merged.update(out); _save_workouts_file(merged)
            return merged
    return _load_workouts_file()


def apply_workouts() -> int:
    """Advance the queue for each recorded workout (since block_start) that matches
    the current session's category. Idempotent via state['applied_workouts']."""
    wk = import_workouts()
    if not wk or not BLOCK_START:
        return 0
    applied = set(load_state().get("applied_workouts", []))
    items = sorted((w for w in wk.values() if w["date"] >= BLOCK_START), key=lambda w: w["date"])
    advanced, progress = 0, True
    while progress:                      # fixed-point: out-of-order workouts still match later
        progress = False
        for w in items:
            if w["id"] in applied:
                continue
            cur = current_session()
            if cur.get("done_block"):
                break
            if w["category"] == cur["type"]:
                advance_session(notes=f"auto: {w['type']} on {w['date']}",
                                workout={"type": w["type"], "date": w["date"], "category": w["category"]})
                applied.add(w["id"])
                advanced += 1
                progress = True
    st = load_state()
    st["applied_workouts"] = sorted(applied)
    save_state(st)
    if advanced:
        print(f"[workouts] auto-advanced {advanced} session(s) from recorded workouts")
    return advanced


def set_cursor(i: int) -> dict:
    st = load_state()
    st["cursor"] = max(0, min(i, len(SEQUENCE)))
    st["applied_workouts"] = []   # reset workout-sync tracking when cursor is set manually
    save_state(st)
    push_ha_card()
    return current_session()


def workout_text(w: dict = None) -> str:
    """Plain-text rendering of a session — for the card / Notes / Shortcuts."""
    w = w or current_session()
    head = f"🏋️ {w['focus']}"
    meta = f"{w['block']} · Week {w['week']} · Session {w.get('position', '?')} of {w.get('total', '?')}"
    if w["type"] == "rest":
        return f"{head}\n{meta}\n\n{w['summary']}"
    lines = [head, meta, "", w["summary"], "", w["detail"]]
    if w.get("notion_url"):
        lines += ["", f"Full program: {w['notion_url']}"]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
#  Metrics — parse Health Auto Export payloads, split Oura vs Apple Health.
# --------------------------------------------------------------------------- #
# Health Auto Export metric name -> friendly key we surface to the app.
METRIC_MAP = {
    "heart_rate_variability": "hrv",
    "resting_heart_rate": "resting_hr",
    "step_count": "steps",
    "active_energy": "active_energy",
    "apple_exercise_time": "exercise_minutes",
    "respiratory_rate": "respiratory_rate",
    "blood_oxygen_saturation": "blood_oxygen",
    "weight_body_mass": "weight",
    "body_mass": "weight",
    "sleep_analysis": "sleep",
    "vo2_max": "vo2_max",
    "mindful_minutes": "mindful_minutes",
}


def _load_metrics_store() -> dict:
    if os.path.exists(METRICS_FILE):
        with open(METRICS_FILE) as f:
            return json.load(f)
    return {}


def _save_metrics_store(store: dict):
    tmp = METRICS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(store, f, indent=2)
    os.replace(tmp, METRICS_FILE)


def ingest_payload(payload: dict):
    """
    Accept a Health Auto Export JSON payload and fold the metrics into the
    per-date store keyed as store[date][friendly_key] = {value, unit, source}.
    Tolerant of shape differences between export configs.
    """
    store = _load_metrics_store()
    data = payload.get("data", payload)
    metrics = data.get("metrics", []) or []
    oura_hint = CONFIG.get("oura_source_hint", "Oura").lower()

    for m in metrics:
        name = (m.get("name") or "").lower()
        key = METRIC_MAP.get(name)
        if not key:
            continue
        unit = m.get("units", "")
        for point in m.get("data", []) or []:
            raw_date = point.get("date") or point.get("sleepStart") or ""
            day = _day_of(raw_date)
            if not day:
                continue
            source = point.get("source", "")
            bucket = store.setdefault(day, {})
            if key == "sleep":
                bucket[key] = {
                    "asleep_hours": _sleep_hours(point),
                    "deep": point.get("deep"),
                    "rem": point.get("rem"),
                    "core": point.get("core"),
                    "awake": point.get("awake"),
                    "source": source,
                }
            else:
                bucket[key] = {
                    "value": point.get("qty", point.get("value")),
                    "unit": unit,
                    "source": source,
                    "from_oura": oura_hint in source.lower(),
                }
    _save_metrics_store(store)

    # Workouts (Health Auto Export REST export) → match to the plan.
    if ingest_workouts(data.get("workouts") or []):
        apply_workouts()


def _day_of(raw: str) -> str:
    """Extract YYYY-MM-DD from Health Auto Export date strings."""
    if not raw:
        return ""
    raw = raw.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(raw[:len(datetime.now().strftime(fmt))], fmt).date().isoformat()
        except (ValueError, TypeError):
            continue
    # last-ditch: first 10 chars look like a date?
    return raw[:10] if raw[:4].isdigit() else ""


def _sleep_hours(point: dict):
    for k in ("asleep", "totalSleep", "qty", "value"):
        v = point.get(k)
        if isinstance(v, (int, float)):
            return round(v, 2)
    # try sleepStart/sleepEnd delta
    try:
        s = datetime.fromisoformat(point["sleepStart"][:19])
        e = datetime.fromisoformat(point["sleepEnd"][:19])
        return round((e - s).total_seconds() / 3600, 2)
    except Exception:
        return None


# Match Health Auto Export entity_ids by substring. HAE publishes under the `hae.`
# domain (e.g. hae.ha_heart_rate_variability); we also accept sensor.* just in case.
HA_METRIC_PATTERNS = [
    ("hrv", ["heart_rate_variability"]),
    ("resting_hr", ["resting_heart_rate"]),
    ("heart_rate", ["heart_rate_avg"]),
    ("sleep", ["sleep_analysis", "time_asleep", "sleep_asleep"]),
    ("steps", ["step_count"]),
    ("active_energy", ["active_energy"]),
    ("exercise_minutes", ["exercise_time"]),
    ("respiratory_rate", ["respiratory_rate"]),
    ("blood_oxygen", ["oxygen_saturation", "blood_oxygen"]),
    ("weight", ["weight_body_mass", "body_mass"]),
    ("vo2_max", ["vo2_max"]),
    ("mindful_minutes", ["mindful_minutes"]),
]


def metrics_from_ha(states=None) -> dict:
    """Read today's health metrics from HA (Health Auto Export's native export, `hae.` domain)."""
    if states is None:
        states = _ha_request("/api/states", quiet=True)
    if not isinstance(states, list):
        return {}
    out = {}
    for s in states:
        eid = s.get("entity_id", "").lower()
        if not (eid.startswith("hae.") or eid.startswith("sensor.")):
            continue
        for key, pats in HA_METRIC_PATTERNS:
            if key in out or not any(p in eid for p in pats):
                continue
            attrs = s.get("attributes", {})
            try:
                val = round(float(s.get("state")), 2)
            except (TypeError, ValueError):
                val = s.get("state")
            src = attrs.get("source") or "HA"
            if key == "sleep":
                out[key] = {"asleep_hours": val, "source": src, "entity_id": s["entity_id"]}
            else:
                out[key] = {"value": val, "unit": attrs.get("unit_of_measurement", ""),
                            "source": src, "entity_id": s["entity_id"],
                            "from_oura": "oura" in json.dumps(attrs).lower()}
            break
    return out


# Metrics shown as a daily AVERAGE (they fluctuate intraday) rather than the latest reading.
AVG_METRICS = {"hrv", "resting_hr"}
INTRADAY_FILE = os.path.join(DATA, "intraday.json")


def _load_intraday() -> dict:
    if os.path.exists(INTRADAY_FILE):
        with open(INTRADAY_FILE) as f:
            return json.load(f)
    return {}


def accumulate_intraday(cur: dict):
    """Fold each new reading of an AVG metric into today's running mean."""
    store = _load_intraday()
    day = store.setdefault(date.today().isoformat(), {})
    changed = False
    for k in AVG_METRICS:
        v = (cur.get(k) or {}).get("value")
        if v is None:
            continue
        acc = day.setdefault(k, {"sum": 0.0, "count": 0, "last": None})
        if acc["last"] != v:                      # only count genuinely new readings
            acc["sum"] += v; acc["count"] += 1; acc["last"] = v; changed = True
    if changed:
        tmp = INTRADAY_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(store, f)
        os.replace(tmp, INTRADAY_FILE)


def daily_avg(metric: str):
    acc = _load_intraday().get(date.today().isoformat(), {}).get(metric)
    return round(acc["sum"] / acc["count"], 2) if (acc and acc["count"]) else None


def todays_metrics(states=None) -> dict:
    """Live metrics with AVG_METRICS replaced by the day's running average."""
    cur = metrics_from_ha(states)
    accumulate_intraday(cur)
    for k in AVG_METRICS:
        avg = daily_avg(k)
        if avg is not None and k in cur:
            cur[k] = {**cur[k], "value": avg, "averaged": True}
    return cur


def metrics_for(day: str) -> dict:
    out = dict(_load_metrics_store().get(day, {}))
    if day == date.today().isoformat():
        out.update(todays_metrics())  # daily-averaged live values take precedence for today
    return out


# --------------------------------------------------------------------------- #
#  Analytics — readiness vs baseline, training load, patterns/correlations.
# --------------------------------------------------------------------------- #
# +1 = higher is better, -1 = lower is better, 0 = neutral.
GOOD_DIR = {"hrv": 1, "resting_hr": -1, "sleep": 1, "steps": 1, "active_energy": 1,
            "exercise_minutes": 1, "blood_oxygen": 1, "respiratory_rate": 0,
            "weight": 0, "heart_rate": 0, "vo2_max": 1, "mindful_minutes": 1}
METRIC_LABEL = {"hrv": "HRV", "resting_hr": "Resting HR", "sleep": "Sleep",
                "steps": "Steps", "active_energy": "Active energy",
                "exercise_minutes": "Exercise", "blood_oxygen": "Blood O₂",
                "respiratory_rate": "Respiratory", "weight": "Weight", "heart_rate": "Heart rate",
                "vo2_max": "VO₂ max", "mindful_minutes": "Mindful min"}

# Age/sex reference bands (Mark: 50yo male). Each: ordered (threshold, rating) where the
# rating applies at/above threshold for "higher is better" metrics, or at/below for "lower".
# rating scale: 4 excellent, 3 good, 2 average, 1 below, 0 poor.
AGE_REF = {
    "vo2_max":   {"dir": 1,  "bands": [(45, "excellent"), (39, "good"), (34, "average"), (30, "below"), (0, "poor")]},
    "resting_hr": {"dir": -1, "bands": [(58, "excellent"), (63, "good"), (70, "average"), (80, "below"), (999, "poor")]},
    "hrv":       {"dir": 1,  "bands": [(60, "excellent"), (45, "good"), (33, "average"), (25, "below"), (0, "poor")], "approx": True},
}


def age_rating(metric: str, value):
    ref = AGE_REF.get(metric)
    if ref is None or value is None:
        return None
    if ref["dir"] == 1:
        rating = next((r for t, r in ref["bands"] if value >= t), "poor")
    else:
        rating = next((r for t, r in ref["bands"] if value <= t), "poor")
    return {"rating": rating, "approx": ref.get("approx", False)}


def _series_map() -> dict:
    """metric -> {date: value} across the whole store."""
    out = {}
    for day, ms in _load_metrics_store().items():
        for k, m in ms.items():
            if isinstance(m, dict):
                v = _metric_value(k, m)
                if v is not None:
                    out.setdefault(k, {})[day] = v
    return out


def _window_mean(series: dict, days: int):
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    vals = [v for d, v in series.items() if d >= cutoff]
    return statistics.mean(vals) if vals else None


def metric_baselines(days: int = 90, sm: dict = None) -> dict:
    """Per metric: today vs trailing-`days` baseline (mean/SD/z-score)."""
    sm = sm if sm is not None else _series_map()
    today = date.today().isoformat()
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    out = {}
    for k, series in sm.items():
        hist = [v for d, v in series.items() if cutoff <= d < today]
        cur = series.get(today)
        if len(hist) < 5:
            continue
        mean = statistics.mean(hist)
        sd = statistics.pstdev(hist)
        z = round((cur - mean) / sd, 2) if (cur is not None and sd) else None
        out[k] = {"label": METRIC_LABEL.get(k, k), "today": cur, "mean": round(mean, 2),
                  "sd": round(sd, 2), "z": z, "n": len(hist), "dir": GOOD_DIR.get(k, 0),
                  "age": age_rating(k, cur if cur is not None else mean)}
    return out


def readiness(sm: dict = None) -> dict:
    """Combined readiness from recovery metrics, oriented so higher = better."""
    b = metric_baselines(90, sm)
    comps, zs = {}, []
    for k in ("hrv", "resting_hr", "sleep"):
        if k in b and b[k]["z"] is not None:
            oriented = b[k]["z"] * (b[k]["dir"] or 1)   # resting_hr dir=-1 flips it
            comps[k] = round(oriented, 2)
            zs.append(oriented)
    if not zs:
        return {"score": None, "label": "no baseline yet", "components": {}}
    avg = statistics.mean(zs)
    score = round(max(0, min(100, 50 + avg * 20)))      # z 0->50, +1SD->70, -1SD->30
    label = "High" if avg > 0.5 else "Low" if avg < -0.5 else "Normal"
    return {"score": score, "label": label, "components": comps}


def training_load(sm: dict = None) -> dict:
    """Acute (7d) vs chronic (28d) load + recovery direction."""
    sm = sm if sm is not None else _series_map()
    load = sm.get("active_energy") or sm.get("exercise_minutes") or {}
    acute, chronic = _window_mean(load, 7), _window_mean(load, 28)
    ratio = round(acute / chronic, 2) if (acute and chronic) else None
    flag = "balanced"
    if ratio is not None:
        flag = "ramping hard — watch recovery" if ratio > 1.3 else \
               "easing / detraining" if ratio < 0.8 else "balanced"
    def rec(metric):
        return _window_mean(sm.get(metric, {}), 7), _window_mean(sm.get(metric, {}), 28)
    hrv7, hrv28 = rec("hrv")
    rhr7, rhr28 = rec("resting_hr")
    return {
        "metric": "active_energy" if sm.get("active_energy") else "exercise_minutes",
        "acute_7d": round(acute, 1) if acute else None,
        "chronic_28d": round(chronic, 1) if chronic else None,
        "ratio": ratio, "flag": flag,
        "hrv_7d": round(hrv7, 1) if hrv7 else None, "hrv_28d": round(hrv28, 1) if hrv28 else None,
        "resting_hr_7d": round(rhr7, 1) if rhr7 else None,
        "resting_hr_28d": round(rhr28, 1) if rhr28 else None,
    }


def _pearson(xs, ys, minn=20):
    n = len(xs)
    if n < minn:
        return None
    mx, my = statistics.mean(xs), statistics.mean(ys)
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if not sx or not sy:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)


def correlations(sm: dict = None) -> dict:
    sm = sm if sm is not None else _series_map()

    def pair(a, b, lag):
        A, B = sm.get(a, {}), sm.get(b, {})
        xs, ys = [], []
        for d, va in A.items():
            d2 = (date.fromisoformat(d) + timedelta(days=lag)).isoformat()
            if d2 in B:
                xs.append(va); ys.append(B[d2])
        return xs, ys

    checks = [
        ("Sleep → same-day HRV", "sleep", "hrv", 0),
        ("Sleep → next-day resting HR", "sleep", "resting_hr", 1),
        ("Training → next-day HRV", "active_energy", "hrv", 1),
        ("Training → next-day resting HR", "active_energy", "resting_hr", 1),
        ("Steps → that night's sleep", "steps", "sleep", 0),
    ]
    found = []
    for label, a, b, lag in checks:
        xs, ys = pair(a, b, lag)
        r = _pearson(xs, ys)
        if r is not None and abs(r) >= 0.15:
            found.append({"label": label, "r": round(r, 2), "n": len(xs)})
    found.sort(key=lambda x: -abs(x["r"]))

    # weekday HRV averages
    byday = {}
    for d, v in sm.get("hrv", {}).items():
        byday.setdefault(date.fromisoformat(d).strftime("%a"), []).append(v)
    weekday_hrv = {k: round(statistics.mean(v), 1) for k, v in byday.items() if len(v) >= 5}

    def drift_per_year(metric):
        s = sm.get(metric, {})
        if len(s) < 30:
            return None
        ds = sorted(s)
        xs = [date.fromisoformat(d).toordinal() for d in ds]
        ys = [s[d] for d in ds]
        mx, my = statistics.mean(xs), statistics.mean(ys)
        den = sum((x - mx) ** 2 for x in xs)
        if not den:
            return None
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
        return round(slope * 365, 2)

    drift = {m: drift_per_year(m) for m in ("hrv", "resting_hr", "weight", "vo2_max")}

    # behaviour correlations (evening logger + auto meditation)
    bh = _load_behav()
    bseries = {}
    for d, rec in bh.items():
        for k, v in rec.items():
            if isinstance(v, (int, float)):
                bseries.setdefault(k, {})[d] = v

    def bpair(bk, metric, lag):
        A, B = bseries.get(bk, {}), sm.get(metric, {})
        xs, ys = [], []
        for d, va in A.items():
            d2 = (date.fromisoformat(d) + timedelta(days=lag)).isoformat()
            if d2 in B:
                xs.append(va); ys.append(B[d2])
        return xs, ys

    bchecks = [
        ("Drink → next-day HRV", "drink", "hrv", 1),
        ("Drink → that night's sleep", "drink", "sleep", 0),
        ("Ate clean → next-day HRV", "clean", "hrv", 1),
        ("Work stress → next-day HRV", "stress", "hrv", 1),
        ("Work stress → that night's sleep", "stress", "sleep", 0),
    ]
    behaviour = []
    for label, bk, metric, lag in bchecks:
        xs, ys = bpair(bk, metric, lag)
        r = _pearson(xs, ys, minn=10)
        if r is not None and abs(r) >= 0.15:
            behaviour.append({"label": label, "r": round(r, 2), "n": len(xs)})
    mx, my = pair("mindful_minutes", "hrv", 1)
    r = _pearson(mx, my, minn=10)
    if r is not None and abs(r) >= 0.15:
        behaviour.append({"label": "Meditation → next-day HRV", "r": round(r, 2), "n": len(mx)})
    behaviour.sort(key=lambda x: -abs(x["r"]))

    return {"correlations": found, "weekday_hrv": weekday_hrv,
            "drift_per_year": drift, "behaviour": behaviour}


def age_assessment(sm: dict = None) -> dict:
    """Latest value for each age-referenced metric + its rating for a 50yo male."""
    sm = sm if sm is not None else _series_map()
    out = {}
    for k in AGE_REF:
        s = sm.get(k, {})
        if not s:
            continue
        latest_day = max(s)
        val = s[latest_day]
        out[k] = {"label": METRIC_LABEL.get(k, k), "value": val, "as_of": latest_day,
                  **(age_rating(k, val) or {})}
    return out


def insights() -> dict:
    sm = _series_map()
    return {
        "readiness": readiness(sm),
        "baselines": metric_baselines(90, sm),
        "training_load": training_load(sm),
        "patterns": correlations(sm),
        "age_assessment": age_assessment(sm),
        "compliance": compliance(),
    }


BEHAV_FILE = os.path.join(DATA, "behaviours.json")
BEHAV_HELPERS = {
    "drink": "input_boolean.had_a_drink",
    "clean": "input_boolean.ate_clean",
    "stress": "input_number.work_stress",
}


def _load_behav() -> dict:
    if os.path.exists(BEHAV_FILE):
        with open(BEHAV_FILE) as f:
            return json.load(f)
    return {}


CHECKIN_HELPER = "input_button.checkin_done"


def _save_behav(store):
    tmp = BEHAV_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(store, f, indent=2)
    os.replace(tmp, BEHAV_FILE)


def snapshot_behaviours(states=None):
    """Record today's behaviour-helper values — unless tonight's entry is already locked."""
    if states is None:
        states = _ha_request("/api/states", quiet=True)
    if not isinstance(states, list):
        return
    store = _load_behav()
    today = date.today().isoformat()
    if store.get(today, {}).get("locked"):
        return                                  # check-in submitted; don't overwrite
    byid = {s.get("entity_id"): s for s in states}
    rec = dict(store.get(today, {}))
    for key, eid in BEHAV_HELPERS.items():
        s = byid.get(eid)
        if not s:
            continue
        st = s.get("state")
        if key in ("drink", "clean"):
            rec[key] = 1 if st == "on" else 0
        elif st not in (None, "unknown", "unavailable"):
            try:
                rec[key] = float(st)
            except (TypeError, ValueError):
                pass
    if rec:
        store[today] = rec
        _save_behav(store)


def reset_behaviour_toggles():
    """Turn the toggles back to default so each evening starts fresh."""
    _ha_request("/api/services/input_boolean/turn_off", "POST", {"entity_id": BEHAV_HELPERS["drink"]})
    _ha_request("/api/services/input_boolean/turn_off", "POST", {"entity_id": BEHAV_HELPERS["clean"]})


def finalize_checkin():
    """Lock tonight's behaviour entry and reset the toggles for tomorrow."""
    snapshot_behaviours()                        # capture the current toggle values
    store = _load_behav()
    today = date.today().isoformat()
    rec = store.setdefault(today, {})
    rec["locked"] = True
    rec["checked_at"] = datetime.now().isoformat(timespec="seconds")
    _save_behav(store)
    reset_behaviour_toggles()
    print(f"[checkin] locked {today}: {rec}")


def compliance() -> dict:
    """Pace vs plan: training sessions due since block_start vs actually done (cursor)."""
    actual = load_state().get("cursor", 0)
    total = len(SEQUENCE)
    try:
        start = datetime.strptime(BLOCK_START, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return {"actual": actual, "expected": None, "total": total, "status": "unknown"}
    expected = 0
    d = start
    while d <= date.today() and expected < total:
        if d.weekday() in TRAINING_WEEKDAYS:
            expected += 1
        d += timedelta(days=1)
    diff = actual - expected
    status = ("ahead" if diff > 0 else "on track" if diff == 0
              else "slightly behind" if diff == -1 else "behind")
    return {"actual": actual, "expected": expected, "total": total,
            "behind_by": max(0, -diff), "status": status}


def sync_status() -> dict:
    store = _load_metrics_store()
    latest = max(store) if store else None
    states = _ha_request("/api/states", quiet=True)
    hae_last = None
    if isinstance(states, list):
        ts = [s.get("last_changed", "") for s in states if s.get("entity_id", "").startswith("hae.")]
        hae_last = max(ts) if ts else None
    return {"data_through": latest, "last_ha_update": hae_last,
            "now": datetime.now().astimezone().isoformat(timespec="seconds")}


def snapshot_today():
    """Record today's metrics into the per-date store, building daily history.
    (HA's recorder doesn't track the hae.* domain, so the hub keeps its own history.)"""
    cur = todays_metrics()
    if not cur:
        return
    store = _load_metrics_store()
    store.setdefault(date.today().isoformat(), {}).update(cur)
    _save_metrics_store(store)


def _metric_value(key: str, m: dict):
    v = m.get("asleep_hours") if key == "sleep" else m.get("value")
    return v if isinstance(v, (int, float)) else None


def history_series(days: int = 30) -> dict:
    """Daily time-series per metric from the hub's own store (one value/day)."""
    snapshot_today()
    store = _load_metrics_store()
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    out = {}
    for day in sorted(store):
        if day < cutoff:
            continue
        for key, m in store[day].items():
            if not isinstance(m, dict):
                continue
            val = _metric_value(key, m)
            if val is not None:
                out.setdefault(key, []).append({"t": day, "v": val})
    return out


# --------------------------------------------------------------------------- #
#  State — entry history + rolling AI summary.
# --------------------------------------------------------------------------- #
def load_state() -> dict:
    base = {"entries": [], "summary": "", "cursor": 0, "log": []}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            base.update(json.load(f))
    return base


def save_state(state: dict):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


# --------------------------------------------------------------------------- #
#  Home Assistant integration — card, notify, and the "done" watcher.
# --------------------------------------------------------------------------- #
def _ha_request(path: str, method: str = "GET", body: dict = None, quiet: bool = False):
    """One HA call, trying the remote (Nabu Casa) URL then the LAN URL.
    Returns parsed JSON ({} if empty) on success, or None on failure."""
    token = ha_token()
    candidates = ha_bases()
    if not (candidates and token):
        return None
    data = json.dumps(body).encode() if body is not None else None
    last = None
    for base in candidates:
        try:
            req = urllib.request.Request(
                f"{base}{path}", data=data, method=method,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None  # entity/helper not created yet — expected, stay quiet
            last = e
        except urllib.error.URLError as e:
            last = e
    if not quiet and last is not None:
        print(f"[ha] {method} {path} failed: {last}")
    return None


def push_ha_card() -> bool:
    """Write the CURRENT session into HA as sensor.todays_workout (state + attributes)
    so a Lovelace markdown card can render it. Advances only when you mark done."""
    w = current_session()
    icon = {"strength": "mdi:weight-lifter", "endurance": "mdi:run",
            "conditioning": "mdi:kettlebell-outline", "rest": "mdi:sleep"}.get(w["type"], "mdi:dumbbell")
    prog = f"Session {w.get('position')} of {w.get('total')}"
    meta = f"{w['block']} · Week {w['week']} · {prog}"
    c = compliance()
    cdot = {"ahead": "🟢", "on track": "🟢", "slightly behind": "🟡", "behind": "🔴"}.get(c["status"], "⚪")
    cline = f"\n\n{cdot} **{c['status'].title()}** · {c['actual']}/{c['expected']} sessions vs plan" \
        if c.get("expected") is not None else ""
    if w["type"] == "rest":
        md = f"## 🛌 {w['focus']}\n*{meta}*\n\n{w['summary']}{cline}"
    else:
        detail_md = "\n".join(f"- {ln}" for ln in w["detail"].split("\n") if ln.strip())
        md = (f"## 🏋️ {w['focus']}\n*{meta}*\n\n**{w['summary']}**\n\n{detail_md}{cline}"
              + (f"\n\n[Full program in Notion]({w['notion_url']})" if w.get("notion_url") else ""))
    r = _ha_request("/api/states/sensor.todays_workout", "POST", {
        "state": w["focus"][:255],
        "attributes": {
            "friendly_name": "Next Workout", "icon": icon, "meta": meta,
            "summary": w["summary"], "detail": w["detail"], "markdown": md,
            "week": w["week"], "position": w.get("position"), "total": w.get("total"),
            "type": w["type"],
        },
    })
    ok = r is not None
    print(f"[card] {'pushed: ' + w['focus'] if ok else 'push failed / HA not configured'}")
    return ok


def notify_current():
    w = current_session()
    title = "Next workout" if w["type"] != "rest" else "Rest 🛌"
    msg = f"{w['focus']} · {w['summary']}"
    service = CONFIG.get("notify_service", "").strip("/")
    if service:
        _ha_request(f"/api/services/{service}", "POST", {"title": title, "message": msg})


DONE_HELPER = CONFIG.get("done_helper", "input_boolean.workout_done")
DONE_POLL_SECS = CONFIG.get("done_poll_secs", 20)


def _start_done_watch():
    """Poll the HA 'done' toggle; when it flips on, advance the queue and reset it.
    No HA config-file edits needed — the toggle is a UI-created helper."""
    if not (ha_token() and (CONFIG.get("ha_url") or CONFIG.get("ha_url_local"))):
        print("[done] HA not configured — done-watch disabled.")
        return
    domain, _, name = DONE_HELPER.partition(".")

    def loop():
        last_snap = None
        last_checkin = None
        while True:
            time.sleep(DONE_POLL_SECS)
            try:
                states = _ha_request("/api/states", quiet=True)
                if not isinstance(states, list):
                    continue
                byid = {s.get("entity_id"): s for s in states}
                today = date.today().isoformat()
                if today != last_snap:
                    snapshot_today()
                    if last_snap is not None:
                        reset_behaviour_toggles()      # new day → fresh toggles
                    last_snap = today
                else:
                    accumulate_intraday(metrics_from_ha(states))  # running daily averages
                snapshot_behaviours(states)
                apply_workouts()        # auto-advance from recorded Apple Watch workouts
                # workout done → advance the queue
                done = byid.get(DONE_HELPER)
                if done and done.get("state") == "on":
                    nxt = advance_session(notes="marked done in HA")
                    _ha_request(f"/api/services/{domain}/turn_off", "POST", {"entity_id": DONE_HELPER})
                    print(f"[done] advanced → {nxt['focus']} ({nxt.get('position')}/{nxt.get('total')})")
                # evening check-in done (input_button state is a timestamp that changes on press)
                ci = byid.get(CHECKIN_HELPER)
                if ci:
                    st = ci.get("state")
                    if last_checkin is None:
                        last_checkin = st
                    elif st not in (None, "unknown", "unavailable") and st != last_checkin:
                        last_checkin = st
                        finalize_checkin()
            except Exception as e:
                print("[loop] error:", e)

    threading.Thread(target=loop, daemon=True).start()
    print(f"[done] watching workout + check-in, every {DONE_POLL_SECS}s")


# --------------------------------------------------------------------------- #
#  AI coaching — proxied through the hub so the key never reaches the browser.
# --------------------------------------------------------------------------- #
COACH_SYSTEM = (
    "You are Mark's health coach. He's 50, training an MTI-style strength+endurance block. "
    "All data is automatic (Apple Watch + Oura via Apple Health) — no manual logging. "
    "Background: dairy-free / gluten-free / egg-free with an egg reintroduction trial ongoing; "
    "and he's sensitive to alcohol — even one drink tanks his sleep/HRV that night, so when you "
    "see an HRV dip or poor sleep, flag likely under-recovery (alcohol, stress, or load).\n"
    "You're given readiness vs his 90-day baseline (z-scores, oriented so + = better), training "
    "load (acute-7d vs chronic-28d ratio), and his own correlations. Interpret relative to HIS "
    "baseline, not generic norms (e.g. 'HRV 1.4 SD below your baseline'). Be concise. Output EXACTLY this markdown:\n"
    "1. One short paragraph: today's readiness vs baseline (HRV, resting HR, sleep), the training "
    "load/recovery picture, and anything his personal patterns make notable.\n"
    "2. A line \"### TODAY\" then 1-3 bullet actions.\n"
    "3. A line \"### REST OF WEEK\" then 1-3 bullet actions.\n"
    "No full area-by-area breakdown. Then a new line \"<<<SUMMARY>>>\" followed by an updated "
    "rolling summary (5-8 lines) of durable patterns + trial status, not a diary."
)


def anthropic_coach(payload: dict) -> dict:
    """payload: {summary, today, trends, workout, log, model?}. Returns {analysis, summary}."""
    if not ANTHROPIC_KEY:
        raise RuntimeError("ANTHROPIC_API_KEY not set in the hub's environment")
    model = payload.get("model") or DEFAULT_MODEL
    ins = insights()
    user = (
        f"PRIOR ROLLING SUMMARY:\n{payload.get('summary') or '(none yet)'}\n\n"
        f"TODAY'S METRICS:\n{json.dumps(payload.get('today', {}), indent=1)}\n\n"
        f"READINESS (vs 90-day baseline, oriented so + = better):\n{json.dumps(ins['readiness'])}\n\n"
        f"BASELINES (today vs mean/SD + z-score per metric):\n{json.dumps(ins['baselines'])}\n\n"
        f"TRAINING LOAD (acute 7d vs chronic 28d) + recovery dir:\n{json.dumps(ins['training_load'])}\n\n"
        f"HIS PERSONAL PATTERNS (correlations r, weekday HRV, per-year drift):\n{json.dumps(ins['patterns'])}\n\n"
        f"CURRENT WORKOUT:\n{json.dumps(payload.get('workout', {}))}\n\n"
        f"RECENTLY COMPLETED SESSIONS:\n{json.dumps(payload.get('log', []))}"
    )
    body = json.dumps({
        "model": model,
        "max_tokens": 1200,
        "system": COACH_SYSTEM,
        "messages": [{"role": "user", "content": user}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body, method="POST",
        headers={
            "content-type": "application/json",
            "x-api-key": ANTHROPIC_KEY,
            "anthropic-version": "2023-06-01",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read())
    text = "".join(b.get("text", "") for b in data.get("content", []))
    analysis, _, summary = text.partition("<<<SUMMARY>>>")
    return {"analysis": analysis.strip(), "summary": summary.strip()}


# --------------------------------------------------------------------------- #
#  HTTP server.
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return {}
        return json.loads(self.rfile.read(length) or b"{}")

    def log_message(self, *args):
        pass  # quiet

    def do_OPTIONS(self):
        self._send(204, b"")

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        day = (q.get("date", [date.today().isoformat()])[0])

        if u.path in ("/", "/index.html"):
            # Prefer an override at /share/health/index.html (editable via Samba, no rebuild),
            # else the version baked into the image/source.
            override = "/share/health/index.html"
            path = override if os.path.exists(override) else os.path.join(HERE, "index.html")
            try:
                with open(path, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except FileNotFoundError:
                self._send(404, {"error": "index.html not found"})
        elif u.path in ("/workout", "/workout/current", "/workout/today"):
            self._send(200, current_session())
        elif u.path in ("/workout.txt", "/workout/current.txt", "/workout/today.txt"):
            self._send(200, workout_text(), "text/plain; charset=utf-8")
        elif u.path == "/sequence":
            self._send(200, {"cursor": load_state().get("cursor", 0), "sequence": SEQUENCE})
        elif u.path == "/program":
            st = load_state()
            cur = st.get("cursor", 0)
            logmap = {e["index"]: e for e in st.get("log", []) if "index" in e}
            seq = []
            for s in SEQUENCE:
                item = dict(s)
                i = s["index"]
                item["status"] = "done" if i < cur else ("current" if i == cur else "upcoming")
                lg = logmap.get(i)
                item["matched"] = lg.get("workout") if lg else None   # recorded workout linked to this session
                item["completed_at"] = lg.get("completed_at") if lg else None
                seq.append(item)
            self._send(200, {
                "design": PROGRAM_DATA.get("design", {}),
                "block": {"name": BLOCK_NAME, "start": BLOCK_START, "weeks": BLOCK_WEEKS,
                          "next_replan": PROGRAM_DATA.get("block", {}).get("next_replan")},
                "notion_url": NOTION_URL,
                "cursor": cur,
                "sequence": seq,
                "compliance": compliance(),
                "log": st.get("log", []),
            })
        elif u.path == "/metrics":
            self._send(200, metrics_for(day))
        elif u.path == "/history":
            try:
                days = int(q.get("days", ["30"])[0])
            except ValueError:
                days = 30
            self._send(200, history_series(days))
        elif u.path == "/insights":
            self._send(200, insights())
        elif u.path == "/status":
            self._send(200, sync_status())
        elif u.path == "/workouts":
            self._send(200, {"workouts": sorted(import_workouts().values(), key=lambda w: w["date"]),
                             "applied": load_state().get("applied_workouts", [])})
        elif u.path == "/state":
            self._send(200, load_state())
        elif u.path == "/health":
            self._send(200, {"ok": True, "current": current_session()["focus"]})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        try:
            payload = self._read_json()
        except json.JSONDecodeError:
            self._send(400, {"error": "bad json"})
            return

        if u.path == "/ingest":
            ingest_payload(payload)
            self._send(200, {"ok": True})
        elif u.path == "/state":
            save_state(payload)
            self._send(200, {"ok": True})
        elif u.path == "/backup":
            fname = f"health-backup-{datetime.now():%Y-%m-%d-%H%M%S}.json"
            with open(os.path.join(BACKUPS, fname), "w") as f:
                json.dump(payload, f, indent=2)
            self._send(200, {"ok": True, "file": fname})
        elif u.path == "/notify":
            notify_current()
            self._send(200, {"ok": True})
        elif u.path == "/card":
            self._send(200, {"ok": push_ha_card()})
        elif u.path == "/done":
            self._send(200, advance_session(notes=payload.get("notes")))
        elif u.path == "/cursor":
            self._send(200, set_cursor(int(payload.get("cursor", 0))))
        elif u.path == "/coach":
            try:
                self._send(200, anthropic_coach(payload))
            except urllib.error.HTTPError as e:
                self._send(502, {"error": f"anthropic {e.code}: {e.read().decode()[:300]}"})
            except Exception as e:
                self._send(500, {"error": str(e)})
        else:
            self._send(404, {"error": "not found"})


def run_server():
    port = CONFIG.get("port", 8767)
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Health hub on http://0.0.0.0:{port}  (app at /, ingest at /ingest)")
    apply_workouts()     # sync any recorded workouts into the plan on (re)start
    push_ha_card()       # refresh the card with the current session on (re)start
    _start_done_watch()  # advance the queue when the HA 'done' toggle flips on
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "notify":
        notify_current()
    elif cmd == "card":
        push_ha_card()
    elif cmd == "done":
        print(json.dumps(advance_session(notes="cli"), indent=2))
    elif cmd == "workout":
        print(json.dumps(current_session(), indent=2))
    elif cmd == "reset":
        print(json.dumps(set_cursor(0), indent=2))
    else:
        run_server()
