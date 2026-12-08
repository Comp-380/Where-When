import os
os.environ["DISABLE_SQLALCHEMY_CEXT"] = "1"
from dotenv import load_dotenv

load_dotenv()
import re
import secrets
import shutil
import uuid
from contextlib import asynccontextmanager
from datetime import date, time, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlencode

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.auth import (
    create_access_token,
    create_oauth_state_token,
    create_password_reset_token,
    create_verification_token,
    decode_access_token_user,
    get_current_user,
    hash_password,
    send_password_reset_email,
    send_verification_email,
    verify_email_token,
    verify_oauth_state_token,
    verify_password,
    verify_password_reset_token,
)
from backend.availability_service import (
    compute_mutual_intervals,
    minutes_to_time,
    time_to_minutes,
)
from backend.google_calendar_service import (
    build_google_auth_url,
    exchange_code_for_tokens,
    fetch_google_userinfo,
    is_google_oauth_configured,
    sync_google_calendar_for_user,
)
from backend.ical_service import remove_ical_calendar_for_user, sync_ical_for_user
from backend.database import Base, SessionLocal, engine, get_db, initialize_database
from backend.models import (
    User,
    UserIcalCalendar,
    Availability,
    Group,
    GroupMember,
    HangoutPoll,
    PollOption,
    PollVote,
    HangoutPlaceVote,
    GroupPollOption,
    generate_invite_code,
)
from backend.realtime import manager as ws_manager
from backend.schemas import (
    AvailabilityCreate,
    AvailabilityResponse,
    CommonAvailabilitySlot,
    ForgotPasswordRequest,
    GoogleCalendarSyncRequest,
    GoogleCalendarSyncResponse,
    IcalCalendarResponse,
    IcalSyncRequest,
    GroupAvailabilityResponse,
    GroupCreate,
    GroupJoinRequest,
    GroupMemberResponse,
    GroupResponse,
    GroupUpdate,
    GroupPollOptionResponse,
    HangoutPollResponse,
    MemberAddRequest,
    MessageResponse,
    PlaceVoteRequest,
    PlaceVoteSummary,
    PollOptionCreate,
    PollOptionResponse,
    PollRecommendationsResponse,
    PollVoteRequest,
    ResendVerificationRequest,
    ResetPasswordRequest,
    TokenResponse,
    UserCreate,
    UserLogin,
    UserResponse,
    UserUpdate,
)
from backend.recommendation_service import (
    geocode_address,
    get_recommendations_for_poll,
)
from backend.weather_service import get_weather_for_date

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
UPLOAD_DIR = Path(__file__).resolve().parent.parent / "uploads" / "avatars"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    initialize_database(engine)
    yield


app = FastAPI(
    title="User Authentication API",
    description="FastAPI backend with SQLite database, secure password hashing, and email verification",
    version="1.3.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def disable_static_cache(request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.post(
    "/api/auth/signup",
    response_model=MessageResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new user account",
)
def signup(
    user_in: UserCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    existing_user_by_username = db.query(User).filter(User.username == user_in.username).first()
    if existing_user_by_username:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A user with this username already exists.",
        )

    existing_user_by_email = db.query(User).filter(User.email == user_in.email).first()
    if existing_user_by_email:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A user with this email address already exists.",
        )

    hashed_pwd = hash_password(user_in.password)
    new_user = User(
        username=user_in.username,
        email=user_in.email,
        full_name=user_in.full_name,
        hashed_password=hashed_pwd,
        is_active=True,
        is_verified=False,
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    verify_token = create_verification_token(new_user.email)
    background_tasks.add_task(send_verification_email, new_user.email, verify_token)

    return MessageResponse(
        message="Registration successful. Please check your email to verify your account before logging in."
    )


@app.get(
    "/api/auth/verify",
    response_model=MessageResponse,
    summary="Verify user email address",
)
def verify_email(token: str, db: Session = Depends(get_db)):
    email = verify_email_token(token)
    if not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification token is invalid or has expired.",
        )
    user = db.query(User).filter(User.email == email).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User associated with this token was not found.",
        )
    if user.is_verified:
        return MessageResponse(message="Email is already verified. You can log in.")
    user.is_verified = True
    db.commit()
    return MessageResponse(message="Email successfully verified. You can now log in.")


@app.post(
    "/api/auth/resend-verification",
    response_model=MessageResponse,
    summary="Resend verification email",
)
def resend_verification(
    request: ResendVerificationRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.email == request.email.strip().lower()).first()
    if not user:
        return MessageResponse(
            message="If an unverified account with this email exists, a verification link has been sent."
        )
    if user.is_verified:
        return MessageResponse(message="This account is already verified.")

    verify_token = create_verification_token(user.email)
    background_tasks.add_task(send_verification_email, user.email, verify_token)
    return MessageResponse(
        message="If an unverified account with this email exists, a verification link has been sent."
    )


@app.post(
    "/api/auth/login",
    response_model=TokenResponse,
    summary="Authenticate and login an existing user",
)
def login(login_in: UserLogin, db: Session = Depends(get_db)):
    identifier = login_in.identifier.strip().lower()
    user = db.query(User).filter((User.email == identifier) | (User.username == identifier)).first()

    if not user or not verify_password(login_in.password, user.hashed_password):
        if user and (not user.hashed_password or user.hashed_password == "!google-oauth-only!"):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="This account uses Google Sign-In. Please continue with Google or reset your password.",
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials. Please check your username/email and password.",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This user account has been disabled.",
        )
    if not user.is_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please verify your email before logging in. Use resend verification if needed.",
        )

    access_token = create_access_token(data={"sub": str(user.id)})
    return TokenResponse(
        access_token=access_token,
        token_type="bearer",
        user=UserResponse.model_validate(user),
    )


def _generate_unique_username(db: Session, email: str, full_name: Optional[str] = None) -> str:
    """Generate a unique lowercase username from Google profile info."""
    base_raw = (full_name or email.split("@")[0] or "user").lower()
    base = re.sub(r"[^a-z0-9_-]", "", base_raw.replace(" ", "_"))[:22]
    if len(base) < 3:
        base = "user"
    candidate = base
    while db.query(User).filter(User.username == candidate).first():
        candidate = f"{base[:18]}_{secrets.token_hex(2)}"
    return candidate


@app.get(
    "/api/auth/google/status",
    summary="Check whether Google OAuth is configured",
)
def google_auth_status():
    return {"configured": is_google_oauth_configured()}


@app.get(
    "/api/auth/google/login",
    summary="Initiate Google OAuth2 login and calendar authorization",
)
def google_login(tz: Optional[str] = Query(None, max_length=64)):
    if not is_google_oauth_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google OAuth is not configured on this server (missing GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET).",
        )
    state = create_oauth_state_token(tz_name=tz)
    return RedirectResponse(url=build_google_auth_url(state))


@app.post(
    "/api/calendar/google/connect-url",
    summary="Get an authenticated Google OAuth2 URL to link Google to the current user account",
)
def google_connect_url(
    tz: Optional[str] = Query(None, max_length=64),
    current_user: User = Depends(get_current_user),
):
    if not is_google_oauth_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google OAuth is not configured on this server (missing GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET).",
        )
    state = create_oauth_state_token(tz_name=tz, link_user_id=current_user.id)
    return {"url": build_google_auth_url(state)}


