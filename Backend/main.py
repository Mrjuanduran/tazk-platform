import hmac
import json
import re as _re
import os
import threading
import traceback
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from supabase import create_client

from . import pricing as pr

try:
    from pywebpush import webpush
except Exception:   # push is optional: without the library the API still works
    webpush = None

# --------------------------------------------------
# SUPABASE CONFIGURATION
# --------------------------------------------------

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_ANON_KEY = os.environ["SUPABASE_ANON_KEY"]
SUPABASE_SERVICE_ROLE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
CRON_SECRET = os.getenv("CRON_SECRET", "")
SEASON = os.getenv("TAZK_SEASON", "2026-27")

db = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)

# --------------------------------------------------
# FASTAPI
# --------------------------------------------------

app = FastAPI(
    title="TAZK API",
    version="1.2.0",
    description="Central API for TAZK Customer, Crew and Admin",
)

@app.middleware("http")
async def catch_errors(request: Request, call_next):
    """Any crash becomes a JSON 500 that still carries the CORS headers (added by the middleware wrapped around this one),
    so the browser shows the real message instead of a vague network error. The traceback goes to the Render logs."""
    try:
        return await call_next(request)
    except Exception as e:
        print(f"TAZK_UNHANDLED {request.method} {request.url.path}: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"detail": f"Server error ({type(e).__name__})"})


origins = os.getenv("TAZK_ALLOWED_ORIGINS", "http://localhost:3000,http://localhost:8000").split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[x.strip() for x in origins if x.strip()],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "PUT", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

app.add_middleware(GZipMiddleware, minimum_size=800)

bearer_scheme = HTTPBearer(auto_error=False)

_USER_CACHE = {}   # token -> (expires, profile): saves two round trips to Supabase on every call
USER_TTL = 45

# --------------------------------------------------
# MODELS
# --------------------------------------------------


class RequestCreate(BaseModel):
    service_id: Optional[str] = None
    service_slug: Optional[str] = None
    address: str = Field(min_length=3, max_length=500)
    city: Optional[str] = None
    state: Optional[str] = None
    postal_code: Optional[str] = None
    latitude: Optional[float] = Field(default=None, ge=-90, le=90)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180)
    requested_at: Optional[datetime] = None
    notes: Optional[str] = Field(default=None, max_length=3000)
    photos: list[str] = Field(default_factory=list, max_length=12)
    # new: the server decides the price from these, never from the client
    zone: Optional[str] = None
    level: Optional[str] = None                      # snow only
    when_mode: Optional[str] = None                  # asap | today | tomorrow | date
    options: dict[str, Any] = Field(default_factory=dict)   # {"size": "2bed", "addons": {"fridge": 1}}
    pay_method: str = "onsite"
    use_pass: bool = False


class QuoteBody(BaseModel):
    service_slug: str
    level: Optional[str] = None
    when_mode: Optional[str] = None
    requested_at: Optional[datetime] = None
    options: dict[str, Any] = Field(default_factory=dict)
    use_pass: bool = False


class AssignmentCreate(BaseModel):
    crew_user_id: str


class StatusUpdate(BaseModel):
    status: str


class VisitDone(BaseModel):
    photos: list[str] = Field(default_factory=list, max_length=12)


class ShiftBody(BaseModel):
    online: bool
    zone: Optional[str] = None


class ApplicationBody(BaseModel):
    full_name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=7, max_length=30)
    email: Optional[str] = Field(default=None, max_length=200)
    zone: Optional[str] = Field(default=None, max_length=60)
    skills: Optional[str] = Field(default=None, max_length=200)
    website: Optional[str] = Field(default=None, max_length=200)   # hidden field: people leave it empty, bots fill it in


class ConfigBody(BaseModel):
    config: dict[str, Any]


class ServicePatch(BaseModel):
    active: Optional[bool] = None
    base_price: Optional[float] = Field(default=None, ge=0, le=100000)


class RatingBody(BaseModel):
    rating: int = Field(ge=1, le=5)


class VerifyBody(BaseModel):
    verified: bool


class PassCreate(BaseModel):
    customer_id: str
    type: str


# --------------------------------------------------
# AUTHENTICATION
# --------------------------------------------------


def get_user(credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme)):
    if not credentials:
        raise HTTPException(status_code=401, detail="Missing access token")
    token = credentials.credentials.strip()
    if not token:
        raise HTTPException(status_code=401, detail="Empty access token")
    hit = _USER_CACHE.get(token)
    if hit and hit[0] > time.time():
        return dict(hit[1])
    try:
        response = httpx.get(
            f"{SUPABASE_URL}/auth/v1/user",
            headers={"apikey": SUPABASE_ANON_KEY, "Authorization": f"Bearer {token}"},
            timeout=15.0,
        )
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Authentication service unavailable")
    if response.status_code in (401, 403):
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    if response.status_code != 200:
        raise HTTPException(status_code=503, detail="Could not validate authentication")
    try:
        user_id = response.json().get("id")
    except Exception:
        raise HTTPException(status_code=502, detail="Invalid authentication response")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid user identity")
    try:
        profile = db.table("profiles").select("*").eq("id", user_id).limit(1).execute()
    except Exception as e:
        print(f"TAZK_PROFILE_ERROR: {type(e).__name__}: {repr(e)}", flush=True)
        raise HTTPException(status_code=500, detail="Could not load user profile")
    if not profile.data:
        raise HTTPException(status_code=403, detail="User profile not found")
    if len(_USER_CACHE) > 500:
        _USER_CACHE.clear()
    _USER_CACHE[token] = (time.time() + USER_TTL, profile.data[0])
    return dict(profile.data[0])


def get_user_optional(credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme)):
    """For public pages (services, prices, forecast): a visitor without an account gets None instead of a 401."""
    if not credentials or not credentials.credentials.strip():
        return None
    return get_user(credentials)


VAPID_PUBLIC = os.getenv("VAPID_PUBLIC_KEY", "").strip()
VAPID_PRIVATE = os.getenv("VAPID_PRIVATE_KEY", "").strip()
VAPID_SUBJECT = os.getenv("VAPID_SUBJECT", "https://tazk-api.onrender.com").strip()


def _push_send(rows, payload):
    for r in rows:
        try:
            webpush(subscription_info={"endpoint": r["endpoint"], "keys": {"p256dh": r["p256dh"], "auth": r["auth"]}},
                    data=json.dumps(payload), vapid_private_key=VAPID_PRIVATE, vapid_claims={"sub": VAPID_SUBJECT}, ttl=3600)
        except Exception as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (404, 410):   # the device unsubscribed or uninstalled the app
                try:
                    db.table("push_subscriptions").delete().eq("endpoint", r["endpoint"]).execute()
                except Exception:
                    pass
            else:
                print(f"TAZK_PUSH_ERROR: {type(e).__name__}: {e}", flush=True)


def push(title, body, user_ids=None, role=None, url="/", tag=None):
    """Send a web push in the background. Never raises: an alert must not break the action that caused it."""
    if not (webpush and VAPID_PUBLIC and VAPID_PRIVATE):
        return
    try:
        q = db.table("push_subscriptions").select("*")
        if user_ids is not None:
            if not user_ids:
                return
            q = q.in_("user_id", list(user_ids))
        elif role:
            q = q.eq("role", role)
        rows = q.execute().data or []
        if not rows:
            return
        es_ids = set()
        if any(r.get("role") == "customer" for r in rows) or user_ids is not None:
            try:
                ids = list({r["user_id"] for r in rows if r.get("user_id")})
                es_ids = {p["id"] for p in (db.table("profiles").select("id,lang").in_("id", ids).execute().data or []) if p.get("lang") == "es"}
            except Exception:   # before sql/006 there is no lang column
                es_ids = set()
        en = [r for r in rows if r.get("user_id") not in es_ids]
        es = [r for r in rows if r.get("user_id") in es_ids]
        if en:
            threading.Thread(target=_push_send, args=(en, {"title": title, "body": body, "url": url, "tag": tag}), daemon=True).start()
        if es:
            threading.Thread(target=_push_send, args=(es, {"title": to_es(title), "body": to_es(body), "url": url, "tag": tag}), daemon=True).start()
    except Exception as e:
        print(f"TAZK_PUSH_LOOKUP_ERROR: {type(e).__name__}: {e}", flush=True)


ES_PUSH = {
    "Booking confirmed": "Reserva confirmada",
    "Your operator is on the way": "Tu operador va en camino",
    "Get ready, they are heading to you.": "Prepárate, ya va hacia ti.",
    "Work started": "Empezó el trabajo",
    "Your service is in progress.": "Tu servicio está en curso.",
    "Job done": "Trabajo terminado",
    "Your service is complete. Rate your experience in Activity.": "Tu servicio está listo. Califica tu experiencia en Actividad.",
    "Job cancelled": "Trabajo cancelado",
    "This job was cancelled.": "Este trabajo fue cancelado.",
    "Visit done": "Visita terminada",
    "Your operator finished a visit. The next one is coming.": "Tu operador terminó una visita. La siguiente viene en camino.",
    "New operator coming": "Viene otro operador",
    "Your operator changed. We are matching you with another one.": "Tu operador cambió. Te estamos asignando otro.",
    "Snow is coming": "Viene nieve",
    "Snow delay": "Retraso por nieve",
    "A big storm may delay your snow service. We will keep you posted.": "Una tormenta grande puede retrasar tu servicio de nieve. Te mantendremos al tanto.",
    "Operator assigned": "Operador asignado",
    "Test alert": "Alerta de prueba",
}
ES_PATTERNS = [
    (_re.compile(r"^About ([\d.]+) in expected\. We are ready\.$"), r"Se esperan unas \1 pulgadas. Estamos listos."),
    (_re.compile(r"^(.+): We will clear it after the next snowfall and alert you when snow is on the way\.$"), r"\1: lo limpiamos después de la próxima nevada y te avisamos cuando venga nieve."),
    (_re.compile(r"^(.+): We are finding your operator\. We will alert you when they accept\.$"), r"\1: estamos buscando a tu operador. Te avisamos cuando acepte."),
]


def to_es(text):
    if text in ES_PUSH:
        return ES_PUSH[text]
    for rx, out in ES_PATTERNS:
        if rx.match(text or ""):
            return rx.sub(out, text)
    return text


def push_customer(request_id, title, body):
    try:
        r = db.table("service_requests").select("customer_id").eq("id", request_id).limit(1).execute().data
        if r:
            push(title, body, user_ids=[r[0]["customer_id"]], tag="job-" + str(request_id))
    except Exception as e:
        print(f"TAZK_PUSH_CUSTOMER_ERROR: {type(e).__name__}: {e}", flush=True)


def verified_crew_ids():
    """Ids of verified crew, or None if the profiles table has no verified column (then everyone counts)."""
    try:
        return {p["id"] for p in (db.table("profiles").select("id,verified").eq("role", "crew").execute().data or []) if p.get("verified")}
    except Exception:
        return None


def push_crew_new_job(label, zone, price):
    """New job: alert the Crew on shift. If nobody is on shift, alert every Crew member and the admins so it is not missed."""
    try:
        ok = verified_crew_ids()
        on = [x["user_id"] for x in (db.table("crew_status").select("user_id").eq("online", True).execute().data or []) if ok is None or x["user_id"] in ok]
        text = f"{label}" + (f" in {zone}" if zone else "") + f" · ${price:g}"
        if on:
            push("New job", text, user_ids=on, tag="newjob")
        else:
            if ok is None:
                push("New job, nobody is on shift", text, role="crew", tag="newjob")
            else:
                push("New job, nobody is on shift", text, user_ids=list(ok), tag="newjob")
            push("New job, nobody is on shift", text, role="admin", tag="newjob-admin")
        push("New job", text, role="admin", tag="newjob-admin") if on else None
    except Exception as e:
        print(f"TAZK_PUSH_NEWJOB_ERROR: {type(e).__name__}: {e}", flush=True)


def is_verified(user):
    """Crew members take jobs and see exact addresses only after TAZK checks their identity and background.
    If the profiles table has no verified column yet, nobody is blocked."""
    return user.get("verified", True) is not False and user.get("verified", True) is not None


_HOUSE_NO = __import__("re").compile(r"^\s*\d+[\w-]*\s+")


def mask_open_job(r):
    """An open job as a crew member sees it before taking it: street and city, no house number, no notes or photos,
    and the map point rounded to about 1 km. The full address arrives once the job is theirs."""
    r = dict(r)
    r["address"] = _HOUSE_NO.sub("", r.get("address") or "")
    for k in ("notes", "photos", "postal_code"):
        r.pop(k, None)
    for k in ("latitude", "longitude"):
        if r.get(k) is not None:
            r[k] = round(float(r[k]), 2)
    r["masked"] = True
    return r


def require_role(user, roles):
    if user["role"] not in roles:
        raise HTTPException(status_code=403, detail="Insufficient permissions")


def fail(tag, e, detail, code=500):
    print(f"TAZK_{tag}: {type(e).__name__}: {repr(e)}", flush=True)
    raise HTTPException(status_code=code, detail=detail)


# --------------------------------------------------
# CONFIG (edited by the admin, read by every app)
# --------------------------------------------------

_cfg = {"t": 0.0, "v": None}


def get_config(force=False):
    if not force and _cfg["v"] is not None and time.time() - _cfg["t"] < 30:
        return _cfg["v"]
    try:
        r = db.table("app_config").select("value").eq("key", "config").limit(1).execute()
        stored = r.data[0]["value"] if r.data else {}
    except Exception as e:
        print(f"TAZK_CONFIG_ERROR: {type(e).__name__}: {repr(e)}", flush=True)
        stored = {}
    _cfg["v"] = pr.deep_merge(pr.DEFAULT_CONFIG, stored)
    _cfg["t"] = time.time()
    return _cfg["v"]


def validate_config(c: dict):
    """Checks every setting the apps read, so a typo in Admin can not break prices or crash quotes.
    Each problem names the setting, so the admin knows what to fix."""
    def bad(msg):
        raise HTTPException(status_code=400, detail="Setting not saved: " + msg)

    def num(v, lo, hi, name):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            bad(f"{name} must be a number")
        if not (lo <= float(v) <= hi):
            bad(f"{name} must be between {lo:g} and {hi:g}")
        return float(v)

    def flag(v, name):
        if not isinstance(v, bool):
            bad(f"{name} must be on or off")

    flag(c.get("payOnSite"), "Pay on site")
    flag(c.get("cardEnabled"), "Card payments")
    if not (c.get("payOnSite") or c.get("cardEnabled")):
        bad("at least one way to pay must be on")
    num(c.get("snowWindowHours"), 1, 48, "Snow window (hours)")
    zones = c.get("zones")
    if not isinstance(zones, list) or not 1 <= len(zones) <= 40 or not all(isinstance(z, str) and 1 <= len(z.strip()) <= 60 for z in zones):
        bad("service area needs 1 to 40 city names")
    rush = c.get("rush") or {}
    for k in ("asap", "today", "tomorrow", "date"):
        num(rush.get(k, 0), 0, 2, f"Rush fee {k}")
    if num(rush.get("asap", 0), 0, 2, "Rush fee asap") < num(rush.get("today", 0), 0, 2, "Rush fee today"):
        bad("the ASAP fee can not be lower than the Today fee")
    s = c.get("snow") or {}
    flag(s.get("on", True), "Snow removal")
    tiers = s.get("tiers")
    if not isinstance(tiers, list) or not 1 <= len(tiers) <= 8:
        bad("storm pricing needs 1 to 8 tiers")
    last = 0.0
    for i, tr in enumerate(tiers):
        if not isinstance(tr, dict) or not str(tr.get("label", "")).strip():
            bad(f"storm tier {i + 1} needs a name")
        mx = num(tr.get("max"), 0.01, 999, f"storm tier {i + 1} inches")
        num(tr.get("mult"), 0.1, 10, f"storm tier {i + 1} multiplier")
        if mx <= last:
            bad("storm tiers must go from fewer inches to more inches")
        last = mx
    levels = s.get("levels") or {}
    for k in ("standard", "active", "vip"):
        lv = levels.get(k)
        if not isinstance(lv, dict):
            bad(f"service level {k} is missing")
        num(lv.get("mult"), 0.1, 10, f"{k} level multiplier")
        if not isinstance(lv.get("visits"), list) or not 1 <= len(lv["visits"]) <= 5:
            bad(f"{k} level needs 1 to 5 visits")
    num(s.get("cap"), 1, 10, "Price cap")
    num(s.get("afterHours"), 1, 72, "Hours after a storm")
    num(s.get("minTrace"), 0, 2, "Smallest snowfall counted")
    num(s.get("alertIn"), 0, 24, "Inches for the snow alert")
    num(s.get("passCountsAt"), 0, 24, "Inches before a storm uses a pass")
    ps = c.get("pass") or {}
    for k in ("season", "vip"):
        pk = ps.get(k)
        if not isinstance(pk, dict):
            bad(f"{k} pass is missing")
        num(pk.get("price"), 0, 10000, f"{k} pass price")
        num(pk.get("storms"), 1, 100, f"{k} pass storms")
        num(pk.get("extrasOff"), 0, 1, f"{k} pass discount on extras")
        if pk.get("level") not in levels:
            bad(f"{k} pass level must be standard, active or vip")
    num(ps.get("pilotSlots"), 0, 10000, "Pilot slots")
    num(ps.get("costPerVisit"), 0, 1000, "Cost per visit")
    flag(ps.get("soldOut", False), "Passes sold out")
    cap = c.get("capacity") or {}
    flag(cap.get("enabled", False), "Capacity limit")
    num(cap.get("snow", 25), 1, 10000, "Snow capacity")
    num(cap.get("other", 8), 1, 10000, "Other capacity")
    ap = c.get("autopilot") or {}
    flag(ap.get("enabled", False), "Autopilot")
    a1 = num(ap.get("assignAfterMin", 10), 1, 240, "Autopilot: minutes before assigning")
    num(ap.get("reassignAfterMin", 20), 5, 240, "Autopilot: minutes before reassigning")
    if num(ap.get("escalateAfterMin", 30), 5, 720, "Autopilot: minutes before alerting you") < a1:
        bad("the alert to you must come after the automatic assignment")
    num(ap.get("maxPerCrew", 4), 1, 20, "Autopilot: open jobs per operator")
    pay = c.get("pay") or {}
    num(pay.get("crewShare", 0.65), 0, 1, "Crew pay: share of the job")
    num(pay.get("minPerVisit", 0), 0, 500, "Crew pay: minimum per visit")
    num(pay.get("hourly", 0), 0, 200, "Crew pay: per hour")
    num((c.get("photos") or {}).get("requiredOnFinish", 1), 0, 6, "Photos required to finish a job")
    for slug, cat in (c.get("catalog") or {}).items():
        for k, v in (cat.get("sizes") or {}).items():
            num(v, 0.1, 20, f"{slug} size {k}")
        for k, v in (cat.get("addons") or {}).items():
            num(v, 0, 5000, f"{slug} add-on {k}")


