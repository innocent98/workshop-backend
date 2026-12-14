"""
Authentication service layer.
Business logic for user registration, login, and password recovery.
"""

import ipaddress
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple
from uuid import UUID, uuid4

from fastapi import HTTPException, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import attempt_limit
from app.core.logger import log
from app.core.security import create_session_token, get_password_hash, verify_password
from app.db.models.artisan_profile import ArtisanProfile
from app.db.models.otp import OTP, OTPType
from app.db.models.password_reset import PasswordResetToken
from app.db.models.push_device import PushDevice
from app.db.models.service import Service, UserService
from app.db.models.user import User, UserType
from app.utils.email import send_otp_email, send_welcome_email
from app.utils.file_upload import save_profile_picture
from app.utils.otp import calculate_otp_expiry, generate_otp, is_otp_expired


def parse_uuid(user_id: str) -> UUID:
    """
    Safely parse a string to UUID.
    Raises HTTP 400 if invalid UUID format.
    """
    try:
        return UUID(user_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid user ID format. Expected UUID, got: {user_id}",
        )


# One answer for every refused sign-up step, whatever the reason.
STEP_UNAVAILABLE = "This registration step is no longer available. Please sign in to continue."
UNKNOWN_SERVICE = "One or more selected services are not recognised. Please refresh and try again."

PASSWORD_RETRY_SCOPE = "register_password"
SIGN_UP_CODE_SCOPE = "register_otp"
RESET_CODE_SCOPE = "reset_code"
CODE_GUESS_SCOPE = "code_guesses"
CODE_ISSUE_SCOPE = "code_issue"
CODE_GUESS_CLIENT_SCOPE = "code_guesses_client"
CODE_ISSUE_CLIENT_SCOPE = "code_issue_client"
EMAIL_CHANGE_CODE_SCOPE = "email_change_code"
EMAIL_UNAVAILABLE = "That email address can't be used. Please try a different one."

# Emailed codes are short, so guessing is capped per code (5) and again across codes: a small
# budget for each client and a larger one for the address or account, so that one client cannot
# use up what its owner needs. A new code restores neither. Issued codes are capped the same way.
# Budgets are time-boxed: see docs/sop/registration-step-guards.md.
CODE_WINDOW_SECONDS = 24 * 60 * 60
CODE_GUESSES_PER_CLIENT = 20
CODE_GUESSES_PER_ADDRESS = 200
CODES_PER_CLIENT = 10
CODES_PER_ADDRESS = 100


def _step_unavailable() -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=STEP_UNAVAILABLE)


def _take_attempt(
    scope: str,
    key: str,
    limit: int = attempt_limit.DEFAULT_MAX,
    window: int = attempt_limit.DEFAULT_WINDOW_SECONDS,
) -> bool:
    """Count one attempt before making it. False when used up; 503 if it cannot be counted."""
    try:
        return attempt_limit.begin_attempt(scope, key, limit, window, fail_closed=True)
    except attempt_limit.LimiterUnavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="This action is temporarily unavailable. Please try again in a few minutes.",
        )


def _too_many(message: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=message)


def _client_bucket(client: str) -> str:
    """
    One budget per caller. An IPv6 caller can easily hold a whole /48, so that is the unit.
    The budget is per email address as well, so sharing a network costs other users nothing.
    """
    try:
        address = ipaddress.ip_address(client)
    except ValueError:
        return client
    if address.version == 4:
        return client
    if address.ipv4_mapped:
        return str(address.ipv4_mapped)
    return str(ipaddress.ip_network((int(address), 48), strict=False))


def _take_layered(
    client_scope: str,
    address_scope: str,
    owner_key: str,
    client: str,
    per_client: int,
    per_address: int,
) -> Optional[list[tuple[str, str]]]:
    """
    Count against the caller's share first, then the address-wide ceiling. A caller who has used
    its share stops there, so it cannot eat into the ceiling. Returns what was counted, or None.
    """
    layers = [
        (client_scope, f"{owner_key}|{_client_bucket(client)}", per_client),
        (address_scope, owner_key, per_address),
    ]
    for scope, key, limit in layers:
        if not _take_attempt(scope, key, limit, CODE_WINDOW_SECONDS):
            return None
    return [(scope, key) for scope, key, _ in layers]


