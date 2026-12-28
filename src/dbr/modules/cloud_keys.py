"""Short-lived Open Cloud credentials. Never rotate or delete a supplied key."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import re
import secrets
import sys

import requests


class KeyFailure(RuntimeError):
    """Safe to display. Never include request bodies or credentials."""


def validate_key(session, secret, *, owner=None, deadline=None):
    """Return the account ID and read capability. Temporary keys are delete-only."""
    try:
        response = session.post(
            "https://apis.roblox.com/api-keys/v1/introspect",
            json={"apiKey": secret}, timeout=(10, 30), allow_redirects=False,
        )
        if response.status_code != 200:
            raise KeyFailure("API key introspection failed. Check the key and IP restrictions.")
        info = response.json()
        if info["enabled"] is not True or info["expired"] is not False:
            raise KeyFailure("API key is disabled or expired.")
        user = str(info["authorizedUserId"])
        if not re.fullmatch("[1-9][0-9]*", user):
            raise ValueError
        scopes = info["scopes"]
        if not isinstance(scopes, list):
            raise ValueError
        operations = set()
        for scope in scopes:
            if scope.get("name", scope.get("scopeType")) == "badge":
                if not isinstance(scope["operations"], list):
                    raise ValueError
                operations.update(scope["operations"])
        if "delete" not in operations:
            raise KeyFailure("The API key requires badge:delete.")
        if owner is not None:
            if int(user) != owner or len(scopes) != 1 or operations != {"delete"}:
                raise KeyFailure("Temporary key has unexpected owner or permissions.")
            expires = datetime.fromisoformat(info["expirationTimeUtc"])
            if not datetime.now(timezone.utc) < expires <= deadline:
                raise KeyFailure("Temporary key has an invalid expiry.")
        return int(user), "read" in operations
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
        raise KeyFailure("Could not verify API key metadata.") from None


@contextmanager
def temporary_key(cookie_session, key_session, user_id):
    """Create once. The dashboard management API is undocumented and may change."""
    name = "DBR-" + secrets.token_hex(10)
    deadline = (datetime.now(timezone.utc) + timedelta(hours=24)).replace(microsecond=0)
    cidrs = ["0.0.0.0/0"]
    props = {
        "name": name,
        "description": "Temporary badge deletion key for Dumb Badge(s) Remover. "
                       "If you can see this and you haven't been using DBR, *REVOKE* it ASAP!",
        "isEnabled": True,
        "expirationTime": deadline.isoformat().replace("+00:00", "Z"),
        "allowedCidrs": cidrs,
        "scopes": [{"scopeType": "badge", "targetParts": ["*"], "operations": ["delete"]}],
    }
    url = "https://apis.roblox.com/cloud-authentication/v1/apiKey"
    key_id = None
    print(f"Creating {name} for user {user_id}, IPv4 range {cidrs[0]}, up to 24 hours.")
    try:
        try:
            # Do not repeat a POST after an ambiguous failure.
            result = cookie_session.post(
                url, json={"cloudAuthUserConfiguredProperties": props},
                timeout=(10, 30), allow_redirects=False,
            )
            if result.status_code not in (200, 201):
                raise KeyFailure("Temporary key creation failed.")
            body = result.json()
            metadata = body["cloudAuthInfo"]
            candidate = str(metadata["id"])
            if type(metadata["id"]) not in (str, int) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", candidate):
                raise ValueError
            returned = metadata["cloudAuthUserConfiguredProperties"]
            if returned["name"] != name:
                raise ValueError
            key_id = candidate
            secret = body["apikeySecret"]
            if not isinstance(secret, str) or not secret.strip():
                raise ValueError
        except (requests.RequestException, ValueError, KeyError, TypeError):
            raise KeyFailure("Could not confirm temporary key creation.") from None

        validate_key(key_session, secret, owner=user_id, deadline=deadline)
        yield secret
    finally:
        # Only the ID returned for this creation is eligible for cleanup.
        removed = False
        if key_id:
            try:
                for _ in range(2):
                    response = cookie_session.delete(
                        f"{url}/{key_id}", timeout=(10, 30), allow_redirects=False,
                    )
                    token = response.headers.get("X-CSRF-Token")
                    if response.status_code == 403 and token:
                        cookie_session.headers["X-CSRF-Token"] = token
                        continue
                    removed = response.status_code in (200, 204)
                    break
            except requests.RequestException:
                pass
        if not removed:
            warning = (f"Check Creator Dashboard and delete {name} if present. "
                       "Automatic cleanup could not be confirmed.")
            if sys.exc_info()[0] is None:
                raise KeyFailure(warning)
            print(warning, file=sys.stderr)
