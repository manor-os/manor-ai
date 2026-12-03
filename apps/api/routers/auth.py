"""Authentication endpoints — register, login, current user, OAuth, user management."""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import quote

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from packages.core.database import get_db
from packages.core.models.base import generate_ulid
from packages.core.models.user import Entity, OAuthAccount, User, UserMembership
from packages.core.services.geo_ip import valid_timezone
from packages.core.services.user_avatars import real_avatar_url
from packages.core.services.auth_service import (
    authenticate_user,
    change_password,
    create_access_token,
    COLLABORATOR_NOT_SWITCHABLE,
    COLLABORATOR_ROLE,
    activate_user_membership,
    get_or_create_oauth_user,
    get_user_by_login,
    get_user_membership,
    hash_password,
    invite_user,
    list_user_memberships,
    list_users,
    mark_user_login,
    register_user,
    require_assignable_role,
    update_user_role,
    validate_password_strength,
)
from packages.core.services.totp_service import (
    TwoFactorUnavailableError,
    consume_mfa_challenge,
    create_mfa_challenge,
    disable_2fa,
    load_mfa_challenge,
    record_mfa_challenge_failure,
    setup_2fa,
    verify_and_enable_2fa,
    verify_user_second_factor,
)
from apps.api.deps import get_current_user, request_from_mcp_client, require_plan, security
from packages.core.services import browser_session
from packages.core.i18n import SUPPORTED_LOCALES, get_locale
from packages.core.permissions import (
    legacy_role_for_staff_role,
    user_effective_permission_keys,
    user_staff_role_summary,
)
from packages.core.services.captcha_service import CAPTCHA_ENABLED, verify_captcha
from packages.core.services.auth_rate_limit import (
    check_login_allowed,
    clear_login_failures,
    record_login_failure,
)
from packages.core.services.email_verification_service import (
    create_verification,
    resend_verification,
    verify_email,
)
from packages.core.services.email_service import send_verification_email
from packages.core.services.user_email_proof import (
    email_is_verified, mark_email_verified, provider_verified_claim,
)
from packages.core.services.settings_service import update_user_preferences
from packages.core.config import get_settings
from apps.api.middleware.rate_limit import client_ip

logger = logging.getLogger(__name__)

# Cloud-only auth and hosted-provider conveniences are stripped from OSS export.
_CLOUD_FEATURES_ENABLED = False

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


# ── Schemas ──



def _iana_timezone(value: str | None) -> str | None:
    """Return a known IANA zone that fits ``User.timezone``, else ``None``."""
    zone = valid_timezone(value.strip()) if isinstance(value, str) else None
    return zone if zone and len(zone) <= 50 else None


class RegisterRequest(BaseModel):
    username: str | None = None
    email: str
    password: str
    entity_name: str = ""  # company/organization name
    captcha_token: str | None = None
    invitation_code: str | None = None
    invite_token: str | None = None
    chat_invite_token: str | None = None
    """Required when the platform feature flag
    ``require_invitation_code`` is on. When omitted/empty in that mode,
    the endpoint returns 403. Optional codes still work for bonus
    credits / plan auto-assignment when the flag is off."""
    timezone: str | None = None
    """The device's IANA zone. A hint: an unknown value is dropped, not rejected."""

    @field_validator("timezone", mode="before")
    @classmethod
    def device_timezone(cls, value: object) -> str | None:
        return _iana_timezone(value) if isinstance(value, str) else None


class LoginRequest(BaseModel):
    email: str | None = None
    username: str | None = None
    password: str
    remember_me: bool = False
    totp_code: str | None = None
    captcha_token: str | None = None


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user_id: str
    entity_id: str
    role: str
    is_new: bool = False


class MfaStepUpRequest(BaseModel):
    totp_code: str




class UserResponse(BaseModel):
    id: str
    username: str | None = None
    email: str
    email_verified: bool = False
    display_name: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    phone: str | None = None
    role: str
    permissions: list[str] = []
    staff_role_id: str | None = None
    staff_role_name: str | None = None
    entity_id: str
    avatar_url: str | None = None
    llm_model: str | None = None
    timezone: str
    timezone_user_set: bool = False
    locale: str
    created_at: str | None = None
    memberships: list["UserMembershipResponse"] = []




class SwitchEntityRequest(BaseModel):
    entity_id: str


class UserMembershipResponse(BaseModel):
    entity_id: str
    entity_name: str | None = None
    role: str
    status: str
    staff_id: str | None = None
    is_primary: bool = False
    is_current: bool = False


# ── Endpoints ──

def _username_for(user: User) -> str:
    return user.display_name or user.email.split("@")[0]


def _user_response(
    user: User,
    permissions: list[str] | None = None,
    staff_role_id: str | None = None,
    staff_role_name: str | None = None,
    memberships: list[UserMembershipResponse] | None = None,
) -> UserResponse:
    return UserResponse(
        id=user.id,
        username=_username_for(user),
        display_name=user.display_name,
        email=user.email,
        email_verified=email_is_verified(user),
        first_name=user.first_name,
        last_name=user.last_name,
        phone=user.phone,
        role=user.role,
        permissions=permissions or [],
        staff_role_id=staff_role_id,
        staff_role_name=staff_role_name,
        entity_id=user.entity_id,
        avatar_url=real_avatar_url(user.avatar_url),
        llm_model=user.llm_model,
        timezone=user.timezone,
        timezone_user_set=bool(user.timezone_user_set),
        locale=user.locale,
        created_at=user.created_at.isoformat() if user.created_at else None,
        memberships=memberships or [],
    )


UserResponse.model_rebuild()


async def _membership_responses(
    db: AsyncSession,
    user: User,
) -> list[UserMembershipResponse]:
    rows = await list_user_memberships(db, user, include_collaborator=False)
    return [
        UserMembershipResponse(
            entity_id=membership.entity_id,
            entity_name=entity.name if entity else None,
            role=membership.role,
            status=membership.status,
            staff_id=membership.staff_id,
            is_primary=bool(membership.is_primary),
            is_current=membership.entity_id == user.entity_id,
        )
        for membership, entity in rows
    ]


async def _register_from_staff_invite(
    db: AsyncSession,
    *,
    req: RegisterRequest,
) -> tuple[User, Entity]:
    from apps.api.routers.permissions import (
        _find_pending_invite_staff,
        _redeem_staff_invite_for_user,
    )

    invite_token = (req.invite_token or "").strip()
    staff = await _find_pending_invite_staff(db, invite_token)
    if staff is None:
        raise HTTPException(400, "Invalid or expired invite token.")
    if not staff.email:
        raise HTTPException(400, "Invite has no email on file; cannot accept.")

    email = req.email.strip().lower()
    invited_email = staff.email.strip().lower()
    if email != invited_email:
        raise HTTPException(403, "Invite is for a different email address.")

    existing = (await db.execute(
        select(User).where(
            func.lower(User.email) == email,
            User.deleted_at.is_(None),
        )
    )).scalar_one_or_none()
    if existing is not None:
        if existing.entity_id == staff.entity_id:
            raise HTTPException(409, "Account already exists. Sign in to accept this invitation.")
        raise HTTPException(409, "A user with that email already exists in another organization.")

    entity = await db.get(Entity, staff.entity_id)
    if entity is None:
        raise HTTPException(400, "Invite organization no longer exists.")

    role_name = await legacy_role_for_staff_role(
        db,
        staff.role_id,
        staff.entity_id,
        default="member",
    )
    display_name = (req.username or "").strip() or staff.name or email.split("@")[0]
    user = User(
        id=generate_ulid(),
        entity_id=staff.entity_id,
        email=email,
        display_name=display_name,
        password_hash=hash_password(req.password),
        role=role_name,
        status="active",
    )
    db.add(user)
    await db.flush()

    await _redeem_staff_invite_for_user(
        db,
        token=invite_token,
        user=user,
        name=display_name,
    )
    return user, entity








