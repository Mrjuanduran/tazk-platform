
import os
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, Depends, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from supabase import create_client, Client

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_ANON_KEY = os.environ["SUPABASE_ANON_KEY"]
SUPABASE_SERVICE_ROLE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]

auth_client: Client = create_client(
    SUPABASE_URL, SUPABASE_ANON_KEY
)

db: Client = create_client(
    SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY
)

app = FastAPI(
    title="TAZK API",
    version="1.0.0",
    description="Central API for TAZK Customer, Crew and Admin"
)

# Restrict origins before production.
# Configure TAZK_ALLOWED_ORIGINS in Render.
origins = os.getenv(
    "TAZK_ALLOWED_ORIGINS",
    "http://localhost:3000,http://localhost:8000"
).split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[x.strip() for x in origins if x.strip()],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


class RequestCreate(BaseModel):
    service_id: str
    address: str = Field(min_length=3, max_length=500)
    city: Optional[str] = None
    state: Optional[str] = None
    postal_code: Optional[str] = None
    latitude: Optional[float] = Field(default=None, ge=-90, le=90)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180)
    requested_at: Optional[datetime] = None
    notes: Optional[str] = Field(default=None, max_length=3000)
    photos: list[str] = Field(default_factory=list)


class AssignmentCreate(BaseModel):
    crew_user_id: str


class StatusUpdate(BaseModel):
    status: str


def get_user(authorization: Optional[str] = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing access token")

    token = authorization.split(" ", 1)[1]

    try:
        result = auth_client.auth.get_user(token)
        user = result.user
        if not user:
            raise HTTPException(401, "Invalid session")

        profile = (
            db.table("profiles")
            .select("*")
            .eq("id", user.id)
            .single()
            .execute()
        )

        return profile.data

    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401, "Invalid or expired session")


def require_role(user, roles):
    if user["role"] not in roles:
        raise HTTPException(403, "Insufficient permissions")


@app.get("/")
def root():
    return {"name": "TAZK API", "status": "online"}


@app.get("/health")
def health():
    return {"status": "healthy", "service": "tazk-api"}


@app.get("/me")
def me(user=Depends(get_user)):
    return user


@app.get("/services")
def list_services(user=Depends(get_user)):
    result = (
        db.table("services")
        .select("*")
        .eq("active", True)
        .order("name")
        .execute()
    )
    return result.data


@app.post("/requests", status_code=201)
def create_request(
    body: RequestCreate,
    user=Depends(get_user)
):
    require_role(user, ["customer"])

    if (body.latitude is None) != (body.longitude is None):
        raise HTTPException(
            400, "Latitude and longitude must be provided together"
        )

    service = (
        db.table("services")
        .select("id")
        .eq("id", body.service_id)
        .eq("active", True)
        .execute()
    )

    if not service.data:
        raise HTTPException(400, "Service is unavailable")

    payload = body.model_dump(exclude_none=True)
    payload["customer_id"] = user["id"]

    try:
        result = (
            db.table("service_requests")
            .insert(payload)
            .execute()
        )
        return result.data[0]
    except Exception:
        raise HTTPException(500, "Could not create service request")


@app.get("/requests")
def list_requests(user=Depends(get_user)):
    role = user["role"]

    if role == "admin":
        result = (
            db.table("service_requests")
            .select("*")
            .order("created_at", desc=True)
            .execute()
        )
        return result.data

    if role == "customer":
        result = (
            db.table("service_requests")
            .select("*")
            .eq("customer_id", user["id"])
            .order("created_at", desc=True)
            .execute()
        )
        return result.data

    if role == "crew":
        assignments = (
            db.table("job_assignments")
            .select("request_id")
            .eq("crew_user_id", user["id"])
            .execute()
        )

        ids = [x["request_id"] for x in assignments.data]

        if not ids:
            return []

        result = (
            db.table("service_requests")
            .select("*")
            .in_("id", ids)
            .order("created_at", desc=True)
            .execute()
        )
        return result.data

    raise HTTPException(403, "Role not enabled")


@app.post("/requests/{request_id}/assign")
def assign_request(
    request_id: str,
    body: AssignmentCreate,
    user=Depends(get_user)
):
    require_role(user, ["admin"])

    crew = (
        db.table("profiles")
        .select("id,role")
        .eq("id", body.crew_user_id)
        .single()
        .execute()
    )

    if crew.data["role"] != "crew":
        raise HTTPException(400, "User is not an active Crew member")

    request = (
        db.table("service_requests")
        .select("id,status")
        .eq("id", request_id)
        .single()
        .execute()
    )

    if request.data["status"] not in ["pending", "confirmed"]:
        raise HTTPException(409, "Request cannot be assigned")

    try:
        db.table("job_assignments").insert({
            "request_id": request_id,
            "crew_user_id": body.crew_user_id
        }).execute()

        db.table("service_requests").update({
            "status": "assigned"
        }).eq("id", request_id).execute()

        return {"status": "assigned", "request_id": request_id}

    except Exception:
        raise HTTPException(
            409, "Request already assigned or assignment failed"
        )


@app.patch("/requests/{request_id}/status")
def update_request_status(
    request_id: str,
    body: StatusUpdate,
    user=Depends(get_user)
):
    allowed = ["en_route", "in_progress", "completed", "cancelled"]

    if body.status not in allowed:
        raise HTTPException(400, "Invalid status")

    if user["role"] == "admin":
        pass
    elif user["role"] == "crew":
        assignment = (
            db.table("job_assignments")
            .select("id")
            .eq("request_id", request_id)
            .eq("crew_user_id", user["id"])
            .execute()
        )
        if not assignment.data:
            raise HTTPException(403, "Request not assigned to you")
    else:
        raise HTTPException(403, "Not authorized")

    result = (
        db.table("service_requests")
        .update({"status": body.status})
        .eq("id", request_id)
        .execute()
    )

    if not result.data:
        raise HTTPException(404, "Request not found")

    return result.data[0]