# --------------------------------------------------
# GENERAL
# --------------------------------------------------


@app.get("/")
def root():
    return {"name": "TAZK API", "status": "online"}


@app.get("/health")
def health():
    return {"status": "healthy", "service": "tazk-api"}


@app.get("/me")
def me(user=Depends(get_user)):
    return user


class ProfilePatch(BaseModel):
    full_name: Optional[str] = Field(default=None, max_length=120)
    phone: Optional[str] = Field(default=None, max_length=30)
    lang: Optional[str] = Field(default=None, max_length=5)


def clean_phone(v):
    d = "".join(c for c in (v or "") if c.isdigit())
    if len(d) == 11 and d.startswith("1"):
        d = d[1:]
    return d


def profile_complete(u):
    return len((u.get("full_name") or "").split()) >= 2 and len(clean_phone(u.get("phone"))) == 10


@app.patch("/me")
def update_me(body: ProfilePatch, user=Depends(get_user)):
    """The customer or crew member fills in their own name and phone; the profile card keeps growing from there."""
    upd = {}
    if body.full_name is not None:
        n = " ".join(body.full_name.split())
        if len(n.split()) < 2:
            raise HTTPException(status_code=400, detail="Enter your first and last name")
        upd["full_name"] = n
    if body.phone is not None:
        ph = clean_phone(body.phone)
        if len(ph) != 10:
            raise HTTPException(status_code=400, detail="Enter a 10 digit phone number")
        upd["phone"] = ph
    if body.lang is not None:
        if body.lang not in ("en", "es"):
            raise HTTPException(status_code=400, detail="Language must be en or es")
        upd["lang"] = body.lang
    if not upd:
        return user
    db.table("profiles").update(upd).eq("id", user["id"]).execute()
    _NAME_CACHE.pop(user["id"], None)
    _USER_CACHE.clear()
    return {**user, **upd}


class WaitlistBody(BaseModel):
    kind: str = Field(max_length=10)
    service_slug: Optional[str] = Field(default=None, max_length=40)
    plan: Optional[str] = Field(default=None, max_length=20)
    zone: Optional[str] = Field(default=None, max_length=60)
    address: Optional[str] = Field(default=None, max_length=200)
    level: Optional[str] = Field(default=None, max_length=20)
    note: Optional[str] = Field(default=None, max_length=300)
    options: dict = Field(default_factory=dict)


class WaitlistPatch(BaseModel):
    status: str = Field(max_length=12)


class MessageBody(BaseModel):
    body: str = Field(min_length=1, max_length=500)


class PushSub(BaseModel):
    endpoint: str = Field(min_length=10, max_length=1000)
    p256dh: str = Field(min_length=10, max_length=300)
    auth: str = Field(min_length=4, max_length=100)


class PushOff(BaseModel):
    endpoint: str = Field(min_length=10, max_length=1000)


# --------------------------------------------------
# SIGN-IN HANDOFF: Safari -> the app on the iPhone Home Screen
# --------------------------------------------------
import re as _re
_HANDOFF_CODE = _re.compile(r"^[A-Za-z0-9_-]{24,64}$")
HANDOFF_TTL_MIN = 15


class HandoffBody(BaseModel):
    refresh_token: str = Field(min_length=8, max_length=4000)


@app.post("/auth/handoff/{code}")
def handoff_put(code: str, body: HandoffBody, user=Depends(get_user)):
    """Safari opened the sign-in link: it proves the session with its access token and leaves the refresh token here."""
    if not _HANDOFF_CODE.match(code):
        raise HTTPException(status_code=400, detail="Invalid code")
    try:
        old = (datetime.now(timezone.utc) - timedelta(minutes=HANDOFF_TTL_MIN)).isoformat()
        db.table("auth_handoffs").delete().lt("created_at", old).execute()
        db.table("auth_handoffs").upsert({"code": code, "refresh_token": body.refresh_token, "user_id": user["id"],
                                          "created_at": datetime.now(timezone.utc).isoformat()}, on_conflict="code").execute()
    except Exception as e:
        fail("HANDOFF_PUT_ERROR", e, "Could not pass the sign-in to the app")
    return {"status": "ok"}


@app.get("/auth/handoff/{code}")
def handoff_get(code: str):
    """The Home Screen app asks with its own random code. One time only, and only for a few minutes."""
    if not _HANDOFF_CODE.match(code):
        raise HTTPException(status_code=400, detail="Invalid code")
    try:
        rows = db.table("auth_handoffs").select("refresh_token,created_at").eq("code", code).limit(1).execute().data
    except Exception as e:
        fail("HANDOFF_GET_ERROR", e, "Could not check the sign-in")
    if not rows:
        raise HTTPException(status_code=404, detail="Not signed in yet")
    db.table("auth_handoffs").delete().eq("code", code).execute()
    made = datetime.fromisoformat(rows[0]["created_at"].replace("Z", "+00:00"))
    if datetime.now(timezone.utc) - made > timedelta(minutes=HANDOFF_TTL_MIN):
        raise HTTPException(status_code=410, detail="That sign-in expired. Ask for a new link.")
    return {"refresh_token": rows[0]["refresh_token"]}


@app.get("/push/key")
def push_key():
    return {"key": VAPID_PUBLIC, "enabled": bool(webpush and VAPID_PUBLIC and VAPID_PRIVATE)}


@app.post("/push/subscribe")
def push_subscribe(body: PushSub, user=Depends(get_user)):
    db.table("push_subscriptions").upsert({"endpoint": body.endpoint, "user_id": user["id"], "role": user["role"],
                                           "p256dh": body.p256dh, "auth": body.auth}, on_conflict="endpoint").execute()
    return {"status": "ok"}


@app.post("/push/unsubscribe")
def push_unsubscribe(body: PushOff, user=Depends(get_user)):
    db.table("push_subscriptions").delete().eq("endpoint", body.endpoint).eq("user_id", user["id"]).execute()
    return {"status": "ok"}


@app.post("/push/test")
def push_test(user=Depends(get_user)):
    """Sends a test alert to the signed in user's own devices."""
    if not (webpush and VAPID_PUBLIC and VAPID_PRIVATE):
        raise HTTPException(status_code=503, detail="Push is not set up on the server yet")
    n = db.table("push_subscriptions").select("endpoint", count="exact").eq("user_id", user["id"]).execute().count or 0
    if not n:
        raise HTTPException(status_code=404, detail="No device is subscribed for this account")
    push("TAZK test", "If you see this, alerts work on this device.", user_ids=[user["id"]], tag="test")
    return {"status": "sent", "devices": n}


@app.get("/config")
def read_config(user=Depends(get_user_optional)):
    c = get_config()
    # customers and visitors do not need the cost side of the pass table
    if not user or user["role"] != "admin":
        c = {k: v for k, v in c.items() if k != "pass"} | {"pass": {k: v for k, v in c["pass"].items() if k in ("season", "vip")}}
    return c


@app.get("/storm")
def storm(user=Depends(get_user_optional)):
    return safe_storm(get_config())


@app.get("/forecast")
def forecast(user=Depends(get_user_optional)):
    """Hourly snow for the last 24 h and the next 3 days, from the same source that sets the prices."""
    return pr.forecast_payload(hours_now())


# --------------------------------------------------
# SERVICES
# --------------------------------------------------


@app.get("/services")
def list_services(user=Depends(get_user_optional)):
    result = db.table("services").select("*").eq("active", True).order("sort_order").order("name").execute()
    return result.data


def load_service(service_id=None, slug=None):
    q = db.table("services").select("*").eq("active", True)
    q = q.eq("id", service_id) if service_id else q.eq("slug", slug)
    r = q.limit(1).execute()
    if not r.data:
        raise HTTPException(status_code=400, detail="Service is unavailable")
    if not r.data[0].get("base_price") or float(r.data[0]["base_price"]) <= 0:
        raise HTTPException(status_code=400, detail="This service has no price yet")
    return r.data[0]


# --------------------------------------------------
# PASSES
# --------------------------------------------------


def find_pass(customer_id, slug, level, storm_key, counts=True):
    """An active pass that can cover this booking: right level, under the cap, no other open booking, storm not used yet."""
    if slug != "snow":
        return None
    try:
        return _find_pass(customer_id, level, storm_key, counts)
    except Exception as e:   # a pass lookup problem must never block a normal booking
        print(f"TAZK_PASS_LOOKUP_ERROR: {type(e).__name__}: {e}", flush=True)
        return None


def pass_counts(ctx):
    """Light snow does not use up a storm. Anything else (a real storm, or a booking for the next one) does."""
    return not (ctx.get("active") and ctx.get("inches", 0) < get_config()["snow"]["passCountsAt"])


def _find_pass(customer_id, level, storm_key, counts=True):
    r = db.table("season_passes").select("*").eq("customer_id", customer_id).eq("status", "active").eq("season", SEASON).execute()
    for p in r.data or []:
        cfg_p = get_config()["pass"][p["type"]]
        if cfg_p["level"] != level or (counts and p["storms_used"] >= p["storms_cap"]):
            continue
        busy = db.table("service_requests").select("id").eq("pass_id", p["id"]).not_.in_("status", ["completed", "cancelled"]).limit(1).execute()
        if busy.data:   # one open booking per pass at a time
            continue
        if storm_key:
            used = db.table("pass_storm_uses").select("id").eq("pass_id", p["id"]).eq("storm_key", storm_key).limit(1).execute()
            if used.data:
                continue
        return p
    return None


# --------------------------------------------------
# QUOTE (no write)
# --------------------------------------------------


NO_STORM = {"active": False, "phase": "none", "inches": 0.0, "hours_to": None, "tier": None, "mult": 1.0, "key": None, "forecast_ok": False}


_HN = {"t": 0.0, "v": None}


def hours_now(force=False):
    """Cached 60 s: /storm and /quote are called often and the storm_events lookup does not need to repeat."""
    if not force and _HN["v"] is not None and time.time() - _HN["t"] < 60:
        return _HN["v"]
    _HN["v"] = _hours_now(force)
    _HN["t"] = time.time()
    return _HN["v"]


