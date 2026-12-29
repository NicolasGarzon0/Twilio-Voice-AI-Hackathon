"""Deleting an account. Everything else about accounts happens between the page and Supabase."""

import base64
import json
import time
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import APIRouter, Header, HTTPException

from offline_commerce.agent import store
from offline_commerce.config import settings

router = APIRouter()

# How long ago the password may have been entered.
FRESH_SECONDS = 300


@router.post("/account/delete", status_code=204)
async def delete_account(authorization: str = Header("")) -> None:
    """Delete the signed in person. The page asks for the password again just before."""
    if settings.supabase_secret_key is None:
        raise HTTPException(503, "Accounts cannot be deleted right now. Try again later.")
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(401, "Sign in again to delete your account.")
    async with httpx.AsyncClient(base_url=f"{settings.supabase_url}/auth/v1", timeout=15) as auth:
        # Supabase checks the token, so its claims can be trusted after this.
        found = await auth.get(
            "/user",
            headers={
                "apikey": settings.supabase_publishable_key,
                "Authorization": f"Bearer {token}",
            },
        )
        if found.is_client_error:
            raise HTTPException(401, "Sign in again to delete your account.")
        found.raise_for_status()
        if not entered_password(token):
            raise HTTPException(403, "Enter your password again to delete your account.")
        user_id = found.json()["id"]
        if await has_open_call(user_id):
            raise HTTPException(
                409, "A call for you is still going. Delete your account once it has finished."
            )
        # The database erases the person's requests as part of this.
        deleted = await auth.delete(
            f"/admin/users/{user_id}",
            headers={"apikey": settings.supabase_secret_key.get_secret_value()},
        )
        deleted.raise_for_status()


def entered_password(token: str) -> bool:
    """Whether this token comes from typing the password just now, and not from Claude."""
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    return "client_id" not in claims and any(
        method["method"] == "password" and time.time() - method["timestamp"] < FRESH_SECONDS
        for method in claims.get("amr", [])
    )


async def has_open_call(user_id: str) -> bool:
    # Calls last minutes, so an older open one is a lost one and should not get in the way.
    recent = datetime.now(UTC) - timedelta(minutes=15)
    return bool(
        await store.request(
            "GET",
            "/contacts",
            params={
                "select": "id,requests!inner(user_id)",
                "requests.user_id": f"eq.{user_id}",
                "status": "neq.finished",
                "created_at": f"gt.{recent.isoformat()}",
                "limit": 1,
            },
        )
    )
