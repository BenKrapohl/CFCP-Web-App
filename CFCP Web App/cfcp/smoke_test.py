"""End-to-end smoke test using FastAPI's TestClient with seeded fake games."""
import os
import sys
from datetime import timedelta

# Fresh DB each run
for f in ("data/cfcp.db",):
    if os.path.exists(f):
        os.remove(f)

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402
from database import SessionLocal  # noqa: E402
from models import Game, Pick, User, utcnow  # noqa: E402
from services import espn_sync  # noqa: E402

failures = []


def check(name, cond, extra=""):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name} {extra}")
    if not cond:
        failures.append(name)


client = TestClient(main.app, raise_server_exceptions=True)

# --- seed 4 fake games for "current week" -----------------------------------
db = SessionLocal()
now = utcnow()
games = []
for i in range(4):
    g = Game(
        id=f"40100{i}",
        week_number=7,
        season_year=2026,
        home_team=f"Home {i}", away_team=f"Away {i}",
        home_team_id=f"H{i}", away_team_id=f"A{i}",
        home_logo="", away_logo="",
        kickoff_time=now + timedelta(hours=6 + i),
        status="STATUS_SCHEDULED",
    )
    games.append(g)
    db.add(g)
espn_sync.set_setting(db, "season_year", "2026")
espn_sync.set_setting(db, "current_week", "7")
db.commit()

# --- register two users ------------------------------------------------------
r = client.post("/auth/register", data={"username": "alice", "password": "password123"}, follow_redirects=False)
check("register alice redirects", r.status_code == 302)
alice_cookies = r.cookies

r = client.post("/auth/register", data={"username": "bob", "password": "password123"}, follow_redirects=False)
bob_cookies = r.cookies

u = db.query(User).filter_by(username="alice").one()
check("first user is admin", u.role == "admin")
u2 = db.query(User).filter_by(username="bob").one()
check("second user is player", u2.role == "player")

r = client.post("/auth/register", data={"username": "alice", "password": "password123"})
check("duplicate username rejected", r.status_code == 400)

r = client.post("/auth/login", data={"username": "alice", "password": "wrong"}, follow_redirects=False)
check("bad password rejected", r.status_code == 401)

# --- dashboard renders -------------------------------------------------------
client.cookies = alice_cookies
r = client.get("/dashboard")
check("dashboard renders", r.status_code == 200 and "Week 7 Board" in r.text)

# --- picks validation --------------------------------------------------------
def submit(picks, cookies):
    client.cookies = cookies
    return client.post("/api/v1/picks", json={"picks": picks})

r = submit([
    {"game_id": "401000", "predicted_winner_id": "H0", "confidence_points": 4},
    {"game_id": "401001", "predicted_winner_id": "A1", "confidence_points": 4},
], alice_cookies)
check("duplicate confidence rejected", r.status_code == 400, r.json().get("detail", ""))

r = submit([{"game_id": "401000", "predicted_winner_id": "H0", "confidence_points": 9}], alice_cookies)
check("out-of-range points rejected", r.status_code == 400)

r = submit([{"game_id": "401000", "predicted_winner_id": "XX", "confidence_points": 1}], alice_cookies)
check("invalid team rejected", r.status_code == 400)

full_board = [
    {"game_id": "401000", "predicted_winner_id": "H0", "confidence_points": 4},
    {"game_id": "401001", "predicted_winner_id": "A1", "confidence_points": 3},
    {"game_id": "401002", "predicted_winner_id": "H2", "confidence_points": 2},
    {"game_id": "401003", "predicted_winner_id": "H3", "confidence_points": 1},
]
r = submit(full_board, alice_cookies)
check("valid full board saves", r.status_code == 200 and r.json()["saved"] == 4)

# --- lock rule ---------------------------------------------------------------
g0 = db.query(Game).get("401000")
g0.kickoff_time = now - timedelta(minutes=5)  # game 0 has kicked off
db.commit()

r = submit([{"game_id": "401000", "predicted_winner_id": "A0", "confidence_points": 4}], alice_cookies)
check("locked pick change returns 403", r.status_code == 403 and r.json()["detail"] == "Game has already kicked off.",
      r.json().get("detail", ""))