@router.post("/register")
async def register(req: RegisterRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """Register a new user + entity. If email verification is enabled, returns pending status.

    Invitation-code gate: when the platform feature flag
    ``require_invitation_code`` is on, callers MUST pass a valid code
    or the endpoint returns 403. Codes are validated BEFORE the user
    is created so a bad code doesn't leave a half-baked row behind;
    redemption (use-counter increment + bonus credits + plan assign)
    runs AFTER user/entity creation so it can reference the new IDs.
    """
    try:
        validate_password_strength(req.password)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    if CAPTCHA_ENABLED:
        if not req.captcha_token:
            raise HTTPException(400, "Captcha token is required")
        remote_ip = request.client.host if request and request.client else None
        if not await verify_captcha(req.captcha_token, remote_ip):
            raise HTTPException(400, "Captcha verification failed")


    if (req.invite_token or "").strip():
        user, entity = await _register_from_staff_invite(db, req=req)
        user.locale = get_locale()
        if req.timezone:
            user.timezone = req.timezone
        mark_user_login(user, source="auth.register_invite")
        # A following request must see the account before we issue its token.
        await db.commit()
        token = create_access_token(
            user.id, entity.id, user.role, token_version=user.token_version,
        )
        return TokenResponse(
            access_token=token,
            user_id=user.id,
            entity_id=entity.id,
            role=user.role,
            is_new=True,
        )

    # ── Invitation code gate (validate up front) ──────────────────────
    from packages.core.services.invitation_codes import (
        InvitationCodeError,
        is_required as invite_required,
        validate_code as validate_invite,
        redeem_code as redeem_invite,
    )
    invite_row = None
    code_str = (req.invitation_code or "").strip()
    chat_invite_token = (req.chat_invite_token or "").strip()
    allow_chat_signup = False
    if chat_invite_token:
        from packages.core.services.chat_room_invites import valid_chat_registration_invite
        allow_chat_signup = await valid_chat_registration_invite(db, chat_invite_token, req.email)
        if not allow_chat_signup:
            raise HTTPException(403, "Chat invitation is invalid or does not match this email")
    must_have_code = await invite_required(db)
    if code_str:
        try:
            invite_row = await validate_invite(db, code_str)
        except InvitationCodeError as e:
            raise HTTPException(403, str(e))
    elif must_have_code and not allow_chat_signup:
        raise HTTPException(
            403,
            "Registration is invite-only right now. Enter your invitation code to continue.",
        )

    try:
        user, entity = await register_user(
            db,
            email=req.email.strip().lower(),
            password=req.password,
            entity_name=req.entity_name,
            display_name=(req.username or "").strip(),
        )
        user.locale = get_locale()
        if req.timezone:
            user.timezone = req.timezone
    except ValueError as e:
        # If email already registered but pending verification, resend code
        if "already registered" in str(e) and _CLOUD_FEATURES_ENABLED:
            existing = (await db.execute(
                select(User).where(
                    User.email == req.email.strip().lower(),
                    User.deleted_at.is_(None),
                ).with_for_update().execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if existing and existing.status == "pending":
                # Update password to whatever they typed this time
                existing.password_hash = hash_password(req.password)
                await db.flush()
                # Redeem invite if not already redeemed for this user
                if invite_row is not None:
                    from packages.core.models.invitation_code import InvitationCodeRedemption
                    already_redeemed = (await db.execute(
                        select(InvitationCodeRedemption).where(
                            InvitationCodeRedemption.user_id == existing.id,
                            InvitationCodeRedemption.code == invite_row.code,
                        )
                    )).scalar_one_or_none()
                    if not already_redeemed:
                        from packages.core.models.user import Entity
                        entity = (await db.execute(
                            select(Entity).where(Entity.id == existing.entity_id)
                        )).scalar_one()
                        await redeem_invite(db, invite_row, user=existing, entity=entity)
                # Persist the new password before issuing a verifier bound to it.
                await db.commit()
                code = await create_verification(
                    existing.email,
                    existing.id,
                    password_hash=existing.password_hash,
                )
                await send_verification_email(existing.email, code)
                return {
                    "requires_verification": True,
                    "is_new": False,
                    "email": existing.email,
                    "message": "Verification code resent to your email",
                }
        detail = str(e)
        if "already registered" in detail:
            detail = detail.replace("already registered", "already taken")
        raise HTTPException(400, detail)

    # Redeem the invite (if any) inside the same transaction as the
    # signup so a failed redemption (e.g. plan disappeared mid-request)
    # rolls back user/entity too — better than a half-applied state.
    if invite_row is not None:
        try:
            await redeem_invite(db, invite_row, user=user, entity=entity)
        except InvitationCodeError as e:
            raise HTTPException(403, str(e))


    if _CLOUD_FEATURES_ENABLED:
        user.status = "pending"
        # Verification must not become usable before its account is committed.
        await db.commit()
        code = await create_verification(
            user.email,
            user.id,
            password_hash=user.password_hash,
        )
        await send_verification_email(user.email, code)
        return {
            "requires_verification": True,
            "is_new": True,
            "email": user.email,
            "message": "Verification code sent to your email",
        }

    mark_user_login(user, source="auth.register")
    # get_db's teardown can run after the success response has been sent.
    await db.commit()
    token = create_access_token(
        user.id, entity.id, user.role, token_version=user.token_version,
    )
    return TokenResponse(
        access_token=token,
        user_id=user.id,
        entity_id=entity.id,
        role=user.role,
        is_new=True,
    )


# ── Email Verification Schemas ──

class VerifyEmailRequest(BaseModel):
    email: str
    code: str
    remember_me: bool = False


class ResendVerificationRequest(BaseModel):
    email: str


# ── Email Verification Endpoints ──

@router.post("/verify-email")
async def verify_email_endpoint(
    req: VerifyEmailRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Verify email with an 8-character alphanumeric code and return a JWT."""
    ok = await verify_email(db, req.email, req.code)
    if not ok:
        raise HTTPException(400, "Invalid or expired verification code")

    from packages.core.services.auth_service import get_user_by_email
    user = await get_user_by_email(db, req.email)
    if not user:
        raise HTTPException(400, "User not found")

    if user.totp_enabled:
        # The email code proved the address; the session still needs the second factor.
        await db.commit()
        return await _mfa_challenge_response(
            user, remember=req.remember_me, source="auth.verify_email",
        )

    mark_user_login(user, source="auth.verify_email")
    await browser_session.issue_session(db, request, response, user, remember=req.remember_me)
    # Activation must be durable and visible before issuing a token or sending welcome.
    await db.commit()

    from packages.core.services.email_service import send_welcome_email
    await send_welcome_email(req.email, user.display_name or req.email.split("@")[0])

    from packages.core.services.workspace_recommendations import schedule_workspace_recommendations
    schedule_workspace_recommendations(user.id)

    token = create_access_token(
        user.id, user.entity_id, user.role, token_version=user.token_version,
    )
    return TokenResponse(
        access_token=token,
        user_id=user.id,
        entity_id=user.entity_id,
        role=user.role,
    )


@router.post("/resend-verification")
async def resend_verification_endpoint(
    req: ResendVerificationRequest,
    db: AsyncSession = Depends(get_db),
):
    """Resend verification code to email."""
    from packages.core.services.auth_service import get_user_by_email
    user = await get_user_by_email(db, req.email)
    if not user or user.status != "pending":
        return {"message": "If that email is pending verification, a new code has been sent."}

    code = await resend_verification(
        req.email,
        user.id,
        password_hash=user.password_hash,
    )
    if code:
        await send_verification_email(req.email, code)
    return {"message": "If that email is pending verification, a new code has been sent."}


class ConfirmCurrentEmailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=64)


def _email_proof_response(user: User) -> dict:
    return {"email": user.email, "email_verified": email_is_verified(user)}


def _email_proof_error(exc) -> HTTPException:
    headers = {"Cache-Control": "no-store"}
    if exc.retry_after:
        headers["Retry-After"] = str(exc.retry_after)
    return HTTPException(exc.status, exc.code, headers=headers)


@router.get("/me/email-verification")
async def current_email_verification(
    response: Response, user: User = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    return _email_proof_response(user)


@router.post("/me/email-verification/send")
async def send_current_email_verification(
    request: Request, response: Response,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    from packages.core.services import authenticated_email_verification as proof

    response.headers["Cache-Control"] = "no-store"
    try:
        current, code = await proof.issue(db, user, client_ip(request))
    except proof.EmailProofError as exc:
        raise _email_proof_error(exc) from None
    await db.commit()
    if code:
        try:
            sent = await send_verification_email(current.email, code)
        except Exception:
            sent = False
        if not sent:
            raise HTTPException(503, "email_verification_delivery_unavailable",
                                headers={"Cache-Control": "no-store"})
    return {**_email_proof_response(current), "sent": bool(code)}


@router.post("/me/email-verification/confirm")
async def confirm_current_email_verification(
    req: ConfirmCurrentEmailRequest, request: Request, response: Response,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    from packages.core.services import authenticated_email_verification as proof

    response.headers["Cache-Control"] = "no-store"
    try:
        current = await proof.confirm(db, user, client_ip(request), req.code)
    except proof.EmailProofError as exc:
        raise _email_proof_error(exc) from None
    await db.commit()
    # This endpoint never changes status, authenticates an MFA challenge, or mints JWTs.
    return _email_proof_response(current)


@router.post("/login")
async def login(req: LoginRequest, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    """Authenticate and return JWT. If 2FA is enabled, requires totp_code."""
    if CAPTCHA_ENABLED:
        if not req.captcha_token:
            raise HTTPException(400, "Captcha token is required")
        remote_ip = request.client.host if request.client else None
        if not await verify_captcha(req.captcha_token, remote_ip):
            raise HTTPException(400, "Captcha verification failed")

    login_id = (req.email or req.username or "").strip()
    if not login_id:
        raise HTTPException(400, "Email or username is required")

    resolved_client_ip = client_ip(request)
    rate_decision = await check_login_allowed(login_id, resolved_client_ip)
    if not rate_decision.allowed:
        raise HTTPException(
            429,
            "Too many login attempts. Try again later.",
            headers={"Retry-After": str(rate_decision.retry_after)},
        )

    user = await authenticate_user(db, email=login_id, password=req.password)
    if not user:
        failure_decision = await record_login_failure(login_id, resolved_client_ip)
        if not failure_decision.allowed:
            raise HTTPException(
                429,
                "Too many login attempts. Try again later.",
                headers={"Retry-After": str(failure_decision.retry_after)},
            )
        # If this is an OAuth-only account, provide a clear next step.
        existing = await get_user_by_login(db, login_id, include_deleted=True)
        if existing and existing.deleted_at is not None:
            # Account is in the soft-delete trash window. If the
            # password matches, redirect to the restore flow rather
            # than surfacing a misleading "invalid credentials" error.
            from packages.core.services.auth_service import verify_password as _vp
            from packages.core.services.user_lifecycle import USER_PURGE_GRACE_DAYS
            if _vp(req.password, existing.password_hash):
                return {
                    "requires_restore": True,
                    "email": existing.email,
                    "grace_days": USER_PURGE_GRACE_DAYS,
                }
            # Wrong password on a deleted account → fall through to
            # the generic 401 below (don't leak deletion state).
        if existing:
            has_password_login = (
                isinstance(existing.password_hash, str)
                and existing.password_hash.startswith(("$2a$", "$2b$", "$2y$"))
            )
            if not has_password_login:
                providers = (
                    await db.execute(
                        select(OAuthAccount.provider).where(OAuthAccount.user_id == existing.id)
                    )
                ).scalars().all()
                if providers:
                    provider_list = ", ".join(sorted(set(providers)))
                    raise HTTPException(
                        400,
                        f"This account uses {provider_list} sign-in. Please use OAuth login or reset your password first.",
                    )
        raise HTTPException(401, "Invalid email/username or password")

    # Check email verification
    if _CLOUD_FEATURES_ENABLED and user.status == "pending":
        from packages.core.database_runtime import release_read_transaction

        await release_read_transaction(db)
        code = await create_verification(
            user.email,
            user.id,
            password_hash=user.password_hash,
        )
        await send_verification_email(user.email, code)
        return {"requires_verification": True, "email": user.email}

    # Check 2FA
    if user.totp_enabled:
        if not req.totp_code:
            return {"requires_2fa": True, "user_id": user.id}
        if not await _second_factor_ok(db, user, req.totp_code):
            await record_login_failure(login_id, resolved_client_ip)
            raise HTTPException(401, "Invalid 2FA code")

    await clear_login_failures(login_id)
    mark_user_login(user, source="auth.login")
    await browser_session.issue_session(db, request, response, user, remember=req.remember_me, mfa_authenticated=bool(user.totp_enabled))
    token = create_access_token(
        user.id,
        user.entity_id,
        user.role,
        remember=req.remember_me,
        token_version=user.token_version,
        mfa_authenticated=bool(user.totp_enabled),
    )
    return TokenResponse(
        access_token=token,
        user_id=user.id,
        entity_id=user.entity_id,
        role=user.role,
    )


class RefreshSessionRequest(BaseModel):
    entity_id: str | None = None


async def _leave_collaborator_company(db: AsyncSession, session, user: User) -> None:
    """Keep a browser session in the person's own company.

    A provider works in a customer Workspace only through a scoped session
    minted from home; a collaborator membership is never a company to sign in
    to. A session parked there (a legacy switch, or a requested entity_id)
    returns to the company sync moved User.entity_id back to, or to the
    first remaining real membership.
    """
    from packages.core.services.external_collaboration_access import (
        COLLABORATOR_MEMBERSHIP_ROLE,
        home_membership,
    )

    role = await db.scalar(
        select(UserMembership.role).where(
            UserMembership.user_id == user.id, UserMembership.entity_id == session.entity_id
        )
    )
    if role != COLLABORATOR_MEMBERSHIP_ROLE:
        return
    # The persisted company when it is one of the person's own, else their
    # first remaining real membership: never another collaborator one.
    own = await db.scalar(
        select(UserMembership.entity_id).where(
            UserMembership.user_id == user.id,
            UserMembership.entity_id == user.entity_id,
            UserMembership.entity_id != session.entity_id,
            UserMembership.role != COLLABORATOR_MEMBERSHIP_ROLE,
            UserMembership.status == "active",
            UserMembership.deleted_at.is_(None),
        )
    )
    if own is None:
        home = await home_membership(db, user.id, session.entity_id)
        own = home.entity_id if home is not None else None
    if own is not None:
        session.entity_id = own


@router.post("/session/refresh", response_model=TokenResponse)
async def refresh_browser_session(
    req: RefreshSessionRequest, request: Request, response: Response,
    db: AsyncSession = Depends(get_db),
):
    try:
        session, user, secret = await browser_session.rotate_session(db, request)
        if req.entity_id:
            session.entity_id = req.entity_id
        await _leave_collaborator_company(db, session, user)
        # Reuse the normal live account, membership, entity and MFA admission.
        probe = create_access_token(user.id, session.entity_id, user.role,
                                    token_version=user.token_version,
                                    mfa_authenticated=session.mfa_authenticated)
        current = await get_current_user(request, HTTPAuthorizationCredentials(scheme="Bearer", credentials=probe), db)
        token = create_access_token(current.id, current.entity_id, current.role,
                                    token_version=current.token_version,
                                    mfa_authenticated=session.mfa_authenticated)
        await db.commit()
        browser_session.set_cookie(request, response, session, secret)
        return TokenResponse(access_token=token, user_id=current.id, entity_id=current.entity_id, role=current.role)
    except HTTPException as error:
        await db.rollback()
        failed = JSONResponse({"detail": error.detail}, status_code=error.status_code)
        browser_session.clear_cookie(failed)
        return failed


@router.post("/logout", status_code=204)
async def logout(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    db: AsyncSession = Depends(get_db),
):
    """Revoke login authority even after the browser's access token expires."""
    user = None
    if credentials:
        try:
            user = await get_current_user(request, credentials, db)
        except HTTPException as error:
            if error.status_code != 401:
                raise
    if user is None and request.cookies.get(browser_session.COOKIE):
        browser_session.require_browser_origin(request)
        try:
            _, user, _, _ = await browser_session.load_session(db, request)
        except HTTPException:
            user = None
    if user is not None:
        # Lock and update the actual User row, never the selected-company overlay.
        version = await db.scalar(select(User.token_version).where(User.id == user.id).with_for_update())
        user.token_version = int(version or 0) + 1
        await db.commit()
    response = Response(status_code=204)
    browser_session.clear_cookie(response)
    return response


@router.post("/renew", response_model=TokenResponse)
async def renew_session(
    request: Request,
    user: User = Depends(get_current_user),
):
    """Slide an active user's short-lived access-token window.

    The current bearer token must still be valid, so an idle/expired browser
    cannot revive itself. ``get_current_user`` also re-checks account status,
    membership, and ``token_version`` before this handler runs. Support
    impersonation sessions keep their separate hard expiry and are never
    renewable through this endpoint.
    """
    claims = getattr(request.state, "auth_claims", {}) or {}
    if claims.get("typ") == "impersonation":
        raise HTTPException(403, "Support sessions cannot be renewed")

    # ``get_current_user`` resolves the membership carried by the token without
    # mutating it, so these values reflect current server-side membership data
    # rather than trusting possibly stale role claims during renewal.
    entity_id = str(user.entity_id)
    role = str(user.role)
    mfa_authenticated = "mfa" in {
        str(method).strip().lower() for method in claims.get("amr", [])
    }
    token = create_access_token(
        user.id,
        entity_id,
        role,
        token_version=user.token_version,
        mfa_authenticated=mfa_authenticated,
    )
    return TokenResponse(
        access_token=token,
        user_id=user.id,
        entity_id=entity_id,
        role=role,
    )

@router.post("/mfa/step-up", response_model=TokenResponse)
async def mfa_step_up(
    req: MfaStepUpRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Verify TOTP for the current session and mint an MFA-bound token."""
    if not user.totp_enabled:
        raise HTTPException(403, "TOTP is not enabled for this account")
    resolved_client_ip = client_ip(request)
    await _require_second_factor_budget(user, resolved_client_ip)
    if not await _second_factor_ok(db, user, req.totp_code):
        await record_login_failure(user.email, resolved_client_ip)
        raise HTTPException(401, "Invalid 2FA code")
    await db.commit()
    token = create_access_token(
        user.id,
        user.entity_id,
        user.role,
        token_version=user.token_version,
        mfa_authenticated=True,
    )
    return TokenResponse(
        access_token=token,
        user_id=user.id,
        entity_id=user.entity_id,
        role=user.role,
    )


@router.get("/me", response_model=UserResponse)
async def me(
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get current authenticated user."""
    staff_role_id, staff_role_name, _ = await user_staff_role_summary(
        db,
        user.id,
        user.entity_id,
    )
    permissions = sorted(await user_effective_permission_keys(
        db,
        user.id,
        user.entity_id,
        user.role,
    ))
    return _user_response(
        user,
        permissions=permissions,
        staff_role_id=staff_role_id,
        staff_role_name=staff_role_name,
        memberships=await _membership_responses(db, user),
    )


@router.post("/entities/switch", response_model=TokenResponse)
async def switch_entity(
    req: SwitchEntityRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    entity_id = (req.entity_id or "").strip()
    if not entity_id:
        raise HTTPException(400, "entity_id is required")
    membership = await get_user_membership(db, user=user, entity_id=entity_id)
    if not membership or membership.status != "active":
        raise HTTPException(403, "You do not have an active membership in this company.")
    if membership.role == COLLABORATOR_ROLE:
        raise HTTPException(403, COLLABORATOR_NOT_SWITCHABLE)
    await activate_user_membership(db, user=user, membership=membership)
    # A verified second factor survives a company switch, as it does /renew.
    claims = getattr(request.state, "auth_claims", {}) or {}
    token = create_access_token(
        user.id,
        membership.entity_id,
        membership.role,
        token_version=user.token_version,
        mfa_authenticated="mfa" in {str(method).strip().lower() for method in claims.get("amr", [])},
    )
    return TokenResponse(
        access_token=token,
        user_id=user.id,
        entity_id=membership.entity_id,
        role=membership.role,
    )




# ── Profile Update Schemas ──

class UpdateProfileRequest(BaseModel):
    display_name: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    phone: str | None = None
    timezone: str | None = None
    timezone_source: Literal["user", "device"] | None = None
    """``device``: a client syncing its zone; ignored once the user chose one."""
    locale: str | None = None
    expected_locale: str | None = None
    llm_model: str | None = None

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        zone = _iana_timezone(value)
        if zone is None:
            raise ValueError("Unknown timezone")
        return zone

    @field_validator("locale", "expected_locale")
    @classmethod
    def validate_locale(cls, value: str | None) -> str | None:
        if value is None:
            return None
        locale = value.strip().lower().replace("_", "-").split("-", 1)[0]
        if locale not in SUPPORTED_LOCALES:
            raise ValueError("Unsupported language")
        return locale


# ── Profile Update Endpoints ──

@router.put("/me", response_model=UserResponse)
async def update_profile(
    req: UpdateProfileRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update the current user's profile."""
    updates = req.model_dump(exclude_none=True, exclude={"expected_locale", "timezone_source"})
    if not updates:
        raise HTTPException(400, "No fields to update")
    if req.expected_locale is not None and "locale" not in updates:
        raise HTTPException(400, "Expected language requires a language update")
    if req.timezone_source is not None and "timezone" not in updates:
        raise HTTPException(400, "Timezone source requires a timezone")
    if "timezone" in updates:
        from packages.core.services.calendar_settings_lock import (
            lock_calendar_settings_user,
        )

        locked_user = await lock_calendar_settings_user(db, user.id)
        if not locked_user:
            raise HTTPException(404, "User not found")
        user = locked_user
        if req.timezone_source == "device":
            # Checked under the row lock: a choice made on another device wins.
            if user.timezone_user_set or user.timezone == updates["timezone"]:
                del updates["timezone"]
        else:
            user.timezone_user_set = True
    if req.expected_locale is not None:
        # Device-language sync must not overwrite a choice made after its GET /me.
        current_locale = await db.scalar(
            select(User.locale)
            .where(User.id == user.id, User.deleted_at.is_(None))
            .with_for_update()
        )
        if current_locale is None:
            raise HTTPException(404, "User not found")
        if current_locale != req.expected_locale:
            raise HTTPException(409, "The account language changed")
        # Refresh only locale: auth binds entity/role to the current membership.
        set_committed_value(user, "locale", current_locale)
    for key, value in updates.items():
        setattr(user, key, value)
    await db.flush()
    if "timezone" in updates:
        calendar_settings = (user.preferences or {}).get("calendar_settings")
        if isinstance(calendar_settings, dict):
            synced_calendar_settings = {**calendar_settings, "timezone": user.timezone}
            await update_user_preferences(db, user.id, {"calendar_settings": synced_calendar_settings})
        try:
            from packages.core.briefing.scheduling import sync_user_briefing_schedules

            await sync_user_briefing_schedules(db, user)
        except Exception as exc:
            logger.warning("failed to sync briefing schedules after timezone update: %s", exc)
    return _user_response(user)


@router.post("/me/avatar")
async def upload_avatar(
    file: UploadFile,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Upload avatar image. Stores via JuiceFS or base64 fallback."""
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(400, "File must be an image")

    import uuid

    raw_ext = file.filename.rsplit(".", 1)[-1] if file.filename and "." in file.filename else "jpg"
    ext = "".join(ch for ch in raw_ext.lower() if ch.isalnum())[:10] or "jpg"
    content = await file.read()

    from packages.core.services.upload_security import UploadSecurityError, inspect_upload_content
    try:
        await inspect_upload_content(
            content,
            filename=file.filename or f"avatar.{ext}",
            declared_content_type=file.content_type,
            allowed_extensions={".avif", ".gif", ".jpeg", ".jpg", ".png", ".webp"},
        )
    except UploadSecurityError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc

    from packages.core.services.entity_fs import (
        EntityFilesystemError,
        is_fs_enabled,
        write_entity_file_atomic,
    )
    if is_fs_enabled():
        fname = f"{uuid.uuid4().hex}.{ext}"
        try:
            write_entity_file_atomic(
                user.entity_id,
                f"avatars/{fname}",
                content,
                expected_size=len(content),
            )
        except EntityFilesystemError as exc:
            raise HTTPException(
                503,
                f"Entity filesystem is not available: {exc}",
            ) from exc
        from packages.core.services.generated_file_refs import entity_fs_open_url

        avatar_url = entity_fs_open_url(user.entity_id, f"avatars/{fname}")
    else:
        import base64
        b64 = base64.b64encode(content).decode()
        avatar_url = f"data:{file.content_type};base64,{b64}"

    user.avatar_url = avatar_url
    await db.flush()
    return {"avatar_url": avatar_url}


# ── AI Model Config ──

@router.get("/models/catalog")
async def get_model_catalog(db: AsyncSession = Depends(get_db)):
    """Return available AI models grouped by role.

    Admin-disabled models are filtered out and admin default overrides
    applied, so the picker only ever offers what the platform allows.
    """
    from packages.core.services.model_gateway import model_provider_catalog
    from packages.core.services.model_pricing_gateway import pricing_catalog
    from packages.core.services.model_settings import (
        effective_catalog,
        effective_defaults,
        get_model_settings_cached,
    )

    settings = await get_model_settings_cached(db)
    return {
        "catalog": effective_catalog(settings),
        "defaults": effective_defaults(settings),
        "providers": model_provider_catalog(),
        "pricing": pricing_catalog(),
    }


@router.get("/me/models")
async def get_my_models(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the user's selected models per role."""
    from packages.core.constants.models import DEFAULTS
    from packages.core.services.model_resolver import resolve_model_for_user

    entity = await _save_role_keys_moved(db, user, await _load_current_entity(db, user))
    entity_settings = entity.settings if entity else {}

    resolved = {}
    for role in DEFAULTS:
        resolved[role] = await resolve_model_for_user(
            role,
            user_id=user.id,
            entity_id=user.entity_id,
            db=db,
        )

    return {
        "models": resolved,
        "user_models": {},
        "entity_models": (entity_settings.get("models") or {}),
        "can_manage_byok": await _can_manage_entity_byok(db, user),
    }


class UpdateModelsRequest(BaseModel):
    models: dict  # {"primary": "openai/gpt-5.6-luna", "worker": "deepseek/deepseek-v4-flash", ...}


@router.put("/me/models")
async def update_my_models(
    req: UpdateModelsRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update catalog model selections without changing saved BYOK credentials.

    A BYOK credential is bound to the exact model it was tested with. Selecting
    another model keeps that credential available for later, while the runtime
    ignores it until the bound model is selected again.
    """
    from packages.core.constants.models import DEFAULTS
    from packages.core.services.audit_service import log_action
    from packages.core.services.model_settings import (
        effective_catalog,
        get_model_settings_cached,
    )

    # Validate against the effective catalog so admin-disabled models
    # can't be saved as a preference.
    catalog = effective_catalog(await get_model_settings_cached(db))
    entity = await _require_entity_byok_manager(db, user)

    updates: dict[str, str] = {}
    for role, raw_model in (req.models or {}).items():
        role_key = str(role or "").strip()
        model_id = str(raw_model or "").strip()
        if role_key not in DEFAULTS:
            raise HTTPException(status_code=400, detail=f"Unknown model role: {role_key or '(empty)'}")
        if not model_id:
            raise HTTPException(status_code=400, detail=f"Model id is required for role: {role_key}")

        catalog_ids = {str(item.get("id")) for item in catalog.get(role_key, []) if item.get("id")}
        if catalog_ids and model_id not in catalog_ids:
            raise HTTPException(
                status_code=400,
                detail=f"Model {model_id} is not available for role: {role_key}",
            )
        updates[role_key] = model_id

    entity = await _lock_entity(db, entity.id)
    settings = _with_role_keys_moved(await _effective_entity_settings(db, entity))
    existing_models = dict(settings.get("models") or {})
    changed = {
        role: {"old": existing_models.get(role), "new": model_id}
        for role, model_id in updates.items()
        if existing_models.get(role) != model_id
    }
    settings["models"] = {**existing_models, **updates}
    from packages.core.services.byok_provider_keys import with_role_key

    # Picking a Manor catalog model drops the saved key the role picked.
    for role in updates:
        settings = with_role_key(settings, role, None)
    entity.settings = settings

    if changed:
        await log_action(
            db,
            entity_id=user.entity_id,
            user_id=user.id,
            action="entity.models.update",
            resource_type="entity",
            resource_id=entity.id,
            details={
                "changes": changed,
                "user_agent": request.headers.get("user-agent", "")[:300],
            },
            ip_address=request.client.host if request.client else None,
        )

    await db.flush()
    return {"models": settings["models"], "changed": changed}


# ── LLM API Key Config ──

async def _can_manage_entity_byok(db: AsyncSession, user: User) -> bool:
    from packages.core.permissions import effective_user_role_name
    from packages.core.services.actor_authorization import AuthenticatedUserCredential

    # Support reads must not trigger the owner's credential migration either.
    if AuthenticatedUserCredential.from_user(user).impersonation_session_id:
        return False

    return await effective_user_role_name(db, user) == "owner"


async def _load_current_entity(db: AsyncSession, user: User) -> Entity:
    entity = (await db.execute(
        select(Entity).where(Entity.id == user.entity_id)
    )).scalar_one_or_none()
    if entity is None:
        raise HTTPException(status_code=404, detail="Organization not found.")
    return entity


async def _require_entity_byok_manager(db: AsyncSession, user: User) -> Entity:
    if not await _can_manage_entity_byok(db, user):
        raise HTTPException(status_code=403, detail="Only the organization owner can manage model provider keys.")
    return await _load_current_entity(db, user)


def _require_entity_byok_plan(entity: Entity) -> None:
    """Reject new BYOK configuration when the active cloud plan locks it."""
    from packages.core.services.model_resolver import byok_allowed_for_plan

    if not byok_allowed_for_plan(getattr(entity, "plan_id", None)):
        raise HTTPException(
            status_code=403,
            detail=(
                "Using your own provider API key is not available on the Free "
                "plan. Upgrade your plan to add provider keys and custom model "
                "endpoints."
            ),
        )


async def _legacy_owner_preferences(db: AsyncSession, entity_id: str) -> dict:
    from packages.core.services.model_resolver import load_entity_owner_preferences

    return await load_entity_owner_preferences(db, entity_id) or {}


async def _effective_entity_settings(db: AsyncSession, entity: Entity) -> dict:
    from packages.core.services.byok_provider_keys import entity_key_store_is_authoritative

    settings = dict(entity.settings or {})
    if (
        entity_key_store_is_authoritative(settings)
        or settings.get("llm_api_key") or settings.get("llm_api_keys") or settings.get("llm_provider_keys")
    ):
        return settings
    owner_prefs = await _legacy_owner_preferences(db, entity.id)
    if owner_prefs.get("llm_api_key") or owner_prefs.get("llm_api_keys"):
        merged = dict(settings)
        for key in (
            "llm_api_key",
            "llm_base_url",
            "llm_api_keys",
            "llm_base_urls",
            "llm_api_key_models",
            "llm_model_limits",
        ):
            if key in owner_prefs and key not in merged:
                merged[key] = owner_prefs[key]
        return merged
    return settings

@router.get("/me/llm-config")
async def get_llm_config(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get the current entity's LLM API key config (key is masked)."""
    entity = await _save_role_keys_moved(db, user, await _load_current_entity(db, user))
    # A member's view shows the keys where the owner's next visit moves them.
    prefs = _with_role_keys_moved(await _effective_entity_settings(db, entity))
    from packages.core.services.model_resolver import byok_allowed_for_plan, sanitize_llm_api_key
    def _visible_native_key(value: str | None) -> str:
        key = sanitize_llm_api_key(str(value or ""), "stored_user_api_key")
        return key if key and not key.startswith("sk-or-") else ""

    raw_key = prefs.get("llm_api_key", "")
    visible_key = _visible_native_key(raw_key)
    has_key = bool(visible_key)
    masked = (visible_key[:4] + "****" + visible_key[-4:]) if len(visible_key) > 8 else ("****" if visible_key else "")
    role_keys = prefs.get("llm_api_keys") or {}
    masked_role_keys = {
        role: (visible[:4] + "****" + visible[-4:] if len(visible) > 8 else "****")
        for role, key in role_keys.items()
        if (visible := _visible_native_key(str(key)))
    }
    role_base_urls = {
        role: url
        for role, url in (prefs.get("llm_base_urls") or {}).items()
        if role in masked_role_keys
    }
    role_api_key_models = {
        role: model
        for role, model in (prefs.get("llm_api_key_models") or {}).items()
        if role in masked_role_keys and str(model or "").strip()
    }
    from packages.core.services.model_resolver import model_limits_from_settings

    role_model_limits = {
        role: limits
        for role, model in role_api_key_models.items()
        if (limits := model_limits_from_settings(prefs, role, str(model).strip()))
    }
    from packages.core.services.byok_provider_keys import custom_endpoints, role_key_bindings

    for role, entry in (prefs.get("llm_model_limits") or {}).items():
        if role not in role_model_limits and isinstance(entry, dict):
            limits = model_limits_from_settings(prefs, role, str(entry.get("model") or "").strip())
            if limits:
                role_model_limits[role] = limits
    byok_allowed = byok_allowed_for_plan(getattr(entity, "plan_id", None))
    provider_keys = _provider_key_listing(prefs)
    endpoints = [
        {
            "id": endpoint_id,
            "name": entry["name"],
            "base_url": entry["base_url"],
            "masked": _mask_key(entry["api_key"]),
            "updated_at": entry["updated_at"] or None,
        }
        for endpoint_id, entry in custom_endpoints(prefs).items()
    ]
    role_provider_keys = await _role_provider_keys(db, user, prefs)
    return {
        "provider_keys": provider_keys,
        "provider_key_options": _provider_key_options(),
        "custom_endpoints": endpoints,
        "role_keys": role_key_bindings(prefs),
        "role_provider_keys": role_provider_keys,
        "has_api_key": has_key,
        "llm_api_key": masked if has_key else "",
        "llm_base_url": prefs.get("llm_base_url", "") if has_key else "",
        "role_api_keys": masked_role_keys,
        "role_base_urls": role_base_urls,
        "role_api_key_models": role_api_key_models,
        "role_model_limits": role_model_limits,
        "byok_allowed": byok_allowed,
        "byok_effective": byok_allowed
        and (has_key or bool(masked_role_keys) or bool(provider_keys) or bool(endpoints)),
        "can_manage_byok": await _can_manage_entity_byok(db, user),
        "scope": "entity",
    }


class RoleKeyModelRequest(BaseModel):
    """A chat role's custom model run on one saved key."""

    role: str
    model: str
    # "provider:<provider>" or "endpoint:<endpoint id>".
    key: str
    test_token: str | None = None
    context_window_tokens: int | None = None
    max_output_tokens: int | None = None


async def _resolve_role_model_for_user(db: AsyncSession, user: User, role: str) -> str:
    from packages.core.services.model_resolver import resolve_model_for_user

    return await resolve_model_for_user(role, user_id=user.id, entity_id=user.entity_id, db=db)


def _catalog_model_provider(model: str) -> str | None:
    if not model or "/" not in model:
        return None
    return model.split("/", 1)[0].strip().lower() or None


def _is_catalog_model(role: str, model: str) -> bool:
    from packages.core.constants.models import CATALOG
    return any(str(item.get("id") or "") == model for item in CATALOG.get(role, []))


# Chat roles whose catalog keys are saved per provider.
_PROVIDER_KEY_ROLES = frozenset({"primary", "worker"})


# Grok keys are saved with their relay for these roles, and reused only with both unchanged.
_XAI_KEY_ROLES = frozenset({"video", "image"})


async def _probe_xai_relay(base_url: str | None, api_key: str, model: str = "") -> None:
    """Test xAI or an xAI-compatible relay by listing its models, which is not billed.

    A model ID outside the catalog must be one the relay lists.
    """
    from packages.core.services.xai_video_transport import (
        XaiTransportError, normalize_xai_url, xai_request,
    )

    try:
        response = await xai_request(
            "GET", f"{normalize_xai_url(base_url)}/models",
            headers={"Authorization": f"Bearer {api_key}"}, timeout=15,
        )
        if response.status_code >= 400:
            raise XaiTransportError("Grok rejected the model test. Check the relay and API key.")
        listing = response.json()
        if not isinstance(listing, dict):
            raise ValueError("invalid response")
    except (XaiTransportError, ValueError):
        raise HTTPException(status_code=400, detail="Grok model test failed. Use a reachable public HTTPS relay and a valid key; redirects and private targets are not allowed.") from None
    if model:
        native = model.split("/", 1)[1] if "/" in model else model
        listed = {
            str(item.get("id") or "").strip()
            for item in listing.get("data") or []
            if isinstance(item, dict)
        }
        if native not in listed:
            raise HTTPException(
                status_code=400,
                detail=f"The relay does not list model {native} at /models. Check the model ID and base URL.",
            )


_MODEL_TEST_TOKEN_TTL_SECONDS = 10 * 60


def _model_test_fingerprint(role: str, model: str, api_key: str, base_url: str) -> str:
    normalized = "\0".join(
        (
            role.strip(),
            model.strip(),
            api_key.strip(),
            base_url.strip().rstrip("/"),
        )
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _create_model_test_token(
    *,
    user: User,
    role: str,
    model: str,
    api_key: str,
    base_url: str,
) -> str:
    settings = get_settings()
    payload = {
        "sub": user.id,
        "entity_id": user.entity_id,
        "scope": "model_test",
        "fingerprint": _model_test_fingerprint(role, model, api_key, base_url),
        "exp": datetime.now(timezone.utc) + timedelta(seconds=_MODEL_TEST_TOKEN_TTL_SECONDS),
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def _model_test_token_matches(
    token: str | None,
    *,
    user: User,
    role: str,
    model: str,
    api_key: str,
    base_url: str,
) -> bool:
    if not token:
        return False
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
        )
    except jwt.PyJWTError:
        return False
    expected = _model_test_fingerprint(role, model, api_key, base_url)
    return (
        payload.get("scope") == "model_test"
        and payload.get("sub") == user.id
        and payload.get("entity_id") == user.entity_id
        and hmac.compare_digest(str(payload.get("fingerprint") or ""), expected)
    )


def _provider_probe_error_detail(response: httpx.Response) -> str:
    detail = response.text[:500]
    try:
        data = response.json()
    except Exception:
        return detail
    if not isinstance(data, dict):
        return detail
    error = data.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error.get("msg") or detail)
    return str(data.get("message") or data.get("msg") or data.get("detail") or detail)


def _listed_model_ids(data: object) -> set[str]:
    """Model ids from a provider's model listing (bare list, data or models)."""
    items = data if isinstance(data, list) else []
    if isinstance(data, dict):
        items = data.get("data") or data.get("models") or []
    if not isinstance(items, list):
        return set()
    ids: set[str] = set()
    for item in items:
        if isinstance(item, str):
            ids.add(item)
        elif isinstance(item, dict):
            for field in ("id", "model", "modelId", "name"):
                if isinstance(item.get(field), str):
                    ids.add(item[field])
    return ids


async def _probe_media_role_key(
    role: str,
    api_key: str,
    model: str,
    base_url: str,
) -> str | None:
    """Live-test a media model without creating a billable asset.

    Returns a note when the provider can only confirm the key, not the model.
    """
    from packages.core.services.model_resolver import (
        normalize_llm_model_for_provider,
        resolve_llm_provider_base_url,
    )

    provider = _catalog_model_provider(model)
    provider_labels = {
        "openai": "OpenAI",
        "google": "Google Gemini",
        "groq": "Groq",
        "bytedance": "Seedance",
        "kwaivgi": "Kling",
        "atlascloud": "Atlas Cloud",
        "xai": "xAI Grok",
        "zyphra": "Zyphra",
        "sesame": "OpenRouter / Sesame",
        "elevenlabs": "OpenRouter / ElevenLabs",
    }
    label = provider_labels.get(provider or "", provider or "provider")

    if role == "video":
        from packages.core.tasks.video_adapters import (
            kling_base_url_candidates,
            volcengine_base_url_candidates,
        )

        if provider == "bytedance":
            targets = [
                f"{base}/contents/generations/tasks?page_num=1&page_size=1"
                for base in volcengine_base_url_candidates(base_url)
            ]
        elif provider == "kwaivgi":
            targets = [
                f"{base}/v1/videos/text2video?pageNum=1&pageSize=1"
                for base in kling_base_url_candidates(base_url)
            ]
        elif provider == "atlascloud":
            atlas_base = (base_url or "https://api.atlascloud.ai").rstrip("/")
            targets = [
                f"{atlas_base}/models"
                if atlas_base.endswith("/v1")
                else f"{atlas_base}/v1/models"
            ]
        elif provider == "xai":
            await _probe_xai_relay(base_url, api_key, "" if _is_catalog_model(role, model) else model)
            return
        elif provider == "google":
            from packages.core.tasks.video_adapters import native_video_model, normalize_google_base_url

            # Reading the model's card is free and proves the key can use the model.
            targets = [
                f"{normalize_google_base_url(base_url)}/v1beta/models/"
                f"{quote(native_video_model(model), safe='')}"
            ]
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Video model {model} does not have a supported BYOK test route.",
            )
    elif role == "image" and provider == "xai":
        await _probe_xai_relay(base_url, api_key, "" if _is_catalog_model(role, model) else model)
        return
    elif role in {"image", "voice", "audio", "sfx", "stt"}:
        supported_providers = {
            "image": {"openai", "google"},
            "voice": {"google", "zyphra", "sesame", "elevenlabs"},
            "audio": {"google", "openai"},
            "sfx": {"openai"},
            "stt": {"openai", "groq"},
        }
        if provider not in supported_providers[role]:
            raise HTTPException(
                status_code=400,
                detail=f"Model {model} does not have a supported native BYOK route.",
            )
        resolved_base = resolve_llm_provider_base_url(model, api_key, base_url).rstrip("/")
        from packages.core.services.model_provider_handlers import (
            detect_provider_from_key,
            openrouter_byok_media_model,
            provider_from_base_url,
        )

        openrouter_route = openrouter_byok_media_model(role, model) and (
            provider in {"sesame", "elevenlabs"}
            or detect_provider_from_key(api_key) == "openrouter"
            or provider_from_base_url(base_url) == "openrouter"
        )
        if openrouter_route:
            # Probe the same OpenRouter model the runtime calls with this key.
            if provider_from_base_url(resolved_base) != "openrouter":
                resolved_base = "https://openrouter.ai/api/v1"
            if provider == "google":
                label = "OpenRouter / Google Lyria"
            target = f"{resolved_base}/models/{quote(model, safe='/')}/endpoints"
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    response = await client.get(
                        target,
                        headers={"Authorization": f"Bearer {api_key}"},
                    )
            except Exception as exc:
                raise HTTPException(
                    status_code=400,
                    detail=f"Could not reach OpenRouter to test {label}: {exc}",
                ) from exc
            if response.status_code in (401, 403):
                raise HTTPException(
                    status_code=400,
                    detail=f"OpenRouter rejected this API key for {label}.",
                )
            if response.status_code >= 400:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"{label} model test failed ({response.status_code}): "
                        f"{_provider_probe_error_detail(response)}"
                    ),
                )
            return
        if provider == "zyphra":
            provider_model = model
            headers = {"Authorization": f"Bearer {api_key}"}
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    account_response = await client.get(
                        f"{resolved_base}/account",
                        headers=headers,
                    )
                    models_response = await client.get(
                        f"{resolved_base}/models",
                        headers=headers,
                    )
            except Exception as exc:
                raise HTTPException(
                    status_code=400,
                    detail=f"Could not reach Zyphra to test this model: {exc}",
                ) from exc
            if account_response.status_code in (401, 403):
                raise HTTPException(
                    status_code=400,
                    detail="Zyphra rejected this API key or model access.",
                )
            if account_response.status_code >= 400:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Zyphra account test failed ({account_response.status_code}): "
                        f"{_provider_probe_error_detail(account_response)}"
                    ),
                )
            if models_response.status_code >= 400:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Zyphra model catalog test failed ({models_response.status_code}): "
                        f"{_provider_probe_error_detail(models_response)}"
                    ),
                )
            try:
                available_models = models_response.json()
            except Exception as exc:
                raise HTTPException(
                    status_code=400,
                    detail="Zyphra returned an invalid model catalog response.",
                ) from exc
            if not isinstance(available_models, list) or provider_model not in {
                str(item.get("modelId") or "")
                for item in available_models
                if isinstance(item, dict)
            }:
                raise HTTPException(
                    status_code=400,
                    detail=f"Zyphra could not find model {model}.",
                )
            return
        else:
            provider_model = normalize_llm_model_for_provider(model, resolved_base)
            if role == "image":
                from packages.core.services.model_provider_handlers import (
                    native_catalog_model_id,
                )

                provider_model = native_catalog_model_id(model)
            if provider == "google":
                google_base = resolved_base.removesuffix("/openai")
                targets = [f"{google_base}/models/{quote(provider_model, safe='')}"]
            else:
                targets = [f"{resolved_base}/models/{quote(provider_model, safe='')}"]
    else:
        raise HTTPException(
            status_code=400,
            detail=f"Live BYOK testing is not supported for role: {role}.",
        )

    response: httpx.Response | None = None
    last_error: Exception | None = None
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            for index, target in enumerate(targets):
                try:
                    headers = (
                        {"x-goog-api-key": api_key}
                        if provider == "google"
                        else {"Authorization": f"Bearer {api_key}"}
                    )
                    response = await client.get(target, headers=headers)
                except Exception as exc:
                    last_error = exc
                    if index + 1 < len(targets):
                        continue
                    raise
                if response.status_code in {401, 403, 404} and index + 1 < len(targets):
                    continue
                break
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Could not reach {label} to test this model: {last_error or exc}",
        ) from exc
    if response is None:
        raise HTTPException(status_code=400, detail=f"Could not reach {label} to test this model.")
    if response.status_code in (401, 403):
        raise HTTPException(
            status_code=400,
            detail=f"{label} rejected this API key or model access.",
        )
    if response.status_code == 404:
        raise HTTPException(status_code=400, detail=f"{label} could not find model {model}.")
    if response.status_code >= 400:
        raise HTTPException(
            status_code=400,
            detail=f"{label} model test failed ({response.status_code}): {_provider_probe_error_detail(response)}",
        )

    try:
        data = response.json()
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=f"{label} returned a non-JSON response. Check the provider base URL.",
        ) from exc
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=400,
            detail=f"{label} returned an invalid model-test response.",
        )
    if provider == "kwaivgi" and data.get("code") not in (None, 0):
        raise HTTPException(
            status_code=400,
            detail=f"Kling rejected this API key or model access: {_provider_probe_error_detail(response)}",
        )
    if role == "video" and not _is_catalog_model(role, model):
        from packages.core.tasks.video_adapters import native_video_model

        if provider == "atlascloud":
            if native_video_model(model) not in _listed_model_ids(data):
                raise HTTPException(status_code=400, detail=f"{label} could not find model {model}.")
        elif provider in {"bytedance", "kwaivgi"}:
            # Seedance and Kling publish no model lookup; a wrong id is
            # refused, unbilled, on the first generation.
            return (
                f"{label} accepted this key. {label} has no model lookup, so the "
                "model id is checked when the first video is generated."
            )
    return None


