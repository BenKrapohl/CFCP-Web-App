"""College Football Confidence Picks — FastAPI application entry point."""
import logging
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import List, Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

import models
from auth import (
    clear_auth_cookie,
    create_access_token,
    get_admin_user,
    get_current_user,
    get_optional_user,
    hash_password,
    set_auth_cookie,
    verify_password,
)
from database import Base, engine, get_db
from models import Game, Pick, User
from services import espn_sync

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger("cfcp")

Base.metadata.create_all(bind=engine)

scheduler = AsyncIOScheduler(timezone="UTC")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Mid-week (Sun–Wed): schedule/team info sync every 6 hours.
    scheduler.add_job(
        espn_sync.sync_espn_data,
        CronTrigger(day_of_week="sun,mon,tue,wed", hour="*/6", minute=0),
        id="midweek_sync",
        replace_existing=True,
    )
    # Game days (Thu–Sat): live-score sync every 5 minutes.
    scheduler.add_job(
        espn_sync.sync_espn_data,
        CronTrigger(day_of_week="thu,fri,sat", minute="*/5"),
        id="gameday_sync",
        replace_existing=True,
    )
    # Every minute, no network: lock passed kickoffs and burn forfeit points
    # even between ESPN polls.
    scheduler.add_job(
        espn_sync.run_lock_and_forfeit_check,
        CronTrigger(minute="*"),
        id="lock_forfeit_check",
        replace_existing=True,
    )
    scheduler.start()
    # Prime the database on boot so a fresh install has the current week.
    try:
        await espn_sync.sync_espn_data()
    except Exception:
        logger.exception("Initial ESPN sync failed; scheduler will retry")
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(title="College Football Confidence Picks", lifespan=lifespan)
templates = Jinja2Templates(directory="templates")


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #

def _week_games(db: Session, year: int, week: int) -> List[Game]:
    return (
        db.query(Game)
        .filter(Game.season_year == year, Game.week_number == week)
        .order_by(Game.kickoff_time.asc(), Game.id.asc())
        .all()
    )


def _game_dict(game: Game) -> dict:
    return {
        "id": game.id,
        "week_number": game.week_number,
        "home_team": game.home_team,
        "away_team": game.away_team,
        "home_team_id": game.home_team_id,
        "away_team_id": game.away_team_id,
        "home_logo": game.home_logo,
        "away_logo": game.away_logo,
        "kickoff_time": game.kickoff_time.isoformat() + "Z",
        "status": game.status,
        "home_score": game.home_score,
        "away_score": game.away_score,
        "winner_team_id": game.winner_team_id,
        "locked": game.is_locked,
        "final": game.is_final,
    }


def _season_standings(db: Session, year: int) -> dict:
    """Compute per-week and season point totals for every active user."""
    users = db.query(User).filter(User.is_active.is_(True)).order_by(User.username).all()
    rows = (
        db.query(Pick, Game)
        .join(Game, Pick.game_id == Game.id)
        .filter(Game.season_year == year)
        .all()
    )
    weeks = sorted({g.week_number for _, g in rows}) if rows else []
    weekly = defaultdict(lambda: defaultdict(int))  # weekly[user_id][week] = pts
    totals = defaultdict(int)

    for pick, game in rows:
        if (
            game.status == "STATUS_FINAL"
            and not pick.is_auto_forfeit
            and pick.predicted_winner_id is not None
            and game.winner_team_id is not None
            and pick.predicted_winner_id == game.winner_team_id
        ):
            weekly[pick.user_id][game.week_number] += pick.confidence_points
            totals[pick.user_id] += pick.confidence_points

    standings = [
        {
            "user_id": u.id,
            "username": u.username,
            "weekly": {w: weekly[u.id].get(w, 0) for w in weeks},
            "total": totals[u.id],
        }
        for u in users
    ]
    standings.sort(key=lambda r: (-r["total"], r["username"].lower()))
    for i, row in enumerate(standings, start=1):
        row["rank"] = i
    return {"weeks": weeks, "standings": standings}


# --------------------------------------------------------------------------- #
# Auth pages + endpoints
# --------------------------------------------------------------------------- #

@app.get("/", response_class=HTMLResponse)
def root(user: Optional[User] = Depends(get_optional_user)):
    return RedirectResponse("/dashboard" if user else "/login", status_code=302)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, user: Optional[User] = Depends(get_optional_user)):
    if user:
        return RedirectResponse("/dashboard", status_code=302)
    return templates.TemplateResponse(request, "login.html", {"user": None, "error": None})


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request, user: Optional[User] = Depends(get_optional_user)):
    if user:
        return RedirectResponse("/dashboard", status_code=302)
    return templates.TemplateResponse(request, "register.html", {"user": None, "error": None})


