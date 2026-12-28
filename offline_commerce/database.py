"""Database access as the signed in user.

Requests carry the user's own token, so row level security applies and this
service never needs a privileged key.
"""

from typing import Any

import httpx
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token

from offline_commerce.config import settings


async def request(method: str, path: str, **kwargs: Any) -> Any:
    token = get_access_token()
    if token is None:
        raise ToolError("Sign in to use this tool.")
    headers = {
        "apikey": settings.supabase_publishable_key,
        "Authorization": f"Bearer {token.token}",
        "Prefer": "return=representation",
    }
    try:
        async with httpx.AsyncClient(
            base_url=f"{settings.supabase_url}/rest/v1", timeout=15
        ) as client:
            response = await client.request(method, path, headers=headers, **kwargs)
            response.raise_for_status()
    except httpx.HTTPError as error:
        raise ToolError("The business directory is unavailable. Try again shortly.") from error
    return response.json()


def user_id() -> str:
    token = get_access_token()
    if token is None:
        raise ToolError("Sign in to use this tool.")
    return token.claims["sub"]
