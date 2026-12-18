import os
import re
from dataclasses import dataclass
from enum import StrEnum

import jwt

ISSUER = "adops"
AUDIENCE = "adops"


class Role(StrEnum):
    OPERATOR = "operator"
    OPTIMIZER = "optimizer"
    REVIEWER = "reviewer"
    LEGAL = "legal"
    ADVERTISER = "advertiser"


@dataclass(frozen=True)
class Principal:
    subject: str
    role: Role
    advertiser_id: str
    trace_id: str | None = None


def signing_key() -> str:
    secret = os.getenv("JWT_SECRET", "")
    if len(secret.encode()) < 32:
        raise RuntimeError("JWT_SECRET must contain at least 32 bytes")
    return secret


def authenticate(header: str) -> Principal:
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token or len(token) > 8192:
        raise jwt.InvalidTokenError("Invalid Bearer token")
    claims = jwt.decode(
        token, signing_key(), algorithms=["HS256"], issuer=ISSUER, audience=AUDIENCE,
        options={"require": ["exp", "iat", "sub", "role", "advertiser_id"]},
    )
    subject, tenant = claims["sub"], claims["advertiser_id"]
    if not isinstance(subject, str) or not 0 < len(subject) <= 64:
        raise jwt.InvalidTokenError("Invalid subject")
    if not isinstance(tenant, str) or not 0 < len(tenant) <= 64:
        raise jwt.InvalidTokenError("Invalid advertiser scope")
    try:
        role = Role(claims["role"])
    except ValueError as exc:
        raise jwt.InvalidTokenError("Invalid role") from exc
    trace_id = claims.get("trace_id")
    if trace_id is not None and (not isinstance(trace_id, str) or not re.fullmatch(r"[0-9a-f]{32}", trace_id)):
        raise jwt.InvalidTokenError("Invalid trace identifier")
    return Principal(subject, role, tenant, trace_id)