def _require_guess_budget(otp_type: OTPType, owner: str, client: str) -> None:
    if not _take_layered(
        CODE_GUESS_CLIENT_SCOPE,
        CODE_GUESS_SCOPE,
        f"{otp_type.value}:{owner}",
        client,
        CODE_GUESSES_PER_CLIENT,
        CODE_GUESSES_PER_ADDRESS,
    ):
        raise _too_many("Too many incorrect attempts. Please try again later.")


def _require_code_budget(otp_type: OTPType, email: str, client: str) -> list[tuple[str, str]]:
    """Checked before a code is issued, so a refusal leaves the current code usable."""
    counted = _take_layered(
        CODE_ISSUE_CLIENT_SCOPE,
        CODE_ISSUE_SCOPE,
        f"{otp_type.value}:{email}",
        client,
        CODES_PER_CLIENT,
        CODES_PER_ADDRESS,
    )
    if not counted:
        raise _too_many("Too many codes requested. Please try again later.")
    return counted


def _release_code_budget(counted: list[tuple[str, str]]) -> None:
    """Give the count back when no code went out."""
    for scope, key in counted:
        attempt_limit.release_attempt(scope, key)


def _live_code(db: Session, user_id: UUID, otp_type: OTPType) -> Optional[OTP]:
    """The newest unused code of this type (sending a code retires the earlier ones)."""
    return (
        db.query(OTP)
        .filter(OTP.user_id == user_id, OTP.otp_type == otp_type, OTP.is_used.is_(False))
        .order_by(OTP.created_at.desc(), OTP.id.desc())
        .first()
    )


def _refusal(http_status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=http_status, detail={"code": code, "message": message})


def _email_in_use(db: Session, email: str, by_other_than: UUID) -> bool:
    return (
        db.query(User.id).filter(func.lower(User.email) == email, User.id != by_other_than).first()
        is not None
    )


def _retire_codes(db: Session, user_id: UUID, *otp_types: OTPType) -> None:
    db.query(OTP).filter(
        OTP.user_id == user_id, OTP.otp_type.in_(otp_types), OTP.is_used.is_(False)
    ).update({"is_used": True}, synchronize_session=False)


def _end_sessions(db: Session, user: User) -> None:
    """
    After a change of password or email, nothing issued before it still works: sessions, emailed
    codes and reset tokens. Push stops until a device registers again.
    """
    user.token_version += 1
    db.query(PushDevice).filter(PushDevice.user_id == user.id).update(
        {"is_active": False}, synchronize_session=False
    )
    _retire_codes(db, user.id, *OTPType)
    db.query(PasswordResetToken).filter(PasswordResetToken.user_id == user.id).update(
        {"is_used": True}, synchronize_session=False
    )


def _hold_user(db: Session, user_id: UUID, email: str) -> bool:
    """
    Take the user row before any of its codes, the order an email change uses. Call this before
    replacing codes; the lock is the one the new row would take anyway. False if the account has
    left ``email`` since it was looked up, so no code must be sent there.
    """
    held = (
        db.query(User.id)
        .filter(User.id == user_id, User.email == email.lower())
        .with_for_update(read=True, key_share=True)
        .first()
    )
    return held is not None


def _store_email_change_code(
    db: Session, user_id: UUID, new_email: str, code: str, credentials: tuple
) -> None:
    # The user row is locked before its codes, the same order as confirming, so the two cannot
    # deadlock.
    current = (
        db.query(User.hashed_password, User.token_version)
        .filter(User.id == user_id)
        .with_for_update()
        .one()
    )
    if tuple(current) != credentials:  # changed while the mail was being sent
        db.rollback()
        raise _refusal(409, "request_superseded", "Your account changed. Please start again.")
    _retire_codes(db, user_id, OTPType.EMAIL_CHANGE)
    db.add(
        OTP(
            user_id=user_id,
            otp_code=code,
            otp_type=OTPType.EMAIL_CHANGE,
            target_email=new_email,
            expires_at=calculate_otp_expiry(minutes=10),
        )
    )
    db.commit()


