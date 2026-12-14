"""TAZK pricing and storm logic. Pure functions plus a cached Open-Meteo forecast.
Everything that touches money lives here, on the server, so a customer can never choose or fake the numbers."""
import os
import re
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

CHI = ZoneInfo("America/Chicago")
LAT = float(os.getenv("WEATHER_LAT", "41.8661"))   # Wheaton, IL
LON = float(os.getenv("WEATHER_LON", "-88.1070"))

DEFAULT_CONFIG = {
    "payOnSite": True,
    "cardEnabled": False,   # turn on only after Stripe is connected
    "snowWindowHours": 6,
    "zones": ["Wheaton", "Glen Ellyn", "Naperville", "Carol Stream", "Glendale Heights"],
    "rush": {"asap": 0.25, "today": 0.10, "tomorrow": 0.0, "date": 0.0},
    "snow": {
        "on": True,
        "tiers": [
            {"label": "Light snow", "max": 0.5, "mult": 1.0},
            {"label": "Moderate snow", "max": 2, "mult": 1.2},
            {"label": "Heavy snow", "max": 6, "mult": 1.5},
            {"label": "Major storm", "max": 99, "mult": 1.9},
        ],
        "levels": {
            "standard": {"label": "Standard", "mult": 1.0, "visits": ["After the storm"]},
            "active": {"label": "Active clearing", "mult": 1.5, "visits": ["While it snows", "Final pass after the storm"]},
            "vip": {"label": "VIP Always Clear", "mult": 2.5, "visits": ["Before the storm", "During the storm", "After the storm"]},
        },
        "afterHours": 24, "minTrace": 0.1, "cap": 3.5, "alertIn": 1, "passCountsAt": 2,
    },
    "pass": {
        "season": {"price": 349, "storms": 12, "level": "standard", "extrasOff": 0.2},
        "vip": {"price": 899, "storms": 14, "level": "vip", "extrasOff": 1.0},
        "pilotSlots": 10, "costPerVisit": 28,
        "soldOut": True,   # passes show as sold out with a waitlist until the numbers are proven
    },
    # While TAZK runs with its own crew: when this many jobs are open, new requests join a waitlist (no guarantee).
    "capacity": {"enabled": False, "snow": 25, "other": 8},
    # Autopilot: dispatches by itself while the owner is busy. Minutes: assign an unclaimed job, reassign one that
    # did not start, and alert the owner about a job still without an operator. maxPerCrew caps open jobs per person.
    "autopilot": {"enabled": False, "assignAfterMin": 10, "reassignAfterMin": 20, "escalateAfterMin": 30, "maxPerCrew": 4},
    # Crew pay, worked out by the server when a visit is finished. crewShare of the job value (a job covered by a pass
    # counts at its regular price), never less than minPerVisit. hourly: pay per hour on shift (0 = not paid by the hour).
    "pay": {"crewShare": 0.65, "minPerVisit": 0, "hourly": 0},
    "photos": {"requiredOnFinish": 1},
    "catalog": {  # sizes and add-ons per service. The base price comes from services.base_price.
        "cleaning": {"sizes": {"studio": 1, "1bed": 1.3, "2bed": 1.7, "3bed": 2.2},
                     "addons": {"fridge": 35, "windows": 40, "carpet": 60}},
        "turnover": {"sizes": {"studio": 1, "1bed": 1.3, "2bed": 1.7, "3bed": 2.2},
                     "addons": {"paint": 90, "locks": 45, "haul": 60}},
        "junk": {"sizes": {"item": 1, "few": 1.7, "garage": 3.2, "truck": 4.6}, "addons": {"stairs": 25, "sweep": 15}},
        "handyman": {"sizes": {"1h": 1, "2h": 1.8, "half": 3.2}, "addons": {"parts": 20}},
        "battery": {"sizes": {}, "addons": {"test": 10}},
        "snow": {"sizes": {}, "addons": {"drive": 45, "veh": 20, "salt": 15}},   # veh is per vehicle
    },
}


def deep_merge(base, extra):
    out = deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# ---------------- Forecast ----------------
# National Weather Service (api.weather.gov): free for any use, including commercial. It asks for a
# User-Agent that says who is calling; set NWS_USER_AGENT in Render, e.g. "TAZK (you@yourmail.com)".
NWS_UA = os.getenv("NWS_USER_AGENT", "TAZK snow service (tazk-api.onrender.com)").strip()
_cache = {"t": 0.0, "hours": None, "hist": {}, "grid": os.getenv("NWS_GRID_URL", "").strip() or None}

_MM = {"wmoUnit:mm": 1 / 25.4, "wmoUnit:cm": 1 / 2.54, "wmoUnit:m": 1000 / 25.4, "wmoUnit:in": 1.0}