def _hours_now(force=False):
    """NWS hourly forecast, plus the hours of recent storms saved in storm_events.
    NWS does not report the past, and Render may restart, so a storm that just ended is rebuilt from the table.
    That keeps the 'after the storm' window (and its pricing) working after a restart."""
    hours = pr.fetch_hours(force=force)
    if hours is None:
        return None
    try:
        since = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        rows = db.table("storm_events").select("starts_at,ends_at,inches").gte("ends_at", since).execute().data or []
    except Exception as e:
        print(f"TAZK_STORM_HISTORY_ERROR: {type(e).__name__}: {e}", flush=True)
        return hours
    now = datetime.now(pr.CHI)
    extra = {}
    for r in rows:
        try:
            s = datetime.fromisoformat(r["starts_at"]).astimezone(pr.CHI)
            e = datetime.fromisoformat(r["ends_at"]).astimezone(pr.CHI)
        except Exception:
            continue
        n = max(1, int((e - s).total_seconds() // 3600))
        for i in range(n):
            h = (s + timedelta(hours=i)).replace(minute=0, second=0, microsecond=0)
            if h < now:
                extra[h] = float(r.get("inches") or 0) / n
    if not extra:
        return hours
    return [(t, s if s > 0 else extra.get(t, 0.0)) for t, s in hours]


_ANCHOR = {}   # forecast key -> stable key, for a minute


def anchor_storm(ctx):
    """Give a storm one id for its whole life. The forecast moves the start hour as it updates, which used to make a
    new key each time (repeat alerts, a pass used twice). If a saved storm overlaps this one, reuse its key;
    otherwise save this one now, so later forecasts find it."""
    if not ctx.get("active") or not ctx.get("key") or not ctx.get("starts"):
        return ctx
    hit = _ANCHOR.get(ctx["key"])
    if hit and time.time() - hit[1] < 60:
        return {**ctx, "key": hit[0]}
    try:
        s = datetime.fromisoformat(ctx["starts"])
        e = datetime.fromisoformat(ctx["ends"])
        pad = timedelta(hours=6)
        rows = db.table("storm_events").select("storm_key,starts_at,ends_at").gte("ends_at", (s - pad).isoformat()).execute().data or []
        match = None
        for r in sorted(rows, key=lambda r: r.get("starts_at") or ""):
            rs, re_ = datetime.fromisoformat(r["starts_at"]), datetime.fromisoformat(r["ends_at"])
            if rs - pad <= e and s <= re_ + pad:
                match = r["storm_key"]
                break
        key = match or ctx["key"]
        db.table("storm_events").upsert({"storm_key": key, "starts_at": ctx["starts"], "ends_at": ctx["ends"],
                                         "inches": ctx["inches"], "tier": ctx["tier"]}, on_conflict="storm_key").execute()
    except Exception as ex:
        print(f"TAZK_STORM_ANCHOR_ERROR: {type(ex).__name__}: {ex}", flush=True)
        return ctx
    _ANCHOR[ctx["key"]] = (key, time.time())
    return {**ctx, "key": key}


def safe_storm(cfg, hours=None):
    try:
        return anchor_storm(pr.storm_ctx(cfg, hours=hours if hours is not None else hours_now()))
    except Exception as e:   # if the forecast breaks we price at the base rate, like when there is no snow
        print(f"TAZK_STORM_ERROR: {type(e).__name__}: {e}", flush=True)
        return dict(NO_STORM)


OPTION_KEYS = {"size", "addons", "batch", "pets"}
PETS = {"", "none", "dog", "cat", "both", "other"}


def clean_options(options):
    """Booking options come from the app: only known keys, short values, a few add-ons. Anything else is refused,
    so nobody can store large or odd data in a booking."""
    o = options or {}
    if not isinstance(o, dict) or set(o) - OPTION_KEYS:
        raise HTTPException(status_code=400, detail="Unknown booking option")
    out = {}
    if o.get("size") is not None:
        if not isinstance(o["size"], str) or len(o["size"]) > 20:
            raise HTTPException(status_code=400, detail="Invalid size")
        out["size"] = o["size"]
    add = o.get("addons") or {}
    if not isinstance(add, dict) or len(add) > 10:
        raise HTTPException(status_code=400, detail="Too many add-ons")
    clean_add = {}
    for k, v in add.items():
        if not isinstance(k, str) or len(k) > 20:
            raise HTTPException(status_code=400, detail="Invalid add-on")
        if isinstance(v, bool):
            v = 1 if v else 0
        if not isinstance(v, int) or not 0 <= v <= 6:
            raise HTTPException(status_code=400, detail="Invalid add-on amount")
        if v:
            clean_add[k] = v
    out["addons"] = clean_add
    if o.get("batch") is not None:
        if not isinstance(o["batch"], str) or len(o["batch"]) > 40:
            raise HTTPException(status_code=400, detail="Invalid order id")
        out["batch"] = o["batch"]
    if o.get("pets") is not None:
        if o["pets"] not in PETS:
            raise HTTPException(status_code=400, detail="Invalid pets answer")
        out["pets"] = o["pets"]
    return out


def build_quote(user, body_slug, base, level, when_mode, options, use_pass):
    cfg = get_config()
    ctx = safe_storm(cfg) if body_slug == "snow" else dict(NO_STORM)
    pass_row = None
    if use_pass and body_slug == "snow" and user["role"] == "customer":
        pass_row = find_pass(user["id"], body_slug, level or "standard", ctx.get("key"), pass_counts(ctx))
    try:
        q = pr.quote(cfg, body_slug, base, options, level, when_mode, ctx, pass_row["type"] if pass_row else None)
    except pr.QuoteError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return q, ctx, pass_row


OPEN_STATUSES = ["pending", "confirmed", "assigned", "en_route", "in_progress"]


def capacity_state(cfg=None):
    """How many jobs are open versus the limit. The limit only applies when the admin turns it on."""
    cfg = cfg or get_config()
    cap = cfg.get("capacity", {})
    out = {"enabled": bool(cap.get("enabled")), "snow": {"open": 0, "limit": int(cap.get("snow", 25)), "full": False},
           "other": {"open": 0, "limit": int(cap.get("other", 8)), "full": False}}
    try:
        svc = {x["id"]: x["slug"] for x in (db.table("services").select("id,slug").execute().data or [])}
        for r in (db.table("service_requests").select("service_id").in_("status", OPEN_STATUSES).execute().data or []):
            out["snow" if svc.get(r["service_id"]) == "snow" else "other"]["open"] += 1
    except Exception as e:
        print(f"TAZK_CAPACITY_ERROR: {type(e).__name__}: {e}", flush=True)
    if out["enabled"]:
        for k in ("snow", "other"):
            out[k]["full"] = out[k]["open"] >= out[k]["limit"]
    return out


def is_full(slug):
    cs = capacity_state()
    return bool(cs["enabled"] and cs["snow" if slug == "snow" else "other"]["full"])


@app.post("/quote")
def quote_route(body: QuoteBody, user=Depends(get_user)):
    svc = load_service(slug=body.service_slug)
    body.options = clean_options(body.options)
    when_mode = "next_storm" if body.service_slug == "snow" else normalize_when(body.when_mode, body.requested_at)[0]
    q, ctx, p = build_quote(user, body.service_slug, svc["base_price"] or 0, body.level, when_mode, body.options, body.use_pass)
    return {"quote": q, "storm": ctx, "pass_applied": bool(p), "capacity_full": is_full(body.service_slug)}


@app.get("/capacity")
def capacity(user=Depends(get_user)):
    cfg = get_config()
    cs = capacity_state(cfg)
    mine = []
    try:
        mine = db.table("waitlist").select("kind,service_slug,plan").eq("user_id", user["id"]).eq("status", "waiting").execute().data or []
    except Exception as e:   # before sql/008 the table does not exist
        print(f"TAZK_WAITLIST_READ_ERROR: {type(e).__name__}: {e}", flush=True)
    return {"enabled": cs["enabled"], "snow": {"full": cs["snow"]["full"]}, "other": {"full": cs["other"]["full"]},
            "pass_sold_out": bool(cfg["pass"].get("soldOut")), "my_waitlist": mine}


@app.post("/waitlist", status_code=201)
def join_waitlist(body: WaitlistBody, user=Depends(get_user)):
    require_role(user, ["customer"])
    body.options = clean_options(body.options)
    if body.kind == "service":
        if not body.service_slug:
            raise HTTPException(status_code=400, detail="Pick a service")
        key = ("service_slug", body.service_slug)
        what = body.service_slug
    elif body.kind == "pass":
        if not body.plan:
            raise HTTPException(status_code=400, detail="Pick a plan")
        key = ("plan", body.plan)
        what = {"snow": "Snow Season Pass", "season": "Snow Season Pass", "vip": "VIP All-Access Pass"}.get(body.plan, "Plan: " + body.plan)
    else:
        raise HTTPException(status_code=400, detail="Invalid waitlist type")
    try:
        have = db.table("waitlist").select("id").eq("user_id", user["id"]).eq("kind", body.kind).eq(key[0], key[1]).eq("status", "waiting").limit(1).execute().data
        if have:
            return {"status": "already"}
        db.table("waitlist").insert({"user_id": user["id"], "kind": body.kind, "service_slug": body.service_slug, "plan": body.plan,
                                     "zone": body.zone, "address": body.address, "level": body.level, "options": body.options or {}, "note": body.note}).execute()
    except Exception as e:
        fail("WAITLIST_ERROR", e, "Could not join the waitlist")
    push("New waitlist entry", f"{user.get('full_name') or 'A customer'} joined the waitlist: {what}", role="admin", tag="waitlist")
    return {"status": "joined"}


# --------------------------------------------------
# CUSTOMER REQUESTS
# --------------------------------------------------


MAX_OPEN_BOOKINGS = int(os.getenv("TAZK_MAX_OPEN_BOOKINGS", "6"))
MAX_BOOKINGS_10MIN = int(os.getenv("TAZK_MAX_BOOKINGS_10MIN", "6"))


def check_booking_limits(customer_id):
    """A customer can not flood the crew: a cap on open bookings and on bookings in 10 minutes.
    A normal order (a few services at once) stays well under both."""
    open_n = db.table("service_requests").select("id", count="exact").eq("customer_id", customer_id).in_("status", OPEN_STATUSES).execute().count or 0
    if open_n >= MAX_OPEN_BOOKINGS:
        raise HTTPException(status_code=429, detail=f"You have {open_n} open bookings. Wait until one is done, or cancel one, to book more.")
    since = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    recent = db.table("service_requests").select("id", count="exact").eq("customer_id", customer_id).gte("created_at", since).execute().count or 0
    if recent >= MAX_BOOKINGS_10MIN:
        raise HTTPException(status_code=429, detail="Too many bookings in a few minutes. Wait a little and try again.")


WHEN_MODES = ("asap", "today", "tomorrow", "date")
MAX_DAYS_AHEAD = 90


def normalize_when(mode, requested_at):
    """Returns (mode used for the price, requested_at). A picked date of today pays the same-day fee,
    tomorrow pays nothing extra, and only real future dates count as 'date'. Unknown modes are refused."""
    mode = mode or "tomorrow"
    if mode not in WHEN_MODES:
        raise HTTPException(status_code=400, detail="Choose when you want the service")
    now = datetime.now(pr.CHI)
    if mode in ("asap", "today"):
        return mode, now
    if mode == "tomorrow":
        return mode, (now + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    if not requested_at:
        raise HTTPException(status_code=400, detail="Pick a date for the visit")
    ra = requested_at if requested_at.tzinfo else requested_at.replace(tzinfo=timezone.utc)
    day = ra.astimezone(pr.CHI).date()
    if day < now.date():
        raise HTTPException(status_code=400, detail="That date has passed. Pick another day")
    if day > now.date() + timedelta(days=MAX_DAYS_AHEAD):
        raise HTTPException(status_code=400, detail=f"Book up to {MAX_DAYS_AHEAD} days ahead")
    if day == now.date():
        return "today", ra
    if day == now.date() + timedelta(days=1):
        return "tomorrow", ra
    return "date", ra


@app.post("/requests", status_code=201)
def create_request(body: RequestCreate, user=Depends(get_user)):
    require_role(user, ["customer"])
    if not profile_complete(user):
        raise HTTPException(status_code=409, detail="Add your full name and phone number to book")
    if (body.latitude is None) != (body.longitude is None):
        raise HTTPException(status_code=400, detail="Latitude and longitude must be provided together")
    if not body.service_id and not body.service_slug:
        raise HTTPException(status_code=400, detail="Pick a service")
    if body.pay_method not in ("onsite", "card"):
        raise HTTPException(status_code=400, detail="Invalid payment method")
    cfg = get_config()
    slug_for_cap = body.service_slug
    if not slug_for_cap and body.service_id:
        s0 = db.table("services").select("slug").eq("id", body.service_id).limit(1).execute().data
        slug_for_cap = s0[0]["slug"] if s0 else None
    if slug_for_cap and is_full(slug_for_cap):
        raise HTTPException(status_code=409, detail="CAPACITY_FULL")
    if body.pay_method == "onsite" and not cfg["payOnSite"]:
        raise HTTPException(status_code=400, detail="Pay on site is not available right now")
    if body.pay_method == "card" and not cfg.get("cardEnabled"):
        raise HTTPException(status_code=400, detail="Card payments open soon. Choose pay on site")
    if not body.zone:
        raise HTTPException(status_code=400, detail="Choose your city")
    if body.zone not in cfg["zones"]:
        raise HTTPException(status_code=400, detail="We are not in that city yet")
    body.options = clean_options(body.options)
    check_booking_limits(user["id"])
    try:
        svc = load_service(body.service_id, body.service_slug)
        slug = svc.get("slug") or body.service_slug
        if not slug:
            raise HTTPException(status_code=400, detail="Service is not configured")
        level = (body.level or "standard") if slug == "snow" else None
        if slug == "snow":
            when_mode, requested_at = "next_storm", None
        else:
            when_mode, requested_at = normalize_when(body.when_mode, body.requested_at)
        q, ctx, pass_row = build_quote(user, slug, svc["base_price"] or 0, level, when_mode, body.options, body.use_pass)

        payload = body.model_dump(mode="json", exclude_none=True, exclude={"service_slug", "use_pass", "options", "when_mode", "level", "requested_at", "pay_method"})
        payload.update(
            service_id=svc["id"], customer_id=user["id"], level=level, when_mode=when_mode, options=body.options,
            requested_at=requested_at.isoformat() if requested_at else None,
            price=q["total"], price_breakdown=q, storm=(ctx if slug == "snow" else None),
            pay_method=("card" if pass_row else body.pay_method), pay_status=("prepaid" if pass_row and q["total"] == 0 else "unpaid"),
            visits_total=q["visits"], pass_id=(pass_row["id"] if pass_row else None),
        )
        payload = {k: v for k, v in payload.items() if v is not None}

        labels = cfg["snow"]["levels"][level]["visits"] if slug == "snow" else ["Visit"]
        per = round(q["total"] / len(labels), 2)
        amounts = [per] * (len(labels) - 1) + [round(q["total"] - per * (len(labels) - 1), 2)]   # the last visit takes the cents left over
        visits = [{"visit_no": i + 1, "label": lab, "amount": amounts[i]} for i, lab in enumerate(labels)]

        # request + visits + pass use in one transaction (sql/004): all saved, or nothing
        try:
            req = db.rpc("create_service_request", {
                "p_request": payload, "p_visits": visits,
                "p_pass_id": pass_row["id"] if pass_row else None,
                "p_storm_key": ctx.get("key") if pass_row else None,
                "p_pass_counts": pass_counts(ctx) if pass_row else True,
            }).execute().data
        except Exception as e:
            text = str(e)
            for code, msg in (("pass_busy", "Your pass already covers an open booking. It can cover the next one when that job is done."),
                              ("pass_full", "Your pass has no storms left this season."),
                              ("pass_storm_used", "Your pass already covers this storm."),
                              ("pass_inactive", "Your pass is not active.")):
                if "TAZK:" + code in text:
                    raise HTTPException(status_code=409, detail=msg)
            raise
        if not isinstance(req, dict) or not req.get("id"):
            raise HTTPException(status_code=500, detail="Request was not created")
        if body.latitude is None:
            geocode_later(req["id"])
        push_crew_new_job(svc.get("name") or slug, body.zone or body.city, q["total"])
        if slug == "snow":
            confirm = "We will clear it after the next snowfall and alert you when snow is on the way."
        else:
            confirm = "We are finding your operator. We will alert you when they accept."
        push("Booking confirmed", f"{svc.get('name') or slug}: {confirm}", user_ids=[user["id"]],
             tag="booked-" + str((body.options or {}).get("batch") or req["id"]))
        return req
    except HTTPException:
        raise
    except Exception as e:
        fail("CREATE_REQUEST_ERROR", e, "Could not create service request")


_NAME_CACHE = {}


def name_for(uid, full_name):
    """Profile name, or the part of the sign-in email before the @ when the profile has no name yet."""
    if (full_name or "").strip():
        return full_name.strip()
    if uid in _NAME_CACHE:
        return _NAME_CACHE[uid]
    n = ""
    try:
        em = db.auth.admin.get_user_by_id(uid).user.email or ""
        n = em.split("@")[0].replace(".", " ").replace("_", " ").title()
    except Exception:
        pass
    _NAME_CACHE[uid] = n
    return n


def short_name(full):
    parts = (full or "").split()
    if not parts:
        return "Your operator"
    return parts[0] + (" " + parts[-1][0] + "." if len(parts) > 1 else "")


def attach_operator(rows):
    """Customers see who is coming: first name, last initial and whether TAZK verified them."""
    ids = [r["id"] for r in rows]
    if not ids:
        return rows
    try:
        a = db.table("job_assignments").select("request_id,crew_user_id").in_("request_id", ids).execute().data or []
        crew_ids = list({x["crew_user_id"] for x in a})
        info = {}
        if crew_ids:
            try:
                ps = db.table("profiles").select("id,full_name,verified").in_("id", crew_ids).execute().data or []
            except Exception:   # the verified column is added by sql/005
                ps = db.table("profiles").select("id,full_name").in_("id", crew_ids).execute().data or []
            info = {p["id"]: p for p in ps}
        by_req = {x["request_id"]: info.get(x["crew_user_id"]) for x in a}
        for r in rows:
            p = by_req.get(r["id"])
            r["operator"] = {"name": short_name(name_for(p["id"], p.get("full_name"))), "verified": bool(p.get("verified"))} if p else None
    except Exception as e:
        print(f"TAZK_OPERATOR_ERROR: {type(e).__name__}: {e}", flush=True)
    return rows


def attach_last_msg(rows):
    """Each job carries who wrote last and when, so the apps can show an unread dot without opening every chat."""
    ids = [r["id"] for r in rows]
    if not ids:
        return rows
    try:
        ms = db.table("job_messages").select("request_id,sender_role,created_at").in_("request_id", ids).order("created_at", desc=True).limit(600).execute().data or []
        seen = {}
        for m in ms:
            seen.setdefault(m["request_id"], {"from": m["sender_role"], "at": m["created_at"]})
        for r in rows:
            r["last_msg"] = seen.get(r["id"])
    except Exception as e:   # before sql/007 the table does not exist
        print(f"TAZK_LASTMSG_ERROR: {type(e).__name__}: {e}", flush=True)
    return rows


def attach_customer_first(rows):
    """The operator sees only the customer's first name, never a phone number."""
    ids = list({r["customer_id"] for r in rows if r.get("customer_id")})
    if not ids:
        return rows
    try:
        ps = db.table("profiles").select("id,full_name").in_("id", ids).execute().data or []
        names = {p["id"]: (name_for(p["id"], p.get("full_name")).split() or [""])[0] for p in ps}
        for r in rows:
            r["customer_first"] = names.get(r.get("customer_id")) or ""
    except Exception as e:
        print(f"TAZK_CUSTNAME_ERROR: {type(e).__name__}: {e}", flush=True)
    return rows


def attach_issues(rows):
    """The customer sees the problem they reported on each finished job."""
    done = [r["id"] for r in rows if r.get("status") == "completed"]
    try:
        got = {}
        for part in chunks(done):
            for i in (db.table("job_issues").select("request_id,reason,note,status,created_at").in_("request_id", part).execute().data or []):
                got[i["request_id"]] = i
        for r in rows:
            if r["id"] in got:
                r["issue"] = got[r["id"]]
    except Exception as e:   # before sql/006
        print(f"TAZK_ISSUES_ATTACH_ERROR: {type(e).__name__}: {e}", flush=True)
    return rows


@app.get("/requests")
def list_requests(user=Depends(get_user)):
    role = user["role"]
    if role == "admin":
        return db.table("service_requests").select("*").order("created_at", desc=True).execute().data
    if role == "customer":
        return attach_issues(attach_last_msg(attach_operator(db.table("service_requests").select("*").eq("customer_id", user["id"]).order("created_at", desc=True).execute().data or [])))
    if role == "crew":
        available = []
        if is_verified(user):   # not verified yet: only jobs dispatch gave them directly
            available = [mask_open_job(r) for r in (db.table("service_requests").select("*").in_("status", ["pending", "confirmed"]).order("created_at").execute().data or [])]
        assignments = db.table("job_assignments").select("request_id").eq("crew_user_id", user["id"]).execute()
        ids = [i["request_id"] for i in (assignments.data or [])]
        mine = []
        if ids:
            mine = db.table("service_requests").select("*").in_("id", ids).order("created_at").execute().data or []
        by_id = {i["id"]: i for i in available}
        by_id.update({i["id"]: i for i in mine})
        cfg = get_config()
        notes = {}
        cust = list({i["customer_id"] for i in mine if i.get("customer_id") and i.get("status") not in ("completed", "cancelled")})
        try:
            for part in chunks(cust):
                for n in (db.table("customer_notes").select("customer_id,crew_note").in_("customer_id", part).execute().data or []):
                    notes[n["customer_id"]] = n.get("crew_note")
        except Exception:   # before sql/006
            pass
        for i in by_id.values():
            i["pay_visit"] = visit_pay(i, cfg)
            if not i.get("masked") and notes.get(i.get("customer_id")):
                i["tazk_note"] = notes[i["customer_id"]]
        return attach_last_msg(attach_customer_first(sorted(by_id.values(), key=lambda i: i.get("created_at") or "")))
    raise HTTPException(status_code=403, detail="Role not enabled")


def can_see(user, req):
    if user["role"] == "admin" or req["customer_id"] == user["id"]:
        return True
    if user["role"] == "crew":
        a = db.table("job_assignments").select("id").eq("request_id", req["id"]).eq("crew_user_id", user["id"]).limit(1).execute()
        return bool(a.data)
    return False


@app.get("/requests/{request_id}")
def get_request(request_id: str, user=Depends(get_user)):
    r = db.table("service_requests").select("*").eq("id", request_id).limit(1).execute()
    if not r.data:
        raise HTTPException(status_code=404, detail="Request not found")
    if user["role"] == "crew" and r.data[0]["status"] in ("pending", "confirmed") and is_verified(user) and not can_see(user, r.data[0]):
        r.data[0] = mask_open_job(r.data[0])   # an open job: they may look, without the exact address
    elif not can_see(user, r.data[0]):
        raise HTTPException(status_code=404, detail="Request not found")
    visits = db.table("job_visits").select("*").eq("request_id", request_id).order("visit_no").execute().data
    a = db.table("job_assignments").select("crew_user_id,assigned_at").eq("request_id", request_id).limit(1).execute().data
    row = {**r.data[0], "visits": visits, "assignment": a[0] if a else None}
    if user["role"] == "customer":
        attach_operator([row])
        row["issue"] = job_issue(request_id)
    return row


# --------------------------------------------------
# JOB MESSAGES: customer <-> operator, only while the job is assigned, on the way or in progress
# --------------------------------------------------

CHAT_OPEN = ("assigned", "en_route", "in_progress")


def chat_context(request_id, user):
    r = db.table("service_requests").select("id,customer_id,status").eq("id", request_id).limit(1).execute().data
    if not r:
        raise HTTPException(status_code=404, detail="Request not found")
    req = r[0]
    a = db.table("job_assignments").select("crew_user_id").eq("request_id", request_id).limit(1).execute().data
    crew_id = a[0]["crew_user_id"] if a else None
    role = user["role"]
    if role == "admin":
        pass
    elif role == "customer" and req["customer_id"] == user["id"]:
        pass
    elif role == "crew" and crew_id == user["id"]:
        pass
    else:
        raise HTTPException(status_code=404, detail="Request not found")
    return req, crew_id, bool(crew_id) and req["status"] in CHAT_OPEN


@app.get("/requests/{request_id}/messages")
def list_messages(request_id: str, user=Depends(get_user)):
    req, crew_id, is_open = chat_context(request_id, user)
    rows = db.table("job_messages").select("id,sender_id,sender_role,body,created_at").eq("request_id", request_id).order("created_at").limit(300).execute().data or []
    me = user["role"]
    return {"open": is_open and me != "admin", "messages": [
        {"id": m["id"], "from": m["sender_role"], "mine": m["sender_id"] == user["id"], "body": m["body"], "at": m["created_at"]} for m in rows]}


@app.post("/requests/{request_id}/messages")
def send_message(request_id: str, body: MessageBody, user=Depends(get_user)):
    require_role(user, ["customer", "crew"])
    req, crew_id, is_open = chat_context(request_id, user)
    if not is_open:
        raise HTTPException(status_code=409, detail="Messages are open from when an operator accepts until the job is done")
    text = body.body.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Write a message first")
    since = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    recent = db.table("job_messages").select("id", count="exact").eq("sender_id", user["id"]).gte("created_at", since).execute().count or 0
    if recent >= 20:
        raise HTTPException(status_code=429, detail="Too many messages. Wait a moment.")
    try:
        row = db.table("job_messages").insert({"request_id": request_id, "sender_id": user["id"], "sender_role": user["role"], "body": text}).execute().data[0]
    except Exception as e:
        fail("SEND_MESSAGE_ERROR", e, "Could not send the message")
    to = crew_id if user["role"] == "customer" else req["customer_id"]
    who = (name_for(user["id"], user.get("full_name")).split() or ["Customer"])[0] if user["role"] == "customer" else short_name(name_for(user["id"], user.get("full_name")))
    push("Message from " + who, text[:120], user_ids=[to], tag="msg-" + request_id)
    return {"id": row["id"], "at": row["created_at"]}


# --------------------------------------------------
# CREW
# --------------------------------------------------


@app.post("/requests/{request_id}/claim")
def claim_request(request_id: str, user=Depends(get_user)):
    require_role(user, ["crew"])
    if not is_verified(user):
        raise HTTPException(status_code=403, detail="Your account is not verified yet. TAZK checks your identity and background before you can take jobs.")
    try:
        data = db.rpc("claim_service_request", {"p_request_id": request_id, "p_crew_user_id": user["id"]}).execute().data
        if isinstance(data, dict) and not data.get("claimed"):
            raise HTTPException(status_code=409, detail="This job is no longer available")
        push_customer(request_id, "Your operator is assigned", short_name(user.get("full_name")) + " will take care of your service.")
        return data
    except HTTPException:
        raise
    except Exception as e:
        fail("CLAIM_REQUEST_ERROR", e, "Could not claim service request")


@app.post("/requests/{request_id}/release")
def release_request(request_id: str, user=Depends(get_user)):
    """The operator can't make it (or dispatch takes it back): the job returns to the open list."""
    require_role(user, ["crew", "admin"])
    try:
        res = db.rpc("release_service_request", {"p_request_id": request_id,
                                                 "p_crew_user_id": user["id"] if user["role"] == "crew" else None}).execute().data
    except Exception as e:
        fail("RELEASE_ERROR", e, "Could not hand the job back")
    if not isinstance(res, dict) or not res.get("released"):
        reason = res.get("reason") if isinstance(res, dict) else None
        msg = {"not_found": "Request not found", "not_yours": "Request not assigned to you",
               "not_releasable": "This job can no longer be handed back"}.get(reason, "Could not hand the job back")
        raise HTTPException(status_code=404 if reason in ("not_found", "not_yours") else 409, detail=msg)
    clear_location(request_id)
    if user["role"] == "crew":
        note_declined(request_id, user["id"])
        who = short_name(name_for(user["id"], user.get("full_name")))
        push("Job handed back", f"{who} can't make it. The job needs a new operator.", role="admin", tag="release-" + request_id)
    elif res.get("crew_user_id"):
        push("Job moved", "Dispatch took back one of your jobs. Do not go to that address.", user_ids=[res["crew_user_id"]], tag="moved-" + request_id)
    push_customer(request_id, "New operator coming", "Your operator changed. We are matching you with another one.")
    return {"status": "released", "request_id": request_id}


RATING_EDIT_MIN = 5


@app.post("/requests/{request_id}/rating")
def rate_request(request_id: str, body: RatingBody, user=Depends(get_user)):
    """The customer rates a finished job. Low ratings alert the admins."""
    require_role(user, ["customer"])
    r = db.table("service_requests").select("id,customer_id,status,rating,rated_at").eq("id", request_id).limit(1).execute().data
    if not r or r[0]["customer_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="Request not found")
    if r[0]["status"] != "completed":
        raise HTTPException(status_code=409, detail="You can rate the job once it is done")
    first = r[0].get("rated_at")
    if r[0].get("rating") and first:   # a rating can be corrected for a few minutes, then it is final
        try:
            at = datetime.fromisoformat(str(first).replace("Z", "+00:00"))
            at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
        except Exception:
            at = datetime.now(timezone.utc) - timedelta(days=1)
        if datetime.now(timezone.utc) - at > timedelta(minutes=RATING_EDIT_MIN):
            raise HTTPException(status_code=409, detail="Your rating is final. Thank you for it.")
    try:
        upd = {"rating": body.rating}
        if not first:
            upd["rated_at"] = datetime.now(timezone.utc).isoformat()   # the 5 minutes count from the first rating
        db.table("service_requests").update(upd).eq("id", request_id).execute()
    except Exception as e:
        fail("RATING_ERROR", e, "Could not save your rating")
    if body.rating <= 3:
        push("Low rating", f"A customer rated a job {body.rating} of 5. Check it in Dispatch.", role="admin", tag="rating-" + request_id)
    return {"status": "ok", "rating": body.rating, "rated_at": first or upd.get("rated_at")}


@app.post("/requests/{request_id}/assign")
def assign_request(request_id: str, body: AssignmentCreate, user=Depends(get_user)):
    require_role(user, ["admin"])
    crew = db.table("profiles").select("id,role,full_name").eq("id", body.crew_user_id).limit(1).execute().data
    if not crew or crew[0]["role"] != "crew":
        raise HTTPException(status_code=400, detail="User is not an active Crew member")
    prev_crew = None
    cur = db.table("service_requests").select("status").eq("id", request_id).limit(1).execute().data
    if not cur:
        raise HTTPException(status_code=404, detail="Request not found")
    if cur[0]["status"] in ("assigned", "en_route"):   # reassign: take it back from the current operator first
        try:
            rel = db.rpc("release_service_request", {"p_request_id": request_id, "p_crew_user_id": None}).execute().data
        except Exception as e:
            fail("REASSIGN_ERROR", e, "Could not take the job back from the current operator", 409)
        if not isinstance(rel, dict) or not rel.get("released"):
            raise HTTPException(status_code=409, detail="This job can no longer be reassigned")
        prev_crew = rel.get("crew_user_id")
    try:
        data = db.rpc("assign_service_request", {"p_request_id": request_id, "p_crew_user_id": body.crew_user_id}).execute().data
    except Exception as e:
        fail("ASSIGN_ERROR", e, "Request already assigned or assignment failed", 409)
    if isinstance(data, dict) and not data.get("assigned"):
        raise HTTPException(status_code=409, detail="Request cannot be assigned")
    if prev_crew and prev_crew != body.crew_user_id:
        push("Job moved", "Dispatch gave one of your jobs to another operator. Do not go to that address.", user_ids=[prev_crew], tag="moved-" + request_id)
    push_customer(request_id, "Your operator is assigned", short_name(crew[0].get("full_name")) + " will take care of your service.")
    push("New job assigned to you", "Open TAZK Crew to see the details.", user_ids=[body.crew_user_id], tag="assigned-" + request_id)
    return {"status": "assigned", "request_id": request_id}


def allowed_from(to, req):
    """Which statuses a job may be in to move to `to`. Closed jobs (completed, cancelled) never move.
    pending/confirmed -> assigned happens only through claim/assign; in_progress -> completed only through visits."""
    if to == "en_route":
        # the next visit of a multi-visit snow job starts again from in_progress
        done, total = int(req.get("visits_done") or 0), int(req.get("visits_total") or 1)
        return ("assigned", "in_progress") if 0 < done < total else ("assigned",)
    if to == "in_progress":
        return ("en_route", "assigned")
    return ()


@app.patch("/requests/{request_id}/status")
def update_request_status(request_id: str, body: StatusUpdate, user=Depends(get_user)):
    if body.status == "completed":
        raise HTTPException(status_code=400, detail="Jobs are completed by finishing their visits")
    if body.status not in ("en_route", "in_progress", "cancelled"):
        raise HTTPException(status_code=400, detail="Invalid status")
    req = db.table("service_requests").select("id,customer_id,status,visits_done,visits_total").eq("id", request_id).limit(1).execute().data
    if not req:
        raise HTTPException(status_code=404, detail="Request not found")
    req = req[0]
    if user["role"] == "admin":
        pass
    elif user["role"] == "crew":
        a = db.table("job_assignments").select("id").eq("request_id", request_id).eq("crew_user_id", user["id"]).execute()
        if not a.data:
            raise HTTPException(status_code=403, detail="Request not assigned to you")
        if body.status == "cancelled":
            raise HTTPException(status_code=403, detail="Use Can't make it to hand the job back")
    elif user["role"] == "customer":
        # a customer can cancel their own job until the crew is on the way
        if req["customer_id"] != user["id"] or body.status != "cancelled" or req["status"] not in ("pending", "confirmed", "assigned"):
            raise HTTPException(status_code=403, detail="Not authorized")
    else:
        raise HTTPException(status_code=403, detail="Not authorized")
    if body.status == "cancelled":
        try:
            res = db.rpc("cancel_service_request", {"p_request_id": request_id}).execute().data
        except Exception as e:
            fail("CANCEL_ERROR", e, "Could not cancel the job")
        if not isinstance(res, dict) or not res.get("cancelled"):
            raise HTTPException(status_code=409, detail="This job is already closed")
        clear_location(request_id)
        crew_id = res.get("crew_user_id")
        if crew_id and crew_id != user["id"]:
            push("Job cancelled", "A job you had was cancelled. Do not go to that address.", user_ids=[crew_id], tag="cancel-" + request_id)
        if user["role"] == "customer":
            push("Job cancelled by the customer", "A customer cancelled their booking.", role="admin", tag="cancel-admin-" + request_id)
        result = db.table("service_requests").select("*").eq("id", request_id).limit(1).execute()
    else:
        cur = req["status"]
        if cur not in allowed_from(body.status, req):
            raise HTTPException(status_code=409, detail=f"This job is {cur.replace('_', ' ')}. It can not go to {body.status.replace('_', ' ')}.")
        # only change it if nobody changed it in the meantime
        result = db.table("service_requests").update({"status": body.status}).eq("id", request_id).eq("status", cur).execute()
        if not result.data:
            raise HTTPException(status_code=409, detail="This job just changed. Refresh and try again.")
        if body.status == "in_progress":
            clear_location(request_id)
            try:   # when the visit started, so the reports know how long a visit really takes
                nxt = int(req.get("visits_done") or 0) + 1
                db.table("job_visits").update({"started_at": datetime.now(timezone.utc).isoformat()}).eq("request_id", request_id).eq("visit_no", nxt).execute()
            except Exception as e:
                print(f"TAZK_VISIT_START_ERROR: {type(e).__name__}: {e}", flush=True)
    if not result.data:
        raise HTTPException(status_code=404, detail="Request not found")
    msg = {"en_route": ("Your operator is on the way", "Get ready, they are heading to you."), "in_progress": ("Work started", "Your service is in progress."),
           "completed": ("Job done", "Your service is complete. Rate your experience in Activity."), "cancelled": ("Job cancelled", "This job was cancelled.")}.get(body.status)
    if msg and user["role"] != "customer":
        push_customer(request_id, msg[0], msg[1])
    return result.data[0]


@app.post("/requests/{request_id}/visits/{visit_no}/complete")
def complete_visit(request_id: str, visit_no: int, body: VisitDone, user=Depends(get_user)):
    """The crew finishes one visit. When the last visit is done the job is completed and any cash is added to what the crew owes TAZK."""
    require_role(user, ["crew", "admin"])
    if user["role"] == "crew":
        a = db.table("job_assignments").select("id").eq("request_id", request_id).eq("crew_user_id", user["id"]).execute()
        if not a.data:
            raise HTTPException(status_code=403, detail="Request not assigned to you")
    paths = body.photos
    try:
        shots = db.table("job_photos").select("path").eq("request_id", request_id).eq("kind", "done").eq("visit_no", visit_no).execute().data or []
        paths = [x["path"] for x in shots][:12] or body.photos
    except Exception:   # before sql/006
        shots = None
    need = int((get_config().get("photos") or {}).get("requiredOnFinish", 1))
    if user["role"] == "crew" and shots is not None and len(shots) < need:
        raise HTTPException(status_code=409, detail="Add a photo of the finished work first" if need == 1 else f"Add {need} photos of the finished work first")
    try:
        res = db.rpc("complete_service_visit", {"p_request_id": request_id, "p_visit_no": visit_no,
                                                "p_user": user["id"], "p_photos": paths}).execute().data
    except Exception as e:
        fail("COMPLETE_VISIT_ERROR", e, "Could not complete the visit")
    if not isinstance(res, dict) or not res.get("ok"):
        reason = (res or {}).get("reason") if isinstance(res, dict) else None
        msg = {"not_found": "Request not found", "no_visit": "Visit not found", "closed": "This job was cancelled",
               "order": "Finish the earlier visit first"}.get(reason, "Could not complete the visit")
        raise HTTPException(status_code=404 if reason in ("not_found", "no_visit") else 409, detail=msg)
    record_earning(request_id, visit_no, user["id"] if user["role"] == "crew" else assigned_crew(request_id))
    clear_location(request_id)
    if res["completed"]:
        push_customer(request_id, "Job done", "Your service is complete. Rate your experience in Activity.")
    else:
        push_customer(request_id, "Visit done", "Your operator finished a visit. The next one is coming.")
    return {"request_id": request_id, "visit_no": visit_no, "visits_done": res["visits_done"], "completed": res["completed"]}


@app.post("/crew/shift")
def crew_shift(body: ShiftBody, user=Depends(get_user)):
    require_role(user, ["crew"])
    row = {"user_id": user["id"], "online": body.online, "updated_at": datetime.now(pr.CHI).isoformat()}
    if body.zone:
        row["zone"] = body.zone
    db.table("crew_status").upsert(row, on_conflict="user_id").execute()
    try:   # the time clock for payroll: on shift opens a shift, off shift closes it
        now = datetime.now(timezone.utc).isoformat()
        open_ = db.table("crew_shifts").select("id").eq("crew_user_id", user["id"]).is_("ended_at", "null").execute().data or []
        if body.online and not open_:
            db.table("crew_shifts").insert({"crew_user_id": user["id"], "started_at": now}).execute()
        elif not body.online:
            for x in open_:
                db.table("crew_shifts").update({"ended_at": now}).eq("id", x["id"]).execute()
    except Exception as e:   # before sql/006
        print(f"TAZK_SHIFT_LOG_ERROR: {type(e).__name__}: {e}", flush=True)
    if body.online:
        push("Crew online", (user.get("full_name") or "A crew member") + " is on shift.", role="admin", tag="crew-online")
    return {"online": body.online}


@app.get("/crew/me")
def crew_me(user=Depends(get_user)):
    require_role(user, ["crew"])
    cs = db.table("crew_status").select("*").eq("user_id", user["id"]).limit(1).execute().data
    out = cs[0] if cs else {"user_id": user["id"], "online": False, "cash_owed": 0}
    ask = None
    try:
        ctx = storm_to_ask()
        if ctx:
            a = db.table("crew_availability").select("answer").eq("crew_user_id", user["id"]).eq("storm_key", ctx["key"]).limit(1).execute().data
            ask = {"storm_key": ctx["key"], "inches": ctx.get("inches"), "tier": ctx.get("tier"), "phase": ctx.get("phase"),
                   "starts": ctx.get("starts"), "hours_to": ctx.get("hours_to"), "answer": a[0]["answer"] if a else None}
    except Exception as e:   # before sql/006
        print(f"TAZK_AVAIL_READ_ERROR: {type(e).__name__}: {e}", flush=True)
    shift = None
    try:
        sh = db.table("crew_shifts").select("started_at").eq("crew_user_id", user["id"]).is_("ended_at", "null").limit(1).execute().data
        shift = sh[0]["started_at"] if sh else None
    except Exception:
        pass
    return {**out, "verified": is_verified(user), "storm_ask": ask, "shift_started": shift}


# crew applications: the applicant may not have an account yet, so this is open, with a small per-IP limit
_hits: dict[str, list[float]] = {}
_hits_all: list[float] = []
APPLICATIONS_PER_HOUR = int(os.getenv("TAZK_APPLICATIONS_PER_HOUR", "30"))


def client_ip(request: Request):
    """The visitor's real address. Cloudflare (in front of Render) sets CF-Connecting-IP itself, so a visitor can not fake it.
    X-Forwarded-For can start with anything the visitor sends; the proxy adds the real address at the end."""
    cf = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf:
        return cf
    xff = [x.strip() for x in (request.headers.get("x-forwarded-for") or "").split(",") if x.strip()]
    if xff:
        return xff[-1]
    return request.client.host if request.client else "unknown"


@app.post("/crew/applications", status_code=201)
def apply_to_crew(body: ApplicationBody, request: Request):
    if body.website:   # a bot filled in the hidden field: answer as usual, save nothing
        return {"status": "received"}
    ip = client_ip(request)
    now = time.time()
    for k in [k for k, v in _hits.items() if not v or now - v[-1] > 3600]:   # forget old visitors so memory stays small
        del _hits[k]
    _hits[ip] = [t for t in _hits.get(ip, []) if now - t < 3600]
    _hits_all[:] = [t for t in _hits_all if now - t < 3600]
    if len(_hits[ip]) >= 3:
        raise HTTPException(status_code=429, detail="Too many applications. Try again later")
    if len(_hits_all) >= APPLICATIONS_PER_HOUR:   # many addresses at once looks like a bot: pause the form for a while
        raise HTTPException(status_code=429, detail="We are getting a lot of applications. Try again in an hour")
    _hits[ip].append(now)
    _hits_all.append(now)
    phone = "".join(c for c in body.phone if c.isdigit())[-10:]
    try:
        dup = db.table("crew_applications").select("id").eq("phone", phone).eq("status", "new").limit(1).execute().data
        if dup:   # the same person applying again: nothing new to save
            return {"status": "received"}
        db.table("crew_applications").insert({**body.model_dump(exclude_none=True, exclude={"website"}), "phone": phone, "status": "new"}).execute()
    except Exception as e:
        fail("APPLICATION_ERROR", e, "Could not save the application")
    return {"status": "received"}


# --------------------------------------------------
# ADMIN
# --------------------------------------------------


@app.put("/admin/config")
def save_config(body: ConfigBody, user=Depends(get_user)):
    require_role(user, ["admin"])
    try:
        cur = db.table("app_config").select("value").eq("key", "config").limit(1).execute().data
        stored = cur[0]["value"] if cur else {}
    except Exception:
        stored = {}
    new_store = pr.deep_merge(stored, body.config)   # keep earlier admin changes, only overwrite what was sent
    merged = pr.deep_merge(pr.DEFAULT_CONFIG, new_store)
    validate_config(merged)
    db.table("app_config").upsert({"key": "config", "value": new_store, "updated_at": datetime.now(pr.CHI).isoformat(), "updated_by": user["id"]}, on_conflict="key").execute()
    get_config(force=True)
    return get_config()


@app.patch("/admin/services/{service_id}")
def patch_service(service_id: str, body: ServicePatch, user=Depends(get_user)):
    require_role(user, ["admin"])
    upd = body.model_dump(exclude_none=True)
    if not upd:
        raise HTTPException(status_code=400, detail="Nothing to change")
    r = db.table("services").update(upd).eq("id", service_id).execute()
    if not r.data:
        raise HTTPException(status_code=404, detail="Service not found")
    return r.data[0]


@app.get("/admin/services")
def admin_services(user=Depends(get_user)):
    require_role(user, ["admin"])
    return db.table("services").select("*").order("sort_order").execute().data


@app.get("/admin/crew")
def admin_crew(user=Depends(get_user)):
    require_role(user, ["admin"])
    people = db.table("profiles").select("id,full_name,phone").eq("role", "crew").execute().data or []
    status = {s["user_id"]: s for s in (db.table("crew_status").select("*").execute().data or [])}
    return [{**p, "online": status.get(p["id"], {}).get("online", False), "zone": status.get(p["id"], {}).get("zone"),
             "cash_owed": float(status.get(p["id"], {}).get("cash_owed", 0))} for p in people]


@app.patch("/admin/waitlist/{wid}")
def patch_waitlist(wid: str, body: WaitlistPatch, user=Depends(get_user)):
    require_role(user, ["admin"])
    if body.status not in ("notified", "removed"):
        raise HTTPException(status_code=400, detail="Invalid status")
    r = db.table("waitlist").update({"status": body.status}).eq("id", wid).execute().data
    if not r:
        raise HTTPException(status_code=404, detail="Entry not found")
    if body.status == "notified":
        push("A spot opened", "A spot is open now. Open TAZK to book. It is first come, first served.", user_ids=[r[0]["user_id"]], tag="waitlist-open")
    return {"status": body.status}


@app.post("/admin/crew/{crew_id}/verify")
def crew_verify(crew_id: str, body: VerifyBody, user=Depends(get_user)):
    """Mark a Crew member verified only after their identity and background check are done."""
    require_role(user, ["admin"])
    r = db.table("profiles").update({"verified": body.verified, "verified_at": datetime.now(pr.CHI).isoformat() if body.verified else None}).eq("id", crew_id).eq("role", "crew").execute()
    if not r.data:
        raise HTTPException(status_code=404, detail="Crew member not found")
    return {"status": "ok", "verified": body.verified}


class TurnInBody(BaseModel):
    amount: Optional[float] = Field(default=None, gt=0, le=100000)   # leave empty to turn in everything owed
    note: Optional[str] = Field(default=None, max_length=200)


@app.post("/admin/crew/{crew_id}/turn-in")
def crew_turn_in(crew_id: str, body: Optional[TurnInBody] = None, user=Depends(get_user)):
    """Records cash an operator handed to TAZK, in the cash history (sql/005), and lowers what they owe."""
    require_role(user, ["admin"])
    body = body or TurnInBody()
    try:
        res = db.rpc("turn_in_cash", {"p_crew_user_id": crew_id, "p_by": user["id"], "p_amount": body.amount, "p_note": body.note}).execute().data
    except Exception as e:
        fail("TURN_IN_ERROR", e, "Could not record the turn-in")
    if not isinstance(res, dict) or not res.get("ok"):
        reason = res.get("reason") if isinstance(res, dict) else None
        if reason == "bad_amount":
            raise HTTPException(status_code=400, detail=f"They owe ${float(res.get('owed') or 0):,.2f}. Enter that amount or less.")
        raise HTTPException(status_code=409, detail="This operator does not owe any cash")
    return {"status": "ok", "amount": res["amount"], "balance": res["balance"]}


@app.get("/admin/crew/{crew_id}/cash")
def crew_cash_history(crew_id: str, user=Depends(get_user)):
    """Last 50 cash movements for one operator: collected on site and turned in."""
    require_role(user, ["admin"])
    rows = db.table("cash_ledger").select("kind,amount,balance_after,by_user,note,created_at").eq("crew_user_id", crew_id).order("created_at", desc=True).limit(50).execute().data or []
    names = {}
    ids = list({r["by_user"] for r in rows if r.get("by_user")})
    if ids:
        names = {p["id"]: p.get("full_name") or "Admin" for p in (db.table("profiles").select("id,full_name").in_("id", ids).execute().data or [])}
    return [{**r, "by": names.get(r.get("by_user"))} for r in rows]


@app.get("/admin/applications")
def admin_applications(user=Depends(get_user)):
    require_role(user, ["admin"])
    return db.table("crew_applications").select("*").eq("status", "new").order("created_at").execute().data


@app.post("/admin/applications/{app_id}/{decision}")
def decide_application(app_id: str, decision: str, user=Depends(get_user)):
    """approve: if the person already has an account (same phone) they become Crew right away. Otherwise they are marked approved and get Crew access when they sign up."""
    require_role(user, ["admin"])
    if decision not in ("approve", "decline"):
        raise HTTPException(status_code=400, detail="Use approve or decline")
    a = db.table("crew_applications").select("*").eq("id", app_id).limit(1).execute().data
    if not a:
        raise HTTPException(status_code=404, detail="Application not found")
    status = "approved" if decision == "approve" else "declined"
    upd = {"status": status}
    if decision == "approve":
        uid = None
        email = (a[0].get("email") or "").strip().lower()
        if email:
            try:   # the person may already have an account with this email
                for u in db.auth.admin.list_users():
                    if (getattr(u, "email", "") or "").lower() == email:
                        uid = u.id
                        break
            except Exception as e:
                print(f"TAZK_APPROVE_LOOKUP_ERROR: {type(e).__name__}: {e}", flush=True)
        if not uid:
            p = db.table("profiles").select("id").eq("phone", a[0]["phone"]).limit(1).execute().data
            uid = p[0]["id"] if p else None
        if uid:
            db.table("profiles").update({"role": "crew"}).eq("id", uid).execute()
            upd["user_id"] = uid
    db.table("crew_applications").update(upd).eq("id", app_id).execute()
    return {"status": status, "linked_account": "user_id" in upd}


@app.get("/admin/passes")
def admin_passes(user=Depends(get_user)):
    require_role(user, ["admin"])
    return db.table("season_passes").select("*").order("created_at", desc=True).execute().data


@app.post("/admin/passes", status_code=201)
def create_pass(body: PassCreate, user=Depends(get_user)):
    """Manual sale for the pilot. Online checkout (Stripe) comes later."""
    require_role(user, ["admin"])
    cfg = get_config()["pass"]
    if body.type not in ("season", "vip"):
        raise HTTPException(status_code=400, detail="Unknown pass type")
    count = db.table("season_passes").select("id", count="exact").eq("season", SEASON).execute().count or 0
    if count >= cfg["pilotSlots"]:
        raise HTTPException(status_code=409, detail="Pilot is full")
    r = db.table("season_passes").insert({"customer_id": body.customer_id, "type": body.type, "season": SEASON,
                                          "price": cfg[body.type]["price"], "storms_cap": cfg[body.type]["storms"]}).execute()
    return r.data[0]


@app.get("/admin/overview")
def admin_overview(user=Depends(get_user)):
    require_role(user, ["admin"])
    jobs = db.table("service_requests").select("id,status,price,created_at,completed_at").execute().data or []
    today = datetime.now(pr.CHI).date().isoformat()
    open_jobs = [j for j in jobs if j["status"] not in ("completed", "cancelled")]
    return {
        "open_jobs": len(open_jobs),
        "needs_crew": sum(1 for j in open_jobs if j["status"] in ("pending", "confirmed")),
        "revenue_today": sum(float(j["price"] or 0) for j in jobs if j["status"] == "completed" and (j["completed_at"] or "")[:10] == today),
        "storm": safe_storm(get_config()),
    }


def chunks(ids, n=100):
    """Split a list of ids so each 'in (...)' query stays a reasonable size."""
    ids = list(ids)
    return [ids[i:i + n] for i in range(0, len(ids), n)]


@app.get("/admin/customers")
def admin_customers(q: Optional[str] = None, user=Depends(get_user)):
    """Customers for the pass sale list, loaded only when that screen opens. Optional search by name or phone."""
    require_role(user, ["admin"])
    query = db.table("profiles").select("id,full_name,phone").eq("role", "customer")
    if q and q.strip():
        s = q.strip().replace(",", " ")[:60]
        digits = "".join(ch for ch in s if ch.isdigit())
        query = query.ilike("phone", f"%{digits}%") if len(digits) >= 3 else query.ilike("full_name", f"%{s}%")
    rows = query.order("full_name").limit(500).execute().data or []
    return [{"id": p["id"], "name": p.get("full_name") or "Customer", "phone": p.get("phone")} for p in rows]


@app.get("/admin/dashboard")
def admin_dashboard(user=Depends(get_user)):
    """Everything the admin console shows, in one call."""
    require_role(user, ["admin"])
    cfg = get_config()
    services = db.table("services").select("*").order("sort_order").execute().data or []
    slug_of = {x["id"]: x for x in services}
    slug_of_slug = {x["slug"]: x.get("name") for x in services if x.get("slug")}
    # Only what the screen shows: the latest 300 jobs and the people they mention, never whole tables.
    reqs = db.table("service_requests").select("*").order("created_at", desc=True).limit(300).execute().data or []
    req_ids = [r["id"] for r in reqs]
    assigns = {}
    for part in chunks(req_ids):
        for a in (db.table("job_assignments").select("request_id,crew_user_id").in_("request_id", part).execute().data or []):
            assigns[a["request_id"]] = a["crew_user_id"]
    passes = db.table("season_passes").select("*").order("created_at", desc=True).limit(200).execute().data or []
    try:
        wl_rows = db.table("waitlist").select("*").in_("status", ["waiting", "notified"]).order("created_at").limit(200).execute().data or []
    except Exception as e:   # before sql/008 the table does not exist
        print(f"TAZK_WAITLIST_ADMIN_ERROR: {type(e).__name__}: {e}", flush=True)
        wl_rows = []
    cols = "id,full_name,phone,role,verified"
    try:
        crew_people = db.table("profiles").select(cols).eq("role", "crew").execute().data or []
    except Exception:   # the verified column is missing
        cols = "id,full_name,phone,role"
        crew_people = db.table("profiles").select(cols).eq("role", "crew").execute().data or []
    people = {p["id"]: p for p in crew_people}
    wanted = {r.get("customer_id") for r in reqs} | {x.get("customer_id") for x in passes} | {w.get("user_id") for w in wl_rows}
    wanted = [i for i in wanted if i and i not in people]
    for part in chunks(wanted):
        for p in (db.table("profiles").select(cols).in_("id", part).execute().data or []):
            people[p["id"]] = p
    status = {x["user_id"]: x for x in (db.table("crew_status").select("*").execute().data or [])}
    apps = db.table("crew_applications").select("*").eq("status", "new").order("created_at").execute().data or []
    today = datetime.now(pr.CHI).date()
    rev = {(today - timedelta(days=i)).isoformat(): 0.0 for i in range(6, -1, -1)}
    # revenue straight from the jobs completed in the last 7 days (not limited to the 300 shown)
    since7 = datetime.combine(today - timedelta(days=6), datetime.min.time(), tzinfo=pr.CHI).isoformat()
    for r in (db.table("service_requests").select("price,completed_at").eq("status", "completed").gte("completed_at", since7).limit(5000).execute().data or []):
        try:
            d = datetime.fromisoformat(r["completed_at"]).astimezone(pr.CHI).date().isoformat()
        except Exception:
            d = (r.get("completed_at") or "")[:10]
        if d in rev:
            rev[d] += float(r.get("price") or 0)
    done_by = {}
    rated = {}   # crew id -> [sum, count]
    jobs = []
    for r in reqs:
        sv = slug_of.get(r["service_id"]) or {}
        crew_id = assigns.get(r["id"])
        if r["status"] == "completed":
            if crew_id:
                done_by[crew_id] = done_by.get(crew_id, 0) + 1
                if r.get("rating"):
                    s = rated.setdefault(crew_id, [0, 0])
                    s[0] += r["rating"]
                    s[1] += 1
        o = r.get("options") or {}
        jobs.append({
            "id": r["id"], "status": r["status"], "svc": sv.get("slug"), "svc_name": sv.get("name") or sv.get("title") or sv.get("slug"),
            "size": o.get("size"), "customer": (people.get(r["customer_id"]) or {}).get("full_name") or "Customer",
            "zone": r.get("zone") or r.get("city") or "", "address": r.get("address") or "", "price": float(r["price"] or 0),
            "level": r.get("level"), "when_mode": r.get("when_mode"), "pay_method": r.get("pay_method"), "pass_id": r.get("pass_id"),
            "crew_id": crew_id, "created_at": r.get("created_at"), "completed_at": r.get("completed_at"),
            "rating": r.get("rating"),
        })
    crew = [{"id": p["id"], "name": p.get("full_name") or "Crew", "phone": p.get("phone"),
             "online": bool(status.get(p["id"], {}).get("online")), "zone": status.get(p["id"], {}).get("zone"),
             "cash_owed": float(status.get(p["id"], {}).get("cash_owed") or 0), "jobs_done": done_by.get(p["id"], 0),
             "verified": bool(p.get("verified")),
             "rating_avg": round(rated[p["id"]][0] / rated[p["id"]][1], 1) if p["id"] in rated else None,
             "ratings": rated.get(p["id"], [0, 0])[1]}
            for p in people.values() if p.get("role") == "crew"]
    passes_out = [{**x, "customer": (people.get(x["customer_id"]) or {}).get("full_name") or "Customer"} for x in passes]
    wl = []
    try:
        for w in wl_rows:
            who = people.get(w["user_id"]) or {}
            what = (slug_of_slug.get(w.get("service_slug")) or w.get("service_slug") or "Service") if w["kind"] == "service" else \
                   {"snow": "Snow Season Pass", "season": "Snow Season Pass", "vip": "VIP All-Access Pass"}.get(w.get("plan"), "Pass")
            wl.append({"id": w["id"], "customer": who.get("full_name") or "Customer", "phone": who.get("phone"), "kind": w["kind"], "what": what,
                       "zone": w.get("zone") or "", "status": w["status"], "created_at": w["created_at"]})
    except Exception as e:   # before sql/008 the table does not exist
        print(f"TAZK_WAITLIST_ADMIN_ERROR: {type(e).__name__}: {e}", flush=True)
    try:
        ap_log = db.table("notifications_log").select("kind,payload,created_at").in_("kind", ["autopilot_assign", "autopilot_reassign", "autopilot_waitlist", "escalate_job", "escalate_stuck", "no_crew"]).order("created_at", desc=True).limit(15).execute().data or []
    except Exception:
        ap_log = []
    try:
        avail = availability_board(cfg, [p for p in people.values() if p.get("role") == "crew"])
    except Exception as e:   # before sql/006
        print(f"TAZK_AVAIL_BOARD_ERROR: {type(e).__name__}: {e}", flush=True)
        avail = None
    try:
        open_issues = db.table("job_issues").select("request_id,reason,note,created_at").eq("status", "open").order("created_at", desc=True).limit(50).execute().data or []
    except Exception:
        open_issues = []
    issue_by = {i["request_id"]: i for i in open_issues}
    for j in jobs:
        if j["id"] in issue_by:
            j["issue"] = issue_by[j["id"]]["reason"]
    cust_of = {r["id"]: r.get("customer_id") for r in reqs}
    for j in jobs:
        j["customer_id"] = cust_of.get(j["id"])
    return {"config": cfg, "storm": safe_storm(cfg), "services": services, "jobs": jobs, "crew": crew, "autopilot_log": ap_log,
            "availability": avail, "issues": open_issues,
            "waitlist": wl, "capacity": capacity_state(cfg),
            "applications": apps, "passes": passes_out, "revenue_7d": [round(v, 2) for v in rev.values()]}


# --------------------------------------------------
# OPERATIONS (sql/006): photos, live location, crew pay, hours, storm availability, customer file, reports, map
# --------------------------------------------------
import base64 as _b64
import math as _math
import uuid as _uuid

PHOTO_BUCKET = os.getenv("TAZK_PHOTO_BUCKET", "job-photos")
PHOTO_MAX_BYTES = 4_000_000
PHOTO_LIMITS = {"done": 6, "issue": 3}
ISSUE_DAYS = 7
ISSUE_REASONS = ("quality", "late", "no_show", "damage", "other")
LOCATION_MAX_AGE_S = 600   # an operator location older than 10 minutes is not shown as live


class PhotoBody(BaseModel):
    kind: str = Field(max_length=10)
    data: str = Field(min_length=100, max_length=6_000_000)   # base64, optionally as a data: URL
    visit_no: Optional[int] = Field(default=None, ge=1, le=5)


class IssueBody(BaseModel):
    reason: str = Field(max_length=20)
    note: Optional[str] = Field(default=None, max_length=1000)


class LocationBody(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    accuracy: Optional[float] = Field(default=None, ge=0, le=100000)


class AvailabilityBody(BaseModel):
    storm_key: str = Field(min_length=1, max_length=80)
    answer: str = Field(max_length=10)


class NotesBody(BaseModel):
    crew_note: Optional[str] = Field(default=None, max_length=500)
    private_note: Optional[str] = Field(default=None, max_length=2000)


class PaidBody(BaseModel):
    pay_status: str = Field(max_length=12)


def _parse_ts(v):
    if not v:
        return None
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _storage(method, path, **kw):
    """Supabase Storage with the service key. The bucket is private: the apps only get short-lived signed links."""
    headers = {"Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}", "apikey": SUPABASE_SERVICE_ROLE_KEY, **kw.pop("headers", {})}
    return httpx.request(method, f"{SUPABASE_URL}/storage/v1/{path}", headers=headers, timeout=25.0, **kw)


def decode_photo(data):
    s = data.split(",", 1)[1] if data.startswith("data:") else data
    try:
        raw = _b64.b64decode(s, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="That photo could not be read. Try again.")
    if len(raw) > PHOTO_MAX_BYTES:
        raise HTTPException(status_code=413, detail="That photo is too large")
    if raw[:3] == b"\xff\xd8\xff":
        return raw, "image/jpeg", "jpg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return raw, "image/png", "png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return raw, "image/webp", "webp"
    raise HTTPException(status_code=400, detail="Send a photo (JPG or PNG)")


def sign_photos(rows):
    """Adds a link that works for one hour to each photo row."""
    if not rows:
        return rows
    try:
        r = _storage("POST", f"object/sign/{PHOTO_BUCKET}", json={"expiresIn": 3600, "paths": [x["path"] for x in rows]})
        links = {x.get("path"): x.get("signedURL") for x in (r.json() if r.status_code == 200 else []) if isinstance(x, dict)}
    except Exception as e:
        print(f"TAZK_PHOTO_SIGN_ERROR: {type(e).__name__}: {e}", flush=True)
        links = {}
    for x in rows:
        u = links.get(x["path"])
        x["url"] = (f"{SUPABASE_URL}/storage/v1{u}" if u and u.startswith("/") else u) if u else None
    return rows


def assigned_crew(request_id):
    a = db.table("job_assignments").select("crew_user_id").eq("request_id", request_id).limit(1).execute().data
    return a[0]["crew_user_id"] if a else None


@app.post("/requests/{request_id}/photos", status_code=201)
def upload_photo(request_id: str, body: PhotoBody, user=Depends(get_user)):
    """done: the operator's photo of the finished work. issue: the customer's photo when they report a problem."""
    if body.kind not in PHOTO_LIMITS:
        raise HTTPException(status_code=400, detail="Unknown photo type")
    r = db.table("service_requests").select("id,customer_id,status,visits_done,visits_total,completed_at").eq("id", request_id).limit(1).execute().data
    if not r:
        raise HTTPException(status_code=404, detail="Request not found")
    r = r[0]
    if body.kind == "done":
        require_role(user, ["crew", "admin"])
        if user["role"] == "crew" and assigned_crew(request_id) != user["id"]:
            raise HTTPException(status_code=403, detail="Request not assigned to you")
        if user["role"] == "crew" and r["status"] not in ("in_progress", "en_route"):
            raise HTTPException(status_code=409, detail="Add photos while you are working on the job")
        visit_no = body.visit_no or min(int(r.get("visits_done") or 0) + 1, int(r.get("visits_total") or 1))
    else:
        require_role(user, ["customer"])
        if r["customer_id"] != user["id"]:
            raise HTTPException(status_code=404, detail="Request not found")
        done_at = _parse_ts(r.get("completed_at"))
        if r["status"] != "completed" or (done_at and datetime.now(timezone.utc) - done_at > timedelta(days=ISSUE_DAYS)):
            raise HTTPException(status_code=409, detail=f"Photos for a problem can be added up to {ISSUE_DAYS} days after the job")
        visit_no = 0
    have = db.table("job_photos").select("id", count="exact").eq("request_id", request_id).eq("kind", body.kind).eq("visit_no", visit_no).execute().count or 0
    if have >= PHOTO_LIMITS[body.kind]:
        raise HTTPException(status_code=409, detail=f"Up to {PHOTO_LIMITS[body.kind]} photos")
    raw, ctype, ext = decode_photo(body.data)
    path = f"{request_id}/{body.kind}-{visit_no}-{_uuid.uuid4().hex[:12]}.{ext}"
    try:
        up = _storage("POST", f"object/{PHOTO_BUCKET}/{path}", content=raw, headers={"Content-Type": ctype, "x-upsert": "false"})
        if up.status_code not in (200, 201):
            raise RuntimeError(f"storage {up.status_code}: {up.text[:200]}")
        row = db.table("job_photos").insert({"request_id": request_id, "kind": body.kind, "visit_no": visit_no,
                                             "path": path, "uploaded_by": user["id"]}).execute().data[0]
    except Exception as e:
        fail("PHOTO_UPLOAD_ERROR", e, "Could not save the photo. Try again.", 502)
    return sign_photos([{"id": row["id"], "kind": body.kind, "visit_no": visit_no, "path": path, "created_at": row.get("created_at")}])[0]


@app.get("/requests/{request_id}/photos")
def list_photos(request_id: str, user=Depends(get_user)):
    r = db.table("service_requests").select("id,customer_id,status").eq("id", request_id).limit(1).execute().data
    if not r or not can_see(user, r[0]):
        raise HTTPException(status_code=404, detail="Request not found")
    q = db.table("job_photos").select("id,kind,visit_no,path,created_at").eq("request_id", request_id)
    if user["role"] == "crew":
        q = q.eq("kind", "done")
    rows = q.order("created_at").limit(30).execute().data or []
    return sign_photos(rows)


@app.post("/requests/{request_id}/issue", status_code=201)
def report_issue(request_id: str, body: IssueBody, user=Depends(get_user)):
    """The customer reports a problem with a finished job. One report per job; sending again updates it."""
    require_role(user, ["customer"])
    if body.reason not in ISSUE_REASONS:
        raise HTTPException(status_code=400, detail="Pick what went wrong")
    r = db.table("service_requests").select("id,customer_id,status,completed_at").eq("id", request_id).limit(1).execute().data
    if not r or r[0]["customer_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="Request not found")
    done_at = _parse_ts(r[0].get("completed_at"))
    if r[0]["status"] != "completed" or (done_at and datetime.now(timezone.utc) - done_at > timedelta(days=ISSUE_DAYS)):
        raise HTTPException(status_code=409, detail=f"Problems can be reported up to {ISSUE_DAYS} days after the job")
    row = {"request_id": request_id, "customer_id": user["id"], "reason": body.reason,
           "note": (body.note or "").strip() or None, "status": "open", "updated_at": datetime.now(timezone.utc).isoformat()}
    try:
        out = db.table("job_issues").upsert(row, on_conflict="request_id").execute().data[0]
    except Exception as e:
        fail("ISSUE_ERROR", e, "Could not send your report. Try again.")
    label = {"quality": "quality of the work", "late": "late", "no_show": "nobody came", "damage": "damage", "other": "other"}[body.reason]
    push("Customer reported a problem", f"Reason: {label}. Open the job in Dispatch.", role="admin", tag="issue-" + request_id)
    return out


def job_issue(request_id):
    try:
        x = db.table("job_issues").select("reason,note,status,created_at,updated_at").eq("request_id", request_id).limit(1).execute().data
        return x[0] if x else None
    except Exception:
        return None


# ---------- live location while the operator is on the way ----------

def miles_between(a_lat, a_lng, b_lat, b_lng):
    r = 3958.8
    p1, p2 = _math.radians(a_lat), _math.radians(b_lat)
    dp, dl = p2 - p1, _math.radians(b_lng - a_lng)
    h = _math.sin(dp / 2) ** 2 + _math.cos(p1) * _math.cos(p2) * _math.sin(dl / 2) ** 2
    return 2 * r * _math.asin(min(1.0, _math.sqrt(h)))


def eta_minutes(miles):
    """Straight-line miles x 1.35 for real streets, at 20 mph for winter driving in town, plus a minute to park."""
    return max(1, int(_math.ceil(miles * 1.35 / 20 * 60)) + 1)


_GEO_BUSY = set()


def geocode(address, city=None, state=None, postal=None):
    """US Census geocoder: free, no key, made for US street addresses. Returns (lat, lng) or None."""
    line = ", ".join(x for x in [address, city, state or "IL", postal] if x)
    try:
        r = httpx.get("https://geocoding.geo.census.gov/geocoder/locations/onelineaddress",
                      params={"address": line, "benchmark": "Public_AR_Current", "format": "json"}, timeout=8.0)
        m = (r.json().get("result") or {}).get("addressMatches") or []
        if m:
            c = m[0]["coordinates"]
            return float(c["y"]), float(c["x"])
    except Exception as e:
        print(f"TAZK_GEOCODE_ERROR: {type(e).__name__}: {e}", flush=True)
    return None


def geocode_request(request_id, row=None):
    """Saves the map point of a job once. Never raises."""
    if request_id in _GEO_BUSY:
        return None
    _GEO_BUSY.add(request_id)
    try:
        if row is None:
            x = db.table("service_requests").select("id,address,city,zone,state,postal_code,latitude,longitude").eq("id", request_id).limit(1).execute().data
            row = x[0] if x else None
        if not row:
            return None
        if row.get("latitude") is not None and row.get("longitude") is not None:
            return float(row["latitude"]), float(row["longitude"])
        hit = geocode(row.get("address"), row.get("city") or row.get("zone"), row.get("state"), row.get("postal_code"))
        if hit:
            db.table("service_requests").update({"latitude": hit[0], "longitude": hit[1]}).eq("id", request_id).execute()
        return hit
    except Exception as e:
        print(f"TAZK_GEOCODE_SAVE_ERROR: {type(e).__name__}: {e}", flush=True)
        return None
    finally:
        _GEO_BUSY.discard(request_id)


def geocode_later(request_id):
    threading.Thread(target=geocode_request, args=(request_id,), daemon=True).start()


def clear_location(request_id):
    """The operator's location is kept only while they drive to the customer."""
    try:
        db.table("crew_locations").delete().eq("request_id", request_id).execute()
    except Exception as e:
        print(f"TAZK_LOCATION_CLEAR_ERROR: {type(e).__name__}: {e}", flush=True)


@app.post("/requests/{request_id}/location")
def post_location(request_id: str, body: LocationBody, user=Depends(get_user)):
    require_role(user, ["crew"])
    r = db.table("service_requests").select("id,status,latitude,longitude").eq("id", request_id).limit(1).execute().data
    if not r or assigned_crew(request_id) != user["id"]:
        raise HTTPException(status_code=404, detail="Request not found")
    if r[0]["status"] != "en_route":
        return {"saved": False, "reason": "not_en_route"}
    db.table("crew_locations").upsert({"request_id": request_id, "crew_user_id": user["id"], "lat": round(body.lat, 6),
                                       "lng": round(body.lng, 6), "accuracy": body.accuracy,
                                       "updated_at": datetime.now(timezone.utc).isoformat()}, on_conflict="request_id").execute()
    if r[0].get("latitude") is None:
        geocode_later(request_id)
    return {"saved": True}


@app.get("/requests/{request_id}/track")
def track(request_id: str, user=Depends(get_user)):
    """What the customer's map shows: where the operator really is, how far, and how fresh that is."""
    r = db.table("service_requests").select("id,customer_id,status,address,city,zone,state,postal_code,latitude,longitude,updated_at").eq("id", request_id).limit(1).execute().data
    if not r or not can_see(user, r[0]):
        raise HTTPException(status_code=404, detail="Request not found")
    r = r[0]
    out = {"status": r["status"], "dest": None, "crew": None, "miles": None, "eta_min": None, "stale": False, "since": None}
    if r.get("latitude") is not None and r.get("longitude") is not None:
        out["dest"] = {"lat": float(r["latitude"]), "lng": float(r["longitude"])}
    if r["status"] != "en_route":
        return out
    out["since"] = r.get("updated_at")
    loc = db.table("crew_locations").select("lat,lng,accuracy,updated_at").eq("request_id", request_id).limit(1).execute().data
    if not loc:
        return out
    loc = loc[0]
    at = _parse_ts(loc.get("updated_at"))
    age = int((datetime.now(timezone.utc) - at).total_seconds()) if at else 99999
    if age > LOCATION_MAX_AGE_S:
        out["stale"] = True
        out["last_seen_s"] = age
        return out
    out["crew"] = {"lat": float(loc["lat"]), "lng": float(loc["lng"]), "age_s": max(0, age), "accuracy": loc.get("accuracy")}
    if out["dest"] is None:
        hit = geocode_request(request_id, r)
        if hit:
            out["dest"] = {"lat": hit[0], "lng": hit[1]}
    if out["dest"]:
        mi = miles_between(out["crew"]["lat"], out["crew"]["lng"], out["dest"]["lat"], out["dest"]["lng"])
        out["miles"] = round(mi, 1)
        out["eta_min"] = 0 if mi < 0.08 else eta_minutes(mi)
    return out


# ---------- crew pay, worked out and saved by the server ----------

def job_value(r):
    """What a job is worth for pay. A job covered by a pass has a price of $0 for the customer, but the work is the same:
    it counts at its regular price (before storm pricing)."""
    v = float(r.get("price") or 0)
    if r.get("pass_id"):
        v = max(v, float((r.get("price_breakdown") or {}).get("subtotal") or 0))
    return v


def visit_pay(r, cfg=None):
    p = (cfg or get_config()).get("pay") or {}
    per = job_value(r) / max(1, int(r.get("visits_total") or 1))
    return round(max(float(p.get("minPerVisit") or 0), per * float(p.get("crewShare") or 0)), 2)


def record_earning(request_id, visit_no, crew_id):
    try:
        r = db.table("service_requests").select("id,price,price_breakdown,pass_id,visits_total").eq("id", request_id).limit(1).execute().data
        if not r or not crew_id:
            return
        cfg = get_config()
        db.table("crew_earnings").upsert({"request_id": request_id, "visit_no": visit_no, "crew_user_id": crew_id,
                                          "amount": visit_pay(r[0], cfg), "job_value": job_value(r[0]),
                                          "share": float((cfg.get("pay") or {}).get("crewShare") or 0)},
                                         on_conflict="request_id,visit_no").execute()
    except Exception as e:
        print(f"TAZK_EARNING_ERROR: {type(e).__name__}: {e}", flush=True)


def week_start(d=None):
    d = d or datetime.now(pr.CHI).date()
    return d - timedelta(days=d.weekday())   # Monday


def shift_hours(rows, start, end):
    """Hours of the shifts inside [start, end). A shift left open counts until now, and never more than 16 hours."""
    now = datetime.now(timezone.utc)
    total = 0.0
    for s in rows:
        a, b = _parse_ts(s.get("started_at")), _parse_ts(s.get("ended_at")) or now
        if not a:
            continue
        b = min(b, a + timedelta(hours=16))
        a, b = max(a, start), min(b, end)
        if b > a:
            total += (b - a).total_seconds() / 3600
    return round(total, 2)


def chi_range(day, days=7):
    start = datetime.combine(day, datetime.min.time(), tzinfo=pr.CHI).astimezone(timezone.utc)
    return start, start + timedelta(days=days)


def shifts_between(start, end, crew_id=None):
    q = db.table("crew_shifts").select("crew_user_id,started_at,ended_at").lt("started_at", end.isoformat()).gte("started_at", (start - timedelta(hours=16)).isoformat())
    if crew_id:
        q = q.eq("crew_user_id", crew_id)
    return q.limit(5000).execute().data or []


@app.get("/crew/earnings")
def crew_earnings(user=Depends(get_user)):
    """The operator's pay as TAZK has it: each finished visit, and this week's hours."""
    require_role(user, ["crew"])
    since = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
    rows = db.table("crew_earnings").select("request_id,visit_no,amount,created_at").eq("crew_user_id", user["id"]).gte("created_at", since).order("created_at", desc=True).limit(500).execute().data or []
    ids = list({x["request_id"] for x in rows})
    info = {}
    for part in chunks(ids):
        for j in (db.table("service_requests").select("id,service_id,zone,city,level,options,visits_total,pay_method,pass_id").in_("id", part).execute().data or []):
            info[j["id"]] = j
    ws, we = chi_range(week_start())
    hours = shift_hours(shifts_between(ws, we, user["id"]), ws, we)
    rate = float((get_config().get("pay") or {}).get("hourly") or 0)
    week = [x for x in rows if (_parse_ts(x["created_at"]) or ws) >= ws]
    return {"items": [{**x, "job": info.get(x["request_id"])} for x in rows],
            "week": {"start": week_start().isoformat(), "jobs_pay": round(sum(float(x["amount"]) for x in week), 2),
                     "visits": len(week), "hours": hours, "hourly": rate, "hours_pay": round(hours * rate, 2)}}


# ---------- "can we count on you?" before a storm ----------

def storm_to_ask(cfg=None):
    ctx = safe_storm(cfg or get_config())
    if ctx.get("active") and ctx.get("key") and ctx.get("phase") in ("before", "during"):
        return ctx
    return None


@app.post("/crew/availability")
def set_availability(body: AvailabilityBody, user=Depends(get_user)):
    require_role(user, ["crew"])
    if body.answer not in ("yes", "maybe", "no"):
        raise HTTPException(status_code=400, detail="Answer yes, maybe or no")
    ctx = storm_to_ask()
    if not ctx or ctx["key"] != body.storm_key:
        raise HTTPException(status_code=409, detail="That storm is no longer on the forecast")
    db.table("crew_availability").upsert({"crew_user_id": user["id"], "storm_key": body.storm_key, "answer": body.answer,
                                          "updated_at": datetime.now(timezone.utc).isoformat()}, on_conflict="crew_user_id,storm_key").execute()
    if body.answer == "no":
        who = short_name(name_for(user["id"], user.get("full_name")))
        push("Crew not available", f"{who} can't work the next storm.", role="admin", tag="avail-" + user["id"])
    return {"storm_key": body.storm_key, "answer": body.answer}


def availability_board(cfg, crew_people):
    ctx = storm_to_ask(cfg)
    if not ctx:
        return None
    rows = db.table("crew_availability").select("crew_user_id,answer,updated_at").eq("storm_key", ctx["key"]).execute().data or []
    ans = {x["crew_user_id"]: x["answer"] for x in rows}
    board = {"storm_key": ctx["key"], "inches": ctx.get("inches"), "tier": ctx.get("tier"), "phase": ctx.get("phase"),
             "starts": ctx.get("starts"), "hours_to": ctx.get("hours_to"), "yes": [], "maybe": [], "no": [], "none": []}
    for p in crew_people:
        if p.get("verified") is False:
            continue
        board[ans.get(p["id"], "none")].append({"id": p["id"], "name": p.get("full_name") or "Crew"})
    return board


def ask_crew(ctx, crew_ids=None):
    when = ""
    try:
        when = datetime.fromisoformat(ctx["starts"]).astimezone(pr.CHI).strftime("%a %-I %p")
    except Exception:
        pass
    text = f"About {ctx.get('inches')} in expected" + (f", starting {when}" if when else "") + ". Can we count on you? Answer in the app."
    ok = verified_crew_ids()
    ids = crew_ids if crew_ids is not None else (list(ok) if ok is not None else None)
    if ids is None:
        push("Snow coming: are you in?", text, role="crew", tag="avail-ask")
    else:
        push("Snow coming: are you in?", text, user_ids=ids, tag="avail-ask")


@app.post("/admin/availability/ask")
def admin_ask_availability(user=Depends(get_user)):
    """Ask the crew members who have not answered yet."""
    require_role(user, ["admin"])
    cfg = get_config()
    ctx = storm_to_ask(cfg)
    if not ctx:
        raise HTTPException(status_code=409, detail="No storm on the forecast right now")
    crew_people = db.table("profiles").select("id,full_name,verified").eq("role", "crew").execute().data or []
    board = availability_board(cfg, crew_people)
    ids = [x["id"] for x in board["none"]]
    if ids:
        ask_crew(ctx, ids)
    return {"asked": len(ids)}


# ---------- admin: pay per week ----------

@app.get("/admin/payouts")
def admin_payouts(start: Optional[str] = None, user=Depends(get_user)):
    """What TAZK owes each operator for one week (Monday to Sunday, Chicago time), from the server's own records."""
    require_role(user, ["admin"])
    try:
        day = week_start(datetime.fromisoformat(start).date()) if start else week_start()
    except Exception:
        raise HTTPException(status_code=400, detail="Use a date like 2026-12-14")
    ws, we = chi_range(day)
    rate = float((get_config().get("pay") or {}).get("hourly") or 0)
    earn = db.table("crew_earnings").select("crew_user_id,request_id,visit_no,amount,created_at").gte("created_at", ws.isoformat()).lt("created_at", we.isoformat()).limit(10000).execute().data or []
    shifts = shifts_between(ws, we)
    people = {p["id"]: p for p in (db.table("profiles").select("id,full_name,role").eq("role", "crew").execute().data or [])}
    status = {x["user_id"]: x for x in (db.table("crew_status").select("user_id,cash_owed").execute().data or [])}
    ids = set(people) | {x["crew_user_id"] for x in earn} | {x["crew_user_id"] for x in shifts}
    out = []
    for cid in ids:
        mine = [x for x in earn if x["crew_user_id"] == cid]
        sh = [x for x in shifts if x["crew_user_id"] == cid]
        hrs = shift_hours(sh, ws, we)
        jobs_pay = round(sum(float(x["amount"]) for x in mine), 2)
        open_long = any(not x.get("ended_at") and (_parse_ts(x["started_at"]) or we) < datetime.now(timezone.utc) - timedelta(hours=16) for x in sh)
        if not (mine or hrs or cid in people):
            continue
        out.append({"id": cid, "name": (people.get(cid) or {}).get("full_name") or "Crew", "visits": len(mine), "jobs_pay": jobs_pay,
                    "hours": hrs, "hours_pay": round(hrs * rate, 2), "total": round(jobs_pay + hrs * rate, 2),
                    "cash_owed": float((status.get(cid) or {}).get("cash_owed") or 0), "open_shift_too_long": open_long,
                    "lines": sorted(mine, key=lambda x: x["created_at"])})
    out.sort(key=lambda x: -x["total"])
    return {"start": day.isoformat(), "end": (day + timedelta(days=6)).isoformat(), "hourly": rate, "crew": out,
            "total": round(sum(x["total"] for x in out), 2)}


# ---------- admin: season report ----------

def season_start():
    try:
        y = int(SEASON.split("-")[0])
    except Exception:
        y = datetime.now(pr.CHI).year
    return datetime(y, 7, 1, tzinfo=pr.CHI)


@app.get("/admin/reports")
def admin_reports(user=Depends(get_user)):
    """Season numbers to decide prices: revenue by service, city and storm; real pay and minutes per visit against
    the price; passes sold against the work they used."""
    require_role(user, ["admin"])
    since = season_start().astimezone(timezone.utc).isoformat()
    svc = {s["id"]: s for s in (db.table("services").select("id,slug,name").execute().data or [])}
    jobs = db.table("service_requests").select("id,service_id,zone,city,price,price_breakdown,pass_id,storm,level,visits_total,rating,completed_at").eq("status", "completed").gte("completed_at", since).limit(20000).execute().data or []
    earn = db.table("crew_earnings").select("request_id,amount").gte("created_at", since).limit(50000).execute().data or []
    pay_by = {}
    for e in earn:
        pay_by[e["request_id"]] = pay_by.get(e["request_id"], 0.0) + float(e["amount"])
    mins = {}
    try:
        for v in (db.table("job_visits").select("request_id,started_at,completed_at").eq("status", "done").gte("completed_at", since).limit(50000).execute().data or []):
            a, b = _parse_ts(v.get("started_at")), _parse_ts(v.get("completed_at"))
            if a and b and timedelta(0) < b - a < timedelta(hours=10):
                mins.setdefault(v["request_id"], []).append((b - a).total_seconds() / 60)
    except Exception as e:
        print(f"TAZK_REPORT_MINUTES_ERROR: {type(e).__name__}: {e}", flush=True)
    try:
        issues = db.table("job_issues").select("request_id,reason").gte("created_at", since).limit(5000).execute().data or []
    except Exception:
        issues = []

    def blank():
        return {"jobs": 0, "visits": 0, "revenue": 0.0, "value": 0.0, "crew_pay": 0.0, "minutes": [], "ratings": []}

    by_svc, by_city, by_storm, tot = {}, {}, {}, blank()
    for j in jobs:
        s = svc.get(j["service_id"]) or {}
        storm = j.get("storm") or {}
        keys = [(by_svc, s.get("slug") or "other"), (by_city, j.get("zone") or j.get("city") or "Other")]
        if s.get("slug") == "snow" and storm.get("key"):
            keys.append((by_storm, storm["key"]))
        for bucket, k in keys + [(None, None)]:
            b = tot if bucket is None else bucket.setdefault(k, blank())
            b["jobs"] += 1
            b["visits"] += int(j.get("visits_total") or 1)
            b["revenue"] += float(j.get("price") or 0)
            b["value"] += job_value(j)
            b["crew_pay"] += pay_by.get(j["id"], 0.0)
            b["minutes"] += mins.get(j["id"], [])
            if j.get("rating"):
                b["ratings"].append(j["rating"])
            if bucket is by_storm:
                b.setdefault("inches", storm.get("inches"))
                b.setdefault("date", (j.get("completed_at") or "")[:10])

    def done(k, b):
        m = b.pop("minutes")
        r = b.pop("ratings")
        rev, pay = round(b["revenue"], 2), round(b["crew_pay"], 2)
        return {"key": k, **{x: (round(y, 2) if isinstance(y, float) else y) for x, y in b.items()},
                "avg_price": round(rev / b["jobs"], 2) if b["jobs"] else 0,
                "pay_per_visit": round(pay / b["visits"], 2) if b["visits"] else 0,
                "avg_minutes": round(sum(m) / len(m)) if m else None, "timed_visits": len(m),
                "margin": round(rev - pay, 2), "margin_pct": round((rev - pay) / rev * 100) if rev else None,
                "rating": round(sum(r) / len(r), 1) if r else None}

    passes = db.table("season_passes").select("type,price,storms_used,status").eq("season", SEASON).limit(5000).execute().data or []
    sold = [p for p in passes if p.get("status") != "refunded"]
    pass_jobs = [j for j in jobs if j.get("pass_id")]
    return {
        "season": SEASON, "since": since[:10],
        "total": done("all", tot),
        "by_service": sorted((done(k, b) for k, b in by_svc.items()), key=lambda x: -x["revenue"]),
        "by_city": sorted((done(k, b) for k, b in by_city.items()), key=lambda x: -x["revenue"]),
        "by_storm": sorted((done(k, b) for k, b in by_storm.items()), key=lambda x: x.get("date") or ""),
        "passes": {"sold": len(sold), "revenue": round(sum(float(p.get("price") or 0) for p in sold), 2),
                   "storms_used": sum(int(p.get("storms_used") or 0) for p in sold), "jobs": len(pass_jobs),
                   "work_value": round(sum(job_value(j) for j in pass_jobs), 2),
                   "extra_paid": round(sum(float(j.get("price") or 0) for j in pass_jobs), 2),
                   "crew_pay": round(sum(pay_by.get(j["id"], 0.0) for j in pass_jobs), 2)},
        "issues": {"total": len(issues), "by_reason": {k: sum(1 for i in issues if i["reason"] == k) for k in ISSUE_REASONS}},
    }


# ---------- admin: customer file ----------

def customer_notes(cid):
    try:
        x = db.table("customer_notes").select("crew_note,private_note,updated_at").eq("customer_id", cid).limit(1).execute().data
        return x[0] if x else {"crew_note": None, "private_note": None}
    except Exception:
        return {"crew_note": None, "private_note": None}


@app.get("/admin/customers/{customer_id}")
def admin_customer(customer_id: str, user=Depends(get_user)):
    require_role(user, ["admin"])
    p = db.table("profiles").select("*").eq("id", customer_id).limit(1).execute().data
    if not p:
        raise HTTPException(status_code=404, detail="Customer not found")
    p = p[0]
    svc = {s["id"]: s for s in (db.table("services").select("id,slug,name").execute().data or [])}
    reqs = db.table("service_requests").select("id,service_id,status,price,pay_method,pay_status,pass_id,level,zone,address,rating,created_at,completed_at").eq("customer_id", customer_id).order("created_at", desc=True).limit(100).execute().data or []
    issues = {}
    try:
        ids = [r["id"] for r in reqs]
        for part in chunks(ids):
            for i in (db.table("job_issues").select("request_id,reason,note,status,created_at").in_("request_id", part).execute().data or []):
                issues[i["request_id"]] = i
    except Exception:
        pass
    email = None
    try:
        email = db.auth.admin.get_user_by_id(customer_id).user.email
    except Exception:
        pass
    owed = [r for r in reqs if r["status"] == "completed" and r.get("pay_method") == "onsite" and r.get("pay_status") == "unpaid"]
    done = [r for r in reqs if r["status"] == "completed"]
    rated = [r["rating"] for r in done if r.get("rating")]
    passes = db.table("season_passes").select("*").eq("customer_id", customer_id).order("created_at", desc=True).execute().data or []
    return {
        "id": customer_id, "name": p.get("full_name") or "Customer", "phone": p.get("phone"), "email": email, "lang": p.get("lang"),
        "since": p.get("created_at"), "notes": customer_notes(customer_id), "passes": passes,
        "stats": {"jobs": len(reqs), "done": len(done), "cancelled": sum(1 for r in reqs if r["status"] == "cancelled"),
                  "spent": round(sum(float(r.get("price") or 0) for r in done), 2),
                  "rating": round(sum(rated) / len(rated), 1) if rated else None, "issues": len(issues)},
        "balance": round(sum(float(r.get("price") or 0) for r in owed), 2), "unpaid": [r["id"] for r in owed],
        "jobs": [{**r, "svc": (svc.get(r["service_id"]) or {}).get("slug"), "svc_name": (svc.get(r["service_id"]) or {}).get("name"),
                  "issue": issues.get(r["id"])} for r in reqs],
    }


@app.put("/admin/customers/{customer_id}/notes")
def admin_customer_notes(customer_id: str, body: NotesBody, user=Depends(get_user)):
    """crew_note: shown to the operator on this customer's jobs (dog, gate code, where to put salt).
    private_note: only Admin sees it (complaints, payment history)."""
    require_role(user, ["admin"])
    row = {"customer_id": customer_id, "crew_note": (body.crew_note or "").strip() or None,
           "private_note": (body.private_note or "").strip() or None,
           "updated_at": datetime.now(timezone.utc).isoformat(), "updated_by": user["id"]}
    db.table("customer_notes").upsert(row, on_conflict="customer_id").execute()
    return row


@app.post("/admin/requests/{request_id}/paid")
def admin_mark_paid(request_id: str, body: PaidBody, user=Depends(get_user)):
    """The customer paid TAZK directly (Zelle, check...) for a job that was not collected on site, or the reverse."""
    require_role(user, ["admin"])
    if body.pay_status not in ("paid", "unpaid"):
        raise HTTPException(status_code=400, detail="Use paid or unpaid")
    r = db.table("service_requests").update({"pay_status": body.pay_status}).eq("id", request_id).eq("status", "completed").in_("pay_status", ["paid", "unpaid"]).execute().data
    if not r:
        raise HTTPException(status_code=409, detail="Only finished jobs that were not collected on site can change")
    return {"id": request_id, "pay_status": body.pay_status}


@app.patch("/admin/issues/{request_id}")
def admin_close_issue(request_id: str, body: WaitlistPatch, user=Depends(get_user)):
    require_role(user, ["admin"])
    if body.status not in ("open", "resolved"):
        raise HTTPException(status_code=400, detail="Use open or resolved")
    r = db.table("job_issues").update({"status": body.status, "updated_at": datetime.now(timezone.utc).isoformat()}).eq("request_id", request_id).execute().data
    if not r:
        raise HTTPException(status_code=404, detail="No report for that job")
    return r[0]


@app.get("/admin/requests/{request_id}")
def admin_request(request_id: str, user=Depends(get_user)):
    """One job with its photos and the customer's report, for the job panel in Admin."""
    require_role(user, ["admin"])
    r = db.table("service_requests").select("*").eq("id", request_id).limit(1).execute().data
    if not r:
        raise HTTPException(status_code=404, detail="Request not found")
    visits = db.table("job_visits").select("*").eq("request_id", request_id).order("visit_no").execute().data or []
    photos = sign_photos(db.table("job_photos").select("id,kind,visit_no,path,created_at").eq("request_id", request_id).order("created_at").limit(30).execute().data or [])
    return {**r[0], "visits": visits, "photos": photos, "issue": job_issue(request_id)}


# ---------- admin: map of open jobs ----------

@app.get("/admin/map")
def admin_map(user=Depends(get_user)):
    require_role(user, ["admin"])
    rows = db.table("service_requests").select("id,service_id,status,address,city,zone,state,postal_code,latitude,longitude,level,customer_id,created_at").in_("status", OPEN_STATUSES).order("created_at").limit(500).execute().data or []
    svc = {s["id"]: s for s in (db.table("services").select("id,slug,name").execute().data or [])}
    tries = 0
    for r in rows:   # a few addresses without a map point get one now; the rest on the next load
        if r.get("latitude") is None and tries < 6:
            tries += 1
            hit = geocode_request(r["id"], r)
            if hit:
                r["latitude"], r["longitude"] = hit
    assigns = {}
    ids = [r["id"] for r in rows]
    for part in chunks(ids):
        for a in (db.table("job_assignments").select("request_id,crew_user_id").in_("request_id", part).execute().data or []):
            assigns[a["request_id"]] = a["crew_user_id"]
    crew_names = {}
    if assigns:
        for p in (db.table("profiles").select("id,full_name").in_("id", list(set(assigns.values()))).execute().data or []):
            crew_names[p["id"]] = p.get("full_name") or "Crew"
    locs = {}
    try:
        for x in (db.table("crew_locations").select("request_id,crew_user_id,lat,lng,updated_at").execute().data or []):
            at = _parse_ts(x.get("updated_at"))
            if at and (datetime.now(timezone.utc) - at).total_seconds() <= LOCATION_MAX_AGE_S:
                locs[x["crew_user_id"]] = {"lat": x["lat"], "lng": x["lng"], "name": crew_names.get(x["crew_user_id"], "Crew")}
    except Exception:
        pass
    jobs = [{"id": r["id"], "status": r["status"], "svc": (svc.get(r["service_id"]) or {}).get("slug"), "level": r.get("level"),
             "address": r.get("address"), "zone": r.get("zone") or r.get("city"), "lat": r.get("latitude"), "lng": r.get("longitude"),
             "crew": crew_names.get(assigns.get(r["id"])), "created_at": r.get("created_at")} for r in rows]
    return {"jobs": jobs, "missing": sum(1 for j in jobs if j["lat"] is None), "crew": list(locs.values())}


# --------------------------------------------------
# SCHEDULED JOB (Render Cron calls this every 30 minutes)
# --------------------------------------------------


def check_cron(secret):
    if not CRON_SECRET or not hmac.compare_digest((secret or "").encode(), CRON_SECRET.encode()):
        raise HTTPException(status_code=401, detail="Unauthorized")


@app.post("/internal/storm/refresh")
def storm_refresh(x_cron_secret: str = Header(default="")):
    check_cron(x_cron_secret)
    return do_storm_refresh()


def do_storm_refresh():
    cfg = get_config(force=True)
    hours = hours_now(force=True)
    _ANCHOR.clear()
    ctx = anchor_storm(pr.storm_ctx(cfg, hours=hours))   # also saves the storm under its stable key
    out = {"storm": ctx, "sent": []}
    if not ctx["active"] or not ctx["key"]:
        return out

    def once(kind, audience, payload):
        seen = db.table("notifications_log").select("id").eq("kind", kind).eq("storm_key", ctx["key"]).limit(1).execute().data
        if not seen:
            db.table("notifications_log").insert({"kind": kind, "storm_key": ctx["key"], "audience": audience, "payload": payload}).execute()
            out["sent"].append(kind)
            return True
        return False

    if ctx["phase"] == "before" and ctx["inches"] >= cfg["snow"]["alertIn"] and ctx["hours_to"] <= 36:
        if once("heads_up", "customers", {"text": "Snow is coming. We are ready.", "inches": ctx["inches"]}):
            for r in ("customer", "crew", "admin"):
                push("Snow is coming", f"About {ctx['inches']} in expected. We are ready.", role=r, tag="storm-heads-up")
    if ctx["phase"] == "before" and ctx["inches"] >= cfg["snow"]["alertIn"] and ctx["hours_to"] <= 48:
        if once("crew_ask", "crew", {"inches": ctx["inches"]}):
            ask_crew(ctx)
    visits = db.table("job_visits").select("id", count="exact").eq("status", "pending").execute().count or 0
    online = db.table("crew_status").select("user_id", count="exact").eq("online", True).execute().count or 0
    hrs = visits / (max(online, 1) * 2)
    if hrs > cfg["snowWindowHours"]:
        if once("delay_warning", "snow_customers", {"hours": round(hrs, 1), "visits": visits, "crew": online}):
            rows = db.table("service_requests").select("customer_id").not_.is_("level", "null").not_.in_("status", ["completed", "cancelled"]).execute().data or []
            push("Snow delay", "A big storm may delay your snow service. We will keep you posted.", user_ids=list({x["customer_id"] for x in rows}), tag="storm-delay")
            push("Snow delay risk", f"About {round(hrs, 1)} h of work after the snow. Over the promise window.", role="admin", tag="storm-delay-admin")
    # Sending the SMS or push for each log row is the next step (Twilio / web push). The log is the single source of truth.
    return out


# --------------------------------------------------
# AUTOPILOT: dispatches while the owner is busy (cron-job.org calls it every minute)
# --------------------------------------------------

_AP = {"lock": threading.Lock(), "storm_at": 0.0}
ACTIVE_JOB = ("assigned", "en_route", "in_progress")


def note_declined(request_id, crew_id):
    """Remember who said no (or did not start) so the autopilot does not hand the same job back to them."""
    try:
        db.table("notifications_log").insert({"kind": "declined", "storm_key": str(request_id), "audience": str(crew_id), "payload": {}}).execute()
    except Exception as e:
        print(f"TAZK_DECLINED_LOG_ERROR: {type(e).__name__}: {e}", flush=True)


def _ts(v):
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def due_from(r, slug, ctx, now):
    """When this job needs an operator, or None if not yet. Snow follows the level's promise:
    Standard after the snow stops, Active once it snows, VIP from 6 h before. Other services: 3 h before the
    requested time (ASAP and today: right away)."""
    if slug == "snow":
        if not ctx.get("active"):
            return None
        phase, level = ctx.get("phase"), r.get("level") or "standard"
        starts, ends = _ts(ctx.get("starts")) or now, _ts(ctx.get("ends")) or now
        if level == "vip":
            return starts - timedelta(hours=6) if phase in ("during", "after") or (ctx.get("hours_to") or 99) <= 6 else None
        if level == "active":
            return starts if phase in ("during", "after") else None
        return ends if phase == "after" else None
    ra = _ts(r.get("requested_at"))
    if r.get("when_mode") in ("asap", "today") or not ra:
        return _ts(r.get("created_at")) or now
    start = ra - timedelta(hours=3)
    return start if start <= now else None


def _log_once(kind, ref, payload=None):
    """True the first time (kind, ref) is seen. Used so an alert to the owner goes out only once."""
    seen = db.table("notifications_log").select("id").eq("kind", kind).eq("storm_key", str(ref)).limit(1).execute().data
    if seen:
        return False
    db.table("notifications_log").insert({"kind": kind, "storm_key": str(ref), "audience": "admin", "payload": payload or {}}).execute()
    return True


def _log_action(kind, ref, text):
    try:
        db.table("notifications_log").insert({"kind": kind, "storm_key": str(ref), "audience": "autopilot", "payload": {"text": text}}).execute()
    except Exception:
        pass


def run_autopilot(now=None):
    cfg = get_config(force=True)
    ap = cfg.get("autopilot") or {}
    now = now or datetime.now(timezone.utc)
    out = {"enabled": bool(ap.get("enabled")), "assigned": [], "reassigned": [], "alerts": [], "waitlist": []}
    if not ap.get("enabled"):
        return out
    m_assign, m_reassign, m_escalate = (timedelta(minutes=float(ap.get(k, d))) for k, d in
                                        (("assignAfterMin", 10), ("reassignAfterMin", 20), ("escalateAfterMin", 30)))
    max_per = int(ap.get("maxPerCrew", 4))
    ctx = safe_storm(cfg)
    slug_of = {s["id"]: s.get("slug") for s in (db.table("services").select("id,slug").execute().data or [])}

    # who can work: verified crew on shift, with their open jobs counted
    ok = verified_crew_ids()
    online = {s["user_id"]: s for s in (db.table("crew_status").select("user_id,zone,online").eq("online", True).execute().data or [])
              if ok is None or s["user_id"] in ok}
    active = db.table("service_requests").select("id").in_("status", list(ACTIVE_JOB)).execute().data or []
    load = {}
    for part in chunks([r["id"] for r in active]):
        for a in (db.table("job_assignments").select("crew_user_id").in_("request_id", part).execute().data or []):
            load[a["crew_user_id"]] = load.get(a["crew_user_id"], 0) + 1

    def declined(rid):
        rows = db.table("notifications_log").select("audience").eq("kind", "declined").eq("storm_key", str(rid)).execute().data or []
        return {r["audience"] for r in rows}

    def pick(r, exclude):
        free = [u for u in online if u not in exclude and load.get(u, 0) < max_per]
        if not free:
            return None
        zone = r.get("zone") or r.get("city")
        free.sort(key=lambda u: (online[u].get("zone") != zone, load.get(u, 0)))   # same city first, then the least busy
        return free[0]

    def assign(r, crew_id):
        res = db.rpc("assign_service_request", {"p_request_id": r["id"], "p_crew_user_id": crew_id}).execute().data
        if isinstance(res, dict) and res.get("assigned"):
            load[crew_id] = load.get(crew_id, 0) + 1
            push("New job assigned to you", "Autopilot gave you a job. Open TAZK Crew to start your route.", user_ids=[crew_id], tag="assigned-" + r["id"])
            push_customer(r["id"], "Your operator is assigned", "An operator will take care of your service.")
            return True
        return False

    # 1. open jobs: assign when due and unclaimed for a while; alert the owner if still nobody
    open_jobs = db.table("service_requests").select("id,status,service_id,level,zone,city,when_mode,requested_at,created_at,updated_at").in_("status", ["pending", "confirmed"]).order("created_at").limit(200).execute().data or []
    for r in open_jobs:
        slug = slug_of.get(r["service_id"])
        due = due_from(r, slug, ctx, now)
        if not due:
            continue
        since = max(due, _ts(r.get("updated_at")) or due, _ts(r.get("created_at")) or due)
        waited = now - since
        if waited >= m_assign:
            crew_id = pick(r, declined(r["id"]))
            if crew_id and assign(r, crew_id):
                out["assigned"].append(r["id"])
                _log_action("autopilot_assign", r["id"], f"Assigned {slug or 'a job'} in {r.get('zone') or r.get('city') or 'the area'}")
                continue
        if waited >= m_escalate and _log_once("escalate_job", r["id"]):
            push("Job still without an operator", f"A {slug or 'job'} in {r.get('zone') or r.get('city') or 'your area'} has waited over {int(m_escalate.total_seconds() // 60)} min. Open Dispatch.", role="admin", tag="esc-" + r["id"])
            out["alerts"].append(r["id"])

    # 2. assigned jobs that did not start: give them to someone else
    stuck = db.table("service_requests").select("id,status,service_id,level,zone,city,when_mode,requested_at,created_at").eq("status", "assigned").limit(200).execute().data or []
    amap = {}
    for part in chunks([r["id"] for r in stuck]):
        for a in (db.table("job_assignments").select("request_id,crew_user_id,assigned_at").in_("request_id", part).execute().data or []):
            amap[a["request_id"]] = a
    for r in stuck:
        a = amap.get(r["id"])
        due = due_from(r, slug_of.get(r["service_id"]), ctx, now)
        if not a or not due:
            continue
        since = max(due, _ts(a.get("assigned_at")) or due)
        if now - since < m_reassign:
            continue
        old = a["crew_user_id"]
        new = pick(r, declined(r["id"]) | {old})
        if not new:
            if _log_once("escalate_stuck", r["id"]):
                push("Job not started", f"An assigned job has not started after {int(m_reassign.total_seconds() // 60)} min and nobody else is free. Open Dispatch.", role="admin", tag="stuck-" + r["id"])
                out["alerts"].append(r["id"])
            continue
        rel = db.rpc("release_service_request", {"p_request_id": r["id"], "p_crew_user_id": None}).execute().data
        if not (isinstance(rel, dict) and rel.get("released")):
            continue
        note_declined(r["id"], old)
        load[old] = max(0, load.get(old, 1) - 1)
        push("Job moved", "You did not start this job in time, so it went to another operator. Do not go to that address.", user_ids=[old], tag="moved-" + r["id"])
        if assign(r, new):
            out["reassigned"].append(r["id"])
            _log_action("autopilot_reassign", r["id"], "Moved a job that did not start to another operator")

    # 3. a storm with nobody on shift: tell the owner once per storm
    if ctx.get("active") and ctx.get("key") and not online and (ctx.get("phase") != "before" or (ctx.get("hours_to") or 99) <= 6):
        if _log_once("no_crew", ctx["key"]):
            push("Snow and nobody on shift", f"About {ctx.get('inches')} in. No verified operator is on shift.", role="admin", tag="nocrew-" + ctx["key"])
            out["alerts"].append("no_crew")

    # 4. capacity freed: tell the next person on the service waitlist
    cs = capacity_state(cfg)
    if cs["enabled"]:
        for kind in ("snow", "other"):
            if cs[kind]["full"]:
                continue
            try:
                q = db.table("waitlist").select("id,user_id,service_slug").eq("kind", "service").eq("status", "waiting").order("created_at").limit(20).execute().data or []
            except Exception:
                q = []
            nxt = next((w for w in q if (w.get("service_slug") == "snow") == (kind == "snow")), None)
            if nxt:
                db.table("waitlist").update({"status": "notified"}).eq("id", nxt["id"]).execute()
                push("A spot opened", "A spot is open now. Open TAZK to book. It is first come, first served.", user_ids=[nxt["user_id"]], tag="waitlist-open")
                out["waitlist"].append(nxt["id"])
                _log_action("autopilot_waitlist", nxt["id"], "Told the next customer on the waitlist that a spot opened")
    return out


@app.post("/internal/autopilot")
def autopilot(x_cron_secret: str = Header(default="")):
    """Called every minute by cron-job.org (it also keeps Render awake). Every 15 minutes it also refreshes the storm."""
    check_cron(x_cron_secret)
    if not _AP["lock"].acquire(blocking=False):
        return {"status": "busy"}
    try:
        out = {}
        if time.time() - _AP["storm_at"] > 15 * 60:
            _AP["storm_at"] = time.time()
            try:
                out["storm"] = do_storm_refresh().get("sent")
            except Exception as e:
                print(f"TAZK_AUTOPILOT_STORM_ERROR: {type(e).__name__}: {e}", flush=True)
        out.update(run_autopilot())
        return out
    except HTTPException:
        raise
    except Exception as e:
        print(f"TAZK_AUTOPILOT_ERROR: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="Autopilot error")
    finally:
        _AP["lock"].release()
