# College Football Confidence Picks (CFCP)

A self-hosted confidence-pool platform for college football leagues. FastAPI +
SQLAlchemy/SQLite backend, Jinja2 + Tailwind + Alpine.js frontend, APScheduler
background sync against the public ESPN FBS scoreboard API.

## Quick start

```bash
pip install -r requirements.txt
python main.py            # or: uvicorn main:app --host 0.0.0.0 --port 8000
```

Open http://localhost:8000. **The first account registered becomes the league
admin.** On boot the app immediately syncs the current ESPN week; the SQLite
database lives at `data/cfcp.db`.

## How it works

**Game mechanics** — Each week players pick a straight-up winner for every FBS
game on the slate and assign each game a unique confidence value 1..N. Games
lock at kickoff (server-enforced: changing a locked pick returns
`403 "Game has already kicked off."`). Miss a kickoff and the system burns your
lowest available confidence value as an auto-forfeit; that value can't be used
on remaining games. Correct picks on final games earn their confidence points.

**Background jobs** (APScheduler inside the FastAPI process, UTC):
- Sun–Wed: full ESPN sync every 6 hours (schedules, kickoff times, logos).
- Thu–Sat: sync every 5 minutes (live scores, final processing, winner calc).
- Every minute: a local, no-network pass that locks games whose kickoff has
  passed and creates auto-forfeit picks — so locks happen on time even
  between ESPN polls.

**ESPN endpoint** — `site.api.espn.com/.../college-football/scoreboard?groups=80`
(`groups=80` = FBS only). Fetched with plain `httpx`; no wrapper libraries.

**Auth** — bcrypt-hashed passwords, JWT in an HTTP-only `SameSite=Lax` cookie.
The signing secret persists in `data/.jwt_secret` (override with the
`CFCP_SECRET_KEY` env var in production).

## File map

| File | Purpose |
|---|---|
| `database.py` | Engine, session factory, `get_db` dependency |
| `models.py` | `User`, `Game`, `Pick`, `Setting` models + lock logic |
| `auth.py` | Password hashing, JWT cookie issuing/validation, role deps |
| `services/espn_sync.py` | Scoreboard fetch/parse, upserts, forfeits, winner calc |
| `main.py` | Routes, pick validation, standings, admin actions, scheduler |
| `templates/` | `base`, `login`, `register`, `dashboard`, `standings`, `admin` |
| `smoke_test.py` | End-to-end test of auth, locking, forfeits, scoring, admin |

## Admin panel (`/admin`)

Force an immediate ESPN sync, force-lock / force-open any game (overrides the
clock rule), override scores or mark a game final manually, and view the master
picks matrix — picks for games that haven't kicked off stay masked, even from
the admin.

## Testing

```bash
python smoke_test.py
```

Seeds a fake week, registers users, and asserts 26 behaviors: duplicate-point
rejection, out-of-range/invalid-team rejection, the 403 lock rule, lowest-point
auto-forfeit and burned-point enforcement, winner determination, standings
math, role-gated admin, lock overrides, and score overrides.

## Notes & extensions beyond the spec

- `Game` gained `home_team_id` / `away_team_id` (needed so `predicted_winner_id`
  and `winner_team_id` reference ESPN team IDs) and `lock_override` (backs the
  admin manual lock/unlock requirement).
- A tiny `Setting` table tracks the current season/week, populated
  automatically from ESPN's response (calling the scoreboard with no `week`
  param returns the current week).
- Tied final games leave `winner_team_id` null — nobody scores, since no one
  "picked the winner."