@app.get(
    "/api/auth/google/callback",
    include_in_schema=False,
)
def google_callback(
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    db: Session = Depends(get_db),
):
    if error:
        return RedirectResponse(url=f"/?{urlencode({'google_error': error})}")
    if not code or not state:
        return RedirectResponse(url=f"/?{urlencode({'google_error': 'Missing OAuth code or state.'})}")

    state_payload = verify_oauth_state_token(state)
    if not state_payload:
        return RedirectResponse(url=f"/?{urlencode({'google_error': 'Invalid or expired OAuth state.'})}")

    try:
        token_data = exchange_code_for_tokens(code)
        access_token = token_data.get("access_token")
        if not access_token:
            raise ValueError("No access token returned by Google.")
        userinfo = fetch_google_userinfo(access_token)
    except Exception as exc:
        return RedirectResponse(url=f"/?{urlencode({'google_error': f'Google authentication failed: {exc}'})}")

    google_sub = userinfo.get("sub")
    email = (userinfo.get("email") or "").strip().lower()
    if not google_sub or not email:
        return RedirectResponse(url=f"/?{urlencode({'google_error': 'Google account did not provide an email address.'})}")

    link_user_id = state_payload.get("link_user_id")
    tz_name = state_payload.get("tz") or "UTC"
    expires_in = int(token_data.get("expires_in", 3600))
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

    if link_user_id is not None:
        user = db.query(User).filter(User.id == int(link_user_id)).first()
        if not user or not user.is_active:
            return RedirectResponse(url=f"/?{urlencode({'google_error': 'Target user account not found or disabled.'})}")
        existing_owner = (
            db.query(User)
            .filter(User.google_sub == google_sub, User.id != user.id)
            .first()
        )
        if existing_owner:
            return RedirectResponse(
                url=f"/?{urlencode({'google_error': 'This Google account is already linked to another user.'})}"
            )
    else:
        user = db.query(User).filter(User.google_sub == google_sub).first()
        if not user:
            user = db.query(User).filter(User.email == email).first()

    if not user:
        user = User(
            username=_generate_unique_username(db, email, userinfo.get("name")),
            email=email,
            full_name=userinfo.get("name"),
            avatar_url=userinfo.get("picture"),
            hashed_password="!google-oauth-only!",
            google_sub=google_sub,
            google_access_token=access_token,
            google_refresh_token=token_data.get("refresh_token"),
            google_token_expires_at=expires_at,
            timezone=tz_name,
            is_active=True,
            is_verified=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
    else:
        if not user.is_active:
            return RedirectResponse(url=f"/?{urlencode({'google_error': 'This user account has been disabled.'})}")
        user.google_sub = google_sub
        user.google_access_token = access_token
        if token_data.get("refresh_token"):
            user.google_refresh_token = token_data["refresh_token"]
        user.google_token_expires_at = expires_at
        user.is_verified = True
        if not user.full_name and userinfo.get("name"):
            user.full_name = userinfo.get("name")
        if not user.avatar_url and userinfo.get("picture"):
            user.avatar_url = userinfo.get("picture")
        if tz_name and (not user.timezone or user.timezone == "UTC"):
            user.timezone = tz_name
        db.commit()
        db.refresh(user)

    try:
        sync_google_calendar_for_user(db=db, user=user, tz_name=tz_name)
    except Exception:
        # Allow login to succeed even if initial calendar sync fails
        pass

    jwt_token = create_access_token(data={"sub": str(user.id)})
    return RedirectResponse(url=f"/?{urlencode({'google_token': jwt_token})}")


def generate_unique_group_code(db: Session) -> str:
    """Generate a unique invite code for a new group."""
    for _ in range(10):
        code = generate_invite_code()
        if not db.query(Group).filter(Group.invite_code == code).first():
            return code
    return generate_invite_code() + secrets.token_hex(2).upper()


# --- Group Endpoints ---
@app.post(
    "/api/groups",
    response_model=GroupResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new group record",
)
def create_group(
    group_in: GroupCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    code = generate_unique_group_code(db)
    new_group = Group(
        name=group_in.name,
        description=group_in.description,
        owner_id=current_user.id,
        invite_code=code,
    )
    db.add(new_group)
    db.commit()
    db.refresh(new_group)

    membership = GroupMember(
        group_id=new_group.id,
        user_id=current_user.id,
        role="owner",
    )
    db.add(membership)
    db.commit()

    return GroupResponse(
        id=new_group.id,
        name=new_group.name,
        description=new_group.description,
        owner_id=new_group.owner_id,
        invite_code=new_group.invite_code,
        member_count=1,
        created_at=new_group.created_at,
    )


@app.get(
    "/api/groups",
    response_model=List[GroupResponse],
    summary="List groups the current user belongs to",
)
def get_user_groups(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    memberships = (
        db.query(GroupMember)
        .filter(GroupMember.user_id == current_user.id)
        .all()
    )
    group_ids = [m.group_id for m in memberships]
    groups = db.query(Group).filter(Group.id.in_(group_ids)).order_by(Group.id.desc()).all()

    response = []
    for g in groups:
        count = db.query(GroupMember).filter(GroupMember.group_id == g.id).count()
        response.append(
            GroupResponse(
                id=g.id,
                name=g.name,
                description=g.description,
                owner_id=g.owner_id,
                invite_code=g.invite_code,
                member_count=count,
                created_at=g.created_at,
                group_photo_url=g.group_photo_url,
            )
        )
    return response


@app.post(
    "/api/groups/join",
    response_model=GroupResponse,
    status_code=status.HTTP_200_OK,
    summary="Join an existing group using an invite code",
)
def join_group(
    req: GroupJoinRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    code = req.invite_code.strip().upper()
    group = db.query(Group).filter(func.upper(Group.invite_code) == code).first()
    if not group:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invalid invite code. Group not found.",
        )

    existing_mem = (
        db.query(GroupMember)
        .filter(GroupMember.group_id == group.id, GroupMember.user_id == current_user.id)
        .first()
    )
    if existing_mem:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You are already a member of this group.",
        )

    membership = GroupMember(
        group_id=group.id,
        user_id=current_user.id,
        role="member",
    )
    db.add(membership)
    db.commit()

    count = db.query(GroupMember).filter(GroupMember.group_id == group.id).count()
    return GroupResponse(
        id=group.id,
        name=group.name,
        description=group.description,
        owner_id=group.owner_id,
        invite_code=group.invite_code,
        member_count=count,
        created_at=group.created_at,
    )


@app.post(
    "/api/groups/{group_id}/leave",
    response_model=MessageResponse,
    status_code=status.HTTP_200_OK,
    summary="Leave a group that you are a member of",
)
@app.delete(
    "/api/groups/{group_id}/leave",
    response_model=MessageResponse,
    status_code=status.HTTP_200_OK,
    summary="Leave a group that you are a member of",
)
def leave_group(
    group_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    if group.owner_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Group owners cannot leave the group. Delete or transfer the group instead.",
        )

    membership = (
        db.query(GroupMember)
        .filter(GroupMember.group_id == group_id, GroupMember.user_id == current_user.id)
        .first()
    )
    if not membership:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="You are not a member of this group.",
        )

    db.delete(membership)
    db.commit()
    return MessageResponse(message=f"You have left '{group.name}'.")


@app.patch(
    "/api/groups/{group_id}",
    response_model=GroupResponse,
    status_code=status.HTTP_200_OK,
    summary="Update a group's details (owner only)",
)
def update_group(
    group_id: int,
    group_in: GroupUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Group not found.",
        )
    if group.owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the group owner has permission to update this group.",
        )

    if "description" in group_in.model_fields_set:
        group.description = group_in.description

    db.commit()
    db.refresh(group)
    count = db.query(GroupMember).filter(GroupMember.group_id == group.id).count()
    return GroupResponse(
        id=group.id,
        name=group.name,
        description=group.description,
        group_photo_url=group.group_photo_url,
        owner_id=group.owner_id,
        invite_code=group.invite_code,
        member_count=count,
        created_at=group.created_at,
    )