def _duration_hours(s):
    """ISO 8601 duration as NWS writes it (PT1H, PT6H, P1D, P1DT6H) -> whole hours, at least 1."""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", s or "")
    if not m:
        return 1
    d, h, mi = (int(x or 0) for x in m.groups())
    return max(1, d * 24 + h + (1 if mi else 0))


def parse_nws_snow(grid_json):
    """NWS gridpoint JSON -> {local hour (naive, Chicago): inches}. Each period's total is spread evenly over its hours."""
    snow = grid_json["properties"]["snowfallAmount"]
    k = _MM.get(snow.get("uom", "wmoUnit:mm"), 1 / 25.4)
    out = {}
    for v in snow.get("values", []):
        start_s, _, dur = v["validTime"].partition("/")
        start = datetime.fromisoformat(start_s).astimezone(CHI).replace(minute=0, second=0, microsecond=0, tzinfo=None)
        n = _duration_hours(dur)
        per = float(v.get("value") or 0) * k / n
        for i in range(n):
            t = start + timedelta(hours=i)
            out[t] = out.get(t, 0.0) + per
    return out


def _nws_get(client, url):
    last = None
    for _ in range(3):   # the gridpoint service returns an occasional 500/503; a retry usually works
        try:
            r = client.get(url, headers={"User-Agent": NWS_UA, "Accept": "application/geo+json"})
            if r.status_code < 500:
                r.raise_for_status()
                return r.json()
            last = RuntimeError(f"NWS {r.status_code}")
        except Exception as e:
            last = e
        time.sleep(1.5)
    raise last


def fetch_hours(force=False):
    """Hourly snowfall in inches: list of (aware datetime, inches), from 24 h ago to 3 days ahead.
    Cached 15 min, stale up to 6 h if NWS fails. NWS only forecasts ahead, so the past hours come from what
    earlier fetches saw (kept in memory) plus any extra history the caller merges in (see main.hours_now)."""
    import httpx  # lazy, so pricing can be unit tested without it
    age = time.time() - _cache["t"]
    if not force and _cache["hours"] is not None and age < 900:
        return _cache["hours"]
    try:
        with httpx.Client(timeout=12.0, follow_redirects=True) as c:
            if not _cache["grid"]:
                _cache["grid"] = _nws_get(c, f"https://api.weather.gov/points/{LAT:.4f},{LON:.4f}")["properties"]["forecastGridData"]
            ahead = parse_nws_snow(_nws_get(c, _cache["grid"]))
        now = datetime.now(CHI).replace(minute=0, second=0, microsecond=0, tzinfo=None)
        hist = _cache["hist"]
        for t, s in ahead.items():
            hist[t] = s                      # newest forecast wins for every hour it covers
        lo, hi = now - timedelta(hours=24), now + timedelta(hours=72)
        for t in [t for t in hist if t < lo - timedelta(hours=6)]:
            del hist[t]
        hours = [(t.replace(tzinfo=CHI), hist.get(t, 0.0)) for t in (lo + timedelta(hours=i) for i in range(97)) if t <= hi]
        _cache.update(t=time.time(), hours=hours)
        return hours
    except Exception as e:
        print(f"TAZK_FORECAST_ERROR: {type(e).__name__}: {e}", flush=True)
        if _cache["hours"] is not None and age < 6 * 3600:
            return _cache["hours"]
        return None


def forecast_payload(hours):
    """The shape the customer app already reads: hourly times and inches plus 3 daily totals, Chicago time."""
    if not hours:
        return {"ok": False}
    today = datetime.now(CHI).date()
    days = [(today + timedelta(days=i)).isoformat() for i in range(3)]
    sums = {d: 0.0 for d in days}
    ht, hs = [], []
    for t, s in hours:
        ht.append(t.strftime("%Y-%m-%dT%H:00"))
        hs.append(round(s, 2))
        if t.date().isoformat() in sums:
            sums[t.date().isoformat()] += s
    return {"ok": True, "source": "NWS", "days": days, "d": [round(sums[d], 2) for d in days], "ht": ht, "hs": hs}


def build_events(hours, min_trace):
    """Group snowy hours (gap of 3 h or less) into storms."""
    events, cur, last = [], None, None
    for t, s in hours or []:
        if s < min_trace:
            continue
        if cur and (t - last) <= timedelta(hours=4):
            cur["end"] = t + timedelta(hours=1)
            cur["inches"] += s
        else:
            cur = {"start": t, "end": t + timedelta(hours=1), "inches": s}
            events.append(cur)
        last = t
    return events