@app.post("/auth/register", response_class=HTMLResponse)
def register(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    email: str = Form(""),
    db: Session = Depends(get_db),
):
    username = username.strip()
    error = None
    if len(username) < 3:
        error = "Username must be at least 3 characters."
    elif len(password) < 8:
        error = "Password must be at least 8 characters."
    elif db.query(User).filter(func.lower(User.username) == username.lower()).first():
        error = "That username is taken."
    if error:
        return templates.TemplateResponse(
            request, "register.html", {"user": None, "error": error}, status_code=400
        )

    # First account in a fresh database becomes the league admin.
    is_first = db.query(func.count(User.id)).scalar() == 0
    user = User(
        username=username,
        email=email.strip() or None,
        hashed_password=hash_password(password),
        role="admin" if is_first else "player",
    )
    db.add(user)
    db.commit()

    response = RedirectResponse("/dashboard", status_code=302)
    set_auth_cookie(response, create_access_token(user))
    return response


@app.post("/auth/login", response_class=HTMLResponse)
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(func.lower(User.username) == username.strip().lower()).first()
    if not user or not verify_password(password, user.hashed_password) or not user.is_active:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"user": None, "error": "Invalid username or password."},
            status_code=401,
        )
    response = RedirectResponse("/dashboard", status_code=302)
    set_auth_cookie(response, create_access_token(user))
    return response


@app.get("/logout")
def logout():
    response = RedirectResponse("/login", status_code=302)
    clear_auth_cookie(response)
    return response


# --------------------------------------------------------------------------- #
# Player dashboard + picks API
# --------------------------------------------------------------------------- #

@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    if user is None:
        return RedirectResponse("/login", status_code=302)

    year, week = espn_sync.get_current_week(db)
    games = _week_games(db, year, week) if year is not None else []
    game_ids = [g.id for g in games]

    picks = (
        db.query(Pick).filter(Pick.user_id == user.id, Pick.game_id.in_(game_ids)).all()
        if game_ids
        else []
    )
    my_picks = {
        p.game_id: {
            "predicted_winner_id": p.predicted_winner_id,
            "confidence_points": p.confidence_points,
            "is_auto_forfeit": p.is_auto_forfeit,
        }
        for p in picks
    }
    burned = sorted(p.confidence_points for p in picks if p.is_auto_forfeit)

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "user": user,
            "season_year": year,
            "week_number": week,
            "n_games": len(games),
            "games_json": [_game_dict(g) for g in games],
            "my_picks_json": my_picks,
            "burned_json": burned,
        },
    )


class PickIn(BaseModel):
    game_id: str
    predicted_winner_id: str
    confidence_points: int = Field(ge=1)


class PicksSubmission(BaseModel):
    picks: List[PickIn]


@app.post("/api/v1/picks")
def submit_picks(
    submission: PicksSubmission,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    year, week = espn_sync.get_current_week(db)
    if year is None:
        raise HTTPException(status_code=409, detail="No active week is loaded yet.")

    games = _week_games(db, year, week)
    games_by_id = {g.id: g for g in games}
    n = len(games)

    existing = (
        db.query(Pick)
        .filter(Pick.user_id == user.id, Pick.game_id.in_(list(games_by_id)))
        .all()
    )
    existing_by_game = {p.game_id: p for p in existing}
    forfeited_points = {p.confidence_points for p in existing if p.is_auto_forfeit}

    # ---- Validate every submitted pick ---------------------------------- #
    seen_games = set()
    for item in submission.picks:
        game = games_by_id.get(item.game_id)
        if game is None:
            raise HTTPException(status_code=400, detail=f"Unknown game {item.game_id} for this week.")
        if item.game_id in seen_games:
            raise HTTPException(status_code=400, detail="Duplicate game in submission.")
        seen_games.add(item.game_id)

        if item.predicted_winner_id not in (game.home_team_id, game.away_team_id):
            raise HTTPException(status_code=400, detail=f"Invalid team for game {game.id}.")
        if not (1 <= item.confidence_points <= n):
            raise HTTPException(
                status_code=400, detail=f"Confidence points must be between 1 and {n}."
            )
        if item.confidence_points in forfeited_points:
            raise HTTPException(
                status_code=400,
                detail=f"Point value {item.confidence_points} was forfeited and cannot be used.",
            )

        prior = existing_by_game.get(item.game_id)
        changed = (
            prior is None
            or prior.predicted_winner_id != item.predicted_winner_id
            or prior.confidence_points != item.confidence_points
        )
        if game.is_locked and changed:
            raise HTTPException(status_code=403, detail="Game has already kicked off.")

    # ---- Enforce week-wide confidence uniqueness ------------------------- #
    final_points: dict[str, int] = {}
    for p in existing:
        if p.game_id in games_by_id and (p.game.is_locked or p.is_auto_forfeit):
            final_points[p.game_id] = p.confidence_points
    for item in submission.picks:
        game = games_by_id[item.game_id]
        if not game.is_locked:
            final_points[item.game_id] = item.confidence_points
    values = list(final_points.values())
    if len(values) != len(set(values)):
        raise HTTPException(
            status_code=400,
            detail="Each confidence value from 1 to N may be used exactly once.",
        )

    # ---- Persist --------------------------------------------------------- #
    saved = 0
    for item in submission.picks:
        game = games_by_id[item.game_id]
        if game.is_locked:
            continue  # unchanged locked picks pass through untouched
        prior = existing_by_game.get(item.game_id)
        if prior:
            prior.predicted_winner_id = item.predicted_winner_id
            prior.confidence_points = item.confidence_points
            prior.is_auto_forfeit = False
        else:
            db.add(
                Pick(
                    user_id=user.id,
                    game_id=item.game_id,
                    predicted_winner_id=item.predicted_winner_id,
                    confidence_points=item.confidence_points,
                )
            )
        saved += 1
    db.commit()
    return {"ok": True, "saved": saved}


# --------------------------------------------------------------------------- #
# Standings
# --------------------------------------------------------------------------- #

@app.get("/standings", response_class=HTMLResponse)
def standings(
    request: Request,
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_optional_user),
):
    year, week = espn_sync.get_current_week(db)
    data = _season_standings(db, year) if year is not None else {"weeks": [], "standings": []}
    return templates.TemplateResponse(
        request,
        "standings.html",
        {
            "user": user,
            "season_year": year,
            "current_week": week,
            "weeks": data["weeks"],
            "standings_json": data["standings"],
        },
    )