async def _probe_provider_relay(provider: str, model: str, api_key: str, base_url: str) -> tuple[int, str]:
    """One minimal chat call through a third-party relay of ``provider``.

    Same protocol, headers and pinned public connection as runtime calls
    (``llm_client._byok_relay_route``). Error bodies are never echoed: a relay
    may repeat the key in them.
    """
    from packages.core.ai.llm_client import normalize_model_for_provider
    from packages.core.services.dashboard_http import DashboardHttpPolicyError, DashboardHttpUnavailable
    from packages.core.services.platform_model_relays import relay_http_options

    base = base_url.rstrip("/")
    if provider == "anthropic":
        if not base.endswith("/v1"):
            base = f"{base}/v1"
        url = f"{base}/messages"
        headers = {
            "x-api-key": api_key, "authorization": f"Bearer {api_key}",
            "anthropic-version": "2023-06-01", "content-type": "application/json",
        }
        body = {
            "model": normalize_model_for_provider(model, base).replace(".", "-"),
            "max_tokens": 1, "messages": [{"role": "user", "content": "ping"}],
        }
    else:
        url = f"{base}/chat/completions"
        headers = {"authorization": f"Bearer {api_key}", "content-type": "application/json"}
        body = {
            "model": normalize_model_for_provider(model, base),
            "max_tokens": 1, "messages": [{"role": "user", "content": "ping"}],
        }
    started = time.perf_counter()
    try:
        options = await relay_http_options(base)
        async with httpx.AsyncClient(timeout=30, **options) as client:
            response = await client.post(url, headers=headers, json=body)
    except (DashboardHttpPolicyError, DashboardHttpUnavailable):
        raise HTTPException(status_code=400, detail="The relay must resolve to a public address.") from None
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=400, detail=f"The relay did not answer ({type(exc).__name__}).") from None
    latency_ms = int((time.perf_counter() - started) * 1000)
    if response.is_redirect:
        raise HTTPException(status_code=400, detail="The relay redirected; enter the final base URL.")
    if response.status_code >= 400:
        hint = " Check the key." if response.status_code in (401, 403) else ""
        raise HTTPException(status_code=400, detail=f"The relay rejected the test call (HTTP {response.status_code}).{hint}")
    try:
        data = response.json()
    except ValueError:
        data = None
    shaped = isinstance(data, dict) and (
        isinstance(data.get("content"), list) if provider == "anthropic" else isinstance(data.get("choices"), list)
    )
    if not shaped:
        raise HTTPException(status_code=400, detail="The relay answered, but not in the provider's API format.")
    return latency_ms, f"Relay test passed ({model})"


