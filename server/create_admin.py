"""Create the first administrator.  python -m server.create_admin admin@example.com "Full Name"

The password is read from the prompt (or AUTH_ADMIN_PASSWORD for automation); it is never
passed on the command line or stored anywhere except as an Argon2 hash.
"""

import getpass
import os
import sys

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from server import security
from server.models import Base, User, utcnow


def create_admin(database_url, email, full_name, password):
    if len(password) < security.MIN_PASSWORD:
        raise ValueError(f"password must be at least {security.MIN_PASSWORD} characters")
    engine = create_engine(database_url)
    Base.metadata.create_all(engine)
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
    create_admin(os.environ.get("DATABASE_URL", "sqlite:///./auth_dev.db"), argv[1], argv[2], password)
    print("Administrator created.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