# --------------------------------------------------------------------------- #
# Admin control panel
# --------------------------------------------------------------------------- #

@app.get("/admin", response_class=HTMLResponse)
def admin_panel(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    year, week = espn_sync.get_current_week(db)
    games = _week_games(db, year, week) if year is not None else []
    users = db.query(User).filter(User.is_active.is_(True)).order_by(User.username).all()

    game_ids = [g.id for g in games]
    picks = db.query(Pick).filter(Pick.game_id.in_(game_ids)).all() if game_ids else []
    picks_map = defaultdict(dict)  # picks_map[user_id][game_id]
    for p in picks:
        picks_map[p.user_id][p.game_id] = {
            "predicted_winner_id": p.predicted_winner_id,
            "confidence_points": p.confidence_points,
            "is_auto_forfeit": p.is_auto_forfeit,
        }

    return templates.TemplateResponse(
        request,
        "admin.html",
        {
            "user": admin,
            "season_year": year,
            "week_number": week,
            "games": games,
            "games_json": [dict(_game_dict(g), lock_override=g.lock_override) for g in games],
            "users_json": [{"id": u.id, "username": u.username} for u in users],
            "picks_json": {uid: gm for uid, gm in picks_map.items()},
        },
    )


@app.post("/admin/sync")
async def admin_force_sync(admin: User = Depends(get_admin_user)):
    result = await espn_sync.sync_espn_data()
    status_code = 200 if result.get("ok") else 502
    return JSONResponse(result, status_code=status_code)


@app.post("/admin/game/{game_id}/lock")
def admin_lock(
    game_id: str,
    mode: str = Form(...),  # 'locked' | 'unlocked' | 'auto'
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    game = db.get(Game, game_id)
    if game is None:
        raise HTTPException(status_code=404, detail="Game not found")
    if mode not in ("locked", "unlocked", "auto"):
        raise HTTPException(status_code=400, detail="mode must be locked, unlocked, or auto")
    game.lock_override = None if mode == "auto" else mode
    db.commit()
    return {"ok": True, "game_id": game_id, "lock_override": game.lock_override}


@app.post("/admin/game/{game_id}/score")
def admin_override_score(
    game_id: str,
    home_score: int = Form(...),
    away_score: int = Form(...),
    make_final: bool = Form(False),
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    game = db.get(Game, game_id)
    if game is None:
        raise HTTPException(status_code=404, detail="Game not found")
    game.home_score = home_score
    game.away_score = away_score
    if make_final:
        game.status = "STATUS_FINAL"
    if game.status == "STATUS_FINAL":
        if home_score > away_score:
            game.winner_team_id = game.home_team_id
        elif away_score > home_score:
            game.winner_team_id = game.away_team_id
        else:
            game.winner_team_id = None
    db.commit()
    return {"ok": True, "game_id": game_id, "winner_team_id": game.winner_team_id}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)
