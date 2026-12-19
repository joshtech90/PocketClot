"""Optional server-side Whisper pools. Never put pool contents into user settings."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import deque
from pathlib import Path

from fastapi import HTTPException, Request


def split_keys(value: str) -> list[str]:
    return list(dict.fromkeys(filter(None, re.split(r"[,;\s]+", value))))


def load_policy() -> dict:
    filename = os.environ.get("VOICE_POOL_FILE")
    if not filename:
        return {}
    try:
        path = Path(filename)
        if path.stat().st_mode & 0o007:
            return {}
        data = json.loads(path.read_text())
        if (isinstance(data, dict) and isinstance(data.get("keys"), list)
                and isinstance(data.get("users"), list)
                and all(isinstance(uid, str) and uid for uid in data["users"])
                and isinstance(data.get("clients"), dict)
                and all(re.fullmatch("[0-9a-f]{64}", digest) and isinstance(label, str)
                        for digest, label in data["clients"].items())
                and all(isinstance(k, str) and re.fullmatch(r"gsk_[A-Za-z0-9_-]+", k)
                        for k in data["keys"])):
            return data
    except (OSError, ValueError):
        pass
    return {}


def user_keys(uid: str, personal: str) -> str:
    """Share with signed-in users when explicitly enabled, otherwise use the allowlist."""
    policy = load_policy()
    if uid and (policy.get("all_users") is True
                or (personal.strip() and uid in policy.get("users", []))):
        return " ".join(dict.fromkeys(split_keys(personal) + policy["keys"]))
    return personal.strip()


# State never contains a credential. Requests all run on the server event loop.
_rest: dict[bytes, float] = {}
_starts: dict[bytes, int] = {}


def candidates(value: str):
    keys = split_keys(value)
    if not keys:
        return
    group = hashlib.sha256("\0".join(keys).encode()).digest()
    if len(_starts) >= 1024:
        _starts.clear()
    i = _starts.get(group, 0)
    _starts[group] = (i + 1) % len(keys)
    for key in keys[i:] + keys[:i]:
        digest = hashlib.sha256(key.encode()).digest()
        if _rest.get(digest, 0) <= time.monotonic():
            yield key, digest


def pause(digest: bytes, retry_after: str) -> None:
    try:
        delay = float(retry_after)
    except ValueError:
        delay = 60
    now = time.monotonic()
    if len(_rest) >= 2048:
        for item, until in list(_rest.items()):
            if until <= now:
                del _rest[item]
    _rest[digest] = now + (delay if 0 < delay <= 86400 else 60)


_windows: dict[str, deque] = {}


async def authorize_audio(request: Request) -> list[str]:
    """Dedicated audio-only credentials, independent of chat and user login."""
    header = request.headers.get("authorization", "")
    if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{32,100}", header):
        raise HTTPException(401)
    policy = load_policy()
    digest = hashlib.sha256(header[7:].encode()).hexdigest()
    if digest not in policy.get("clients", {}) or not policy.get("keys"):
        raise HTTPException(401)
    length = request.headers.get("content-length", "")
    if not re.fullmatch(r"[0-9]{1,8}", length) or int(length) > 25 * 1024 * 1024:
        raise HTTPException(413)
    now = time.monotonic()
    window = _windows.setdefault(digest, deque())
    while window and window[0] <= now - 60:
        window.popleft()
    if len(window) >= 20:
        raise HTTPException(429)
    window.append(now)
    return policy["keys"]
