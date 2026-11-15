
import os
from datetime import datetime
from typing import Optional

import httpx

from fastapi import (
    FastAPI,
    Depends,
    HTTPException
)
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from supabase import create_client


# --------------------------------------------------
# SUPABASE CONFIGURATION
# --------------------------------------------------

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_ANON_KEY = os.environ["SUPABASE_ANON_KEY"]
SUPABASE_SERVICE_ROLE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]

db = create_client(
    SUPABASE_URL,
    SUPABASE_SERVICE_ROLE_KEY
)


# --------------------------------------------------
# FASTAPI
# --------------------------------------------------

app = FastAPI(
    title="TAZK API",
    version="1.1.0",
    description="Central API for TAZK Customer, Crew and Admin"
)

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


# --------------------------------------------------
# AUTHENTICATION SCHEME
# --------------------------------------------------

bearer_scheme = HTTPBearer(auto_error=False)


# --------------------------------------------------
# MODELS
# --------------------------------------------------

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


# --------------------------------------------------
# AUTHENTICATION
# --------------------------------------------------

def get_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme)
):

    if not credentials:
        raise HTTPException(
            status_code=401,
            detail="Missing access token"
        )

    token = credentials.credentials.strip()

    if not token:
        raise HTTPException(
            status_code=401,
            detail="Empty access token"
        )

    try:
        response = httpx.get(
            f"{SUPABASE_URL}/auth/v1/user",
            headers={
                "apikey": SUPABASE_ANON_KEY,
                "Authorization": f"Bearer {token}"
            },
            timeout=15.0
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=503,
            detail="Authentication service unavailable"
        )

    if response.status_code in (401, 403):
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired session"
        )

    if response.status_code != 200:
        raise HTTPException(
            status_code=503,
            detail="Could not validate authentication"
        )

    try:
        auth_user = response.json()
        user_id = auth_user.get("id")

        if not user_id:
            raise HTTPException(
                status_code=401,
                detail="Invalid user identity"
            )

    except HTTPException:
        raise

    except Exception:
        raise HTTPException(
            status_code=502,
            detail="Invalid authentication response"
        )

    try:
        profile = (
            db.table("profiles")
            .select("*")
            .eq("id", user_id)
            .maybe_single()
            .execute()
        )

        if not profile.data:
            raise HTTPException(
                status_code=403,
                detail="User profile not found"
            )

        return profile.data

    except HTTPException:
        raise

    except Exception as e:
        print(
            f"TAZK_PROFILE_ERROR: {type(e).__name__}: {repr(e)}",
            flush=True
        )

        raise HTTPException(
            status_code=500,
            detail="Could not load user profile"
        )


def require_role(user, roles):
    if user["role"] not in roles:
        raise HTTPException(
            status_code=403,
            detail="Insufficient permissions"
        )


# --------------------------------------------------
# GENERAL
# --------------------------------------------------

@app.get("/")
def root():
    return {
        "name": "TAZK API",
        "status": "online"
    }


@app.get("/health")
def health():
    return {
        "status": "healthy",
        "service": "tazk-api"
    }


@app.get("/me")
def me(user=Depends(get_user)):
    return user


# --------------------------------------------------
# SERVICES
# --------------------------------------------------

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


# --------------------------------------------------
# CUSTOMER REQUESTS
# --------------------------------------------------

@app.post("/requests", status_code=201)
def create_request(
    body: RequestCreate,
    user=Depends(get_user)
):

    require_role(user, ["customer"])

    if (body.latitude is None) != (body.longitude is None):
        raise HTTPException(
            status_code=400,
            detail="Latitude and longitude must be provided together"
        )

    try:
        service = (
            db.table("services")
            .select("id")
            .eq("id", body.service_id)
            .eq("active", True)
            .execute()
        )

        if not service.data:
            raise HTTPException(
                status_code=400,
                detail="Service is unavailable"
            )

        payload = body.model_dump(exclude_none=True)
        payload["customer_id"] = user["id"]

        result = (
            db.table("service_requests")
            .insert(payload)
            .execute()
        )

        if not result.data:
            raise HTTPException(
                status_code=500,
                detail="Request was not created"
            )

        return result.data[0]

    except HTTPException:
        raise

    except Exception as e:
        print(
            f"TAZK_CREATE_REQUEST_ERROR: {type(e).__name__}: {repr(e)}",
            flush=True
        )

        raise HTTPException(
            status_code=500,
            detail="Could not create service request"
        )


# --------------------------------------------------
# LIST REQUESTS
# --------------------------------------------------

