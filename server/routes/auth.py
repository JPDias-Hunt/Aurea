import re

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import config, security
from ..db import Household, Membership, User, new_id, utcnow
from ..deps import current_user, current_user_w, get_db, get_wdb
from ..errors import ApiError

router = APIRouter(prefix="/api/auth", tags=["auth"])
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,189}\.[^@\s]{2,}$")


class Credentials(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(min_length=1, max_length=256)

    @field_validator("email")
    @classmethod
    def _email(cls, v):
        v = v.strip().lower()
        if not _EMAIL.match(v):
            raise ValueError("invalid email address")
        return v


class Register(Credentials):
    name: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=10, max_length=256)


class PasswordChange(BaseModel):
    current_password: str = Field(max_length=256)
    new_password: str = Field(min_length=10, max_length=256)


def _user_out(u: User) -> dict:
    return {"id": u.id, "email": u.email, "name": u.name}


@router.post("/register", status_code=201)
def register(body: Register, db: Session = Depends(get_wdb)):
    first_user = db.scalar(select(func.count()).select_from(User)) == 0
    if not (first_user or config.ALLOW_REGISTRATION):
        raise ApiError(403, "registration_closed", "Registration is closed on this server.")
    if db.scalar(select(User.id).where(User.email == body.email)):
        raise ApiError(409, "email_taken", "That email is already registered.")
    user = User(email=body.email, name=body.name.strip(), pw_hash=security.hash_password(body.password))
    db.add(user)
    db.flush()
    # Everyone starts with their own household so the app is usable immediately.
    hh = Household(name=f"{user.name}'s household")
    db.add(hh)
    db.flush()
    db.add(Membership(household_id=hh.id, user_id=user.id, role="owner"))
    db.commit()
    return {"token": security.make_token(user.id), "user": _user_out(user), "household_id": hh.id}


@router.post("/login")
def login(body: Credentials, request: Request, db: Session = Depends(get_db)):
    key = f"{request.client.host if request.client else '?'}|{body.email}"
    if security.login_limiter.blocked(key):
        raise ApiError(429, "too_many_attempts", "Too many failed attempts. Try again later.")
    user = db.scalar(select(User).where(User.email == body.email))
    if not security.verify_password(body.password, user.pw_hash if user else None) or user is None:
        security.login_limiter.fail(key)
        raise ApiError(401, "invalid_credentials", "Wrong email or password.")
    security.login_limiter.reset(key)
    return {"token": security.make_token(user.id), "user": _user_out(user)}


@router.get("/me")
def me(user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.execute(select(Household, Membership.role).join(
        Membership, Membership.household_id == Household.id).where(Membership.user_id == user.id)
        .order_by(Household.created_at)).all()
    return {**_user_out(user), "households": [
        {"id": h.id, "name": h.name, "currency": h.currency, "role": role} for h, role in rows]}


@router.post("/password", status_code=204)
def change_password(body: PasswordChange, user: User = Depends(current_user_w),
                    db: Session = Depends(get_wdb)):
    if not security.verify_password(body.current_password, user.pw_hash):
        raise ApiError(403, "invalid_credentials", "Current password is wrong.")
    user.pw_hash = security.hash_password(body.new_password)
    user.tokens_valid_after = utcnow()  # signs out every other device
    db.commit()


@router.post("/logout-all", status_code=204)
def logout_all(user: User = Depends(current_user_w), db: Session = Depends(get_wdb)):
    user.tokens_valid_after = utcnow()
    db.commit()