def tier_for(cfg, inches):
    tiers = cfg["snow"]["tiers"]
    for t in tiers:
        if inches <= t["max"]:
            return t
    return tiers[-1]


def storm_ctx(cfg, hours=None, now=None):
    """What the customer is looking at right now: phase (before / during / after / none), inches and the storm tier."""
    now = now or datetime.now(CHI)
    s = cfg["snow"]
    hours = fetch_hours() if hours is None else hours
    none = {"active": False, "phase": "none", "inches": 0.0, "hours_to": None, "tier": None, "mult": 1.0, "key": None,
            "forecast_ok": hours is not None}
    if not hours or not s.get("on", True):
        return none
    ev = [e for e in build_events(hours, s["minTrace"]) if e["inches"] >= s["minTrace"]]
    pick, phase = None, None
    for e in ev:
        if e["start"] <= now < e["end"]:
            pick, phase = e, "during"
            break
    if not pick:
        upcoming = [e for e in ev if e["start"] > now]
        if upcoming:
            pick, phase = upcoming[0], "before"
    if not pick:
        past = [e for e in ev if e["end"] <= now and (now - e["end"]) <= timedelta(hours=s["afterHours"])]
        if past:
            pick, phase = past[-1], "after"
    if not pick:
        return none
    t = tier_for(cfg, pick["inches"])
    return {"active": True, "phase": phase, "inches": round(pick["inches"], 1),
            "hours_to": round((pick["start"] - now).total_seconds() / 3600, 1) if phase == "before" else 0,
            "tier": t["label"], "mult": t["mult"], "key": pick["start"].strftime("%Y-%m-%dT%H"),
            "starts": pick["start"].isoformat(), "ends": pick["end"].isoformat(), "forecast_ok": True}


# ---------------- Quote ----------------
class QuoteError(ValueError):
    pass


def level_allowed(level, ctx):
    return not (ctx["phase"] == "after" and level in ("active", "vip"))


def quote(cfg, slug, base, options, level, when_mode, ctx, pass_type=None):
    """Return the price breakdown. `options` = {"size": key, "addons": {key: qty}}."""
    options = options or {}
    cat = cfg["catalog"].get(slug, {"sizes": {}, "addons": {}})
    lines = []
    if slug == "snow":
        if not cfg["snow"].get("on", True):
            raise QuoteError("Snow removal is paused")
        level = level or "standard"
        if level not in cfg["snow"]["levels"]:
            raise QuoteError("Unknown service level")
        if not level_allowed(level, ctx):
            raise QuoteError("The storm already passed. Standard is the only level available")
        lines.append({"label": "Entryway and walkway", "amount": float(base)})
        extras = 0.0
        for k, qty in (options.get("addons") or {}).items():
            if k not in cat["addons"]:
                raise QuoteError("Unknown add-on: " + str(k))
            q = max(1, min(int(qty), 6)) if k == "veh" else 1
            amt = float(cat["addons"][k]) * q
            extras += amt
            lines.append({"label": k, "amount": amt, "qty": q})
        sub = float(base) + extras
        tier_mult = ctx["mult"] if ctx["active"] else 1.0
        mult = min(tier_mult * cfg["snow"]["levels"][level]["mult"], cfg["snow"]["cap"])
        total = round(sub * mult)
        info = {"lines": lines, "subtotal": sub, "multiplier": round(mult, 3), "level": level,
                "tier": ctx["tier"], "phase": ctx["phase"], "inches": ctx["inches"], "rush": 0.0, "total": total,
                "visits": len(cfg["snow"]["levels"][level]["visits"])}
        if pass_type:
            p = cfg["pass"][pass_type]
            covered = float(base) if pass_type == "season" else sub
            rest = sub - covered
            info["pass"] = pass_type
            info["total"] = round(rest * (1 - p["extrasOff"]))
            info["multiplier"] = 1.0
            info["note"] = "Storm pricing does not apply to storms covered by your pass"
        return info
    size_key = options.get("size")
    mult = 1.0
    if cat["sizes"]:
        if size_key not in cat["sizes"]:
            raise QuoteError("Pick a size")
        mult = float(cat["sizes"][size_key])
    sub = float(base) * mult
    lines.append({"label": "Base", "amount": round(sub, 2)})
    for k, qty in (options.get("addons") or {}).items():
        if k not in cat["addons"]:
            raise QuoteError("Unknown add-on: " + str(k))
        sub += float(cat["addons"][k])
        lines.append({"label": k, "amount": float(cat["addons"][k])})
    rush = float(cfg["rush"].get(when_mode or "tomorrow", 0))
    total = round(sub * (1 + rush))
    return {"lines": lines, "subtotal": round(sub, 2), "rush": rush, "total": total, "visits": 1, "level": None}
