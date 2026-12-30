"""One-time: hash any leftover plaintext Teachers.password values in place.

A stored value is treated as plaintext when it is not already a Werkzeug hash.
Already-hashed rows are left alone, so the script is safe to re-run.

    PYTHONPATH=. ./venv/bin/python scripts/hash_teacher_passwords.py
"""
from sqlalchemy import text

import db


def main():
    hashed = 0
    skipped = 0
    with db.engine.begin() as conn:
        rows = conn.execute(
            text("SELECT teacherid, password FROM Teachers")
        ).mappings().all()
        for row in rows:
            stored = row["password"]
            if db.password_is_hashed(stored):
                skipped += 1
                continue
            conn.execute(
                text(
                    "UPDATE Teachers SET password = :password WHERE teacherid = :teacher_id"
                ),
                {
                    "teacher_id": row["teacherid"],
                    "password": db.hash_password(stored),
                },
            )
            hashed += 1
    print(f"Hashed {hashed} plaintext passwords; {skipped} already hashed.")


if __name__ == "__main__":
    main()
