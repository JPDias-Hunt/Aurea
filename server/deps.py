from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator

from fastapi import Depends, Path
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from . import security
from .db import ROLES, Membership, ReadSession, User, WriteSession
from .errors import ApiError

_bearer = HTTPBearer(auto_error=False)


def get_db() -> Iterator[Session]:
    """Read session. Closed (and rolled back) automatically."""
    with ReadSession() as s:
        yield s


def get_wdb() -> Iterator[Session]:
    """Write session (BEGIN IMMEDIATE). Routes must commit explicitly."""
    with WriteSession() as s:
        yield s


def current_user(creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
                 db: Session = Depends(get_db)) -> User:
    unauthorized = ApiError(401, "unauthorized", "Missing or invalid credentials.")
    if creds is None:
        raise unauthorized
    claims = security.decode_token(creds.credentials)
    if not claims:
        raise unauthorized
    user = db.get(User, claims["sub"])
    if user is None:
        raise unauthorized
    issued = datetime.fromtimestamp(claims["iat"], tz=timezone.utc).replace(tzinfo=None)
    if issued < user.tokens_valid_after.replace(microsecond=0):
        raise unauthorized
    return user


def current_user_w(creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
                   db: Session = Depends(get_wdb)) -> User:
    return current_user(creds, db)


@dataclass
class Ctx:
    db: Session
    user: User
    household_id: str
    role: str

    def require(self, minimum: str) -> None:
        if ROLES.index(self.role) < ROLES.index(minimum):
            raise ApiError(403, "forbidden", f"This action requires the '{minimum}' role or higher.")


def _ctx(db: Session, user: User, hid: str) -> Ctx:
    m = db.get(Membership, (hid, user.id))
    if m is None:  # 404, not 403: don't reveal that the household exists
        raise ApiError(404, "not_found", "Household not found.")
    return Ctx(db=db, user=user, household_id=hid, role=m.role)


def ctx_r(hid: str = Path(...), user: User = Depends(current_user),
          db: Session = Depends(get_db)) -> Ctx:
    return _ctx(db, user, hid)


def ctx_w(hid: str = Path(...), user: User = Depends(current_user_w),
          db: Session = Depends(get_wdb)) -> Ctx:
    return _ctx(db, user, hid)
