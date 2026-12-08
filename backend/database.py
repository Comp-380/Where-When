import os
os.environ["DISABLE_SQLALCHEMY_CEXT"] = "1"
import secrets
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import declarative_base, sessionmaker

DATABASE_FILE = os.getenv("DATABASE_FILE", "users.db")
DATABASE_URL = f"sqlite:///{DATABASE_FILE}"

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False}
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def initialize_database(db_engine=engine):
    """Create tables and upgrade databases created before address/group invite/poll deletion support."""
    from backend import models  # Register models before creating tables
    Base.metadata.create_all(bind=db_engine)

    inspector = inspect(db_engine)
    tables = inspector.get_table_names()
    
    if "users" in tables:
        columns = {column["name"] for column in inspector.get_columns("users")}
        profile_columns = {
            "avatar_url": "VARCHAR(255)",
            "display_name": "VARCHAR(100)",
            "profile_picture": "VARCHAR(255)",
            "general_location": "VARCHAR(100)",
            "activity_interests": "VARCHAR(255)",
            "bio": "VARCHAR(500)",
            "street_address": "VARCHAR(255)",
            "state": "VARCHAR(2)",
            "zip_code": "VARCHAR(10)",
            "max_travel_distance": "INTEGER DEFAULT 25",  # <--- Added
            "latitude": "FLOAT",
            "longitude": "FLOAT",
            "geocoded_address": "VARCHAR(255)",
            "google_sub": "VARCHAR(255)",
            "google_access_token": "VARCHAR(1024)",
            "google_refresh_token": "VARCHAR(1024)",
            "google_token_expires_at": "DATETIME",
            "timezone": "VARCHAR(64) DEFAULT 'UTC'",
            "last_calendar_sync_at": "DATETIME",
            "ical_url": "VARCHAR(1024)",
        }
        with db_engine.begin() as connection:
            for col_name, col_type in profile_columns.items():
                if col_name not in columns:
                    connection.execute(text(f"ALTER TABLE users ADD COLUMN {col_name} {col_type}"))

    if "availabilities" in tables:
        avail_columns = {column["name"] for column in inspector.get_columns("availabilities")}
        if "source" not in avail_columns:
            with db_engine.begin() as connection:
                connection.execute(text("ALTER TABLE availabilities ADD COLUMN source VARCHAR(32) DEFAULT 'manual' NOT NULL"))

    if "groups" in tables:
        columns = {column["name"] for column in inspector.get_columns("groups")}
        if "invite_code" not in columns:
            with db_engine.begin() as connection:
                connection.execute(text("ALTER TABLE groups ADD COLUMN invite_code VARCHAR(32)"))
        if "group_photo_url" not in columns:
            with db_engine.begin() as connection:
                connection.execute(text("ALTER TABLE groups ADD COLUMN group_photo_url VARCHAR(255)"))

        SessionClass = sessionmaker(bind=db_engine)
        with SessionClass() as session:
            try:
                groups_without_code = session.query(models.Group).filter(
                    (models.Group.invite_code.is_(None)) | (models.Group.invite_code == "")
                ).all()
                for g in groups_without_code:
                    g.invite_code = models.generate_invite_code()
                session.commit()
            except Exception:
                session.rollback()

    if "hangout_polls" in tables:
        poll_columns = {column["name"] for column in inspector.get_columns("hangout_polls")}
        if "is_deleted" not in poll_columns:
            with db_engine.begin() as connection:
                connection.execute(text("ALTER TABLE hangout_polls ADD COLUMN is_deleted BOOLEAN DEFAULT 0"))

    if "users" in tables and "user_ical_calendars" in inspector.get_table_names():
        SessionClass = sessionmaker(bind=db_engine)
        with SessionClass() as session:
            try:
                legacy_users = session.query(models.User).filter(
                    models.User.ical_url.isnot(None),
                    models.User.ical_url != "",
                ).all()
                for legacy_user in legacy_users:
                    if not legacy_user.ical_calendars:
                        session.add(
                            models.UserIcalCalendar(
                                user_id=legacy_user.id,
                                name="Primary",
                                url=legacy_user.ical_url,
                                last_synced_at=legacy_user.last_calendar_sync_at,
                            )
                        )
                session.commit()
            except Exception:
                session.rollback()


def get_db():
    """Dependency that yields a database session and ensures it closes."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()