# unchanged locked pick passes through
r = submit(full_board, alice_cookies)
check("unchanged locked pick tolerated", r.status_code == 200)

# --- auto-forfeit: bob never picked game 0 -----------------------------------
espn_sync.run_lock_and_forfeit_check()
db.expire_all()
bob = db.query(User).filter_by(username="bob").one()
bob_picks = db.query(Pick).filter_by(user_id=bob.id).all()
check("bob forfeit created", len(bob_picks) == 1 and bob_picks[0].is_auto_forfeit)
check("bob forfeit burned lowest point (1)", bob_picks[0].confidence_points == 1)

# bob cannot reuse the burned point on remaining games
r = submit([{"game_id": "401001", "predicted_winner_id": "H1", "confidence_points": 1}], bob_cookies)
check("burned point rejected for bob", r.status_code == 400, r.json().get("detail", ""))
r = submit([
    {"game_id": "401001", "predicted_winner_id": "H1", "confidence_points": 4},
    {"game_id": "401002", "predicted_winner_id": "H2", "confidence_points": 3},
    {"game_id": "401003", "predicted_winner_id": "A3", "confidence_points": 2},
], bob_cookies)
check("bob remaining board saves", r.status_code == 200 and r.json()["saved"] == 3)

# --- finals + scoring --------------------------------------------------------
payload = {
    "week": {"number": 7}, "season": {"year": 2026},
    "events": [{
        "id": "401000", "date": (now - timedelta(minutes=5)).isoformat() + "Z",
        "status": {"type": {"name": "STATUS_FINAL"}},
        "competitions": [{"competitors": [
            {"homeAway": "home", "score": "31", "team": {"id": "H0", "displayName": "Home 0", "logo": ""}},
            {"homeAway": "away", "score": "17", "team": {"id": "A0", "displayName": "Away 0", "logo": ""}},
        ]}],
    }],
}
espn_sync._upsert_games(db, payload)
db.commit()
db.expire_all()
g0 = db.query(Game).get("401000")
check("winner determined on final", g0.winner_team_id == "H0")

r = client.get("/standings")
check("standings renders", r.status_code == 200)
data = main._season_standings(db, 2026)
alice_row = next(x for x in data["standings"] if x["username"] == "alice")
bob_row = next(x for x in data["standings"] if x["username"] == "bob")
check("alice scored 4 points", alice_row["total"] == 4, str(alice_row))
check("bob scored 0 (forfeit game)", bob_row["total"] == 0, str(bob_row))
check("alice ranked #1", alice_row["rank"] == 1)

# --- admin -------------------------------------------------------------------
client.cookies = bob_cookies
r = client.get("/admin")
check("player blocked from admin", r.status_code == 403)

client.cookies = alice_cookies
r = client.get("/admin")
check("admin panel renders", r.status_code == 200 and "Weekly Picks Matrix" in r.text)

r = client.post("/admin/game/401001/lock", data={"mode": "locked"})
check("admin force-lock works", r.status_code == 200 and r.json()["lock_override"] == "locked")
r = submit([{"game_id": "401001", "predicted_winner_id": "H1", "confidence_points": 3}], alice_cookies)
check("force-locked game rejects changes", r.status_code == 403)
client.cookies = alice_cookies
r = client.post("/admin/game/401001/lock", data={"mode": "auto"})
check("admin lock reset works", r.status_code == 200 and r.json()["lock_override"] is None)

r = client.post("/admin/game/401002/score", data={"home_score": 10, "away_score": 24, "make_final": "true"})
check("admin score override + final", r.status_code == 200 and r.json()["winner_team_id"] == "A2")

# --- unauthenticated API -----------------------------------------------------
client.cookies = None
r = client.post("/api/v1/picks", json={"picks": []})
check("unauthenticated picks API rejected", r.status_code == 401)

db.close()
print()
if failures:
    print(f"{len(failures)} FAILURES: {failures}")
    sys.exit(1)
print("ALL CHECKS PASSED")
