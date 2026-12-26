"""Server administration (run on the server): python -m server.manage <command>

  create-user EMAIL NAME     create a user even when FM_ALLOW_REGISTRATION=0 (prompts for password)
  process                    run scheduled transaction processing once and exit
  backup PATH                write a consistent copy of the database (safe while the server runs)
"""
import getpass
import sqlite3
import sys

from sqlalchemy import select

from . import config, db, security
from .db import Household, Membership, User, WriteSession
from .services.recurrence import process_due


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    db.init_db()
    cmd = argv[0]
    if cmd == "create-user" and len(argv) == 3:
        email, name = argv[1].strip().lower(), argv[2]
        pw = getpass.getpass("Password (10+ chars): ")
        if len(pw) < 10:
            print("error: password too short", file=sys.stderr)
            return 1
        with WriteSession() as s:
            if s.scalar(select(User.id).where(User.email == email)):
                print("error: that email already exists", file=sys.stderr)
                return 1
            u = User(email=email, name=name, pw_hash=security.hash_password(pw))
            s.add(u)
            s.flush()
            hh = Household(name=f"{name}'s household")
            s.add(hh)
            s.flush()
            s.add(Membership(household_id=hh.id, user_id=u.id, role="owner"))
            s.commit()
        print(f"created {email}")
        return 0
    if cmd == "process":
        print(process_due(config.today()))
        return 0
    if cmd == "backup" and len(argv) == 2:
        src = sqlite3.connect(config.DB_PATH)
        dst = sqlite3.connect(argv[1])
        with dst:
            src.backup(dst)  # online backup API: consistent even with concurrent writers
        print(f"backup written to {argv[1]}")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
