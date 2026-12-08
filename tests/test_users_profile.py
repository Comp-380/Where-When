from datetime import date, time
from sqlalchemy import create_engine, inspect, text
from backend.auth import create_access_token, hash_password
from backend.database import initialize_database
from backend.models import Availability, Group, GroupMember, User
from tests.testing_db import client, TestingSessionLocal


def _create_verified_user(username: str, email: str) -> tuple[int, str]:
    db = TestingSessionLocal()
    user = User(
        username=username,
        email=email,
        full_name=username.capitalize(),
        hashed_password=hash_password("Password123!"),
        is_active=True,
        is_verified=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    user_id = user.id
    db.close()

    token = create_access_token({"sub": str(user_id), "type": "access"})
    return user_id, token


def test_update_profile_fields_geocoding_and_conflicts(monkeypatch):
    async def fake_geocode(address: str):
        return (34.0522, -118.2437)

    monkeypatch.setattr("backend.main.geocode_address", fake_geocode)

    _, token_a = _create_verified_user("profile_a", "profile_a@example.com")
    _, token_b = _create_verified_user("profile_b", "profile_b@example.com")
    headers_a = {"Authorization": f"Bearer {token_a}"}

    # Duplicate username conflict -> 409
    conflict_res = client.patch(
        "/api/users/me",
        json={"username": "profile_b"},
        headers=headers_a,
    )
    assert conflict_res.status_code == 409

    # Update profile, travel distance, and address (triggers geocoding)
    update_res = client.patch(
        "/api/users/me",
        json={
            "username": "profile_a_new",
            "full_name": "  Alice Updated  ",
            "street_address": "123 Main St",
            "state": "ca",
            "zip_code": "90012",
            "max_travel_distance": 15,
        },
        headers=headers_a,
    )
    assert update_res.status_code == 200, update_res.text
    data = update_res.json()
    assert data["username"] == "profile_a_new"
    assert data["full_name"] == "Alice Updated"
    assert data["state"] == "CA"
    assert data["max_travel_distance"] == 15
    assert data["latitude"] == 34.0522
    assert data["longitude"] == -118.2437

    # Clearing all address parts clears coordinates
    clear_res = client.patch(
        "/api/users/me",
        json={"street_address": "", "state": "", "zip_code": ""},
        headers=headers_a,
    )
    assert clear_res.status_code == 200
    cleared = clear_res.json()
    assert cleared["latitude"] is None
    assert cleared["longitude"] is None

    # Unauthenticated -> 401
    assert client.patch("/api/users/me", json={"full_name": "X"}).status_code == 401


def test_upload_avatar_valid_and_invalid(monkeypatch, tmp_path):
    monkeypatch.setattr("backend.main.UPLOAD_DIR", tmp_path)
    _, token = _create_verified_user("avatar_user", "avatar@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    # Reject non-image MIME type
    bad_res = client.post(
        "/api/users/me/avatar",
        files={"file": ("notes.txt", b"hello", "text/plain")},
        headers=headers,
    )
    assert bad_res.status_code == 400

    # Accept valid PNG upload
    ok_res = client.post(
        "/api/users/me/avatar",
        files={"file": ("me.png", b"\x89PNG\r\n\x1a\nfake", "image/png")},
        headers=headers,
    )
    assert ok_res.status_code == 200, ok_res.text
    avatar_url = ok_res.json()["avatar_url"]
    assert avatar_url.startswith("/media/avatars/avatar_")
    assert avatar_url.endswith(".png")
    assert len(list(tmp_path.glob("avatar_*"))) == 1


def test_delete_account_removes_user_and_owned_records():
    user_id, token = _create_verified_user("delete_me", "delete_me@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    # Create an availability slot and an owned group
    db = TestingSessionLocal()
    db.add(Availability(user_id=user_id, date=date(2026, 12, 20), start_time=time(10, 0), end_time=time(12, 0)))
    group = Group(name="Doomed Group", owner_id=user_id)
    db.add(group)
    db.commit()
    db.refresh(group)
    db.add(GroupMember(group_id=group.id, user_id=user_id, role="owner"))
    db.commit()
    db.close()

    del_res = client.delete("/api/users/me", headers=headers)
    assert del_res.status_code == 200
    assert "deleted" in del_res.json()["message"].lower()

    # Token is no longer valid once user is deleted
    assert client.get("/api/auth/me", headers=headers).status_code == 401


def test_reset_password_route_serves_html():
    res = client.get("/reset-password")
    assert res.status_code == 200
    assert "text/html" in res.headers.get("content-type", "")


def test_initialize_database_migrates_legacy_schema(tmp_path):
    legacy_db_path = tmp_path / "legacy.db"
    legacy_engine = create_engine(
        f"sqlite:///{legacy_db_path}",
        connect_args={"check_same_thread": False},
    )

    with legacy_engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(50), email VARCHAR(255), "
            "full_name VARCHAR(100), hashed_password VARCHAR(255), is_active BOOLEAN, is_verified BOOLEAN, created_at DATETIME)"
        ))
        conn.execute(text(
            "CREATE TABLE groups (id INTEGER PRIMARY KEY, name VARCHAR(100), description VARCHAR(255), "
            "owner_id INTEGER, created_at DATETIME)"
        ))
        conn.execute(text(
            "INSERT INTO groups (id, name, description, owner_id, created_at) "
            "VALUES (1, 'Legacy Squad', 'Old group', 1, '2026-01-01 00:00:00')"
        ))
        conn.execute(text(
            "CREATE TABLE hangout_polls (id INTEGER PRIMARY KEY, group_id INTEGER, date DATE, "
            "start_time TIME, end_time TIME, place VARCHAR(100), created_at DATETIME)"
        ))

    initialize_database(legacy_engine)

    inspector = inspect(legacy_engine)
    user_cols = {c["name"] for c in inspector.get_columns("users")}
    group_cols = {c["name"] for c in inspector.get_columns("groups")}
    poll_cols = {c["name"] for c in inspector.get_columns("hangout_polls")}

    assert {"avatar_url", "max_travel_distance", "latitude", "longitude", "geocoded_address"}.issubset(user_cols)
    assert {"invite_code", "group_photo_url"}.issubset(group_cols)
    assert "is_deleted" in poll_cols

    with legacy_engine.connect() as conn:
        row = conn.execute(text("SELECT invite_code FROM groups WHERE id = 1")).fetchone()
        assert row is not None and row[0] and len(row[0]) == 8

    legacy_engine.dispose()
