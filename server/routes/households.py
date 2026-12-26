from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import ROLES, Household, Membership, User
from ..deps import Ctx, current_user_w, ctx_r, ctx_w, get_wdb
from ..errors import ApiError

router = APIRouter(prefix="/api", tags=["households"])


class HouseholdIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    currency: str = Field(default="USD", min_length=3, max_length=3)

    @field_validator("currency")
    @classmethod
    def _cur(cls, v):
        v = v.upper()
        if not v.isalpha():
            raise ValueError("currency must be a 3-letter code")
        return v


class MemberAdd(BaseModel):
    email: str = Field(max_length=254)
    role: str = "member"


class RoleChange(BaseModel):
    role: str


def _check_role(role: str) -> str:
    if role not in ROLES or role == "owner":
        raise ApiError(422, "invalid_role", "role must be viewer, member or admin.")
    return role


@router.post("/households", status_code=201)
def create_household(body: HouseholdIn, user: User = Depends(current_user_w), db: Session = Depends(get_wdb)):
    hh = Household(name=body.name.strip(), currency=body.currency)
    db.add(hh)
    db.flush()
    db.add(Membership(household_id=hh.id, user_id=user.id, role="owner"))
    db.commit()
    return {"id": hh.id, "name": hh.name, "currency": hh.currency, "role": "owner"}


@router.get("/h/{hid}")
def get_household(ctx: Ctx = Depends(ctx_r)):
    hh = ctx.db.get(Household, ctx.household_id)
    return {"id": hh.id, "name": hh.name, "currency": hh.currency, "role": ctx.role}


@router.patch("/h/{hid}")
def update_household(body: HouseholdIn, ctx: Ctx = Depends(ctx_w)):
    ctx.require("admin")
    hh = ctx.db.get(Household, ctx.household_id)
    hh.name, hh.currency = body.name.strip(), body.currency
    ctx.db.commit()
    return {"id": hh.id, "name": hh.name, "currency": hh.currency, "role": ctx.role}


@router.get("/h/{hid}/members")
def list_members(ctx: Ctx = Depends(ctx_r)):
    rows = ctx.db.execute(select(User, Membership.role).join(Membership, Membership.user_id == User.id)
                          .where(Membership.household_id == ctx.household_id).order_by(User.name)).all()
    return [{"user_id": u.id, "name": u.name, "email": u.email, "role": r} for u, r in rows]


@router.post("/h/{hid}/members", status_code=201)
def add_member(body: MemberAdd, ctx: Ctx = Depends(ctx_w)):
    ctx.require("admin")
    role = _check_role(body.role)
    user = ctx.db.scalar(select(User).where(User.email == body.email.strip().lower()))
    if user is None:
        raise ApiError(404, "user_not_found", "No registered user with that email. Ask them to register first.")
    if ctx.db.get(Membership, (ctx.household_id, user.id)):
        raise ApiError(409, "already_member", "That user is already a member.")
    ctx.db.add(Membership(household_id=ctx.household_id, user_id=user.id, role=role))
    ctx.db.commit()
    return {"user_id": user.id, "name": user.name, "email": user.email, "role": role}


def _target(ctx: Ctx, user_id: str) -> Membership:
    m = ctx.db.get(Membership, (ctx.household_id, user_id))
    if m is None:
        raise ApiError(404, "not_found", "Member not found.")
    if m.role == "owner":
        raise ApiError(409, "owner_protected", "The owner's membership cannot be changed.")
    if m.role == "admin" and ctx.role != "owner":
        raise ApiError(403, "forbidden", "Only the owner can change an admin.")
    return m


@router.patch("/h/{hid}/members/{user_id}")
def change_role(user_id: str, body: RoleChange, ctx: Ctx = Depends(ctx_w)):
    ctx.require("admin")
    m = _target(ctx, user_id)
    if _check_role(body.role) == "admin" and ctx.role != "owner":
        raise ApiError(403, "forbidden", "Only the owner can promote to admin.")
    m.role = body.role
    ctx.db.commit()
    return {"user_id": user_id, "role": m.role}


@router.delete("/h/{hid}/members/{user_id}", status_code=204)
def remove_member(user_id: str, ctx: Ctx = Depends(ctx_w)):
    if user_id != ctx.user.id:  # anyone may leave; removing others needs admin
        ctx.require("admin")
    m = ctx.db.get(Membership, (ctx.household_id, user_id))
    if m is None:
        raise ApiError(404, "not_found", "Member not found.")
    if m.role == "owner":
        raise ApiError(409, "owner_protected", "The owner cannot be removed.")
    if user_id != ctx.user.id:
        _target(ctx, user_id)
    ctx.db.delete(m)
    ctx.db.commit()