@app.delete(
    "/api/groups/{group_id}",
    response_model=MessageResponse,
    status_code=status.HTTP_200_OK,
    summary="Delete a group record (owner only)",
)
def delete_group(
    group_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Group not found.",
        )
    if group.owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the group owner has permission to delete this group.",
        )

    group_name = group.name
    db.delete(group)
    db.commit()
    return MessageResponse(message=f"Group '{group_name}' has been deleted successfully.")


@app.get(
    "/api/groups/{group_id}/availability",
    response_model=GroupAvailabilityResponse,
    summary="Get group members' schedules and shared times when members are free",
)
def get_group_availability(
    group_id: int,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    user_ids: Optional[List[int]] = Query(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")

    user_mem = (
        db.query(GroupMember)
        .filter(GroupMember.group_id == group_id, GroupMember.user_id == current_user.id)
        .first()
    )
    if not user_mem:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    all_members = (
        db.query(GroupMember, User)
        .join(User, GroupMember.user_id == User.id)
        .filter(GroupMember.group_id == group_id)
        .all()
    )

    filtered_members = all_members
    if user_ids:
        filtered_members = [(m, u) for m, u in all_members if u.id in user_ids]
        if not filtered_members:
            filtered_members = all_members

    members_response = []
    dates_map: Dict[date, Dict[str, List[Tuple[int, int]]]] = {}

    for mem, usr in filtered_members:
        query = db.query(Availability).filter(Availability.user_id == usr.id)
        if start_date:
            query = query.filter(Availability.date >= start_date)
        if end_date:
            query = query.filter(Availability.date <= end_date)
        slots = query.order_by(Availability.date.asc(), Availability.start_time.asc()).all()

        members_response.append(
            GroupMemberResponse(
                id=mem.id,
                user_id=usr.id,
                username=usr.username,
                full_name=usr.full_name,
                role=mem.role,
                joined_at=mem.joined_at,
                availabilities=[AvailabilityResponse.model_validate(s) for s in slots],
            )
        )

        for s in slots:
            if s.date not in dates_map:
                dates_map[s.date] = {}
            if usr.username not in dates_map[s.date]:
                dates_map[s.date][usr.username] = []
            dates_map[s.date][usr.username].append(
                (time_to_minutes(s.start_time), time_to_minutes(s.end_time))
            )

    total_considered = len(filtered_members)
    all_shared_slots: List[CommonAvailabilitySlot] = []
    all_partial_slots: List[CommonAvailabilitySlot] = []

    for d in sorted(dates_map.keys()):
        day_user_intervals = dates_map[d]
        mutual = compute_mutual_intervals(day_user_intervals, total_considered)
        for slot in mutual["shared_slots"]:
            all_shared_slots.append(
                CommonAvailabilitySlot(
                    date=d,
                    start_time=minutes_to_time(slot["start"]),
                    end_time=minutes_to_time(slot["end"]),
                    available_member_count=slot["count"],
                    total_member_count=total_considered,
                    is_everyone=True,
                    available_users=slot["users"],
                )
            )
        for slot in mutual["partial_slots"]:
            is_ev = slot["count"] == total_considered
            all_partial_slots.append(
                CommonAvailabilitySlot(
                    date=d,
                    start_time=minutes_to_time(slot["start"]),
                    end_time=minutes_to_time(slot["end"]),
                    available_member_count=slot["count"],
                    total_member_count=total_considered,
                    is_everyone=is_ev,
                    available_users=slot["users"],
                )
            )

    # Sync hangout polls for shared slots
    poll_map = sync_group_hangout_polls(group.id, all_shared_slots, db)
    for slot in all_shared_slots:
        key = (slot.date, slot.start_time, slot.end_time)
        if key in poll_map and not getattr(poll_map[key], "is_deleted", False):
            slot.poll = build_poll_response(poll_map[key], current_user.id)
        else:
            slot.poll = None

    all_polls = [
        build_poll_response(p, current_user.id)
        for p in poll_map.values()
        if not getattr(p, "is_deleted", False)
    ]

    return GroupAvailabilityResponse(
        group_id=group.id,
        group_name=group.name,
        total_members=total_considered,
        members=members_response,
        shared_slots=all_shared_slots,
        partial_slots=all_partial_slots,
        polls=all_polls,
    )


def build_poll_response(poll: HangoutPoll, current_user_id: Optional[int] = None) -> HangoutPollResponse:
    total_votes = len(poll.votes)
    my_vote_option_id = None
    if current_user_id:
        for v in poll.votes:
            if v.user_id == current_user_id:
                my_vote_option_id = v.option_id
                break

    options_resp = []
    for opt in poll.options:
        opt_voters = [v.user.username for v in opt.votes if v.user]
        count = len(opt.votes)
        percentage = round((count / total_votes * 100), 1) if total_votes > 0 else 0.0
        options_resp.append(
            PollOptionResponse(
                id=opt.id,
                poll_id=poll.id,
                text=opt.text,
                is_default=opt.is_default,
                count=count,
                percentage=percentage,
                voters=opt_voters,
            )
        )

    # Compute place votes and leading place
    from collections import defaultdict
    place_vote_map = defaultdict(list)
    my_place_votes = []
    for pv in getattr(poll, "place_votes", []):
        voter_name = pv.user.username if pv.user else ""
        place_vote_map[pv.place_name].append(voter_name)
        if current_user_id and pv.user_id == current_user_id:
            my_place_votes.append(pv.place_name)

    place_votes_resp = []
    top_places = []
    max_place_votes = 0

    for p_name, voters in place_vote_map.items():
        v_count = len(voters)
        if v_count > max_place_votes:
            max_place_votes = v_count
            top_places = [p_name]
        elif v_count == max_place_votes and v_count > 0:
            top_places.append(p_name)

        place_votes_resp.append(
            PlaceVoteSummary(
                place_name=p_name,
                count=v_count,
                voters=voters,
                has_voted=bool(current_user_id and p_name in my_place_votes),
            )
        )

    current_place_text = "Not Yet Decided"
    if max_place_votes > 0 and top_places:
        current_place_text = " / ".join(top_places)

    return HangoutPollResponse(
        id=poll.id,
        group_id=poll.group_id,
        date=poll.date,
        start_time=poll.start_time,
        end_time=poll.end_time,
        place=poll.place,
        current_place=current_place_text,
        total_votes=total_votes,
        my_vote_option_id=my_vote_option_id,
        options=options_resp,
        place_votes=place_votes_resp,
        my_place_votes=my_place_votes,
        created_at=poll.created_at,
    )


def ensure_group_poll_options(group_id: int, db: Session) -> List[GroupPollOption]:
    opts = (
        db.query(GroupPollOption)
        .filter(GroupPollOption.group_id == group_id)
        .order_by(GroupPollOption.id.asc())
        .all()
    )
    if not opts:
        yes_opt = GroupPollOption(group_id=group_id, text="Yes", is_default=True)
        no_opt = GroupPollOption(group_id=group_id, text="No", is_default=True)
        db.add_all([yes_opt, no_opt])
        db.commit()
        opts = (
            db.query(GroupPollOption)
            .filter(GroupPollOption.group_id == group_id)
            .order_by(GroupPollOption.id.asc())
            .all()
        )
    return opts


def sync_group_hangout_polls(
    group_id: int,
    slots: List[CommonAvailabilitySlot],
    db: Session,
) -> Dict[Tuple[date, time, time], HangoutPoll]:
    group_options = ensure_group_poll_options(group_id, db)
    poll_map = {}
    
    # Query all polls including soft-deleted ones so we NEVER recreate them
    existing_polls = db.query(HangoutPoll).filter(HangoutPoll.group_id == group_id).all()
    for p in existing_polls:
        poll_map[(p.date, p.start_time, p.end_time)] = p

    changed_any = False
    for s in slots:
        key = (s.date, s.start_time, s.end_time)
        if key not in poll_map:
            # Genuinely new slot: create poll
            new_poll = HangoutPoll(
                group_id=group_id,
                date=s.date,
                start_time=s.start_time,
                end_time=s.end_time,
                place="Dinner at a restaurant",
                is_deleted=False,
            )
            db.add(new_poll)
            db.flush()
            for g_opt in group_options:
                db.add(PollOption(poll_id=new_poll.id, text=g_opt.text, is_default=g_opt.is_default))
            poll_map[key] = new_poll
            changed_any = True
        else:
            # Poll already exists (or was deleted); update options only if NOT deleted
            curr_poll = poll_map[key]
            if not getattr(curr_poll, "is_deleted", False):
                existing_texts = {opt.text.lower() for opt in curr_poll.options}
                for g_opt in group_options:
                    if g_opt.text.lower() not in existing_texts:
                        db.add(PollOption(poll_id=curr_poll.id, text=g_opt.text, is_default=g_opt.is_default))
                        changed_any = True

    if changed_any:
        db.commit()
        for p in poll_map.values():
            db.refresh(p)
    return poll_map


@app.get(
    "/api/groups/{group_id}/poll-options",
    response_model=List[GroupPollOptionResponse],
    summary="List all hangout poll options configured for a group",
)
def get_group_poll_options(
    group_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    user_mem = (
        db.query(GroupMember)
        .filter(GroupMember.group_id == group_id, GroupMember.user_id == current_user.id)
        .first()
    )
    if not user_mem:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")
    return ensure_group_poll_options(group_id, db)


@app.post(
    "/api/groups/{group_id}/poll-options",
    response_model=List[GroupPollOptionResponse],
    summary="Group leader adds a poll option applied to all current and future polls",
)
async def add_group_poll_option(
    group_id: int,
    option_in: PollOptionCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    if group.owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the group leader can configure group poll options.",
        )

    clean_text = option_in.text.strip()
    current_options = ensure_group_poll_options(group_id, db)
    if any(opt.text.lower() == clean_text.lower() for opt in current_options):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An option with this name already exists.",
        )

    new_g_opt = GroupPollOption(group_id=group_id, text=clean_text, is_default=False)
    db.add(new_g_opt)
    db.flush()

    existing_polls = db.query(HangoutPoll).filter(
        HangoutPoll.group_id == group_id,
        HangoutPoll.is_deleted == False
    ).all()
    for p in existing_polls:
        existing_texts = {o.text.lower() for o in p.options}
        if clean_text.lower() not in existing_texts:
            db.add(PollOption(poll_id=p.id, text=clean_text, is_default=False))
    db.commit()

    for p in existing_polls:
        db.refresh(p)
        poll_resp = build_poll_response(p)
        await ws_manager.broadcast_to_group(group_id, {
            "type": "POLL_UPDATED",
            "poll": poll_resp.model_dump(mode="json"),
        })

    await ws_manager.broadcast_to_group(group_id, {
        "type": "GROUP_OPTIONS_UPDATED",
        "group_id": group_id,
    })

    return (
        db.query(GroupPollOption)
        .filter(GroupPollOption.group_id == group_id)
        .order_by(GroupPollOption.id.asc())
        .all()
    )


@app.delete(
    "/api/groups/{group_id}/poll-options/{option_id}",
    response_model=List[GroupPollOptionResponse],
    summary="Group leader deletes a custom poll option from all current and future polls",
)
async def delete_group_poll_option(
    group_id: int,
    option_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    if group.owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the group leader can configure group poll options.",
        )

    opt = (
        db.query(GroupPollOption)
        .filter(GroupPollOption.id == option_id, GroupPollOption.group_id == group_id)
        .first()
    )
    if not opt:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Option not found.")
    if opt.is_default:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Default options ('Yes' and 'No') cannot be deleted.",
        )

    opt_text = opt.text
    db.delete(opt)

    existing_polls = db.query(HangoutPoll).filter(
        HangoutPoll.group_id == group_id,
        HangoutPoll.is_deleted == False
    ).all()
    for p in existing_polls:
        for p_opt in list(p.options):
            if p_opt.text.lower() == opt_text.lower():
                db.delete(p_opt)
    db.commit()

    for p in existing_polls:
        db.refresh(p)
        poll_resp = build_poll_response(p)
        await ws_manager.broadcast_to_group(group_id, {
            "type": "POLL_UPDATED",
            "poll": poll_resp.model_dump(mode="json"),
        })

    await ws_manager.broadcast_to_group(group_id, {
        "type": "GROUP_OPTIONS_UPDATED",
        "group_id": group_id,
    })

    return (
        db.query(GroupPollOption)
        .filter(GroupPollOption.group_id == group_id)
        .order_by(GroupPollOption.id.asc())
        .all()
    )


@app.get(
    "/api/groups/{group_id}/hangouts",
    response_model=List[HangoutPollResponse],
    summary="Get all active hangout polls and votes for a group",
)
def get_group_hangouts(
    group_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    user_mem = (
        db.query(GroupMember)
        .filter(GroupMember.group_id == group_id, GroupMember.user_id == current_user.id)
        .first()
    )
    if not user_mem:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")
    polls = db.query(HangoutPoll).filter(
        HangoutPoll.group_id == group_id,
        HangoutPoll.is_deleted == False
    ).order_by(HangoutPoll.date.asc(), HangoutPoll.start_time.asc()).all()
    return [build_poll_response(p, current_user.id) for p in polls]


@app.delete(
    "/api/groups/{group_id}/hangouts/{poll_id}",
    response_model=MessageResponse,
    summary="Group owner deletes a specific hangout poll",
)
async def delete_hangout_poll(
    group_id: int,
    poll_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    if group.owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the group owner has permission to delete polls.",
        )

    poll = db.query(HangoutPoll).filter(HangoutPoll.id == poll_id, HangoutPoll.group_id == group_id).first()
    if not poll:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Poll not found.")

    poll.is_deleted = True
    db.commit()

    await ws_manager.broadcast_to_group(group_id, {
        "type": "POLL_DELETED",
        "poll_id": poll_id,
        "group_id": group_id,
        "date": str(poll.date),
        "start_time": str(poll.start_time),
        "end_time": str(poll.end_time),
    })

    return MessageResponse(message="Poll deleted successfully.")


@app.post(
    "/api/groups/{group_id}/hangouts/{poll_id}/vote",
    response_model=HangoutPollResponse,
    summary="Cast or toggle off a vote on a hangout poll option",
)
async def cast_hangout_vote(
    group_id: int,
    poll_id: int,
    vote_in: PollVoteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    user_mem = (
        db.query(GroupMember)
        .filter(GroupMember.group_id == group_id, GroupMember.user_id == current_user.id)
        .first()
    )
    if not user_mem:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    poll = db.query(HangoutPoll).filter(
        HangoutPoll.id == poll_id,
        HangoutPoll.group_id == group_id,
        HangoutPoll.is_deleted == False
    ).first()
    if not poll:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Hangout poll not found.")

    option = db.query(PollOption).filter(PollOption.id == vote_in.option_id, PollOption.poll_id == poll_id).first()
    if not option:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Poll option not found.")

    existing_vote = (
        db.query(PollVote)
        .filter(PollVote.poll_id == poll_id, PollVote.user_id == current_user.id)
        .first()
    )
    if existing_vote:
        if existing_vote.option_id == option.id:
            db.delete(existing_vote)
        else:
            existing_vote.option_id = option.id
    else:
        new_vote = PollVote(poll_id=poll.id, option_id=option.id, user_id=current_user.id)
        db.add(new_vote)

    db.commit()
    db.refresh(poll)

    poll_resp = build_poll_response(poll, current_user.id)
    await ws_manager.broadcast_to_group(group_id, {
        "type": "POLL_UPDATED",
        "poll": poll_resp.model_dump(mode="json"),
    })
    return poll_resp


@app.post(
    "/api/groups/{group_id}/hangouts/{poll_id}/options",
    response_model=HangoutPollResponse,
    summary="Group member adds a custom option to a hangout poll",
)
async def add_poll_option(
    group_id: int,
    poll_id: int,
    option_in: PollOptionCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    if group.owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the group leader can add poll options.",
        )

    poll = db.query(HangoutPoll).filter(
        HangoutPoll.id == poll_id,
        HangoutPoll.group_id == group_id,
        HangoutPoll.is_deleted == False
    ).first()
    if not poll:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Hangout poll not found.")

    clean_text = option_in.text.strip()
    existing_option = next(
        (opt for opt in poll.options if opt.text.lower() == clean_text.lower()),
        None,
    )
    if existing_option:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An option with this name already exists.",
        )

    new_option = PollOption(poll_id=poll.id, text=clean_text, is_default=False)
    db.add(new_option)
    db.commit()
    db.refresh(poll)

    poll_resp = build_poll_response(poll, current_user.id)
    await ws_manager.broadcast_to_group(group_id, {
        "type": "POLL_UPDATED",
        "poll": poll_resp.model_dump(mode="json"),
    })
    return poll_resp


@app.delete(
    "/api/groups/{group_id}/hangouts/{poll_id}/options/{option_id}",
    response_model=HangoutPollResponse,
    summary="Group leader deletes a custom option from a hangout poll",
)
async def delete_poll_option(
    group_id: int,
    poll_id: int,
    option_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    if group.owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the group leader can manage poll options.",
        )

    poll = db.query(HangoutPoll).filter(
        HangoutPoll.id == poll_id,
        HangoutPoll.group_id == group_id,
        HangoutPoll.is_deleted == False
    ).first()
    if not poll:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Hangout poll not found.")

    option = db.query(PollOption).filter(PollOption.id == option_id, PollOption.poll_id == poll_id).first()
    if not option:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Option not found.")
    if option.is_default:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Default options ('Yes' and 'No') cannot be deleted.",
        )

    db.delete(option)
    db.commit()
    db.refresh(poll)

    poll_resp = build_poll_response(poll, current_user.id)
    await ws_manager.broadcast_to_group(group_id, {
        "type": "POLL_UPDATED",
        "poll": poll_resp.model_dump(mode="json"),
    })
    return poll_resp


@app.get(
    "/api/groups/{group_id}/hangouts/{poll_id}/recommendations",
    response_model=PollRecommendationsResponse,
    summary="Get food or entertainment recommendations for a poll based on members' locations, max distance, and budget",
)
async def get_hangout_recommendations(
    group_id: int,
    poll_id: int,
    category: str = Query("food", pattern="^(food|entertainment)$"),
    budget: Optional[str] = Query(None, description="Budget filter: all, $, $$, $$$, $$$$"),
    max_distance: Optional[float] = Query(None, ge=1, le=500, description="Max travel distance in miles"),
    within_limits_only: bool = Query(False, description="Filter only to venues within all members' limits"),
    weather_friendly_only: bool = Query(False, description="Filter only to weather-suitable venues"),
    sort_by: Optional[str] = Query("recommended", pattern="^(recommended|distance|rating|budget)$", description="Sort by recommended, distance, rating, or budget"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    user_mem = (
        db.query(GroupMember)
        .filter(GroupMember.group_id == group_id, GroupMember.user_id == current_user.id)
        .first()
    )
    if not user_mem:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    poll = (
        db.query(HangoutPoll)
        .filter(
            HangoutPoll.id == poll_id,
            HangoutPoll.group_id == group_id,
            HangoutPoll.is_deleted == False,
        )
        .first()
    )
    if not poll:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Hangout poll not found.")

    group_members = (
        db.query(GroupMember, User)
        .join(User, GroupMember.user_id == User.id)
        .filter(GroupMember.group_id == group_id)
        .all()
    )

    members_with_coords = []
    for gm, u in group_members:
        lat = u.latitude
        lon = u.longitude
        if lat is None or lon is None:
            addr_parts = [p for p in [u.street_address, u.state, u.zip_code] if p]
            if addr_parts:
                full_addr = ", ".join(addr_parts)
                coords = await geocode_address(full_addr)
                if coords:
                    lat, lon = coords
                    u.latitude = lat
                    u.longitude = lon
                    u.geocoded_address = full_addr
                    db.add(u)
                    db.commit()

        members_with_coords.append({
            "user_id": u.id,
            "username": u.username,
            "full_name": u.full_name,
            "lat": lat,
            "lon": lon,
            "max_travel_distance": u.max_travel_distance or 25,
        })

    recommendations_data = await get_recommendations_for_poll(
        poll_id=poll.id,
        group_id=group.id,
        category=category,
        slot_date=poll.date,
        slot_start=poll.start_time,
        slot_end=poll.end_time,
        members_with_coords=members_with_coords,
        budget=budget,
        max_distance=max_distance,
        within_limits_only=within_limits_only,
        weather_friendly_only=weather_friendly_only,
        sort_by=sort_by or "recommended",
    )

    return PollRecommendationsResponse(**recommendations_data)


@app.patch(
    "/api/groups/{group_id}/hangouts/{poll_id}/place",
    response_model=HangoutPollResponse,
    summary="Update the hangout poll place",
)
async def update_hangout_place(
    group_id: int,
    poll_id: int,
    place_in: PollOptionCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    user_mem = (
        db.query(GroupMember)
        .filter(GroupMember.group_id == group_id, GroupMember.user_id == current_user.id)
        .first()
    )
    if not user_mem:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    poll = (
        db.query(HangoutPoll)
        .filter(
            HangoutPoll.id == poll_id,
            HangoutPoll.group_id == group_id,
            HangoutPoll.is_deleted == False,
        )
        .first()
    )
    if not poll:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Hangout poll not found.")

    poll.place = place_in.text.strip()
    db.commit()
    db.refresh(poll)

    poll_resp = build_poll_response(poll, current_user.id)
    await ws_manager.broadcast_to_group(group_id, {
        "type": "POLL_UPDATED",
        "poll": poll_resp.model_dump(mode="json"),
    })
    return poll_resp


@app.post(
    "/api/groups/{group_id}/hangouts/{poll_id}/place-vote",
    response_model=HangoutPollResponse,
    summary="User casts or toggles a Yes vote on a recommendation venue/activity",
)
async def vote_hangout_place(
    group_id: int,
    poll_id: int,
    vote_in: PlaceVoteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    user_mem = (
        db.query(GroupMember)
        .filter(GroupMember.group_id == group_id, GroupMember.user_id == current_user.id)
        .first()
    )
    if not user_mem:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    poll = (
        db.query(HangoutPoll)
        .filter(
            HangoutPoll.id == poll_id,
            HangoutPoll.group_id == group_id,
            HangoutPoll.is_deleted == False,
        )
        .first()
    )
    if not poll:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Hangout poll not found.")

    place_name = vote_in.place_name.strip()
    existing_place_vote = (
        db.query(HangoutPlaceVote)
        .filter(
            HangoutPlaceVote.poll_id == poll_id,
            HangoutPlaceVote.place_name == place_name,
            HangoutPlaceVote.user_id == current_user.id,
        )
        .first()
    )

    if existing_place_vote:
        # Toggle off
        db.delete(existing_place_vote)
    else:
        # Cast vote
        new_vote = HangoutPlaceVote(
            poll_id=poll.id,
            place_name=place_name,
            user_id=current_user.id,
        )
        db.add(new_vote)

    db.commit()
    db.refresh(poll)

    poll_resp = build_poll_response(poll, current_user.id)
    await ws_manager.broadcast_to_group(group_id, {
        "type": "POLL_UPDATED",
        "poll": poll_resp.model_dump(mode="json"),
    })
    return poll_resp


@app.websocket("/ws/groups/{group_id}")
async def websocket_group(websocket: WebSocket, group_id: int, token: Optional[str] = Query(None)):
    if not token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    if get_db in app.dependency_overrides:
        db_gen = app.dependency_overrides[get_db]()
        db = next(db_gen)
    else:
        db = SessionLocal()

    try:
        user = decode_access_token_user(token, db)
        if not user:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        member = (
            db.query(GroupMember)
            .filter(GroupMember.group_id == group_id, GroupMember.user_id == user.id)
            .first()
        )
        if not member:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
    finally:
        db.close()

    await ws_manager.connect(group_id, websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(group_id, websocket)
    except Exception:
        ws_manager.disconnect(group_id, websocket)


@app.get(
    "/api/groups/{group_id}/members",
    response_model=List[GroupMemberResponse],
    summary="List members of a specific group along with their availability",
)
def get_group_members(
    group_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    user_mem = (
        db.query(GroupMember)
        .filter(GroupMember.group_id == group_id, GroupMember.user_id == current_user.id)
        .first()
    )
    if not user_mem:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied.")

    members = (
        db.query(GroupMember, User)
        .join(User, GroupMember.user_id == User.id)
        .filter(GroupMember.group_id == group_id)
        .all()
    )

    response = []
    for mem, usr in members:
        slots = (
            db.query(Availability)
            .filter(Availability.user_id == usr.id)
            .order_by(Availability.date.asc(), Availability.start_time.asc())
            .all()
        )
        response.append(
            GroupMemberResponse(
                id=mem.id,
                user_id=usr.id,
                username=usr.username,
                full_name=usr.full_name,
                role=mem.role,
                joined_at=mem.joined_at,
                availabilities=[AvailabilityResponse.model_validate(s) for s in slots],
            )
        )
    return response


@app.post(
    "/api/groups/{group_id}/members",
    response_model=MessageResponse,
    summary="Add a user to the group by username or email",
)
def add_group_member(
    group_id: int,
    req: MemberAddRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    if group.owner_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the group owner can add members.")

    identifier = req.identifier.strip().lower()
    target_user = (
        db.query(User)
        .filter((User.username == identifier) | (User.email == identifier))
        .first()
    )
    if not target_user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    existing_mem = (
        db.query(GroupMember)
        .filter(GroupMember.group_id == group_id, GroupMember.user_id == target_user.id)
        .first()
    )
    if existing_mem:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="User is already in this group.")

    new_mem = GroupMember(group_id=group_id, user_id=target_user.id, role="member")
    db.add(new_mem)
    db.commit()
    return MessageResponse(message=f"Added @{target_user.username} to {group.name} successfully.")


@app.delete(
    "/api/groups/{group_id}/members/{user_id}",
    response_model=MessageResponse,
    summary="Remove a member from the group (owner only)",
)
def remove_group_member(
    group_id: int,
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")
    if group.owner_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the owner can remove members.")
    if user_id == group.owner_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The owner cannot be removed from the group.")

    membership = (
        db.query(GroupMember)
        .filter(GroupMember.group_id == group_id, GroupMember.user_id == user_id)
        .first()
    )
    if not membership:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found in this group.")

    db.delete(membership)
    db.commit()
    return MessageResponse(message="Member removed from group successfully.")


@app.post(
    "/api/auth/forgot-password",
    response_model=MessageResponse,
    summary="Request a password reset link via email",
)
def forgot_password(
    request: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.email == request.email.strip().lower()).first()
    if not user or not user.is_active:
        return MessageResponse(
            message="If an account with this email exists, a password reset link has been sent."
        )

    reset_token = create_password_reset_token(user)
    background_tasks.add_task(send_password_reset_email, user.email, reset_token)
    return MessageResponse(
        message="If an account with this email exists, a password reset link has been sent."
    )


@app.get(
    "/api/auth/verify-reset-token",
    response_model=MessageResponse,
    summary="Verify if a password reset token is valid and unexpired",
)
def verify_reset_token(token: str, db: Session = Depends(get_db)):
    user = verify_password_reset_token(token, db)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password reset token is invalid or has expired.",
        )
    return MessageResponse(message="Password reset token is valid.")


@app.post(
    "/api/auth/reset-password",
    response_model=MessageResponse,
    summary="Reset user password using a valid reset token",
)
def reset_password(
    request: ResetPasswordRequest,
    db: Session = Depends(get_db),
):
    user = verify_password_reset_token(request.token, db)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password reset token is invalid or has expired.",
        )
    user.hashed_password = hash_password(request.password)
    user.is_verified = True
    db.commit()
    return MessageResponse(
        message="Your password has been successfully reset. You can now log in."
    )


@app.get(
    "/api/auth/me",
    response_model=UserResponse,
    summary="Get profile of currently logged-in user",
)
def get_me(current_user: User = Depends(get_current_user)):
    return current_user


@app.patch(
    "/api/users/me",
    response_model=UserResponse,
    summary="Update current user profile",
)
async def update_profile(
    user_update: UserUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if user_update.username and user_update.username != current_user.username:
        existing = db.query(User).filter(User.username == user_update.username).first()
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Username is already taken.",
            )
        current_user.username = user_update.username

    if user_update.email and user_update.email != current_user.email:
        existing_email = db.query(User).filter(User.email == user_update.email).first()
        if existing_email:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Email is already in use.",
            )
        current_user.email = user_update.email

    if user_update.full_name is not None:
        current_user.full_name = user_update.full_name.strip() if user_update.full_name else None

    address_changed = False
    if user_update.street_address is not None:
        new_street = user_update.street_address.strip() if user_update.street_address else None
        if new_street != current_user.street_address:
            address_changed = True
        current_user.street_address = new_street

    if user_update.state is not None:
        new_state = user_update.state.strip().upper() if user_update.state else None
        if new_state != current_user.state:
            address_changed = True
        current_user.state = new_state

    if user_update.zip_code is not None:
        new_zip = user_update.zip_code.strip() if user_update.zip_code else None
        if new_zip != current_user.zip_code:
            address_changed = True
        current_user.zip_code = new_zip

    if user_update.max_travel_distance is not None:
        current_user.max_travel_distance = user_update.max_travel_distance

    if address_changed:
        addr_parts = [p for p in [current_user.street_address, current_user.state, current_user.zip_code] if p]
        if addr_parts:
            full_addr = ", ".join(addr_parts)
            coords = await geocode_address(full_addr)
            if coords:
                current_user.latitude = coords[0]
                current_user.longitude = coords[1]
                current_user.geocoded_address = full_addr
        else:
            current_user.latitude = None
            current_user.longitude = None
            current_user.geocoded_address = None

    db.add(current_user)
    db.commit()
    db.refresh(current_user)
    return current_user


@app.delete(
    "/api/users/me",
    response_model=MessageResponse,
    summary="Delete current user account",
)
def delete_account(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    db.delete(current_user)
    db.commit()
    return MessageResponse(message="Account successfully deleted.")


@app.post(
    "/api/users/me/avatar",
    response_model=UserResponse,
    summary="Upload user avatar image",
)
def upload_avatar(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    allowed_types = ["image/jpeg", "image/png", "image/webp", "image/gif"]
    if file.content_type not in allowed_types:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid image format. Allowed formats: JPEG, PNG, WEBP, GIF.",
        )
    ext = Path(file.filename or "").suffix.lower()
    if ext not in [".jpg", ".jpeg", ".png", ".webp", ".gif"]:
        ext = ".png"

    unique_filename = f"avatar_{current_user.id}_{uuid.uuid4().hex[:8]}{ext}"
    dest_path = UPLOAD_DIR / unique_filename

    with dest_path.open("wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    current_user.avatar_url = f"/media/avatars/{unique_filename}"
    db.commit()
    db.refresh(current_user)
    return current_user


@app.put("/api/groups/{group_id}/photo", response_model=GroupResponse)
async def upload_group_photo(
    group_id: int,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")
    if group.owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the group owner has permission to update the group photo.",
        )

    allowed_types = ["image/jpeg", "image/png", "image/webp", "image/gif"]
    if file.content_type and file.content_type not in allowed_types:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid image format. Allowed formats: JPEG, PNG, WEBP, GIF.",
        )

    ext = Path(file.filename or "").suffix.lower()
    if ext not in [".jpg", ".jpeg", ".png", ".webp", ".gif"]:
        ext = ".png"

    unique_filename = f"group_{group_id}_{uuid.uuid4().hex[:8]}{ext}"
    dest_path = UPLOAD_DIR / unique_filename

    with dest_path.open("wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    group.group_photo_url = f"/media/uploads/{unique_filename}"
    db.commit()
    db.refresh(group)
    count = db.query(GroupMember).filter(GroupMember.group_id == group.id).count()
    return GroupResponse(
        id=group.id,
        name=group.name,
        description=group.description,
        group_photo_url=group.group_photo_url,
        owner_id=group.owner_id,
        invite_code=group.invite_code,
        member_count=count,
        created_at=group.created_at,
    )


@app.delete("/api/groups/{group_id}/photo", response_model=GroupResponse)
def delete_group_photo(
    group_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")
    if group.owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the group owner has permission to remove the group photo.",
        )

    group.group_photo_url = None
    db.commit()
    db.refresh(group)
    count = db.query(GroupMember).filter(GroupMember.group_id == group.id).count()
    return GroupResponse(
        id=group.id,
        name=group.name,
        description=group.description,
        group_photo_url=group.group_photo_url,
        owner_id=group.owner_id,
        invite_code=group.invite_code,
        member_count=count,
        created_at=group.created_at,
    )


# --- Availability Endpoints ---
@app.get(
    "/api/availability",
    response_model=List[AvailabilityResponse],
    summary="Get current user availability slots",
)
def get_user_availability(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = db.query(Availability).filter(Availability.user_id == current_user.id)
    if start_date:
        query = query.filter(Availability.date >= start_date)
    if end_date:
        query = query.filter(Availability.date <= end_date)
    return query.order_by(Availability.date.asc(), Availability.start_time.asc()).all()


@app.post(
    "/api/availability",
    response_model=AvailabilityResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Add an availability slot",
)
def add_availability(
    slot_in: AvailabilityCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    slot = Availability(
        user_id=current_user.id,
        date=slot_in.date,
        start_time=slot_in.start_time,
        end_time=slot_in.end_time,
        title=slot_in.title or "Available",
    )
    db.add(slot)
    db.commit()
    db.refresh(slot)
    return slot


@app.delete(
    "/api/availability/{slot_id}",
    response_model=MessageResponse,
    summary="Delete an availability slot",
)
def delete_availability(
    slot_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    slot = (
        db.query(Availability)
        .filter(Availability.id == slot_id, Availability.user_id == current_user.id)
        .first()
    )
    if not slot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Availability slot not found.",
        )
    db.delete(slot)
    db.commit()
    return MessageResponse(message="Availability slot deleted successfully.")


@app.post(
    "/api/calendar/google/sync",
    response_model=GoogleCalendarSyncResponse,
    summary="Sync availability from the user's Google Calendar free times",
)
def sync_google_calendar(
    sync_in: GoogleCalendarSyncRequest = GoogleCalendarSyncRequest(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not current_user.google_connected:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Google Calendar is not connected for this account. Please sign in with Google.",
        )
    try:
        count, start_date, end_date, tz_str = sync_google_calendar_for_user(
            db=db,
            user=current_user,
            days_ahead=sync_in.days_ahead,
            window_start=sync_in.window_start,
            window_end=sync_in.window_end,
            min_slot_minutes=sync_in.min_slot_minutes,
            tz_name=sync_in.timezone,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to sync Google Calendar: {exc}",
        )

    return GoogleCalendarSyncResponse(
        synced_slots=count,
        start_date=start_date,
        end_date=end_date,
        timezone=tz_str,
        message=f"Synced {count} free availability slots from Google Calendar.",
    )


@app.delete(
    "/api/calendar/google",
    response_model=MessageResponse,
    summary="Disconnect Google Calendar and remove synced availability slots",
)
def disconnect_google_calendar(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    db.query(Availability).filter(
        Availability.user_id == current_user.id,
        Availability.source == "google_calendar",
    ).delete(synchronize_session=False)
    current_user.google_sub = None
    current_user.google_access_token = None
    current_user.google_refresh_token = None
    current_user.google_token_expires_at = None
    db.commit()
    return MessageResponse(message="Google Calendar disconnected and synced slots removed.")


@app.get(
    "/api/calendar/ical",
    response_model=List[IcalCalendarResponse],
    summary="List connected iCal (.ics) calendars for the current user",
)
def list_ical_calendars(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return (
        db.query(UserIcalCalendar)
        .filter(UserIcalCalendar.user_id == current_user.id)
        .order_by(UserIcalCalendar.id)
        .all()
    )


@app.post(
    "/api/calendar/ical/sync",
    response_model=GoogleCalendarSyncResponse,
    summary="Sync availability from one or all iCal (.ics) feed URLs",
)
def sync_ical_url(
    sync_in: IcalSyncRequest = IcalSyncRequest(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not sync_in.ical_url and not current_user.ical_url and not current_user.ical_calendars:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please provide an iCal (.ics) feed URL.",
        )
    try:
        count, start_date, end_date, tz_str = sync_ical_for_user(
            db=db,
            user=current_user,
            ical_url=sync_in.ical_url,
            calendar_name=sync_in.name,
            days_ahead=sync_in.days_ahead,
            window_start=sync_in.window_start,
            window_end=sync_in.window_end,
            min_slot_minutes=sync_in.min_slot_minutes,
            tz_name=sync_in.timezone,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to fetch or parse iCal feed: {exc}",
        )

    return GoogleCalendarSyncResponse(
        synced_slots=count,
        start_date=start_date,
        end_date=end_date,
        timezone=tz_str,
        message=f"Synced {count} free availability slots from iCal feed.",
    )


@app.post(
    "/api/calendar/ical/upload",
    response_model=GoogleCalendarSyncResponse,
    summary="Import availability from an uploaded .ics calendar file",
)
async def upload_ical_file(
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    days_ahead: int = Form(14, ge=1, le=60),
    window_start: time = Form(time(8, 0)),
    window_end: time = Form(time(22, 0)),
    min_slot_minutes: int = Form(30, ge=15, le=240),
    timezone_name: Optional[str] = Form(None, alias="timezone"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if window_start >= window_end:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Window start time must be before window end time.",
        )
    ics_bytes = await file.read()
    if not ics_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded .ics file is empty.",
        )
    cal_name = (name or "").strip() or (
        file.filename[:-4] if file.filename and file.filename.lower().endswith(".ics") else file.filename
    )
    try:
        count, start_date, end_date, tz_str = sync_ical_for_user(
            db=db,
            user=current_user,
            ics_bytes=ics_bytes,
            calendar_name=cal_name,
            days_ahead=days_ahead,
            window_start=window_start,
            window_end=window_end,
            min_slot_minutes=min_slot_minutes,
            tz_name=timezone_name,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not parse .ics file: {exc}",
        )

    return GoogleCalendarSyncResponse(
        synced_slots=count,
        start_date=start_date,
        end_date=end_date,
        timezone=tz_str,
        message=f"Imported {count} free availability slots from .ics file.",
    )


@app.delete(
    "/api/calendar/ical/{calendar_id}",
    response_model=MessageResponse,
    summary="Remove a specific iCal calendar and recompute iCal availability",
)
def delete_ical_calendar(
    calendar_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        removed = remove_ical_calendar_for_user(db=db, user=current_user, calendar_id=calendar_id)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Removed calendar, but failed to re-sync remaining iCal feeds: {exc}",
        )
    if removed is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="iCal calendar not found.",
        )
    return MessageResponse(message="iCal calendar removed and availability updated.")


@app.delete(
    "/api/calendar/ical",
    response_model=MessageResponse,
    summary="Disconnect all saved iCal calendars and remove iCal-synced availability slots",
)
def disconnect_ical_calendar(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    db.query(Availability).filter(
        Availability.user_id == current_user.id,
        Availability.source == "ical",
    ).delete(synchronize_session=False)
    db.query(UserIcalCalendar).filter(
        UserIcalCalendar.user_id == current_user.id,
    ).delete(synchronize_session=False)
    current_user.ical_url = None
    db.commit()
    return MessageResponse(message="iCal feed disconnected and synced slots removed.")


@app.get(
    "/api/users",
    response_model=List[UserResponse],
    summary="List registered users",
)
def list_users(db: Session = Depends(get_db)):
    return db.query(User).order_by(User.id.desc()).all()


if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

app.mount("/media/avatars", StaticFiles(directory=str(UPLOAD_DIR)), name="avatars")
app.mount("/media/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads_media")

@app.get(
    "/api/weather",
    summary="Fetch forecast weather data for a coordinate and hangout date",
)
async def get_weather(
    lat: float = Query(..., ge=-90.0, le=90.0, description="Latitude"),
    lon: float = Query(..., ge=-180.0, le=180.0, description="Longitude"),
    target_date: date = Query(..., alias="date", description="Forecast date (YYYY-MM-DD)"),
    current_user: User = Depends(get_current_user),
):
    return await get_weather_for_date(lat=lat, lon=lon, target_date=target_date)

@app.get("/", include_in_schema=False)
@app.get("/reset-password", include_in_schema=False)
def index():
    index_file = FRONTEND_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return {
        "message": "User Auth API is running. Access /docs for interactive Swagger documentation."
    }