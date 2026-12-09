"""Password hashing for the single dashboard user (scrypt, standard library only).

    python -m importresearch.hashpw      -> prompts for a password, prints the hash

Put the printed value into DASHBOARD_PASSWORD_HASH (.env locally, Secret Manager on GCP).
The format uses no '$' so docker compose does not try to expand it.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import os
import sys

N, R, P = 2**14, 8, 1


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P, dklen=32)
    return f"scrypt:{N}:{R}:{P}:{_b64(salt)}:{_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.strip().split(":")
        if scheme != "scrypt":
            return False
        test = hashlib.scrypt(password.encode(), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
                              dklen=len(_unb64(digest)))
        return hmac.compare_digest(test, _unb64(digest))
    except (ValueError, TypeError):
        return False


def main() -> None:
    pw = getpass.getpass("Dashboard password (min. 12 characters): ")
    if len(pw) < 12:
        sys.exit("Too short - use at least 12 characters.")
    if pw != getpass.getpass("Repeat: "):
        sys.exit("Passwords do not match.")
    print(hash_password(pw))


if __name__ == "__main__":
    main()
