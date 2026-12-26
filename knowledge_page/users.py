"""Team logins. With no users, the instance is personal and has no login."""

import hashlib
import hmac
import os
import sqlite3


def digest(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)


UNKNOWN = {"salt": b"-" * 16, "password": b""}


def exist(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM user").fetchone() is not None


def save(db: sqlite3.Connection, name: str, password: str, spaces: list[str]) -> None:
    """Create a user, or replace the password and the spaces of an existing one."""
    salt = os.urandom(16)
    with db:
        db.execute("INSERT OR REPLACE INTO user VALUES (?, ?, ?)", (name, salt, digest(password, salt)))
        db.executemany("INSERT INTO member VALUES (?, ?)", [(name, space) for space in set(spaces)])


def remove(db: sqlite3.Connection, name: str) -> None:
    others = db.execute("SELECT 1 FROM user WHERE name != ?", (name,)).fetchone()
    if not others:
        raise ValueError("Removing the last user would open the instance to everyone")
    with db:
        if not db.execute("DELETE FROM user WHERE name = ?", (name,)).rowcount:
            raise ValueError(f"No user {name}")


def login(db: sqlite3.Connection, name: str, password: str) -> list[str] | None:
    """The spaces of the user, or None when the login is wrong."""
    # Unknown names cost the same time, so that they cannot be told apart.
    row = db.execute("SELECT * FROM user WHERE name = ?", (name,)).fetchone() or UNKNOWN
    if not hmac.compare_digest(digest(password, row["salt"]), row["password"]):
        return None
    return [
        member["space"]
        for member in db.execute("SELECT space FROM member WHERE user = ? ORDER BY space", (name,))
    ]