class AuthService:
    """Authentication service handling all auth operations"""

    @staticmethod
    def _registering_user(db: Session, user_id: str) -> User:
        """The account behind a sign-up step, only while that sign-up is still open."""
        user = db.query(User).filter(User.id == parse_uuid(user_id)).first()
        if not user or not user.is_active or user.registration_completed:
            raise _step_unavailable()
        return user

    @staticmethod
    def _require_step_owner(user: User, caller_id: Optional[str]) -> None:
        """
        Steps after email verification. A Google account is signed in throughout sign-up,
        so it must present its own token; an email sign-up has no token yet.
        """
        if not user.is_email_verified:
            raise _step_unavailable()
        if user.google_id and caller_id != str(user.id):
            raise _step_unavailable()

    @staticmethod
    def create_user_personal_info(
        db: Session,
        full_name: str,
        email: str,
        phone_number: str,
        user_type: str,
    ) -> User:
        """
        Step 1: Create user with personal information.
        Registration is not completed yet.
        """
        # Check if email already exists
        existing_user = db.query(User).filter(User.email == email).first()
        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Email already registered"
            )

        # Check if phone number already exists
        existing_phone = db.query(User).filter(User.phone_number == phone_number).first()
        if existing_phone:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Phone number already registered"
            )

        # Create user (password not set yet, registration not completed)
        user = User(
            full_name=full_name,
            email=email.lower(),
            phone_number=phone_number,
            user_type=UserType(user_type),
            registration_completed=False,
        )

        db.add(user)
        db.commit()
        db.refresh(user)

        log.info(f"User created with personal info: {user.email} (ID: {user.id})")
        return user

    @staticmethod
    def set_user_password(
        db: Session,
        user_id: str,
        password: str,
    ) -> User:
        """
        Step 2: Set user password. Writable only until the email is verified.
        """
        user = AuthService._registering_user(db, user_id)

        if user.is_email_verified:
            # The app lets the user go back to this page after verifying. Re-submitting the
            # password already on file succeeds without writing anything.
            if not user.hashed_password:
                raise _step_unavailable()
            if not _take_attempt(PASSWORD_RETRY_SCOPE, str(user.id)):
                raise _too_many("Too many incorrect attempts. Please try again in a few minutes.")
            if not verify_password(password, user.hashed_password):
                raise _step_unavailable()
            attempt_limit.release_attempt(PASSWORD_RETRY_SCOPE, str(user.id))
            return user

        # Hash and store password
        user.hashed_password = get_password_hash(password)
        db.commit()
        db.refresh(user)

        log.info(f"Password set for user: {user.email}")
        return user

    @staticmethod
    async def send_verification_otp(
        db: Session,
        user_id: str,
        email: str,
        client: str,
    ) -> bool:
        """
        Step 3a: Send OTP for email verification.
        """
        normalized_email = email.strip().lower()

        user = AuthService._registering_user(db, user_id)
        if user.email.lower() != normalized_email:
            raise _step_unavailable()
        uuid_id = user.id
        counted = _require_code_budget(OTPType.PHONE_VERIFICATION, user.email.lower(), client)

        try:
            # Invalidate any existing unused OTPs for this user
            db.query(OTP).filter(
                OTP.user_id == uuid_id,
                OTP.otp_type == OTPType.PHONE_VERIFICATION,
                OTP.is_used.is_(False),
            ).update({"is_used": True})

            # Generate new OTP
            otp_code = generate_otp()
            expires_at = calculate_otp_expiry(minutes=10)

            otp = OTP(
                user_id=user.id,
                otp_code=otp_code,
                otp_type=OTPType.PHONE_VERIFICATION,
                expires_at=expires_at,
            )
            db.add(otp)
            db.flush()

            # Send OTP via email first; commit only if dispatch succeeds.
            success = await send_otp_email(user.email, otp_code, purpose="verification")
            if not success:
                db.rollback()
                _release_code_budget(counted)  # nothing went out
                log.error(f"Failed to send verification OTP email to {user.email}")
                return False

            db.commit()
            log.info(f"Verification OTP sent to {user.email}")
            return True
        except HTTPException:
            db.rollback()
            raise
        except Exception as e:
            db.rollback()
            _release_code_budget(counted)
            log.error(f"Unexpected error while sending verification OTP: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to send verification OTP",
            )

    @staticmethod
    def verify_otp(
        db: Session,
        user_id: str,
        otp_code: str,
        client: str,
    ) -> User:
        """
        Step 3b: Verify OTP code.
        """
        user = AuthService._registering_user(db, user_id)
        _require_guess_budget(OTPType.PHONE_VERIFICATION, str(user.id), client)
        otp = _live_code(db, user.id, OTPType.PHONE_VERIFICATION)

        if (
            not otp
            or not _take_attempt(SIGN_UP_CODE_SCOPE, str(otp.id))
            or otp.otp_code != otp_code
        ):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid OTP code")

        # Check if OTP is expired
        if is_otp_expired(otp.expires_at):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="OTP has expired")

        # Mark OTP as used
        otp.is_used = True

        # Mark email as verified
        user.is_email_verified = True

        # Artisans are NOT auto-verified any more: identity verification (NIN + selfie
        # via Dojah, or admin override) is a separate flow. Just make sure a profile exists.
        if user.user_type == UserType.ARTISAN:
            artisan_profile = (
                db.query(ArtisanProfile).filter(ArtisanProfile.user_id == user.id).first()
            )
            if not artisan_profile:
                db.add(ArtisanProfile(user_id=user.id))

        db.commit()
        db.refresh(user)

        log.info(f"OTP verified for user: {user.email}")
        return user

    @staticmethod
    def select_user_services(
        db: Session,
        user_id: str,
        user_type: str,
        service_names: list[str],
        caller_id: Optional[str],
    ) -> User:
        """
        Step 4: Select services.
        """
        user = AuthService._registering_user(db, user_id)
        AuthService._require_step_owner(user, caller_id)

        # Verify user type matches
        if user.user_type.value != user_type:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="User type mismatch"
            )

        return AuthService.replace_user_services(db, user, service_names)

    @staticmethod
    def replace_user_services(db: Session, user: User, service_names: list[str]) -> User:
        """
        Replace a user's services, matched by name. Any unknown name rejects the whole request
        and leaves the current selection untouched. The caller has already authorised ``user``.
        """
        names = set(service_names)
        services = db.query(Service).filter(Service.name.in_(names)).all()
        if len(services) != len(names):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=UNKNOWN_SERVICE)

        db.query(UserService).filter(UserService.user_id == user.id).delete()
        db.add_all(UserService(user_id=user.id, service_id=service.id) for service in services)

        db.commit()
        db.refresh(user)

        log.info(f"Services selected for user {user.email}: {sorted(names)}")
        return user

    @staticmethod
    async def complete_user_profile(
        db: Session,
        user_id: str,
        bio: Optional[str],
        profile_picture: Optional[UploadFile],
        caller_id: Optional[str],
    ) -> User:
        """
        Step 5: Complete profile with bio and picture.
        Marks registration as completed.
        """
        user = AuthService._registering_user(db, user_id)
        AuthService._require_step_owner(user, caller_id)

        # Update bio if provided
        if bio:
            user.bio = bio

        # Upload profile picture if provided
        if profile_picture:
            image_url = await save_profile_picture(profile_picture, str(user.id))
            if image_url:
                user.profile_picture_url = image_url

        # Mark registration as completed
        user.registration_completed = True

        db.commit()
        db.refresh(user)

        # Send welcome email
        await send_welcome_email(user.email, user.full_name)

        log.info(f"Registration completed for user: {user.email}")
        return user

    @staticmethod
    def login_user(
        db: Session,
        email: str,
        password: str,
    ) -> Tuple[str, User]:
        """
        Standard login with email and password.
        Returns access token and user object.
        """
        user = db.query(User).filter(User.email == email.lower()).first()
        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password"
            )

        # Verify password
        if not user.hashed_password or not verify_password(password, user.hashed_password):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password"
            )

        # Check if user is active
        if not user.is_active:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is inactive")

        # Check if email is verified
        if not user.is_email_verified:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Email address not verified. Please verify your email to continue.",
            )

        # Check if registration is completed
        if not user.registration_completed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Please complete your registration"
            )

        access_token = create_session_token(user)

        log.info(f"User logged in: {user.email}")
        return access_token, user

    @staticmethod
    def google_sign_in(
        db: Session,
        google_id: str,
        email: str,
        full_name: str,
        user_type: Optional[str] = None,
        profile_picture_url: Optional[str] = None,
    ) -> Tuple[str, User, bool]:
        """
        Google OAuth sign-in.
        Creates user if doesn't exist, otherwise logs in.
        Returns access token, user object, and is_new_user flag.
        """
        # Check if user exists with this Google ID
        user = db.query(User).filter(User.google_id == google_id).first()
        is_new_user = False

        if not user:
            # Check if email exists (user might have registered manually)
            user = db.query(User).filter(User.email == email.lower()).first()

            if user:
                # Link Google account to existing user
                user.google_id = google_id
                if not user.is_email_verified:
                    # Google has now verified the address. A password set before anyone
                    # verified it is not kept (the owner can set one through recovery).
                    user.hashed_password = None
                    user.is_email_verified = True
                if profile_picture_url and not user.profile_picture_url:
                    user.profile_picture_url = profile_picture_url
            else:
                if not user_type:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="user_type is required for first-time Google sign-in",
                    )
                # Create new user via Google
                user = User(
                    full_name=full_name,
                    email=email.lower(),
                    phone_number=f"g{uuid4().hex[:10]}",
                    user_type=UserType(user_type),
                    google_id=google_id,
                    profile_picture_url=profile_picture_url,
                    is_email_verified=True,  # Google verified
                    registration_completed=False,  # Still need to complete profile
                )
                db.add(user)
                is_new_user = True

            db.commit()
            db.refresh(user)

        access_token = create_session_token(user)

        log.info(f"Google sign-in for user: {user.email} (new: {is_new_user})")
        return access_token, user, is_new_user

    @staticmethod
    async def send_password_reset_code(
        db: Session,
        email: str,
        client: str,
    ) -> bool:
        """
        Step 1 of password recovery: Send reset code.
        """
        # Counted before the lookup, so registered and unregistered addresses answer alike.
        _require_code_budget(OTPType.PASSWORD_RESET, email.lower(), client)
        user = db.query(User).filter(User.email == email.lower()).first()
        if not user:
            # Don't reveal if email exists or not (security best practice)
            log.warning(f"Password reset requested for non-existent email: {email}")
            return True

        if not _hold_user(db, user.id, email):
            return True  # answer as for an unknown address
        # Invalidate any existing unused OTPs
        db.query(OTP).filter(
            OTP.user_id == user.id, OTP.otp_type == OTPType.PASSWORD_RESET, OTP.is_used == False
        ).update({"is_used": True})

        # Generate new OTP
        otp_code = generate_otp()
        expires_at = calculate_otp_expiry(minutes=10)

        otp = OTP(
            user_id=user.id,
            otp_code=otp_code,
            otp_type=OTPType.PASSWORD_RESET,
            expires_at=expires_at,
        )

        db.add(otp)
        db.commit()

        # Send OTP via email
        success = await send_otp_email(email, otp_code, purpose="password_reset")

        log.info(f"Password reset OTP sent to {email}")
        return success

    @staticmethod
    def verify_password_reset_code(
        db: Session,
        email: str,
        code: str,
        client: str,
    ) -> str:
        """
        Step 2 of password recovery: Verify reset code.
        Returns reset token if valid.
        """
        # Counted before the lookup, so registered and unregistered addresses answer alike.
        _require_guess_budget(OTPType.PASSWORD_RESET, email.lower(), client)
        try:
            return AuthService._apply_reset_code(db, email.lower(), code)
        except HTTPException:
            db.rollback()  # release the row lock now, not at request teardown
            raise

    @staticmethod
    def _apply_reset_code(db: Session, email: str, code: str) -> str:
        # Locked before the code is read: a password or email change committing meanwhile has
        # then retired it, and no reset token is made from it.
        # No key column changes in this flow, so these locks are FOR NO KEY UPDATE: a code being
        # sent at the same moment can still insert its row, where FOR UPDATE would deadlock.
        user = (
            db.query(User)
            .filter(User.email == email)
            .with_for_update(key_share=True)
            .populate_existing()
            .first()
        )
        otp = _live_code(db, user.id, OTPType.PASSWORD_RESET) if user else None

        if not otp or not _take_attempt(RESET_CODE_SCOPE, str(otp.id)) or otp.otp_code != code:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid reset code"
            )

        # Check if OTP is expired
        if is_otp_expired(otp.expires_at):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Reset code has expired"
            )

        # Mark OTP as used
        otp.is_used = True

        # Generate reset token
        reset_token = PasswordResetToken.generate_token()
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=30)

        token_obj = PasswordResetToken(
            user_id=user.id,
            reset_token=reset_token,
            expires_at=expires_at,
        )

        db.add(token_obj)
        db.commit()

        log.info(f"Password reset code verified for user: {user.email}")
        return reset_token

    @staticmethod
    def reset_password(
        db: Session,
        email: str,
        reset_token: str,
        new_password: str,
    ) -> User:
        """
        Step 3 of password recovery: Reset password.
        """
        # Locked before anything is checked: an email change committing at the same moment is
        # then seen, as an address that no longer matches and a token that is already spent.
        user = (
            db.query(User)
            .filter(User.email == email.lower())
            .with_for_update(key_share=True)
            .populate_existing()
            .first()
        )
        if not user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid reset token"
            )

        # Find the reset token
        token_obj = (
            db.query(PasswordResetToken)
            .filter(
                PasswordResetToken.user_id == user.id,
                PasswordResetToken.reset_token == reset_token,
                PasswordResetToken.is_used == False,
            )
            .first()
        )

        # Refusals release the row lock here rather than at request teardown.
        if not token_obj:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid reset token"
            )

        # Check if token is expired
        if datetime.now(timezone.utc) > token_obj.expires_at:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Reset token has expired"
            )

        # Mark token as used
        token_obj.is_used = True

        # Update password
        user.hashed_password = get_password_hash(new_password)
        _end_sessions(db, user)

        db.commit()
        db.refresh(user)

        log.info(f"Password reset for user: {user.email}")
        return user

    @staticmethod
    def change_password(
        db: Session,
        user: User,
        current_password: str,
        new_password: str,
    ) -> str:
        """
        Change password for an authenticated user. Every earlier session ends; returns a new
        token so that the caller stays signed in.
        """
        try:
            return AuthService._apply_password_change(db, user, current_password, new_password)
        except HTTPException:
            db.rollback()  # release the row lock now, not at request teardown
            raise

    @staticmethod
    def _apply_password_change(
        db: Session, user: User, current_password: str, new_password: str
    ) -> str:
        signed_in_version = user.token_version
        # Locked and read again: a reset or an email change committing meanwhile is then seen.
        user = (
            db.query(User)
            .filter(User.id == user.id)
            .with_for_update(key_share=True)
            .populate_existing()
            .one()
        )
        if user.token_version != signed_in_version:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Could not validate credentials"
            )

        if not user.hashed_password:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Password change is not available for this account",
            )

        if not verify_password(current_password, user.hashed_password):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is incorrect"
            )

        if verify_password(new_password, user.hashed_password):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="New password must be different from current password",
            )

        user.hashed_password = get_password_hash(new_password)
        _end_sessions(db, user)
        db.commit()
        db.refresh(user)

        log.info(f"Password changed for user: {user.email}")
        return create_session_token(user)

    @staticmethod
    async def resend_otp(
        db: Session,
        email: str,
        otp_type: str,
        client: str,
    ) -> bool:
        """
        Resend OTP for verification or password reset.
        """
        # Map string type to enum
        if otp_type == "phone_verification":
            otp_type_enum = OTPType.PHONE_VERIFICATION
            purpose = "verification"
        elif otp_type == "password_reset":
            otp_type_enum = OTPType.PASSWORD_RESET
            purpose = "password_reset"
        else:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid OTP type")

        # Counted before the lookup, so registered and unregistered addresses answer alike.
        _require_code_budget(otp_type_enum, email.lower(), client)
        user = db.query(User).filter(User.email == email.lower()).first()
        if not user:
            # Don't reveal if email exists or not
            log.warning(f"OTP resend requested for non-existent email: {email}")
            return True

        sign_up_open = user.is_active and not user.registration_completed
        if otp_type_enum == OTPType.PHONE_VERIFICATION and not sign_up_open:
            return True  # nothing to verify; answer as for an unknown address

        if not _hold_user(db, user.id, email):
            return True  # answer as for an unknown address
        # Invalidate any existing unused OTPs
        db.query(OTP).filter(
            OTP.user_id == user.id, OTP.otp_type == otp_type_enum, OTP.is_used == False
        ).update({"is_used": True})

        # Generate new OTP
        otp_code = generate_otp()
        expires_at = calculate_otp_expiry(minutes=10)

        otp = OTP(
            user_id=user.id,
            otp_code=otp_code,
            otp_type=otp_type_enum,
            expires_at=expires_at,
        )

        db.add(otp)
        db.commit()

        # Send OTP via email
        success = await send_otp_email(email, otp_code, purpose=purpose)

        log.info(f"OTP resent to {email} (type: {otp_type})")
        return success

    @staticmethod
    async def request_email_change(db: Session, user: User, new_email: str, client: str) -> None:
        """
        Send a code to ``new_email``; nothing changes until it is confirmed. The caller has
        already re-authenticated ``user``.
        """
        if user.is_admin:
            raise _refusal(409, "admin_account", "Admin accounts cannot change email in the app.")
        if not user.registration_completed:
            raise _refusal(409, "registration_incomplete", "Please finish signing up first.")
        if new_email == user.email.lower():
            raise _refusal(400, "same_email", "That is already your email address.")

        # Counted before the lookup, so asking which addresses are taken is capped as well.
        # Once for the account, and once for the address the mail goes to.
        counted = _require_code_budget(OTPType.EMAIL_CHANGE, str(user.id), client)
        counted += _require_code_budget(OTPType.EMAIL_CHANGE, new_email, client)
        if _email_in_use(db, new_email, user.id):
            raise _refusal(409, "email_unavailable", EMAIL_UNAVAILABLE)

        # Send before writing: a row lock held across an await lets a second request on the
        # same worker block the event loop, so nothing is written until the mail has gone.
        code = generate_otp()
        user_id, credentials = user.id, (user.hashed_password, user.token_version)
        if not await send_otp_email(new_email, code, purpose="email_change"):
            _release_code_budget(counted)
            raise _refusal(
                503,
                "email_send_failed",
                "We couldn't send the code. Your email is unchanged. Please try again.",
            )
        # Waiting on a row lock must not happen on the event loop.
        await run_in_threadpool(_store_email_change_code, db, user_id, new_email, code, credentials)
        log.info(f"Email change code sent for user {user_id}")

    @staticmethod
    def confirm_email_change(
        db: Session, user: User, code: str, client: str
    ) -> Tuple[str, User, str, bool]:
        """
        Move the account to the address the code was sent to. Every earlier session ends.
        Returns the new token, the user, the old address and whether Google sign-in was removed.
        """
        _require_guess_budget(OTPType.EMAIL_CHANGE, str(user.id), client)
        try:
            return AuthService._apply_email_change(db, user.id, code)
        except HTTPException:
            # Release the row lock here, not at request teardown, which needs the event loop.
            db.rollback()
            raise

    @staticmethod
    def _apply_email_change(db: Session, user_id: UUID, code: str) -> Tuple[str, User, str, bool]:
        user = db.query(User).filter(User.id == user_id).with_for_update().populate_existing().one()
        otp = _live_code(db, user.id, OTPType.EMAIL_CHANGE)

        if (
            not otp
            or not _take_attempt(EMAIL_CHANGE_CODE_SCOPE, str(otp.id))
            or not secrets.compare_digest(otp.otp_code, code)
        ):
            raise _refusal(400, "invalid_code", "That code is not correct.")
        if is_otp_expired(otp.expires_at):
            raise _refusal(400, "code_expired", "That code has expired. Please request a new one.")

        new_email, old_email = otp.target_email, user.email
        if _email_in_use(db, new_email, user.id):
            raise _refusal(409, "email_unavailable", EMAIL_UNAVAILABLE)

        # A Google link made through the old address must not stay as a second way in. A
        # Google-only account keeps it: it is the only way that user signs in.
        google_removed = bool(user.google_id and user.hashed_password)
        if google_removed:
            user.google_id = None
        user.email = new_email
        user.is_email_verified = True
        _end_sessions(db, user)

        try:
            db.commit()
        except IntegrityError:  # another account took the address a moment ago
            db.rollback()
            raise _refusal(409, "email_unavailable", EMAIL_UNAVAILABLE)
        db.refresh(user)

        log.info(f"Email changed for user {user.id}")
        return create_session_token(user), user, old_email, google_removed