async def _probe_custom_model(
    role: str, model: str, api_key: str, base_url: str | None,
) -> tuple[str | None, int | None, str | None]:
    from packages.core.services.model_resolver import (
        adapt_llm_chat_payload_for_provider,
        detect_llm_provider_from_key,
        llm_provider_from_base_url,
        normalize_llm_model_for_provider,
        resolve_llm_provider_base_url,
    )

    started = time.perf_counter()
    def _validate_chat_probe_response(response: httpx.Response, *, stage: str) -> None:
        """Reject successful HTML/login pages and malformed API responses.

        Some custom gateways return their frontend document with HTTP 200 when
        the configured base URL omits the API prefix (commonly ``/v1``). A
        status-only probe therefore reports success even though production
        chat immediately fails while parsing the response.
        """

        try:
            data = response.json()
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Model {stage} test failed: the provider returned a non-JSON response. "
                    "Check that the base URL includes the provider API path, such as /v1."
                ),
            ) from exc

        choices = data.get("choices") if isinstance(data, dict) else None
        first_choice = choices[0] if isinstance(choices, list) and choices else None
        openai_message = first_choice.get("message") if isinstance(first_choice, dict) else None
        anthropic_content = data.get("content") if isinstance(data, dict) else None
        if not isinstance(openai_message, dict) and not isinstance(anthropic_content, list):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Model {stage} test failed: the provider response is not compatible "
                    "with its chat API. Check the model and base URL."
                ),
            )

    if role in {"image", "video", "voice", "audio", "sfx", "stt"}:
        provider = _catalog_model_provider(model)
        _validate_role_api_key_for_model(role, api_key, model)
        note = await _probe_media_role_key(role, api_key, model, base_url or "")
        return provider, int((time.perf_counter() - started) * 1000), note

    resolved_base = resolve_llm_provider_base_url(model, api_key, base_url).rstrip("/")
    provider = (
        llm_provider_from_base_url(resolved_base)
        or _catalog_model_provider(model)
        or detect_llm_provider_from_key(api_key)
    )
    provider_model = normalize_llm_model_for_provider(model, resolved_base)

    if role in {"primary", "worker"}:
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        if "api.anthropic.com" in resolved_base:
            headers["anthropic-version"] = "2023-06-01"
            payload = {
                "model": provider_model,
                "max_tokens": 1,
                "messages": [{"role": "user", "content": "ping"}],
            }
            url = f"{resolved_base}/messages"
        else:
            payload = {
                "model": provider_model,
                "max_tokens": 1,
                "messages": [{"role": "user", "content": "ping"}],
            }
            url = f"{resolved_base}/chat/completions"
            adapt_llm_chat_payload_for_provider(
                payload,
                model=model,
                base_url=resolved_base,
                purpose="probe",
            )
        options = {}
        if _CLOUD_FEATURES_ENABLED:
            from packages.core.services.dashboard_http import DashboardHttpPolicyError, DashboardHttpUnavailable
            from packages.core.services.platform_model_relays import relay_http_options

            try:
                options = await relay_http_options(resolved_base)
            except (DashboardHttpPolicyError, DashboardHttpUnavailable):
                raise HTTPException(status_code=400, detail="The endpoint must resolve to a public address.") from None
        async with httpx.AsyncClient(timeout=20, **options) as client:
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code >= 400:
                detail = resp.text[:500]
                try:
                    data = resp.json()
                    err = data.get("error") if isinstance(data, dict) else None
                    if isinstance(err, dict):
                        detail = str(err.get("message") or detail)
                    elif isinstance(data, dict) and data.get("detail"):
                        detail = str(data.get("detail"))
                except Exception:
                    pass
                raise HTTPException(status_code=400, detail=f"Model test failed: {detail}")
            _validate_chat_probe_response(resp, stage="connection")

            # The normal Manor chat path sends OpenAI/Anthropic-compatible tool
            # schemas. A plain ping can pass while real chat hangs or fails once
            # tools are present, so validate the production-critical shape too.
            if "api.anthropic.com" in resolved_base:
                tool_payload = {
                    "model": provider_model,
                    "max_tokens": 32,
                    "messages": [{"role": "user", "content": "ping"}],
                    "tools": [{
                        "name": "noop_probe",
                        "description": "No-op probe for tool schema compatibility.",
                        "input_schema": {"type": "object", "properties": {}},
                    }],
                }
            else:
                tool_payload = {
                    "model": provider_model,
                    "max_tokens": 32,
                    "messages": [{"role": "user", "content": "ping"}],
                    "tools": [{
                        "type": "function",
                        "function": {
                            "name": "noop_probe",
                            "description": "No-op probe for tool schema compatibility.",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }],
                    "tool_choice": "auto",
                }
                adapt_llm_chat_payload_for_provider(
                    tool_payload,
                    model=model,
                    base_url=resolved_base,
                    purpose="probe",
                )
            tool_resp = await client.post(url, json=tool_payload, headers=headers)
            if tool_resp.status_code >= 400:
                detail = tool_resp.text[:500]
                try:
                    data = tool_resp.json()
                    err = data.get("error") if isinstance(data, dict) else None
                    if isinstance(err, dict):
                        detail = str(err.get("message") or detail)
                    elif isinstance(data, dict) and data.get("detail"):
                        detail = str(data.get("detail"))
                except Exception:
                    pass
                raise HTTPException(status_code=400, detail=f"Model tool-call test failed: {detail}")
            _validate_chat_probe_response(tool_resp, stage="tool-call")

    elif role == "embedding":
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        from packages.core.services.embedding_service import get_embedding_dimensions

        expected_dimensions = get_embedding_dimensions()
        payload = {
            "model": provider_model,
            "input": "ping",
            "dimensions": expected_dimensions,
        }
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(f"{resolved_base}/embeddings", json=payload, headers=headers)
            if resp.status_code >= 400:
                raise HTTPException(status_code=400, detail=f"Embedding test failed: {resp.text[:500]}")
            try:
                data = resp.json()
                items = sorted(data.get("data") or [], key=lambda item: item["index"])
                actual_dimensions = len(items[0]["embedding"]) if items else 0
            except (KeyError, TypeError, ValueError, IndexError) as exc:
                raise HTTPException(
                    status_code=400,
                    detail="Embedding test failed: provider returned an invalid embedding response.",
                ) from exc
            if actual_dimensions != expected_dimensions:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Embedding test failed: provider returned "
                        f"{actual_dimensions} dimensions; expected {expected_dimensions} dimensions."
                    ),
                )
    else:
        raise HTTPException(
            status_code=400,
            detail="Live testing is currently supported for custom chat and embedding models. Save image, video, and speech models through the catalog flow.",
        )

    latency_ms = int((time.perf_counter() - started) * 1000)
    return provider, latency_ms, None


# The provider prefix of a media model ID selects its API format at runtime.
# A bare ID takes the provider of a native endpoint it is saved with (Google's
# Gemini API for video); otherwise image and video relays speak the xAI API.
_BARE_MEDIA_MODEL_PROVIDER = {"image": "xai", "video": "xai"}
_BARE_MEDIA_MODEL_NATIVE_ENDPOINTS = {"video": {"google"}}


def _normalize_custom_media_model(role: str, model: str, base_url: str | None = None) -> str:
    from packages.core.constants.models import CATALOG_ONLY_ROLES
    from packages.core.services.model_resolver import llm_provider_from_base_url

    if not model or role not in CATALOG_ONLY_ROLES or "/" in model or _is_catalog_model(role, model):
        return model
    endpoint_provider = llm_provider_from_base_url(str(base_url or "").strip()) if base_url else None
    if endpoint_provider in _BARE_MEDIA_MODEL_NATIVE_ENDPOINTS.get(role, set()):
        return f"{endpoint_provider}/{model}"
    provider = _BARE_MEDIA_MODEL_PROVIDER.get(role)
    if not provider:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Prefix the {role} model ID with its provider, for example openai/{model}, "
                "so Manor knows which API to call."
            ),
        )
    return f"{provider}/{model}"


def _custom_model_limits(req: RoleKeyModelRequest, role: str) -> dict:
    from packages.core.constants.models import CONTEXT_WINDOW_ROLES
    from packages.core.services.model_context_window import normalize_model_limits

    try:
        limits = normalize_model_limits(req.context_window_tokens, req.max_output_tokens)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if limits and role not in CONTEXT_WINDOW_ROLES:
        raise HTTPException(
            status_code=400,
            detail="Context window and output limits apply to chat models only.",
        )
    return limits


def _mask_key(raw: str) -> str:
    return raw[:4] + "****" + raw[-4:] if len(raw) > 8 else ("****" if raw else "")


def _validate_role_api_key_for_model(role: str, api_key: str, model: str) -> None:
    """Validate that a user BYOK key can call the selected catalog model."""
    from packages.core.services.model_resolver import (
        detect_llm_provider_from_key,
        sanitize_llm_api_key,
    )

    key = sanitize_llm_api_key(api_key, f"{role}.api_key")
    if not key:
        raise HTTPException(status_code=400, detail="API key is empty or malformed.")

    from packages.core.services.model_provider_handlers import openrouter_byok_media_model

    provider = detect_llm_provider_from_key(key)
    model_provider = _catalog_model_provider(model)
    if provider == "openrouter" and openrouter_byok_media_model(role, model):
        # OpenRouter serves this catalog model with Manor's runtime contract.
        return
    if provider == "openrouter":
        raise HTTPException(
            status_code=400,
            detail=(
                "User-provided model keys must be native provider keys. "
                + (
                    "Clear or reset this key to use Manor's official routing with credits."
                    if _CLOUD_FEATURES_ENABLED
                    else "OpenRouter-style gateway keys are not supported in self-hosted mode."
                )
            ),
        )

    if role in _XAI_KEY_ROLES and model_provider == "xai":
        # xAI or an xAI-compatible relay: the key format is the relay's own,
        # and the live /models probe is what proves the key works there.
        return

    if role == "image":
        if model_provider == "openai" and provider == "openai":
            return
        if model_provider == "google" and provider == "google":
            return
        raise HTTPException(
            status_code=400,
            detail=(
                f"Image model {model} requires a native key matching the selected "
                "OpenAI/Google image model."
            ),
        )

    if role == "video":
        if model_provider in {"bytedance", "kwaivgi", "atlascloud"} and provider not in {"anthropic", "google", "groq"}:
            return
        if model_provider == "google" and provider == "google":
            return
        raise HTTPException(
            status_code=400,
            detail=(
                f"Video model {model} requires a native Seedance/Kling/Atlas Cloud/Grok/Google "
                "key for the selected video model."
            ),
        )

    if role == "voice":
        if model_provider == "google" and provider == "google":
            return
        if model_provider == "zyphra" and provider not in {
            "anthropic",
            "google",
            "groq",
            "openai",
            "openrouter",
        }:
            return
        raise HTTPException(
            status_code=400,
            detail=(
                f"Voice model {model} requires a matching native Google Gemini "
                "or Zyphra key, or an OpenRouter key for Sesame CSM or ElevenLabs."
            ),
        )

    if role == "audio":
        if model_provider == "google" and provider == "google":
            return
        if model_provider == "openai" and provider == "openai":
            return
        raise HTTPException(
            status_code=400,
            detail=(
                f"Audio model {model} requires the matching native Google or OpenAI API key "
                "(Google Lyria also accepts an OpenRouter key)."
            ),
        )

    if role == "sfx":
        if model_provider == "openai" and provider == "openai":
            return
        raise HTTPException(
            status_code=400,
            detail=f"Sound-effects model {model} requires the matching native OpenAI API key.",
        )

    if role == "stt":
        if model_provider in {"openai", "groq"} and provider == model_provider:
            return
        raise HTTPException(
            status_code=400,
            detail=(
                f"Speech-to-text model {model} requires a matching native OpenAI or Groq key. "
            ),
        )

    if role in {"primary", "worker"}:
        # DeepSeek, Qwen, and Moonshot all issue generic sk-* keys, so the
        # selected catalog model is the routing signal for those vendors.
        if provider == "openai" and model_provider in {"deepseek", "qwen", "moonshotai"}:
            return
        if provider and model_provider == provider:
            return
        raise HTTPException(
            status_code=400,
            detail=(
                f"The selected {role} model {model} is a {model_provider or 'catalog'} model. "
                "Use a native key that matches your selected model."
            ),
        )


