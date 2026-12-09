import time
import uuid
from base64 import b64decode, b64encode
from datetime import datetime, timedelta
from functools import cache
from hashlib import sha256
from math import ceil

import jwt

from config import JWT_ACCESS_TOKEN_EXPIRE_MINUTES


@cache
def get_secret_key():
    from app.db import GetDB, get_jwt_secret_key

    with GetDB() as db:
        return get_jwt_secret_key(db)


def get_subscription_secret_keys() -> list[str]:
    from app.services.panel_settings import get_cached_legacy_subscription_secret_keys

    primary_key = get_secret_key()
    keys = [primary_key]
    for key in get_cached_legacy_subscription_secret_keys():
        if key and key not in keys:
            keys.append(key)
    return keys


def create_admin_token(username: str, is_sudo=False) -> str:
    data = {"sub": username, "access": "sudo" if is_sudo else "admin", "iat": datetime.utcnow()}
    if JWT_ACCESS_TOKEN_EXPIRE_MINUTES > 0:
        expire = datetime.utcnow() + timedelta(minutes=JWT_ACCESS_TOKEN_EXPIRE_MINUTES)
        data["exp"] = expire
    encoded_jwt = jwt.encode(data, get_secret_key(), algorithm="HS256")
    return encoded_jwt


def get_admin_payload(token: str) -> dict | None:
    try:
        payload = jwt.decode(token, get_secret_key(), algorithms=["HS256"])
        username: str | None = payload.get("sub")
        access: str | None = payload.get("access")
        if not username or access not in ("admin", "sudo"):
            return
        try:
            created_at = datetime.utcfromtimestamp(payload["iat"])
        except KeyError:
            created_at = None

        return {"username": username, "is_sudo": access == "sudo", "created_at": created_at}
    except jwt.exceptions.PyJWTError:
        return


def create_subscription_token(username: str) -> str:
    # The stored token is also the current subscription-link generation.
    # Timestamp-only tokens collide on repeated revocations in one second.
    # Keep the timestamp as the second field for backwards-compatible parsing
    # and add an opaque per-issue nonce.
    data = username + "," + str(ceil(time.time())) + "," + uuid.uuid4().hex
    data_b64_str = b64encode(data.encode("utf-8"), altchars=b"-_").decode("utf-8").rstrip("=")
    data_b64_sign = b64encode(
        sha256((data_b64_str + get_secret_key()).encode("utf-8")).digest(), altchars=b"-_"
    ).decode("utf-8")[:10]
    data_final = data_b64_str + data_b64_sign
    return data_final


def get_subscription_payload(token: str) -> dict | None:
    if len(token) < 15:
        return

    if token.startswith("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."):
        for secret_key in get_subscription_secret_keys():
            try:
                payload = jwt.decode(token, secret_key, algorithms=["HS256"])
            except jwt.exceptions.PyJWTError:
                continue
            if payload.get("access") == "subscription":
                return {"username": payload["sub"], "created_at": datetime.utcfromtimestamp(payload["iat"])}
        return

    u_token = token[:-10]
    u_signature = token[-10:]
    try:
        u_token_dec = b64decode(
            (u_token.encode("utf-8") + b"=" * (-len(u_token.encode("utf-8")) % 4)), altchars=b"-_", validate=True
        )
        u_token_dec_str = u_token_dec.decode("utf-8")
    except Exception:
        return

    for secret_key in get_subscription_secret_keys():
        u_token_resign = b64encode(
            sha256((u_token + secret_key).encode("utf-8")).digest(),
            altchars=b"-_",
        ).decode("utf-8")[:10]
        if u_signature == u_token_resign:
            u_username = u_token_dec_str.split(",")[0]
            u_created_at = int(u_token_dec_str.split(",")[1])
            return {"username": u_username, "created_at": datetime.utcfromtimestamp(u_created_at)}

    return
