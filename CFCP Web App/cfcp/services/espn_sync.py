"""ESPN public API synchronization engine.

Fetches the FBS (groups=80) college football scoreboard, upserts games into the
database, processes auto-forfeits when games lock, and finalizes winners when
games go final. No wrapper libraries — plain httpx against the public endpoint.
"""
import logging
from datetime import datetime, timezone
from typing import Optional

import httpx
from sqlalchemy import and_
from sqlalchemy.orm import Session

from database import SessionLocal
from models import Game, Pick, Setting, User, utcnow

logger = logging.getLogger("cfcp.espn_sync")

SCOREBOARD_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard"
)


# --------------------------------------------------------------------------- #
# Settings helpers (current season/week tracking)
# --------------------------------------------------------------------------- #

def get_setting(db: Session, key: str) -> Optional[str]:
    row = db.get(Setting, key)
    return row.value if row else None


def set_setting(db: Session, key: str, value: str) -> None:
    row = db.get(Setting, key)
    if row:
        row.value = value
    else:
        db.add(Setting(key=key, value=value))


def get_current_week(db: Session) -> tuple[Optional[int], Optional[int]]:
    """Returns (season_year, week_number) or (None, None) if never synced."""
    year = get_setting(db, "season_year")
    week = get_setting(db, "current_week")
    if year is None or week is None:
        return None, None
    return int(year), int(week)


# --------------------------------------------------------------------------- #
# Fetching + parsing
# --------------------------------------------------------------------------- #

async def fetch_scoreboard(week: Optional[int] = None, year: Optional[int] = None) -> dict:
    """Fetch the FBS scoreboard. With no args ESPN returns the current week."""
    params: dict = {"groups": "80"}
    if week is not None:
        params["week"] = week
    if year is not None:
        params["year"] = year
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(SCOREBOARD_URL, params=params)
        resp.raise_for_status()
        return resp.json()


def _parse_iso_utc(value: str) -> datetime:
    """Parse ESPN's ISO 8601 date (e.g. 2026-09-05T23:30Z) to naive UTC."""
    value = value.replace("Z", "+00:00")
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def _parse_event(event: dict) -> Optional[dict]:
    """Extract one event into a flat dict of Game fields. Returns None if malformed."""
    try:
        competition = event["competitions"][0]
        competitors = competition["competitors"]
        home = next(c for c in competitors if c.get("homeAway") == "home")
        away = next(c for c in competitors if c.get("homeAway") == "away")

        def team_fields(comp: dict, prefix: str) -> dict:
            team = comp.get("team", {})
            return {
                f"{prefix}_team": team.get("displayName", "Unknown"),
                f"{prefix}_team_id": str(team.get("id", "")),
                f"{prefix}_logo": team.get("logo"),
                f"{prefix}_score": int(comp.get("score") or 0),
            }

        data = {
            "id": str(event["id"]),
            "kickoff_time": _parse_iso_utc(event["date"]),
            "status": event["status"]["type"]["name"],
        }
        data.update(team_fields(home, "home"))
        data.update(team_fields(away, "away"))
        return data
    except (KeyError, IndexError, StopIteration, ValueError) as exc:
        logger.warning("Skipping malformed event %s: %s", event.get("id"), exc)
        return None


# --------------------------------------------------------------------------- #
# Upsert + lifecycle processing
# --------------------------------------------------------------------------- #

