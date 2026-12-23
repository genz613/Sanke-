"""Create the first administrator.  python -m server.create_admin admin@example.com "Full Name"
Forgotten administrator password:   python -m server.create_admin --reset admin@example.com

The password is read from the prompt (or AUTH_ADMIN_PASSWORD for automation); it is never
passed on the command line or stored anywhere except as an Argon2 hash.
"""

import getpass
import os
import sys

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from server import security
from server.models import User, prepare_schema, utcnow


def _engine(database_url, password):
    if len(password) < security.MIN_PASSWORD:
        raise ValueError(f"password must be at least {security.MIN_PASSWORD} characters")
    engine = create_engine(database_url)
    prepare_schema(engine)
    return engine


def reset_admin(database_url, email, password):
    """Set a new password for an existing administrator and end their sessions."""
    with Session(_engine(database_url, password)) as s:
        user = s.scalar(select(User).where(User.email == email.lower(), User.role == "admin"))
        if user is None:
            raise ValueError("no administrator with this e-mail")
        user.password_hash = security.hash_password(password)
        user.must_change_password = False
        user.token_version += 1
        s.commit()


def create_admin(database_url, email, full_name, password):
    engine = _engine(database_url, password)
    with Session(engine) as s:
        if s.scalar(select(User).where(User.email == email.lower())):
            raise ValueError("a user with this e-mail already exists")
        s.add(User(email=email.lower(), full_name=full_name, password_hash=security.hash_password(password),
                   role="admin", status="approved", approved_at=utcnow(), approved_by="create_admin"))
        s.commit()


def main(argv):
    if len(argv) != 3:
        print(__doc__)
        return 2
    password = os.environ.get("AUTH_ADMIN_PASSWORD") or getpass.getpass("Admin password: ")
    url = os.environ.get("DATABASE_URL", "sqlite:///./auth_dev.db")
    if argv[1] == "--reset":
        reset_admin(url, argv[2], password)
        print("Administrator password changed.")
        return 0
    create_admin(url, argv[1], argv[2], password)
    print("Administrator created.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
