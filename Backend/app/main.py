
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