def _upsert_games(db: Session, payload: dict) -> tuple[int, int]:
    """Insert/update games from a scoreboard payload. Returns (year, week)."""
    week_number = int(payload.get("week", {}).get("number", 0))
    season_year = int(payload.get("season", {}).get("year", 0))

    for event in payload.get("events", []):
        parsed = _parse_event(event)
        if parsed is None:
            continue

        game = db.get(Game, parsed["id"])
        newly_final = False
        if game is None:
            game = Game(
                id=parsed["id"],
                week_number=week_number,
                season_year=season_year,
            )
            db.add(game)

        previous_status = game.status if game.status else "STATUS_SCHEDULED"

        game.week_number = week_number
        game.season_year = season_year
        game.home_team = parsed["home_team"]
        game.away_team = parsed["away_team"]
        game.home_team_id = parsed["home_team_id"]
        game.away_team_id = parsed["away_team_id"]
        game.home_logo = parsed["home_logo"]
        game.away_logo = parsed["away_logo"]
        game.kickoff_time = parsed["kickoff_time"]
        game.status = parsed["status"]
        game.home_score = parsed["home_score"]
        game.away_score = parsed["away_score"]

        if parsed["status"] == "STATUS_FINAL" and previous_status != "STATUS_FINAL":
            newly_final = True

        # Determine the winner whenever the game is final and no winner is set
        # (also covers games that were already final on first sync).
        if game.status == "STATUS_FINAL" and game.winner_team_id is None:
            if game.home_score > game.away_score:
                game.winner_team_id = game.home_team_id
            elif game.away_score > game.home_score:
                game.winner_team_id = game.away_team_id
            # Ties stay null: nobody scores points, matching "picked the winner".
            if newly_final:
                logger.info(
                    "Game %s final: %s %s — %s %s",
                    game.id, game.away_team, game.away_score,
                    game.home_team, game.home_score,
                )

    set_setting(db, "season_year", str(season_year))
    set_setting(db, "current_week", str(week_number))
    return season_year, week_number


def process_forfeits(db: Session, season_year: int, week_number: int) -> int:
    """Burn the lowest available confidence point for every locked game a
    player failed to pick. Returns the number of forfeit picks created."""
    games = (
        db.query(Game)
        .filter(and_(Game.season_year == season_year, Game.week_number == week_number))
        .order_by(Game.kickoff_time.asc(), Game.id.asc())
        .all()
    )
    if not games:
        return 0

    n = len(games)
    locked_games = [g for g in games if g.is_locked]
    if not locked_games:
        return 0

    game_ids = [g.id for g in games]
    users = db.query(User).filter(User.is_active.is_(True)).all()

    created = 0
    for user in users:
        user_picks = (
            db.query(Pick)
            .filter(Pick.user_id == user.id, Pick.game_id.in_(game_ids))
            .all()
        )
        picked_game_ids = {p.game_id for p in user_picks}
        used_points = {p.confidence_points for p in user_picks}
        available = sorted(set(range(1, n + 1)) - used_points)

        # Earliest-kicking unpicked locked games burn the lowest points first.
        for game in locked_games:
            if game.id in picked_game_ids:
                continue
            if not available:
                logger.error(
                    "No available points left to forfeit for user %s week %s",
                    user.username, week_number,
                )
                break
            burned = available.pop(0)
            db.add(
                Pick(
                    user_id=user.id,
                    game_id=game.id,
                    predicted_winner_id=None,
                    confidence_points=burned,
                    is_auto_forfeit=True,
                )
            )
            created += 1
            logger.info(
                "Auto-forfeit: user=%s game=%s burned_point=%s",
                user.username, game.id, burned,
            )
    return created


# --------------------------------------------------------------------------- #
# Public entry points (called by the scheduler and the admin panel)
# --------------------------------------------------------------------------- #

async def sync_espn_data(week: Optional[int] = None, year: Optional[int] = None) -> dict:
    """Full sync cycle: fetch scoreboard, upsert games, process forfeits."""
    try:
        payload = await fetch_scoreboard(week=week, year=year)
    except httpx.HTTPError as exc:
        logger.error("ESPN fetch failed: %s", exc)
        return {"ok": False, "error": str(exc)}

    db = SessionLocal()
    try:
        season_year, week_number = _upsert_games(db, payload)
        forfeits = process_forfeits(db, season_year, week_number)
        db.commit()
        game_count = len(payload.get("events", []))
        logger.info(
            "Synced %s games (season %s, week %s), %s forfeits processed",
            game_count, season_year, week_number, forfeits,
        )
        return {
            "ok": True,
            "season_year": season_year,
            "week_number": week_number,
            "games": game_count,
            "forfeits": forfeits,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def run_lock_and_forfeit_check() -> None:
    """Lightweight local pass (no network): catches games whose kickoff time
    has passed between ESPN polls so picks lock and forfeits burn on time."""
    db = SessionLocal()
    try:
        year, week = get_current_week(db)
        if year is None:
            return
        created = process_forfeits(db, year, week)
        if created:
            db.commit()
        else:
            db.rollback()
    except Exception:
        db.rollback()
        logger.exception("Lock/forfeit check failed")
    finally:
        db.close()