# ── Provider keys: one saved chat key per provider ──


async def _lock_entity(db: AsyncSession, entity_id: str) -> Entity:
    """Re-read the entity under a row lock right before its settings are written."""
    entity = (await db.execute(
        select(Entity)
        .where(Entity.id == entity_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if entity is None:
        raise HTTPException(status_code=404, detail="Organization not found.")
    return entity


def _provider_key_options() -> list[dict]:
    """Providers a key can be saved for; ``chat`` ones serve their models in every chat role."""
    from packages.core.services.byok_provider_keys import provider_key_providers, saved_key_providers
    from packages.core.services.model_provider_handlers import handler_for_provider

    chat = set(provider_key_providers())
    options = []
    for provider in saved_key_providers():
        handler = handler_for_provider(provider)
        options.append({
            "provider": provider,
            "display_name": handler.display_name,
            "endpoints": [handler.base_url, *handler.base_url_aliases],
            "chat": provider in chat,
        })
    return options


def _provider_key_listing(settings: dict | None) -> list[dict]:
    from packages.core.services.byok_provider_keys import (
        legacy_provider_roles,
        provider_display_name,
        provider_key_sources,
        provider_routes_from_settings,
        saved_key_providers,
        stored_key_routes,
    )

    routes = {**stored_key_routes(settings), **provider_routes_from_settings(settings)}
    sources = provider_key_sources(settings)
    stored = (settings or {}).get("llm_provider_keys")
    stored = stored if isinstance(stored, dict) else {}
    legacy_roles: dict[str, list[str]] = {}
    for role, entry in legacy_provider_roles(settings).items():
        legacy_roles.setdefault(entry["provider"], []).append(role)
    listing = []
    for provider in saved_key_providers():
        route = routes.get(provider)
        if not route:
            continue
        entry = stored.get(provider) if sources.get(provider, "provider") == "provider" else None
        listing.append({
            "provider": provider,
            "display_name": provider_display_name(provider),
            "masked": _mask_key(route["api_key"]),
            "base_url": route.get("base_url") or "",
            "relay": bool(route.get("relay")),
            "source": sources.get(provider, "provider"),
            "updated_at": (entry or {}).get("updated_at") if isinstance(entry, dict) else None,
            "legacy_roles": sorted(legacy_roles.get(provider, [])),
        })
    return listing


async def _role_provider_keys(db: AsyncSession, user: User, settings: dict | None) -> dict:
    """``{role: {"provider", "masked"}}`` for chat roles served by a provider key."""
    from packages.core.services.byok_provider_keys import (
        chat_provider_for_model,
        provider_routes_from_settings,
    )
    from packages.core.services.model_resolver import resolve_llm_metadata_from_settings

    routes = provider_routes_from_settings(settings)
    if not routes:
        return {}
    covered: dict = {}
    for role in sorted(_PROVIDER_KEY_ROLES):
        model = await _resolve_role_model_for_user(db, user, role)
        provider = chat_provider_for_model(model)
        route = routes.get(provider or "")
        if not route:
            continue
        meta = resolve_llm_metadata_from_settings(settings, role, source="entity", selected_model=model) or {}
        if meta.get("llm_api_key") == route["api_key"] and not meta.get("_byok_model"):
            covered[role] = {"provider": provider, "masked": _mask_key(route["api_key"])}
    return covered


class ProviderKeyTestRequest(BaseModel):
    provider: str
    api_key: str
    base_url: str | None = None
    # Chat model to test with; defaults to the team's selected model of this
    # provider, else the provider's first catalog chat model.
    model: str | None = None


class ProviderKeySaveRequest(BaseModel):
    api_key: str
    base_url: str | None = None
    test_token: str | None = None


def _validate_provider_key(provider: str, api_key: str | None, base_url: str | None) -> tuple[str, str, str]:
    """``(provider, key, base_url)``; ``base_url`` is "" (default), an official alias or a relay."""
    from packages.core.services.byok_provider_keys import (
        key_fits_provider,
        provider_display_name,
        provider_endpoint,
        route_endpoint,
        saved_key_providers,
    )
    from packages.core.services.model_resolver import (
        detect_llm_provider_from_key,
        sanitize_llm_api_key,
    )

    provider = str(provider or "").strip().lower()
    if provider not in saved_key_providers():
        raise HTTPException(status_code=400, detail=f"Saving a key is not supported for provider: {provider or '(empty)'}")
    key = sanitize_llm_api_key(str(api_key or ""), f"provider.{provider}.api_key")
    if not key:
        raise HTTPException(status_code=400, detail="API key is empty or malformed.")
    if provider == "openrouter":
        # Only OpenRouter's speech and music models use this key; never chat.
        if detect_llm_provider_from_key(key) != "openrouter":
            raise HTTPException(status_code=400, detail="This is not an OpenRouter key (sk-or-…).")
        if provider_endpoint(provider, base_url) is None:
            raise HTTPException(status_code=400, detail="An OpenRouter key uses OpenRouter's own endpoint.")
        return provider, key, ""
    if detect_llm_provider_from_key(key) == "openrouter":
        raise HTTPException(
            status_code=400,
            detail=(
                "User-provided model keys must be native provider keys. "
                + (
                    "Leave the key empty to use Manor's official routing with credits."
                    if _CLOUD_FEATURES_ENABLED
                    else "OpenRouter-style gateway keys are not supported in self-hosted mode."
                )
            ),
        )
    label = provider_display_name(provider)
    endpoint = route_endpoint(provider, base_url)
    if endpoint is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Use {label}'s official endpoint or a relay's public HTTPS base URL "
                "(port 443, no query, no private address)."
            ),
        )
    url, relay = endpoint
    # A relay issues its own keys; an official endpoint needs the provider's.
    if not relay and not key_fits_provider(key, provider):
        raise HTTPException(
            status_code=400,
            detail=f"This is not a {label} key. A key from a relay needs the relay's endpoint.",
        )
    return provider, key, url


async def _provider_probe_model(db: AsyncSession, user: User, provider: str, requested: str | None) -> str:
    from packages.core.constants.models import CATALOG
    from packages.core.services.byok_provider_keys import chat_provider_for_model

    requested = str(requested or "").strip()
    if requested:
        if chat_provider_for_model(requested) != provider:
            raise HTTPException(status_code=400, detail=f"Model {requested} is not a {provider} model.")
        return requested
    for role in ("primary", "worker"):
        model = await _resolve_role_model_for_user(db, user, role)
        if chat_provider_for_model(model) == provider:
            return model
    for role in ("primary", "worker"):
        for item in CATALOG.get(role, []):
            model = str(item.get("id") or "")
            if chat_provider_for_model(model) == provider:
                return model
    raise HTTPException(status_code=400, detail=f"No chat model is available to test a {provider} key.")


async def _media_probe_model(db: AsyncSession, user: User, provider: str) -> tuple[str, str]:
    """``(role, model)`` to test a media provider's key: a role's selected model, else the catalog's."""
    from packages.core.constants.models import CATALOG
    from packages.core.services.byok_provider_keys import MEDIA_KEY_ROLES, media_key_fits_model
    from packages.core.services.model_provider_handlers import catalog_provider_capability

    for role in MEDIA_KEY_ROLES:
        model = await _resolve_role_model_for_user(db, user, role)
        if model and media_key_fits_model(provider, role, model) and catalog_provider_capability(role, model):
            return role, model
    for role in MEDIA_KEY_ROLES:
        for item in CATALOG.get(role, []):
            model = str(item.get("id") or "")
            capability = catalog_provider_capability(role, model)
            if media_key_fits_model(provider, role, model) and capability and capability.test_strategy != "managed_only":
                return role, model
    raise HTTPException(status_code=400, detail=f"No model is available to test a {provider} key.")


def _provider_key_test_role(provider: str) -> str:
    return f"provider:{provider}"


@router.post("/me/provider-keys/test")
async def test_provider_key(
    req: ProviderKeyTestRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Live-test a provider key without saving it: a chat and tool-call request,
    or for a media-only provider the same check its media models get."""
    entity = await _require_entity_byok_manager(db, user)
    _require_entity_byok_plan(entity)
    provider, key, base_url = _validate_provider_key(req.provider, req.api_key, req.base_url)
    from packages.core.services.byok_provider_keys import provider_endpoint, provider_key_providers

    if provider not in provider_key_providers():
        role, model = await _media_probe_model(db, user, provider)
        _provider, latency_ms, note = await _probe_custom_model(role, model, key, base_url or None)
    elif base_url and provider_endpoint(provider, base_url) is None:
        model = await _provider_probe_model(db, user, provider, req.model)
        latency_ms, note = await _probe_provider_relay(provider, model, key, base_url)
    else:
        model = await _provider_probe_model(db, user, provider, req.model)
        _provider, latency_ms, note = await _probe_custom_model("primary", model, key, base_url or None)
    return {
        "ok": True,
        "detail": note or "Key test passed",
        "provider": provider,
        "model": model,
        "latency_ms": latency_ms,
        "test_token": _create_model_test_token(
            user=user,
            role=_provider_key_test_role(provider),
            model="",
            api_key=key,
            base_url=base_url,
        ),
    }


@router.put("/me/provider-keys/{provider}")
async def save_provider_key(
    provider: str,
    req: ProviderKeySaveRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Save (or replace) the team's key for one provider after a passed live test."""
    from packages.core.services.audit_service import log_action
    from packages.core.services.byok_provider_keys import (
        provider_routes_from_settings,
        stored_key_routes,
        with_provider_key,
    )

    entity = await _require_entity_byok_manager(db, user)
    _require_entity_byok_plan(entity)
    provider, key, base_url = _validate_provider_key(provider, req.api_key, req.base_url)
    if not _model_test_token_matches(
        req.test_token,
        user=user,
        role=_provider_key_test_role(provider),
        model="",
        api_key=key,
        base_url=base_url,
    ):
        raise HTTPException(status_code=400, detail="Test this exact key successfully before saving it.")
    entity = await _lock_entity(db, entity.id)
    # Owner-preference keys from before entity scoping are kept alongside.
    settings = _with_role_keys_moved(await _effective_entity_settings(db, entity))
    replaced = provider in provider_routes_from_settings(settings) or provider in stored_key_routes(settings)
    entity.settings = with_provider_key(
        settings,
        provider,
        key,
        base_url=base_url,
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    await log_action(
        db,
        entity_id=user.entity_id,
        user_id=user.id,
        action="entity.provider_key.save",
        resource_type="entity",
        resource_id=entity.id,
        details={
            "provider": provider,
            "replaced": replaced,
            "user_agent": request.headers.get("user-agent", "")[:300],
        },
        ip_address=request.client.host if request.client else None,
    )
    await db.flush()
    return {"detail": "Provider key saved", "provider": provider, "masked": _mask_key(key)}


@router.delete("/me/provider-keys/{provider}")
async def delete_provider_key(
    provider: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete the team's key for one provider, including older per-role copies of it."""
    from packages.core.services.audit_service import log_action
    from packages.core.services.byok_provider_keys import (
        saved_key_providers,
        without_provider_key,
    )
    from packages.core.services.model_resolver import load_entity_owner

    entity = await _require_entity_byok_manager(db, user)
    provider = str(provider or "").strip().lower()
    if provider not in saved_key_providers():
        raise HTTPException(status_code=400, detail=f"Unknown provider: {provider or '(empty)'}")
    entity = await _lock_entity(db, entity.id)
    settings, removed = without_provider_key(
        _with_role_keys_moved(await _effective_entity_settings(db, entity)), provider
    )
    # Keys saved in the owner's preferences before entity scoping still serve
    # this team as a fallback; remove that copy too so the key stops working.
    owner = await load_entity_owner(db, entity.id)
    if owner is not None:
        owner_prefs, owner_removed = without_provider_key(owner.preferences, provider)
        if owner_removed:
            owner.preferences = owner_prefs
            removed = True
    if not removed:
        raise HTTPException(status_code=404, detail="No saved key for this provider.")
    entity.settings = settings
    await log_action(
        db,
        entity_id=user.entity_id,
        user_id=user.id,
        action="entity.provider_key.delete",
        resource_type="entity",
        resource_id=entity.id,
        details={
            "provider": provider,
            "user_agent": request.headers.get("user-agent", "")[:300],
        },
        ip_address=request.client.host if request.client else None,
    )
    await db.flush()
    return {"detail": "Provider key deleted", "provider": provider}


def _with_role_keys_moved(settings: dict | None) -> dict:
    """``settings`` with chat-role keys moved to provider keys or custom endpoints."""
    from packages.core.services.byok_provider_keys import migrate_role_credentials

    return migrate_role_credentials(settings, updated_at=datetime.now(timezone.utc).isoformat())[0]


async def _save_role_keys_moved(db: AsyncSession, user: User, entity: Entity) -> Entity:
    """Save the move of chat-role keys when the owner opens the model settings.

    The settings views then show the models and keys the runtime uses; the
    move is idempotent, so a concurrent request re-reads and finds it done.
    """
    from packages.core.services.byok_provider_keys import migrate_role_credentials

    now = datetime.now(timezone.utc).isoformat()
    if not await _can_manage_entity_byok(db, user):
        return entity
    if not migrate_role_credentials(await _effective_entity_settings(db, entity), updated_at=now)[1]:
        return entity
    entity = await _lock_entity(db, entity.id)
    moved, changed = migrate_role_credentials(await _effective_entity_settings(db, entity), updated_at=now)
    if changed:
        entity.settings = moved
        await db.flush()
    return entity


# ── Custom endpoints: OpenAI-compatible base URL + key a chat role can pick ──


class CustomEndpointRequest(BaseModel):
    name: str
    base_url: str
    api_key: str
    test_token: str | None = None


def _validate_custom_endpoint(req: CustomEndpointRequest) -> tuple[str, str, str]:
    """``(name, base_url, key)``; in the cloud the endpoint must be public HTTPS."""
    from urllib.parse import urlsplit

    from packages.core.services.byok_provider_keys import clean_provider_key, relay_endpoint

    name = " ".join(str(req.name or "").split())[:60]
    if not name:
        raise HTTPException(status_code=400, detail="Name the endpoint.")
    key = clean_provider_key(req.api_key)
    if not key:
        raise HTTPException(status_code=400, detail="API key is empty or malformed.")
    url = str(req.base_url or "").strip().rstrip("/")
    if _CLOUD_FEATURES_ENABLED:
        normalized = relay_endpoint(url)
        if not normalized:
            raise HTTPException(
                status_code=400,
                detail="Use a public HTTPS base URL (port 443, no query, no private address).",
            )
        return name, normalized, key
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https") or not parsed.hostname
        or parsed.username is not None or parsed.password is not None
        or parsed.query or parsed.fragment
    ):
        raise HTTPException(status_code=400, detail="Enter the endpoint's http(s) base URL, such as https://host/v1.")
    return name, url, key


async def _probe_custom_endpoint(base_url: str, api_key: str) -> str:
    """List the endpoint's models with the key; error bodies are never echoed."""
    from packages.core.services.dashboard_http import DashboardHttpPolicyError, DashboardHttpUnavailable
    from packages.core.services.platform_model_relays import relay_http_options

    try:
        options = await relay_http_options(base_url) if _CLOUD_FEATURES_ENABLED else {"follow_redirects": False}
        async with httpx.AsyncClient(timeout=20, **options) as client:
            response = await client.get(f"{base_url}/models", headers={"authorization": f"Bearer {api_key}"})
    except (DashboardHttpPolicyError, DashboardHttpUnavailable):
        raise HTTPException(status_code=400, detail="The endpoint must resolve to a public address.") from None
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=400, detail=f"The endpoint did not answer ({type(exc).__name__}).") from None
    if response.is_redirect:
        raise HTTPException(status_code=400, detail="The endpoint redirected; enter the final base URL.")
    if response.status_code in (401, 403):
        raise HTTPException(status_code=400, detail=f"The endpoint rejected the key (HTTP {response.status_code}).")
    if response.status_code in (404, 405):
        # Some servers do not list models; a role's model test checks the key.
        return "Endpoint answered"
    if response.status_code >= 400:
        raise HTTPException(status_code=400, detail=f"The endpoint answered HTTP {response.status_code}.")
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise HTTPException(status_code=400, detail="The endpoint answered, but not with the OpenAI API format.")
    return f"Endpoint test passed ({len(data['data'])} models)"


_CUSTOM_ENDPOINT_TEST_ROLE = "custom-endpoint"


@router.post("/me/model-endpoints/test")
async def test_custom_endpoint(
    req: CustomEndpointRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Check a custom endpoint's base URL and key, without saving them."""
    entity = await _require_entity_byok_manager(db, user)
    _require_entity_byok_plan(entity)
    _name, base_url, key = _validate_custom_endpoint(req)
    note = await _probe_custom_endpoint(base_url, key)
    return {
        "ok": True,
        "detail": note,
        "test_token": _create_model_test_token(
            user=user, role=_CUSTOM_ENDPOINT_TEST_ROLE, model="", api_key=key, base_url=base_url,
        ),
    }


@router.put("/me/model-endpoints/{endpoint_id}")
async def save_custom_endpoint(
    endpoint_id: str,
    req: CustomEndpointRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Save a tested custom endpoint; ``new`` creates one."""
    from packages.core.services.audit_service import log_action
    from packages.core.services.byok_provider_keys import (
        custom_endpoints,
        new_endpoint_id,
        with_custom_endpoint,
    )

    entity = await _require_entity_byok_manager(db, user)
    _require_entity_byok_plan(entity)
    name, base_url, key = _validate_custom_endpoint(req)
    if not _model_test_token_matches(
        req.test_token, user=user, role=_CUSTOM_ENDPOINT_TEST_ROLE, model="", api_key=key, base_url=base_url,
    ):
        raise HTTPException(status_code=400, detail="Test this exact endpoint successfully before saving it.")
    entity = await _lock_entity(db, entity.id)
    settings = _with_role_keys_moved(await _effective_entity_settings(db, entity))
    if endpoint_id == "new":
        endpoint_id = new_endpoint_id(settings)
    elif endpoint_id not in custom_endpoints(settings):
        raise HTTPException(status_code=404, detail="No saved endpoint with this id.")
    entity.settings = with_custom_endpoint(
        settings,
        endpoint_id,
        name=name,
        base_url=base_url,
        api_key=key,
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    await log_action(
        db,
        entity_id=user.entity_id,
        user_id=user.id,
        action="entity.model_endpoint.save",
        resource_type="entity",
        resource_id=entity.id,
        details={"endpoint": endpoint_id, "user_agent": request.headers.get("user-agent", "")[:300]},
        ip_address=request.client.host if request.client else None,
    )
    await db.flush()
    return {"detail": "Endpoint saved", "id": endpoint_id, "masked": _mask_key(key)}


@router.delete("/me/model-endpoints/{endpoint_id}")
async def delete_custom_endpoint(
    endpoint_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a custom endpoint; roles that used it go back to Manor's routing."""
    from packages.core.services.audit_service import log_action
    from packages.core.services.byok_provider_keys import without_custom_endpoint

    entity = await _require_entity_byok_manager(db, user)
    entity = await _lock_entity(db, entity.id)
    settings, removed = without_custom_endpoint(
        _with_role_keys_moved(await _effective_entity_settings(db, entity)), endpoint_id
    )
    if not removed:
        raise HTTPException(status_code=404, detail="No saved endpoint with this id.")
    entity.settings = settings
    await log_action(
        db,
        entity_id=user.entity_id,
        user_id=user.id,
        action="entity.model_endpoint.delete",
        resource_type="entity",
        resource_id=entity.id,
        details={"endpoint": endpoint_id, "user_agent": request.headers.get("user-agent", "")[:300]},
        ip_address=request.client.host if request.client else None,
    )
    await db.flush()
    return {"detail": "Endpoint deleted", "id": endpoint_id}


# ── A chat role's custom model on a saved key ──


def _role_key_route(settings: dict, req: RoleKeyModelRequest) -> tuple[str, str, str, dict]:
    """``(role, model, kind, route)``; ``route`` holds ``api_key``, ``base_url`` and,
    for a provider key, ``provider`` and ``relay``."""
    from packages.core.services.byok_provider_keys import (
        ENDPOINT_ROLES,
        MEDIA_KEY_ROLES,
        chat_provider_for_model,
        custom_endpoints,
        media_key_fits_model,
        provider_display_name,
        provider_routes_from_settings,
        stored_key_routes,
    )

    role = str(req.role or "").strip()
    if role not in ENDPOINT_ROLES and role not in MEDIA_KEY_ROLES:
        raise HTTPException(status_code=400, detail=f"The {role or '(empty)'} role does not take a saved key.")
    model = str(req.model or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="Model id is required.")
    kind, _, ref = str(req.key or "").partition(":")
    if kind == "provider":
        if role in ENDPOINT_ROLES:
            route = provider_routes_from_settings(settings).get(ref)
            fits = chat_provider_for_model(model) == ref
        else:
            # A bare media id names its provider the way a saved role key did.
            model = _normalize_custom_media_model(role, model)
            route = stored_key_routes(settings).get(ref)
            fits = media_key_fits_model(ref, role, model)
        if route is None:
            raise HTTPException(status_code=400, detail=f"No saved {provider_display_name(ref)} key.")
        if not fits:
            raise HTTPException(
                status_code=400,
                detail=f"The saved {provider_display_name(ref)} key does not run {model}.",
            )
        return role, model, kind, {**route, "provider": ref}
    if kind == "endpoint":
        if role in MEDIA_KEY_ROLES:
            model = _normalize_custom_media_model(role, model, (custom_endpoints(settings).get(ref) or {}).get("base_url"))
        endpoint = custom_endpoints(settings).get(ref)
        if endpoint is None:
            raise HTTPException(status_code=400, detail="That endpoint is no longer saved.")
        return role, model, kind, endpoint
    raise HTTPException(status_code=400, detail="Pick a saved key.")


def _role_key_test_role(role: str) -> str:
    return f"role-key:{role}"


async def _require_runtime_uses_tested_key(
    entity: Entity,
    user: User,
    settings: dict,
    *,
    role: str,
    model: str,
    picked: str | None,
    api_key: str,
) -> None:
    """A chat model test passes only when Manor's own runtime sends this model to this key.

    The probe calls the endpoint directly. The runtime decides again at call time (the
    catalog id, the key checks) and fell back to the platform, on credits, after a test had
    passed: a relay key saved for claude-opus-5-5 never served a Claude call. Here the runtime
    resolves the settings as they will be saved, routes the model and makes one call on them.
    """
    if role not in _PROVIDER_KEY_ROLES:
        return
    from packages.core.ai import llm_client
    from packages.core.services.byok_provider_keys import with_role_key, without_role_credential
    from packages.core.services.model_resolver import resolve_llm_metadata_from_settings

    draft = without_role_credential(settings, role)
    draft["models"] = {**dict(draft.get("models") or {}), role: model}
    draft = with_role_key(draft, role, picked, model)
    metadata = resolve_llm_metadata_from_settings(draft, role=role, source="entity", selected_model=model) or {}
    called = llm_client._resolve_llm_model(model)
    metadata = {**metadata, "_resolved_model": called}
    # An account-level test of the team's own key: the team pays for it, never a trial payer.
    async with llm_client.llm_billing_context(
        entity.id, user_id=user.id, source="model_test", byok=True, payer_entity_id=entity.id,
    ):
        routing = await llm_client.resolve_llm_routing_for_model(called, metadata)
        if not routing.is_byok or routing.api_key != api_key:
            # Checked before any call, so a failed test never spends credits.
            raise HTTPException(
                status_code=400,
                detail=(
                    f"The endpoint answered, but Manor would not run {called} on this key, so calls "
                    "would use Manor credits instead. Check that the model id matches the key's provider."
                ),
            )
        error = await _probe_runtime_call(model, metadata)
    if error:
        raise HTTPException(
            status_code=400,
            detail=f"The endpoint answered, but a call the way Manor makes it failed: {error}.",
        )


async def _probe_runtime_call(model: str, metadata: dict) -> str:
    """One short call through Manor's LLM client; returns its error, or "" when it replied."""
    from packages.core.ai import llm_client

    text, usage = await llm_client.chat_completion(
        [{"role": "user", "content": "Reply with the word ok."}],
        model=model,
        max_tokens=16,
        metadata=metadata,
    )
    if usage.get("error"):
        return str(usage["error"])
    return "" if str(text or "").strip() else "no reply"


@router.post("/me/models/role-key/test")
async def test_role_key_model(
    req: RoleKeyModelRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Live-test a role's model on one saved key, without saving it."""
    entity = await _require_entity_byok_manager(db, user)
    _require_entity_byok_plan(entity)
    settings = _with_role_keys_moved(await _effective_entity_settings(db, entity))
    role, model, kind, route = _role_key_route(settings, req)
    _custom_model_limits(req, role)
    base_url = route.get("base_url") or ""
    if kind == "provider" and route.get("relay") and role in _PROVIDER_KEY_ROLES:
        latency_ms, note = await _probe_provider_relay(route["provider"], model, route["api_key"], base_url)
    else:
        _provider, latency_ms, note = await _probe_custom_model(role, model, route["api_key"], base_url or None)
    await _require_runtime_uses_tested_key(
        entity, user, settings, role=role, model=model, api_key=route["api_key"],
        picked=req.key if kind == "endpoint" or role not in _PROVIDER_KEY_ROLES else None,
    )
    return {
        "ok": True,
        "detail": note or "Model test passed",
        "latency_ms": latency_ms,
        "test_token": _create_model_test_token(
            user=user, role=_role_key_test_role(role), model=model, api_key=route["api_key"], base_url=base_url,
        ),
    }


@router.put("/me/models/role-key")
async def save_role_key_model(
    req: RoleKeyModelRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Save a role's tested model and the saved key it runs on.

    A chat role stores only an endpoint pick: its provider's key already serves
    the model. A media role stores either pick.
    """
    from packages.core.services.audit_service import log_action
    from packages.core.services.byok_provider_keys import with_role_key, without_role_credential

    entity = await _require_entity_byok_manager(db, user)
    _require_entity_byok_plan(entity)
    entity = await _lock_entity(db, entity.id)
    settings = _with_role_keys_moved(await _effective_entity_settings(db, entity))
    role, model, kind, route = _role_key_route(settings, req)
    limits = _custom_model_limits(req, role)
    if not _model_test_token_matches(
        req.test_token,
        user=user,
        role=_role_key_test_role(role),
        model=model,
        api_key=route["api_key"],
        base_url=route.get("base_url") or "",
    ):
        raise HTTPException(status_code=400, detail="Test this exact model configuration successfully before saving it.")
    settings = without_role_credential(settings, role)
    settings["models"] = {**dict(settings.get("models") or {}), role: model}
    picked = req.key if kind == "endpoint" or role not in _PROVIDER_KEY_ROLES else None
    settings = with_role_key(settings, role, picked, model)
    role_limits = dict(settings.get("llm_model_limits") or {})
    if limits:
        role_limits[role] = {"model": model, **limits}
    else:
        role_limits.pop(role, None)
    if role_limits:
        settings["llm_model_limits"] = role_limits
    else:
        settings.pop("llm_model_limits", None)
    entity.settings = settings
    await log_action(
        db,
        entity_id=user.entity_id,
        user_id=user.id,
        action="entity.models.role_key_update",
        resource_type="entity",
        resource_id=entity.id,
        details={
            "role": role,
            "model": model,
            "key": req.key,
            "user_agent": request.headers.get("user-agent", "")[:300],
        },
        ip_address=request.client.host if request.client else None,
    )
    await db.flush()
    return {"detail": "Model settings saved", "models": settings["models"], "model_limits": role_limits.get(role)}


# -- 2FA Schemas --

class TwoFactorCodeRequest(BaseModel):
    code: str


class TwoFactorLoginRequest(BaseModel):
    """Completes a sign-in that answered ``requires_2fa`` with an ``mfa_token``."""

    mfa_token: str = Field(min_length=1, max_length=256)
    code: str = Field(min_length=1, max_length=64)


# -- 2FA helpers --
#
# Password sign-in answers ``{"requires_2fa": true, "user_id"}`` and is
# completed by resubmitting the password with ``totp_code``. Sign-in methods
# whose first factor cannot be resubmitted (Google, Apple, SAML, email
# verification) answer the same shape plus ``mfa_token`` and are completed by
# ``POST /2fa/login``. Either way the token carries ``amr=["mfa"]`` only after
# a valid second factor.

_TWO_FACTOR_UNAVAILABLE = "Two-factor verification is temporarily unavailable. Please try again."
_TWO_FACTOR_EXPIRED = "Two-factor sign-in expired. Please sign in again."


def _two_factor_unavailable() -> HTTPException:
    return HTTPException(503, _TWO_FACTOR_UNAVAILABLE, headers={"Retry-After": "5"})


async def _second_factor_ok(db: AsyncSession, user: User, code: str) -> bool:
    try:
        return await verify_user_second_factor(db, user, code)
    except TwoFactorUnavailableError:
        raise _two_factor_unavailable() from None


async def _require_second_factor_budget(user: User, resolved_client_ip: str | None) -> None:
    """Second-factor guesses spend the account's sign-in failure budget."""
    decision = await check_login_allowed(user.email, resolved_client_ip)
    if not decision.allowed:
        raise HTTPException(
            429,
            "Too many login attempts. Try again later.",
            headers={"Retry-After": str(decision.retry_after)},
        )


async def _mfa_challenge_response(
    user: User,
    *,
    remember: bool,
    source: str,
    entity_id: str | None = None,
    role: str | None = None,
    google_continuation: str | None = None,
) -> dict:
    """The ``requires_2fa`` answer for a sign-in whose first factor is spent."""
    try:
        token = await create_mfa_challenge(
            user, remember=remember, source=source, entity_id=entity_id, role=role,
            google_continuation=google_continuation,
        )
    except TwoFactorUnavailableError:
        raise _two_factor_unavailable() from None
    return {"requires_2fa": True, "user_id": user.id, "mfa_token": token}


# -- 2FA Endpoints --

@router.post("/2fa/login", response_model=TokenResponse)
async def complete_two_factor_login(
    req: TwoFactorLoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Exchange an ``mfa_token`` and a TOTP or backup code for a session."""
    try:
        challenge = await load_mfa_challenge(req.mfa_token)
    except TwoFactorUnavailableError:
        raise _two_factor_unavailable() from None
    if challenge is None:
        raise HTTPException(401, _TWO_FACTOR_EXPIRED)

    user = await db.scalar(select(User).where(User.id == challenge.user_id).with_for_update())
    if (
        user is None
        or user.deleted_at is not None
        or user.status != "active"
        or not user.totp_enabled
        or int(user.token_version or 0) != challenge.token_version
    ):
        try:
            await consume_mfa_challenge(challenge)
        except TwoFactorUnavailableError:
            pass
        raise HTTPException(401, _TWO_FACTOR_EXPIRED)

    resolved_client_ip = client_ip(request)
    await _require_second_factor_budget(user, resolved_client_ip)
    if not await _second_factor_ok(db, user, req.code):
        await record_mfa_challenge_failure(challenge)
        await record_login_failure(user.email, resolved_client_ip)
        raise HTTPException(401, "Invalid 2FA code")
    try:
        consumed = await consume_mfa_challenge(challenge)
    except TwoFactorUnavailableError:
        raise _two_factor_unavailable() from None
    if not consumed:
        raise HTTPException(401, _TWO_FACTOR_EXPIRED)

    if challenge.google_continuation:
        await _complete_google_binding(db, user, challenge.google_continuation)

    entity_id, role = user.entity_id, user.role
    if challenge.entity_id != user.entity_id:
        # SAML signs in to the company whose IdP asserted the identity.
        membership = await get_user_membership(db, user=user, entity_id=challenge.entity_id)
        if membership is None:
            raise HTTPException(401, _TWO_FACTOR_EXPIRED)
        entity_id, role = membership.entity_id, membership.role

    await clear_login_failures(user.email)
    mark_user_login(user, source=challenge.source)
    if entity_id == user.entity_id:
        await browser_session.issue_session(
            db, request, response, user, remember=challenge.remember, mfa_authenticated=True,
        )
    await db.commit()
    token = create_access_token(
        user.id,
        entity_id,
        role,
        remember=challenge.remember,
        token_version=user.token_version,
        mfa_authenticated=True,
    )
    return TokenResponse(access_token=token, user_id=user.id, entity_id=entity_id, role=role)


@router.post("/2fa/setup")
async def setup_2fa_endpoint(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Begin 2FA setup: generate secret and return QR URI."""
    try:
        result = await setup_2fa(db, user.id)
    except TwoFactorUnavailableError:
        raise _two_factor_unavailable() from None
    if "error" in result:
        raise HTTPException(400, result["error"])
    return result


@router.post("/2fa/verify")
async def verify_2fa_endpoint(
    req: TwoFactorCodeRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Verify TOTP, enable 2FA, and upgrade the current session to MFA."""
    try:
        result = await verify_and_enable_2fa(db, user.id, req.code)
    except TwoFactorUnavailableError:
        raise _two_factor_unavailable() from None
    if "error" in result:
        raise HTTPException(400, result["error"])
    token = create_access_token(
        user.id,
        user.entity_id,
        user.role,
        token_version=user.token_version,
        mfa_authenticated=True,
    )
    return {
        **result,
        "access_token": token,
        "token_type": "bearer",
        "user_id": user.id,
        "entity_id": user.entity_id,
        "role": user.role,
    }


@router.post("/2fa/disable")
async def disable_2fa_endpoint(
    req: TwoFactorCodeRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Disable 2FA after verifying current code."""
    resolved_client_ip = client_ip(request)
    if user.totp_enabled:
        await _require_second_factor_budget(user, resolved_client_ip)
    try:
        ok = await disable_2fa(db, user.id, req.code)
    except TwoFactorUnavailableError:
        raise _two_factor_unavailable() from None
    if not ok:
        if user.totp_enabled:
            await record_login_failure(user.email, resolved_client_ip)
        raise HTTPException(400, "Invalid code or 2FA not enabled")
    return {"disabled": True}


@router.get("/2fa/status")
async def get_2fa_status(
    user: User = Depends(get_current_user),
):
    """Check if 2FA is enabled for the current user."""
    return {"enabled": user.totp_enabled, "totp_enabled": user.totp_enabled}


class PermissionsResponse(BaseModel):
    role: str
    permissions: list[str]


@router.get("/permissions", response_model=PermissionsResponse)
async def get_permissions(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get the current user's role and all their permissions."""
    perms = await user_effective_permission_keys(
        db,
        user.id,
        user.entity_id,
        user.role,
    )
    return PermissionsResponse(
        role=user.role,
        permissions=sorted(perms),
    )


@router.get("/locales")
async def get_locales():
    """Return supported locales and the current request locale."""
    return {
        "supported": sorted(SUPPORTED_LOCALES),
        "current": get_locale(),
    }


# ── OAuth Schemas ──

class OAuthGoogleRequest(BaseModel):
    code: str | None = None        # Google auth code (first call)
    # Required with ``code``: an allowlisted redirect URI and the ``state``
    # issued by /oauth/google/start to this browser.
    redirect_uri: str | None = None
    state: str | None = None
    invitation_code: str | None = None
    team_invite_token: str | None = None
    chat_invite_token: str | None = None
    oauth_session: str | None = None  # Opaque token for retry with invite code
    public_chat_token: str | None = None
    remember_me: bool = False


class OAuthGoogleConfigResponse(BaseModel):
    enabled: bool
    client_id: str | None = None


# ── OAuth Endpoints ──

@router.get("/oauth/google/config", response_model=OAuthGoogleConfigResponse)
async def oauth_google_config(db: AsyncSession = Depends(get_db)):
    """Expose the public Google OAuth client id used by the login page."""
    from packages.core.services.oauth_provider_config import resolve_oauth_config

    cfg = await resolve_oauth_config(db, "gmail")
    if not cfg:
        return OAuthGoogleConfigResponse(enabled=False, client_id=None)
    return OAuthGoogleConfigResponse(enabled=True, client_id=cfg.client_id)


# Google sign-in CSRF and redirect protection.
#
# /oauth/google/start validates the redirect URI against the deployment's
# allowlist and returns a random ``state``. The browser also receives an
# HttpOnly cookie holding an HMAC over (issued-at, state, redirect URI), so the
# code exchange accepts only the state issued to that browser, for that
# redirect URI, within ten minutes. The web client additionally keeps the state
# in sessionStorage and refuses a callback whose state is missing or different.

GOOGLE_OAUTH_STATE_COOKIE = "manor_google_oauth_state"
GOOGLE_OAUTH_STATE_COOKIE_PATH = "/api/v1/auth/oauth/google"
GOOGLE_OAUTH_STATE_TTL_SECONDS = 600
GOOGLE_SIGN_IN_SCOPES = "openid email profile"
# The native app signs in with an id_token; this placeholder is never forwarded to Google.
GOOGLE_NATIVE_REDIRECT_URIS = frozenset({"manor://oauth"})


def google_web_redirect_uris() -> frozenset[str]:
    """Redirect URIs this deployment forwards to Google: {APP_URL}/oauth/callback plus configured extras."""
    settings = get_settings()
    base = (settings.APP_URL or settings.PUBLIC_BASE_URL or "").strip().rstrip("/")
    uris = {f"{base}/oauth/callback"} if base else set()
    uris.update(
        uri.strip() for uri in (settings.GOOGLE_OAUTH_REDIRECT_URIS or "").split(",") if uri.strip()
    )
    return frozenset(uris)


def _require_google_redirect_uri(redirect_uri: str | None, *, native: bool = False) -> str:
    allowed = google_web_redirect_uris() | (GOOGLE_NATIVE_REDIRECT_URIS if native else frozenset())
    if not redirect_uri or redirect_uri not in allowed:
        raise HTTPException(400, "Invalid redirect_uri")
    return redirect_uri


def _google_state_mac(issued_at: int, state: str, redirect_uri: str) -> str:
    message = f"google-oauth-state:v1:{issued_at}:{state}:{redirect_uri}"
    return hmac.new(
        get_settings().JWT_SECRET_KEY.encode(), message.encode(), hashlib.sha256,
    ).hexdigest()


def _google_state_cookie_secure(request: Request) -> bool:
    # Same transport rule as the persistent-login cookie.
    from urllib.parse import urlsplit

    origin = urlsplit(request.headers.get("origin") or str(request.base_url))
    cloud_tls_required = (
        get_settings().DEPLOYMENT_MODE.strip().lower() == "cloud"
    )
    return cloud_tls_required or origin.scheme == "https"


def _clear_google_state_cookie(response: Response) -> None:
    response.delete_cookie(
        GOOGLE_OAUTH_STATE_COOKIE, path=GOOGLE_OAUTH_STATE_COOKIE_PATH, httponly=True, samesite="lax",
    )


def _google_state_rejection() -> HTTPException:
    cleared = Response()
    _clear_google_state_cookie(cleared)
    return HTTPException(
        400, "Invalid or expired OAuth state. Please sign in with Google again.",
        headers={"set-cookie": cleared.headers["set-cookie"]},
    )


def _verify_google_state(request: Request, state: str | None, redirect_uri: str) -> None:
    """Accept only the state this browser was issued for this redirect URI."""
    cookie = request.cookies.get(GOOGLE_OAUTH_STATE_COOKIE, "")
    issued_raw, separator, mac = cookie.partition(".")
    if not state or not separator or not issued_raw.isdigit() or len(state) > 256:
        raise _google_state_rejection()
    issued_at = int(issued_raw)
    age = time.time() - issued_at
    if age < -60 or age > GOOGLE_OAUTH_STATE_TTL_SECONDS:
        raise _google_state_rejection()
    if not hmac.compare_digest(mac, _google_state_mac(issued_at, state, redirect_uri)):
        raise _google_state_rejection()


class OAuthGoogleStartRequest(BaseModel):
    redirect_uri: str = Field(min_length=1, max_length=2048)


class OAuthGoogleStartResponse(BaseModel):
    state: str
    client_id: str
    redirect_uri: str
    authorization_url: str


@router.post("/oauth/google/start", response_model=OAuthGoogleStartResponse)
async def oauth_google_start(
    req: OAuthGoogleStartRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Begin Google sign-in: validate the redirect URI and bind a fresh state to this browser."""
    import secrets
    from urllib.parse import urlencode

    from packages.core.services.oauth_provider_config import resolve_oauth_config

    redirect_uri = _require_google_redirect_uri(req.redirect_uri)
    cfg = await resolve_oauth_config(db, "gmail")
    if not cfg or not (cfg.client_id or "").strip():
        raise HTTPException(503, "Google sign-in is not configured")

    state = secrets.token_urlsafe(32)
    issued_at = int(time.time())
    response.set_cookie(
        GOOGLE_OAUTH_STATE_COOKIE,
        f"{issued_at}.{_google_state_mac(issued_at, state, redirect_uri)}",
        max_age=GOOGLE_OAUTH_STATE_TTL_SECONDS,
        path=GOOGLE_OAUTH_STATE_COOKIE_PATH,
        httponly=True,
        secure=_google_state_cookie_secure(request),
        # The exchange is a same-origin POST from the callback page; Lax never
        # sends this cookie on a cross-site POST.
        samesite="lax",
    )
    response.headers["Cache-Control"] = "no-store"
    authorize_url = (cfg.authorize_url or "https://accounts.google.com/o/oauth2/v2/auth").strip()
    query = urlencode({
        "client_id": cfg.client_id.strip(),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": GOOGLE_SIGN_IN_SCOPES,
        "claims": '{"id_token":{"amr":{"essential":true}}}',
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    })
    return OAuthGoogleStartResponse(
        state=state,
        client_id=cfg.client_id.strip(),
        redirect_uri=redirect_uri,
        authorization_url=f"{authorize_url}?{query}",
    )


def _google_link(subject: str):
    return select(OAuthAccount).where(
        OAuthAccount.provider == "google", OAuthAccount.provider_user_id == subject,
    )


async def _google_binding_candidate(db: AsyncSession, email: str) -> User | None:
    matches = await db.execute(
        select(User).where(func.lower(User.email) == email.lower()).limit(2).with_for_update()
    )
    try:
        return matches.scalar_one_or_none()
    except MultipleResultsFound:
        raise HTTPException(409, "Cannot link this Google account automatically. Contact support.") from None


async def _complete_google_binding(db: AsyncSession, user: User, sealed: str) -> None:
    from packages.core.credentials import get_credential_service
    from packages.core.services.team_invite_service import accept_team_invite_with_oauth

    data = get_credential_service().open_google_continuation(user.id, sealed)
    args = data["account"]
    link = await db.scalar(_google_link(args["provider_user_id"]).with_for_update())
    if (
        (link.id if link else None) != data["link_id"]
        or (link is not None and link.user_id != user.id)
        or (link is None and await _google_binding_candidate(db, args["email"]) is not user)
    ):
        raise HTTPException(401, _TWO_FACTOR_EXPIRED)
    if data["team_invite"]:
        result = await accept_team_invite_with_oauth(db, token=data["team_invite"], **args)
        resolved = result.user
        mark_email_verified(resolved, args["email"])
    else:
        if link is None:
            # Provisioning matches the stored email spelling exactly.
            args["email"] = user.email
        resolved, _ = await get_or_create_oauth_user(db, email_verified=data["email_verified"], **args)
    if resolved.id != user.id:
        raise HTTPException(401, _TWO_FACTOR_EXPIRED)
    link = await db.scalar(_google_link(args["provider_user_id"]))
    link.mfa_confirmed_subject = args["provider_user_id"]


@router.post("/oauth/google")
async def oauth_google(req: OAuthGoogleRequest, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    """Exchange Google auth code for JWT. Creates or links user account.

    Two-step flow when invitation code is required for new users:
      1. First call with `code` → exchanges with Google, checks if user exists.
         If new + invite required → returns 403 with `oauth_session` token.
      2. Retry with `oauth_session` + `invitation_code` → creates user.

    Google already verifies the email, so OAuth users skip email verification.

    The `code` step requires an allowlisted `redirect_uri` and the `state`
    /oauth/google/start bound to this browser (400 otherwise). An account
    with 2FA requires a Manor challenge on first binding and whenever Google
    does not attest MFA for a previously confirmed subject.
    """
    import json
    import hashlib
    import hmac
    import base64
    import time
    from packages.core.services.oauth_provider_config import resolve_oauth_config

    cfg = await resolve_oauth_config(db, "gmail")
    if not cfg:
        raise HTTPException(500, "Google OAuth not configured")

    native_id_token = getattr(req, "id_token", None)  # Cloud-only field
    if req.oauth_session or native_id_token:
        # Nothing is forwarded to Google on these paths; still refuse a foreign URI.
        if req.redirect_uri is not None:
            _require_google_redirect_uri(req.redirect_uri, native=bool(native_id_token))
    else:
        redirect_uri = _require_google_redirect_uri(req.redirect_uri)
        _verify_google_state(request, req.state, redirect_uri)
        # The state is spent with this exchange.
        _clear_google_state_cookie(response)

    jwt_secret = get_settings().JWT_SECRET_KEY

    def _sign_session(data: dict) -> str:
        """Create a signed opaque token containing Google user info + tokens."""
        data["_ts"] = int(time.time())
        payload = base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
        sig = hmac.new(jwt_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def _verify_session(token: str) -> dict | None:
        """Verify and decode the signed session. Returns None if invalid/expired (10min)."""
        try:
            payload, sig = token.rsplit(".", 1)
            expected = hmac.new(jwt_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expected):
                return None
            data = json.loads(base64.urlsafe_b64decode(payload))
            if time.time() - data.get("_ts", 0) > 600:  # 10 min expiry
                return None
            return data
        except Exception:
            return None

    # ── Step 2: retry with oauth_session + invitation_code ──────────
    if req.oauth_session:
        session = _verify_session(req.oauth_session)
        if not session:
            raise HTTPException(400, "OAuth session expired. Please sign in with Google again.")
        info = session["info"]
        tokens = session["tokens"]
    else:
        # ── Step 1: exchange Google auth code ───────────────────────
        if not req.code:
            raise HTTPException(400, "Missing Google auth code")

        async with httpx.AsyncClient() as http:
            token_resp = await http.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": req.code,
                    "client_id": cfg.client_id,
                    "client_secret": cfg.client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
            if token_resp.status_code != 200:
                raise HTTPException(400, "Failed to exchange Google auth code")
            tokens = token_resp.json()

            userinfo_resp = await http.get(
                "https://www.googleapis.com/oauth2/v3/userinfo",
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
            )
            if userinfo_resp.status_code != 200:
                raise HTTPException(400, "Failed to get Google user info")
            info = userinfo_resp.json()

    if not info.get("sub") or not info.get("email"):
        raise HTTPException(400, "Google account did not return required profile fields")
    if info.get("email_verified") is False:
        raise HTTPException(400, "Google email is not verified")

    team_invite_token = (req.team_invite_token or "").strip()
    from packages.core.credentials import get_credential_service
    from packages.core.services.google_signin_mfa import has_google_mfa

    # Lock user before link, like the challenge completion path.
    owner_id = await db.scalar(_google_link(info["sub"]).with_only_columns(OAuthAccount.user_id))
    if owner_id:
        target = await db.scalar(select(User).where(User.id == owner_id).with_for_update())
    else:
        target = await _google_binding_candidate(db, info["email"])
    link = await db.scalar(_google_link(info["sub"]).with_for_update())
    if (link.user_id if link else None) != owner_id:
        raise HTTPException(409, "Account changed. Please sign in again.")
    verified_mfa = False
    if target is not None and target.totp_enabled:
        verified_email = provider_verified_claim(info.get("email_verified"))
        if (not link or team_invite_token) and not verified_email:
            raise HTTPException(400, "provider_email_verification_required")
        if target.deleted_at is not None or target.status != "active":
            raise HTTPException(401, "Account unavailable")
        if team_invite_token and target.email.lower() != info["email"].lower():
            raise HTTPException(403, "Invite email does not match account")
        if link and link.mfa_confirmed_subject == info["sub"] and not req.oauth_session:
            audiences = [cfg.client_id]
            verified_mfa = await has_google_mfa(native_id_token or tokens.get("id_token"), audiences, info["sub"])
        if not verified_mfa:
            sealed = get_credential_service().seal_google_continuation(target.id, {
                "link_id": link.id if link else None, "team_invite": team_invite_token,
                "email_verified": verified_email,
                "account": {
                    "provider": "google", "provider_user_id": info["sub"], "email": info["email"],
                    "display_name": info.get("name"), "first_name": info.get("given_name"),
                    "last_name": info.get("family_name"), "avatar_url": info.get("picture"),
                    "access_token": tokens.get("access_token"), "refresh_token": tokens.get("refresh_token"),
                    "locale": get_locale(),
                },
            })
            challenge = await _mfa_challenge_response(
                target, remember=req.remember_me,
                source="auth.oauth.google.team_invite" if team_invite_token else "auth.oauth.google",
                google_continuation=sealed,
            )
            if not link or link.mfa_confirmed_subject != info["sub"]:
                challenge["purpose"] = "confirm_google_link"
            return challenge
    if team_invite_token:
        if not provider_verified_claim(info.get("email_verified")):
            raise HTTPException(400, "provider_email_verification_required")
        from packages.core.services.team_invite_service import accept_team_invite_with_oauth

        existing_team_user_id = await db.scalar(
            select(User.id).where(func.lower(User.email) == info.get("email", "").lower())
        )

        accepted = await accept_team_invite_with_oauth(
            db,
            token=team_invite_token,
            provider="google",
            provider_user_id=info["sub"],
            email=info.get("email", ""),
            display_name=info.get("name"),
            first_name=info.get("given_name"),
            last_name=info.get("family_name"),
            avatar_url=info.get("picture"),
            access_token=tokens.get("access_token"),
            refresh_token=tokens.get("refresh_token"),
            locale=get_locale(),
        )
        if provider_verified_claim(info.get("email_verified")):
            mark_email_verified(accepted.user, info["email"])
        if accepted.user.totp_enabled and not (verified_mfa and accepted.user.id == target.id):
            raise HTTPException(409, "Account changed. Please sign in again.")
        mark_user_login(accepted.user, source="auth.oauth.google.team_invite")
        await browser_session.issue_session(db, request, response, accepted.user, remember=req.remember_me, mfa_authenticated=verified_mfa)
        token = create_access_token(
            accepted.user.id,
            accepted.user.entity_id,
            accepted.user.role,
            remember=req.remember_me,
            token_version=accepted.user.token_version,
            mfa_authenticated=verified_mfa,
        )
        return TokenResponse(
            access_token=token,
            user_id=accepted.user.id,
            entity_id=accepted.user.entity_id,
            role=accepted.user.role,
            is_new=existing_team_user_id is None,
        )

    # ── Invitation code gate (only for NEW users) ──────────────────
    if not link and not provider_verified_claim(info.get("email_verified")):
        raise HTTPException(400, "provider_email_verification_required")

    invite_row = None
    allow_public_customer_signup = False
    allow_chat_signup = False
    if not link and target is None:
        from packages.core.services.invitation_codes import (
            InvitationCodeError,
            is_required as invite_required,
            validate_code as validate_invite,
            redeem_code as redeem_invite,
        )
        code_str = (req.invitation_code or "").strip()
        if req.chat_invite_token:
            from packages.core.services.chat_room_invites import valid_chat_registration_invite
            allow_chat_signup = await valid_chat_registration_invite(db, req.chat_invite_token, info["email"])
            if not allow_chat_signup:
                raise HTTPException(403, "Chat invitation is invalid or does not match this email")
        if req.public_chat_token:
            from packages.core.models.channel import ChannelConfig
            public_chat = (await db.execute(
                select(ChannelConfig).where(
                    ChannelConfig.channel_type == "webchat",
                    ChannelConfig.status == "active",
                    ChannelConfig.config["public_token"].astext == req.public_chat_token,
                )
            )).scalar_one_or_none()
            allow_public_customer_signup = bool(public_chat and (public_chat.config or {}).get("login_required"))
        must_have_code = False if (allow_public_customer_signup or allow_chat_signup) else await invite_required(db)
        if code_str:
            try:
                invite_row = await validate_invite(db, code_str)
            except InvitationCodeError as e:
                raise HTTPException(403, str(e))
        elif must_have_code:
            # Return 403 with a signed session so the frontend can retry
            session_token = _sign_session({
                "info": {k: info.get(k) for k in ("sub", "email", "email_verified", "name", "given_name", "family_name", "picture")},
                "tokens": {"access_token": tokens.get("access_token"), "refresh_token": tokens.get("refresh_token")},
            })
            raise HTTPException(
                403,
                detail={
                    "message": "Registration is invite-only right now. Enter your invitation code to continue.",
                    "oauth_session": session_token,
                },
            )

    user, _is_new = await get_or_create_oauth_user(
        db,
        provider="google",
        provider_user_id=info["sub"],
        email=target.email if target and not link else info["email"],
        email_verified=provider_verified_claim(info.get("email_verified")),
        display_name=info.get("name"),
        first_name=info.get("given_name"),
        last_name=info.get("family_name"),
        avatar_url=info.get("picture"),
        access_token=tokens.get("access_token"),
        refresh_token=tokens.get("refresh_token"),
        locale=get_locale(),
    )
    if _is_new and allow_public_customer_signup:
        user.role = "external"
        await db.flush()

    if _is_new and invite_row is not None:
        from packages.core.models.user import Entity
        entity = (await db.execute(
            select(Entity).where(Entity.id == user.entity_id)
        )).scalar_one()
        await redeem_invite(db, invite_row, user=user, entity=entity)
        # Don't catch — if redemption fails, let the error propagate
        # so the user sees it and can retry. Silent failures = lost credits.


    if user.totp_enabled and not (verified_mfa and target.id == user.id):
        raise HTTPException(409, "Account changed. Please sign in again.")

    mark_user_login(user, source="auth.oauth.google")
    await browser_session.issue_session(db, request, response, user, remember=req.remember_me, mfa_authenticated=verified_mfa)
    # Persist signup/login before waiting on the external welcome email.
    await db.commit()

    if _is_new:
        # Welcome email for new OAuth users (verification is skipped)
        try:
            from packages.core.services.email_service import send_welcome_email
            await send_welcome_email(user.email, user.display_name or user.email.split("@")[0])
        except Exception:
            pass  # non-fatal

    token = create_access_token(
        user.id,
        user.entity_id,
        user.role,
        remember=req.remember_me,
        token_version=user.token_version,
        mfa_authenticated=verified_mfa,
    )
    return TokenResponse(
        access_token=token,
        user_id=user.id,
        entity_id=user.entity_id,
        role=user.role,
        is_new=_is_new,
    )




# ── User Management Schemas ──

class InviteUserRequest(BaseModel):
    email: str
    role: str = "member"

    _assignable_role = field_validator("role")(require_assignable_role)


class ChangeRoleRequest(BaseModel):
    role: str

    _assignable_role = field_validator("role")(require_assignable_role)


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


# ── Helpers ──

async def _require_admin(db: AsyncSession, user: User):
    """Raise 403 if user is not owner or admin."""
    from packages.core.permissions import user_is_effective_entity_admin

    if not await user_is_effective_entity_admin(db, user):
        raise HTTPException(403, "Requires owner or admin role")


# ── User Management Endpoints ──

@router.get("/users", response_model=list[UserResponse])
async def get_users(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List all users in the entity (owner/admin only)."""
    await _require_admin(db, user)
    users = await list_users(db, user.entity_id)
    return [
        _user_response(u)
        for u in users
    ]


@router.post("/users/invite", response_model=UserResponse)
async def invite_user_endpoint(
    req: InviteUserRequest,
    _gate=Depends(require_plan("users")),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Invite a new user by email (owner/admin only)."""
    await _require_admin(db, user)
    new_user = await invite_user(db, user.entity_id, req.email, req.role)
    return _user_response(new_user)


@router.put("/users/{user_id}/role", response_model=UserResponse)
async def change_user_role(
    user_id: str,
    req: ChangeRoleRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Change a user's role (owner/admin only; owner/admin targets and grants need an owner)."""
    from packages.core.services.team_authority import (
        require_can_grant_role,
        require_can_manage_member,
    )

    await _require_admin(db, user)
    await require_can_manage_member(db, user, user_id=user_id)
    await require_can_grant_role(db, user, role_name=req.role)
    updated = await update_user_role(db, user_id, user.entity_id, req.role)
    if not updated:
        raise HTTPException(404, "User not found")
    return _user_response(updated)


@router.delete("/users/{user_id}", status_code=204)
async def delete_user(
    user_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Deactivate a user in this company (owner/admin only).

    Scoped to the current Entity, like deactivating their Team member: their
    other companies and their login stay intact. For full account deletion
    (soft-delete + 30-day grace + Stripe cancel + cascade), use
    ``DELETE /auth/me``."""
    from packages.core.services.people_service import deactivate_entity_member
    from packages.core.services.team_authority import require_can_manage_member

    await _require_admin(db, user)
    await require_can_manage_member(db, user, user_id=user_id)
    ok = await deactivate_entity_member(db, user_id=user_id, entity_id=user.entity_id)
    if not ok:
        raise HTTPException(404, "User not found")
    return Response(status_code=204)


# ── User directory lookups (P3 — used by ShareDialog & access requests) ─

class LookupByEmailRequest(BaseModel):
    email: str


class UserSummary(BaseModel):
    """Minimal user shape returned by lookup endpoints. Excludes role and
    sensitive fields to keep these endpoints safe to call from any
    authenticated user (vs ``/users`` which is admin-only)."""
    id: str
    email: str
    display_name: str | None = None
    avatar_url: str | None = None


@router.get("/users/directory", response_model=list[UserSummary])
async def list_user_directory(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List minimal in-entity user directory entries.

    This supports collaboration surfaces such as mentions, assignee
    pickers, and direct-message compose for non-admin users. It
    deliberately excludes role/status/profile-management fields; the
    richer ``/users`` endpoint remains owner/admin-only.
    """
    rows = (
        await db.execute(
            select(User)
            .join(UserMembership, UserMembership.user_id == User.id)
            .where(
                UserMembership.entity_id == user.entity_id,
                UserMembership.status == "active",
                User.deleted_at.is_(None),
                User.status == "active",
            )
            .order_by(User.display_name.asc().nulls_last(), User.email.asc())
        )
    ).scalars().all()
    return [
        UserSummary(
            id=row.id,
            email=row.email,
            display_name=row.display_name,
            avatar_url=real_avatar_url(row.avatar_url),
        )
        for row in rows
    ]


@router.post("/users/lookup-by-email", response_model=UserSummary)
async def lookup_user_by_email(
    req: LookupByEmailRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Resolve an email address to a user_id within the caller's entity.

    Returns 404 if no match exists. Tenant-scoped, so this is at worst an
    in-entity enumeration probe — acceptable for the share/grant flow.
    Returns no role / status / phone / timezone.
    """
    from sqlalchemy import func
    email_norm = (req.email or "").strip().lower()
    if not email_norm:
        raise HTTPException(400, "email is required")
    row = (
        await db.execute(
            select(User).join(UserMembership, UserMembership.user_id == User.id).where(
                func.lower(User.email) == email_norm,
                UserMembership.entity_id == user.entity_id,
                UserMembership.status == "active",
                User.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(404, "No user with that email in this organization")
    return UserSummary(
        id=row.id,
        email=row.email,
        display_name=row.display_name,
        avatar_url=real_avatar_url(row.avatar_url),
    )


class BatchUsersRequest(BaseModel):
    ids: list[str]


@router.post("/users/batch", response_model=list[UserSummary])
async def batch_get_users(
    req: BatchUsersRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Fetch minimal user info for a list of ids (entity-scoped).

    Drives the ShareDialog's "show email + name beside each grant" without
    forcing the caller to make N round-trips. Returns only ids that resolve
    to users in the caller's entity — silently drops the rest.
    """
    if not req.ids:
        return []
    # Cap to a sane limit to keep this from becoming an unbounded scan.
    ids = list({i for i in req.ids if i})[:200]
    if not ids:
        return []
    rows = (
        await db.execute(
            select(User).join(UserMembership, UserMembership.user_id == User.id).where(
                User.id.in_(ids),
                UserMembership.entity_id == user.entity_id,
                UserMembership.status == "active",
                User.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    return [
        UserSummary(
            id=u.id,
            email=u.email,
            display_name=u.display_name,
            avatar_url=real_avatar_url(u.avatar_url),
        )
        for u in rows
    ]


# ── Account deletion (self-service, with 30-day restore window) ────────────

class DeleteAccountResponse(BaseModel):
    user_id: str
    entity_cascaded: bool
    oauth_revoked: int
    grace_days: int


async def _account_holder(request: Request, user: User = Depends(get_current_user)) -> User:
    if request.state.auth_client or request.state.impersonation or request_from_mcp_client(request):
        raise HTTPException(403, "Sign in directly to manage your account")
    return user


class TransferMyKnowledgeRequest(BaseModel):
    entity_id: str


@router.post("/me/transfer-knowledge")
async def transfer_my_knowledge(
    req: TransferMyKnowledgeRequest,
    user: User = Depends(_account_holder),
    db: AsyncSession = Depends(get_db),
):
    """Account-holder action, not an agent or staff offboarding tool."""
    if req.entity_id != user.entity_id:
        raise HTTPException(403, "Switch to the intended company before transferring Knowledge")
    active_id = await db.scalar(select(User.id).where(
        User.id == user.id, User.deleted_at.is_(None), User.status == "active",
    ).with_for_update())
    membership = await db.scalar(select(UserMembership).where(
        UserMembership.user_id == user.id, UserMembership.entity_id == req.entity_id,
        UserMembership.deleted_at.is_(None), UserMembership.status == "active",
    ).with_for_update())
    if not active_id or not membership or membership.role not in {"owner", "admin", "member"}:
        raise HTTPException(403, "Active company membership required")
    from packages.core.services.knowledge_ownership import transfer_user_knowledge_to_entity
    result = await transfer_user_knowledge_to_entity(
        db, entity_id=req.entity_id, departing_user_id=user.id, actor_user_id=user.id,
    )
    return {"documents_transferred": result.document_count, "folders_transferred": result.folder_count}


@router.delete("/me", response_model=DeleteAccountResponse)
async def delete_my_account(
    user: User = Depends(_account_holder),
    db: AsyncSession = Depends(get_db),
):
    return await _delete_account(db, user, delete_owned_knowledge=False)


@router.delete("/me/including-owned-knowledge", response_model=DeleteAccountResponse)
async def delete_my_account_and_knowledge(
    user: User = Depends(_account_holder), db: AsyncSession = Depends(get_db),
):
    return await _delete_account(db, user, delete_owned_knowledge=True)


async def _delete_account(db: AsyncSession, user: User, *, delete_owned_knowledge: bool):
    """Soft-delete the authenticated user's account. Restorable for
    ``USER_PURGE_GRACE_DAYS`` days via the login flow.

    Side effects (synchronous):
      * Per-provider OAuth revoke (best-effort)
      * If user is sole admin of entity → cascade-soft-delete entity
        + workspaces + cancel Stripe subscription
    Hard delete + reference anonymization runs in the nightly
    ``ops.purge_soft_deleted_users`` Celery task."""
    from packages.core.services.user_lifecycle import (
        USER_PURGE_GRACE_DAYS, soft_delete_user,
    )
    summary = await soft_delete_user(db, user.id, delete_owned_knowledge=delete_owned_knowledge)
    return DeleteAccountResponse(
        user_id=summary["user_id"],
        entity_cascaded=summary["entity_cascaded"],
        oauth_revoked=summary["oauth_revoked"],
        grace_days=USER_PURGE_GRACE_DAYS,
    )


class RestoreAccountRequest(BaseModel):
    email: str
    password: str
    totp_code: str | None = None


@router.post("/me/restore")
async def restore_my_account(
    req: RestoreAccountRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Restore a soft-deleted account via email + password (no JWT —
    the user has logged out by this point). Behaves like a login: on
    success, the account is un-deleted and a new JWT is returned.

    With 2FA enabled it answers ``{"requires_2fa": true, "user_id"}`` until
    the request also carries a valid ``totp_code`` (the password-login
    contract); nothing is restored before that.

    Returns 404 if the email isn't soft-deleted (or never existed).
    Password mismatch returns 401 to avoid leaking which emails are
    in trash."""
    from packages.core.services.auth_service import (
        get_user_by_email_including_deleted, verify_password, create_access_token,
        mark_user_login,
    )
    from packages.core.services.user_lifecycle import restore_user

    login_id = (req.email or "").strip()
    resolved_client_ip = client_ip(request)
    rate_decision = await check_login_allowed(login_id, resolved_client_ip)
    if not rate_decision.allowed:
        raise HTTPException(
            429,
            "Too many login attempts. Try again later.",
            headers={"Retry-After": str(rate_decision.retry_after)},
        )
    user = await get_user_by_email_including_deleted(db, req.email)
    if not user or user.deleted_at is None:
        raise HTTPException(404, "No deleted account matches that email")
    if not verify_password(req.password, user.password_hash):
        await record_login_failure(login_id, resolved_client_ip)
        raise HTTPException(401, "Invalid credentials")
    if user.totp_enabled:
        if not req.totp_code:
            return {"requires_2fa": True, "user_id": user.id}
        if not await _second_factor_ok(db, user, req.totp_code):
            await record_login_failure(login_id, resolved_client_ip)
            raise HTTPException(401, "Invalid 2FA code")
    restored = await restore_user(db, user.id)
    if not restored:
        raise HTTPException(410, "Account already purged — no longer recoverable")
    await clear_login_failures(login_id)
    mark_user_login(restored, source="auth.restore")
    token = create_access_token(
        restored.id,
        restored.entity_id,
        restored.role,
        token_version=restored.token_version,
        mfa_authenticated=bool(restored.totp_enabled),
    )
    return {"access_token": token, "user_id": restored.id}


@router.get("/me/grace-days")
async def get_account_grace_days():
    """Surface the configured user-account grace window. Mirrors the
    workspace endpoint at /workspaces/trash/grace-days."""
    from packages.core.services.user_lifecycle import USER_PURGE_GRACE_DAYS
    return {"grace_days": USER_PURGE_GRACE_DAYS}


@router.put("/password")
async def change_own_password(
    req: ChangePasswordRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Change the current user's password."""
    try:
        ok = await change_password(db, user.id, req.old_password, req.new_password)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not ok:
        raise HTTPException(400, "Invalid old password")
    return {"detail": "Password changed"}


# ── Password Reset Schemas ──

class ForgotPasswordRequest(BaseModel):
    email: str


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str


# ── Password Reset Endpoints ──

@router.post("/forgot-password")
async def forgot_password(
    req: ForgotPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Return the same generic response for known and unknown email addresses.

    Both cases exercise shared storage and return 503 if it is unavailable.
    """
    from packages.core.services.password_reset_service import (
        PasswordResetUnavailableError,
        request_password_reset,
    )
    from packages.core.services.email_service import send_password_reset_email

    try:
        token = await request_password_reset(db, req.email)
    except PasswordResetUnavailableError:
        raise HTTPException(503, "Password reset is temporarily unavailable. Please try again.") from None
    if token:
        try:
            sent = await send_password_reset_email(req.email.strip().lower(), token)
        except Exception:
            sent = False
        if not sent:
            logger.warning("Password reset email delivery unavailable")
    return {"detail": "If that email exists, a reset link has been sent."}


@router.post("/reset-password")
async def reset_password_endpoint(
    req: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Reset password using a valid reset token."""
    from packages.core.services.password_reset_service import PasswordResetUnavailableError, reset_password

    try:
        ok = await reset_password(db, req.token, req.new_password)
    except PasswordResetUnavailableError:
        raise HTTPException(503, "Password reset is temporarily unavailable. Please try again.") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not ok:
        raise HTTPException(400, {
            "code": "auth.password_reset.invalid_token",
            "message": "Invalid or expired reset token",
        })
    await db.commit()
    return {"detail": "Password has been reset"}
