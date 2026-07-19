"""SQLAlchemy models for the College Football Confidence Picks league."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from database import Base


def _uuid() -> str:
    return str(uuid.uuid4())


def utcnow() -> datetime:
    """Naive UTC now — all datetimes in the DB are stored as naive UTC."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(Base):
    __tablename__ = "users"

    id = Column(String, primary_key=True, default=_uuid)
    username = Column(String, unique=True, index=True, nullable=False)
    email = Column(String, unique=True, index=True, nullable=True)
    hashed_password = Column(String, nullable=False)
    role = Column(String, nullable=False, default="player")  # 'admin' | 'player'
    is_active = Column(Boolean, nullable=False, default=True)

    picks = relationship("Pick", back_populates="user", cascade="all, delete-orphan")


class Game(Base):
    __tablename__ = "games"

    # ESPN Event ID is used directly as the primary key.
    id = Column(String, primary_key=True)
    week_number = Column(Integer, index=True, nullable=False)
    season_year = Column(Integer, index=True, nullable=False)

    home_team = Column(String, nullable=False)
    away_team = Column(String, nullable=False)
    home_team_id = Column(String, nullable=False)
    away_team_id = Column(String, nullable=False)
    home_logo = Column(String, nullable=True)
    away_logo = Column(String, nullable=True)

    kickoff_time = Column(DateTime, nullable=False)  # naive UTC
    status = Column(String, nullable=False, default="STATUS_SCHEDULED")
    home_score = Column(Integer, nullable=False, default=0)
    away_score = Column(Integer, nullable=False, default=0)
    winner_team_id = Column(String, nullable=True)  # null until final

    # Admin escape hatch: None = normal clock rule, 'locked' = force lock,
    # 'unlocked' = force open (e.g. ESPN posted a wrong kickoff time).
    lock_override = Column(String, nullable=True)

    picks = relationship("Pick", back_populates="game", cascade="all, delete-orphan")

    @property
    def is_locked(self) -> bool:
        if self.lock_override == "locked":
            return True
        if self.lock_override == "unlocked":
            return False
        if self.status in ("STATUS_IN_PROGRESS", "STATUS_FINAL"):
            return True
        return utcnow() >= self.kickoff_time

    @property
    def is_final(self) -> bool:
        return self.status == "STATUS_FINAL"


class Pick(Base):
    __tablename__ = "picks"
    __table_args__ = (
        UniqueConstraint("user_id", "game_id", name="uq_pick_user_game"),
    )

    id = Column(String, primary_key=True, default=_uuid)
    user_id = Column(String, ForeignKey("users.id"), index=True, nullable=False)
    game_id = Column(String, ForeignKey("games.id"), index=True, nullable=False)

    # Null when the pick is an auto-forfeit placeholder.
    predicted_winner_id = Column(String, nullable=True)
    confidence_points = Column(Integer, nullable=False)
    updated_at = Column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    is_auto_forfeit = Column(Boolean, nullable=False, default=False)

    user = relationship("User", back_populates="picks")
    game = relationship("Game", back_populates="picks")


class Setting(Base):
    """Tiny key/value store — tracks the current season year and week."""

    __tablename__ = "settings"

    key = Column(String, primary_key=True)
    value = Column(String, nullable=False)
