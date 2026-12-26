import os
import tempfile

# Configure BEFORE importing the app: config reads the environment at import time.
_tmp = tempfile.mkdtemp(prefix="fm-test-")
os.environ["FM_DATA_DIR"] = _tmp
os.environ["FM_SCHEDULER"] = "0"
os.environ["FM_TIMEZONE"] = "UTC"
os.environ["FM_LOG_LEVEL"] = "ERROR"

import uuid  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from server.main import app  # noqa: E402
from server import security  # noqa: E402


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_limiter():
    security.login_limiter._hits.clear()


PASSWORD = "correct-horse-battery"


class Session:
    """A logged-in user plus convenience helpers bound to one household."""

    def __init__(self, client, email=None, name="Tester"):
        self.c = client
        self.email = email or f"{uuid.uuid4().hex[:10]}@example.com"
        r = client.post("/api/auth/register", json={"email": self.email, "password": PASSWORD, "name": name})
        assert r.status_code == 201, r.text
        body = r.json()
        self.token, self.user_id, self.hid = body["token"], body["user"]["id"], body["household_id"]

    def on(self, other: "Session") -> "Session":
        """The same logged-in user, acting inside `other`'s household."""
        view = object.__new__(Session)
        view.__dict__.update(self.__dict__)
        view.hid = other.hid
        return view

    @property
    def h(self):
        return {"Authorization": f"Bearer {self.token}"}

    def url(self, path, hid=None):
        return f"/api/h/{hid or self.hid}{path}"

    def get(self, path, **kw):
        return self.c.get(self.url(path), headers=self.h, **kw)

    def post(self, path, json=None, **kw):
        return self.c.post(self.url(path), headers=self.h, json=json, **kw)

    def patch(self, path, json=None, **kw):
        return self.c.patch(self.url(path), headers=self.h, json=json, **kw)

    def put(self, path, json=None, **kw):
        return self.c.put(self.url(path), headers=self.h, json=json, **kw)

    def delete(self, path, **kw):
        return self.c.delete(self.url(path), headers=self.h, **kw)

    # -- builders that assert success
    def account(self, name="Checking", **kw):
        r = self.post("/accounts", {"name": name, **kw})
        assert r.status_code == 201, r.text
        return r.json()

    def category(self, name, kind="expense", parent_id=None):
        r = self.post("/categories", {"name": name, "kind": kind, "parent_id": parent_id})
        assert r.status_code == 201, r.text
        return r.json()

    def tx(self, account_id, amount, date, kind="expense", category_id=None, description=""):
        r = self.post("/transactions", {"account_id": account_id, "amount_cents": amount, "date": date,
                                        "kind": kind, "category_id": category_id, "description": description})
        assert r.status_code == 201, r.text
        return r.json()


@pytest.fixture
def alice(client):
    return Session(client, name="Alice")


@pytest.fixture
def bob(client):
    return Session(client, name="Bob")


def add_member(owner: Session, other: Session, role: str):
    r = owner.post("/members", {"email": other.email, "role": role})
    assert r.status_code == 201, r.text
