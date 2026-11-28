"""Load fictional demo companions so the site can be previewed.

Never run this against the live pilot database: these people don't exist.
Usage:  PILOT_DB_PATH=demo.sqlite3 python -m pilot.seed_demo
"""
import os
import sys

from . import db

DEMO = [
    ("Meera", "SAKHI", "Tamil, English", "Weekday evenings", "Carnatic music, cooking, Chennai life",
     "I spent ten years teaching and love a slow, easy conversation. Happy to just listen after a long day."),
    ("Anjali", "SAKHI", "Hindi, English", "Weekends, late evenings", "Books, travel stories, old Hindi films",
     "Moved cities twice for work, so I know what settling somewhere new feels like."),
    ("Ravi", "MITRA", "Telugu, Hindi, English", "Mornings, Sunday afternoons", "Cricket, farming, family life",
     "Retired bank officer. Patient listener, and I enjoy a good laugh."),
    ("Arjun", "MITRA", "Kannada, English", "Weekday nights", "Startups, fitness, cinema",
     "Calm, curious and easy to talk to. No judgement, whatever's on your mind."),
]


def main() -> None:
    if "demo" not in db.db_path() and "--force" not in sys.argv:
        sys.exit("Refusing to seed: set PILOT_DB_PATH to a demo database (name containing 'demo') or pass --force.")
    db.init_db()
    with db.connect() as conn:
        if conn.execute("SELECT COUNT(*) FROM companions").fetchone()[0]:
            print("Companions already present; nothing to do.")
            return
        for name, service, langs, avail, interests, bio in DEMO:
            conn.execute(
                """INSERT INTO companions (display_name, service, languages, bio, interests, availability,
                       rate_paise_min, payout_share_bps, kyc_verified, active, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 3500, 1, 1, ?)""",
                (name, service, langs, bio, interests, avail, int(os.environ.get("DEFAULT_RATE_PAISE_MIN", "1500")),
                 db.now_iso()),
            )
    print(f"Seeded {len(DEMO)} demo companions into {db.db_path()}")


if __name__ == "__main__":
    main()
