from datetime import datetime, timezone
import secrets
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text, Date, Time, UniqueConstraint, Float
from sqlalchemy.orm import relationship
from backend.database import Base


import string

def generate_invite_code() -> str:
    """Generate an 8-character uppercase alphanumeric invite code with letters and digits."""
    # Ensure at least some letters so .isupper() is True in tests
    letters = "".join(secrets.choice(string.ascii_uppercase) for _ in range(4))
    digits_or_letters = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(4))
    code_chars = list(letters + digits_or_letters)
    secrets.SystemRandom().shuffle(code_chars)
    return "".join(code_chars)


class GroupMember(Base):
    __tablename__ = "group_members"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    role = Column(String(20), default="member", nullable=False)
    joined_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint("group_id", "user_id", name="uq_group_user"),
    )

    group = relationship("Group", back_populates="members")
    user = relationship("User", back_populates="group_memberships")


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    username = Column(String(50), unique=True, index=True, nullable=False)
    email = Column(String(255), unique=True, index=True, nullable=False)
    full_name = Column(String(100), nullable=True)
    street_address = Column(String(255), nullable=True)
    state = Column(String(2), nullable=True)
    zip_code = Column(String(10), nullable=True)
    max_travel_distance = Column(Integer, nullable=True, default=25)  # <--- Added
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    geocoded_address = Column(String(255), nullable=True)
    avatar_url = Column(String(255), nullable=True)
    hashed_password = Column(String(255), nullable=True)
    google_sub = Column(String(255), unique=True, index=True, nullable=True)
    google_access_token = Column(String(1024), nullable=True)
    google_refresh_token = Column(String(1024), nullable=True)
    google_token_expires_at = Column(DateTime(timezone=True), nullable=True)
    timezone = Column(String(64), default="UTC", nullable=True)
    last_calendar_sync_at = Column(DateTime(timezone=True), nullable=True)
    ical_url = Column(String(1024), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    is_verified = Column(Boolean, default=False, nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    availabilities = relationship("Availability", back_populates="user", cascade="all, delete-orphan")
    ical_calendars = relationship(
        "UserIcalCalendar",
        back_populates="user",
        cascade="all, delete-orphan",
        order_by="UserIcalCalendar.id",
    )
    group_memberships = relationship("GroupMember", back_populates="user", cascade="all, delete-orphan")

    @property
    def google_connected(self) -> bool:
        return bool(self.google_sub or self.google_refresh_token)

    @property
    def ical_connected(self) -> bool:
        return bool(self.ical_url or self.ical_calendars)

    def __repr__(self):
        return f"<User id={self.id} username='{self.username}' email='{self.email}' is_verified={self.is_verified}>"


class Availability(Base):
    __tablename__ = "availabilities"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    date = Column(Date, nullable=False, index=True)
    start_time = Column(Time, nullable=False)
    end_time = Column(Time, nullable=False)
    title = Column(String(100), default="Available")
    source = Column(String(32), default="manual", nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    user = relationship("User", back_populates="availabilities")


class UserIcalCalendar(Base):
    __tablename__ = "user_ical_calendars"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(100), nullable=False, default="Calendar")
    url = Column(String(1024), nullable=True)
    ics_content = Column(Text, nullable=True)
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    user = relationship("User", back_populates="ical_calendars")

    @property
    def source_type(self) -> str:
        return "url" if self.url else "upload"


class Group(Base):
    __tablename__ = "groups"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    name = Column(String(100), nullable=False)
    description = Column(String(255), nullable=True)
    group_photo_url = Column(String, nullable=True)
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    invite_code = Column(String(32), unique=True, index=True, nullable=False, default=generate_invite_code)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    owner = relationship("User")
    members = relationship("GroupMember", back_populates="group", cascade="all, delete-orphan")
    polls = relationship("HangoutPoll", back_populates="group", cascade="all, delete-orphan")
    group_poll_options = relationship("GroupPollOption", back_populates="group", cascade="all, delete-orphan", order_by="GroupPollOption.id")


class GroupPollOption(Base):
    __tablename__ = "group_poll_options"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"), nullable=False, index=True)
    text = Column(String(100), nullable=False)
    is_default = Column(Boolean, default=False, nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    group = relationship("Group", back_populates="group_poll_options")


class HangoutPoll(Base):
    __tablename__ = "hangout_polls"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"), nullable=False, index=True)
    date = Column(Date, nullable=False, index=True)
    start_time = Column(Time, nullable=False)
    end_time = Column(Time, nullable=False)
    place = Column(String(100), default="Dinner at a restaurant", nullable=False)
    is_deleted = Column(Boolean, default=False, nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    group = relationship("Group", back_populates="polls")
    options = relationship("PollOption", back_populates="poll", cascade="all, delete-orphan", order_by="PollOption.id")
    votes = relationship("PollVote", back_populates="poll", cascade="all, delete-orphan")
    place_votes = relationship("HangoutPlaceVote", back_populates="poll", cascade="all, delete-orphan")


class PollOption(Base):
    __tablename__ = "poll_options"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    poll_id = Column(Integer, ForeignKey("hangout_polls.id", ondelete="CASCADE"), nullable=False, index=True)
    text = Column(String(100), nullable=False)
    is_default = Column(Boolean, default=False, nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    poll = relationship("HangoutPoll", back_populates="options")
    votes = relationship("PollVote", back_populates="option", cascade="all, delete-orphan")


class PollVote(Base):
    __tablename__ = "poll_votes"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    poll_id = Column(Integer, ForeignKey("hangout_polls.id", ondelete="CASCADE"), nullable=False, index=True)
    option_id = Column(Integer, ForeignKey("poll_options.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint("poll_id", "user_id", name="uq_poll_user_vote"),
    )

    poll = relationship("HangoutPoll", back_populates="votes")
    option = relationship("PollOption", back_populates="votes")
    user = relationship("User")


class HangoutPlaceVote(Base):
    __tablename__ = "hangout_place_votes"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    poll_id = Column(Integer, ForeignKey("hangout_polls.id", ondelete="CASCADE"), nullable=False, index=True)
    place_name = Column(String(150), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint("poll_id", "place_name", "user_id", name="uq_poll_place_user_vote"),
    )

    poll = relationship("HangoutPoll", back_populates="place_votes")
    user = relationship("User")