@app.get("/requests")
def list_requests(user=Depends(get_user)):

    role = user["role"]

    # ADMIN: All requests
    if role == "admin":

        result = (
            db.table("service_requests")
            .select("*")
            .order("created_at", desc=True)
            .execute()
        )

        return result.data

    # CUSTOMER: Only own requests
    if role == "customer":

        result = (
            db.table("service_requests")
            .select("*")
            .eq("customer_id", user["id"])
            .order("created_at", desc=True)
            .execute()
        )

        return result.data

    # CREW: All available jobs + own assigned jobs
    if role == "crew":

        available = (
            db.table("service_requests")
            .select("*")
            .in_("status", ["pending", "confirmed"])
            .order("created_at", desc=False)
            .execute()
        )

        assignments = (
            db.table("job_assignments")
            .select("request_id")
            .eq("crew_user_id", user["id"])
            .execute()
        )

        assigned_ids = [
            item["request_id"]
            for item in (assignments.data or [])
        ]

        assigned_requests = []

        if assigned_ids:
            assigned_result = (
                db.table("service_requests")
                .select("*")
                .in_("id", assigned_ids)
                .order("created_at", desc=False)
                .execute()
            )

            assigned_requests = assigned_result.data or []

        # Combine without duplicates
        requests_by_id = {}

        for item in available.data or []:
            requests_by_id[item["id"]] = item

        for item in assigned_requests:
            requests_by_id[item["id"]] = item

        return sorted(
            requests_by_id.values(),
            key=lambda item: item.get("created_at") or ""
        )

    raise HTTPException(
        status_code=403,
        detail="Role not enabled"
    )


# --------------------------------------------------
# AUTOMATIC CREW CLAIM
# --------------------------------------------------

@app.post("/requests/{request_id}/claim")
def claim_request(
    request_id: str,
    user=Depends(get_user)
):

    require_role(user, ["crew"])

    try:
        result = db.rpc(
            "claim_service_request",
            {
                "p_request_id": request_id,
                "p_crew_user_id": user["id"]
            }
        ).execute()

        data = result.data

        if isinstance(data, dict) and not data.get("claimed"):
            raise HTTPException(
                status_code=409,
                detail="This job is no longer available"
            )

        return data

    except HTTPException:
        raise

    except Exception as e:
        print(
            f"TAZK_CLAIM_REQUEST_ERROR: {type(e).__name__}: {repr(e)}",
            flush=True
        )

        raise HTTPException(
            status_code=500,
            detail="Could not claim service request"
        )


# --------------------------------------------------
# ADMIN MANUAL ASSIGNMENT
# --------------------------------------------------

@app.post("/requests/{request_id}/assign")
def assign_request(
    request_id: str,
    body: AssignmentCreate,
    user=Depends(get_user)
):

    require_role(user, ["admin"])

    try:
        crew = (
            db.table("profiles")
            .select("id,role")
            .eq("id", body.crew_user_id)
            .single()
            .execute()
        )

        if crew.data["role"] != "crew":
            raise HTTPException(
                status_code=400,
                detail="User is not an active Crew member"
            )

        request = (
            db.table("service_requests")
            .select("id,status")
            .eq("id", request_id)
            .single()
            .execute()
        )

        if request.data["status"] not in ["pending", "confirmed"]:
            raise HTTPException(
                status_code=409,
                detail="Request cannot be assigned"
            )

        db.table("job_assignments").insert({
            "request_id": request_id,
            "crew_user_id": body.crew_user_id
        }).execute()

        db.table("service_requests").update({
            "status": "assigned"
        }).eq("id", request_id).execute()

        return {
            "status": "assigned",
            "request_id": request_id
        }

    except HTTPException:
        raise

    except Exception as e:
        print(
            f"TAZK_ASSIGN_ERROR: {type(e).__name__}: {repr(e)}",
            flush=True
        )

        raise HTTPException(
            status_code=409,
            detail="Request already assigned or assignment failed"
        )


# --------------------------------------------------
# UPDATE REQUEST STATUS
# --------------------------------------------------

@app.patch("/requests/{request_id}/status")
def update_request_status(
    request_id: str,
    body: StatusUpdate,
    user=Depends(get_user)
):

    allowed = [
        "en_route",
        "in_progress",
        "completed",
        "cancelled"
    ]

    if body.status not in allowed:
        raise HTTPException(
            status_code=400,
            detail="Invalid status"
        )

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
            raise HTTPException(
                status_code=403,
                detail="Request not assigned to you"
            )

    else:
        raise HTTPException(
            status_code=403,
            detail="Not authorized"
        )

    result = (
        db.table("service_requests")
        .update({"status": body.status})
        .eq("id", request_id)
        .execute()
    )

    if not result.data:
        raise HTTPException(
            status_code=404,
            detail="Request not found"
        )

    return result.data[0]
