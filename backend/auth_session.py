"""Verify a Supabase Auth access token at the pinned project auth service."""

import base64
import binascii
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import time
from uuid import UUID

from dotenv import dotenv_values
import httpx

from backend.database import DatabaseUnavailable
from backend.band_handshake import unique_object


class InvalidSession(Exception):
    """Missing, invalid or expired access token."""


def require_token_shape(token: str) -> None:
    if len(token) > 8192 or not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}", token):
        raise InvalidSession


@dataclass(frozen=True, slots=True)
class AuthConfig:
    project_ref: str
    url: str
    publishable_key: str = field(repr=False)

    def __post_init__(self) -> None:
        if (not re.fullmatch(r"[a-z0-9]{20}", self.project_ref)
            or self.url != f"https://{self.project_ref}.supabase.co"
            or not re.fullmatch(r"sb_publishable_[A-Za-z0-9_-]{1,256}", self.publishable_key)):
            raise DatabaseUnavailable

    @classmethod
    def load(cls) -> "AuthConfig":
        env_file = Path(__file__).resolve().parents[1] / ".env"
        values = {**dotenv_values(env_file, encoding="utf-8-sig", interpolate=False), **os.environ}
        return cls(
            values.get("SUPABASE_PROJECT_REF") or "", (values.get("SUPABASE_URL") or "").rstrip("/"),
            values.get("SUPABASE_PUBLISHABLE_KEY") or "",
        )


class SupabaseSessionVerifier:
    def __init__(self, config: AuthConfig, *, transport: httpx.AsyncBaseTransport | None = None):
        self._config = config
        self._transport = transport

    def _claims(self, token: str) -> tuple[UUID, int]:
        require_token_shape(token)
        payload = token.split(".")[1]
        try:
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)),
                                object_pairs_hook=unique_object)
            if not isinstance(claims, dict):
                raise ValueError
            subject = UUID(claims["sub"])
            expires_at = claims["exp"]
            audience = claims.get("aud")
            audience_ok = audience == "authenticated" or (
                isinstance(audience, list) and "authenticated" in audience
                and all(isinstance(item, str) for item in audience)
            )
            if (not subject.int or not audience_ok or claims.get("role") != "authenticated"
                or claims.get("iss") != self._config.url + "/auth/v1"
                or type(expires_at) is not int or expires_at <= time.time()
                or claims.get("is_anonymous") is True):
                raise ValueError
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError, binascii.Error):
            raise InvalidSession from None
        return subject, expires_at

    async def verify(self, token: str) -> dict:
        subject, expires_at = self._claims(token)
        try:
            async with httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False,
                                         transport=self._transport) as client:
                response = await client.get(self._config.url + "/auth/v1/user", headers={
                    "apikey": self._config.publishable_key, "Authorization": "Bearer " + token,
                })
        except httpx.HTTPError:
            raise DatabaseUnavailable from None
        if response.status_code in (400, 401, 403):
            raise InvalidSession
        if response.status_code != 200:
            raise DatabaseUnavailable
        try:
            user = response.json()
            if (not isinstance(user, dict) or UUID(user.get("id")) != subject
                or user.get("is_anonymous") is True or expires_at <= time.time()):
                raise InvalidSession
        except (AttributeError, TypeError, ValueError):
            raise InvalidSession from None
        # Only the authenticated Auth response supplies authorization metadata.
        return user
