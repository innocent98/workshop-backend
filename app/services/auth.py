"""
Authentication service layer.
Business logic for user registration, login, and password recovery.
"""

import ipaddress
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple
from uuid import UUID, uuid4

from fastapi import HTTPException, UploadFile, status
from sqlalchemy.orm import Session

from app.core import attempt_limit
from app.core.logger import log
from app.core.security import create_access_token, get_password_hash, verify_password
from app.db.models.artisan_profile import ArtisanProfile
from app.db.models.otp import OTP, OTPType
from app.db.models.password_reset import PasswordResetToken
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

        # Generate access token
        access_token = create_access_token(data={"sub": str(user.id)})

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

        # Generate access token
        access_token = create_access_token(data={"sub": str(user.id)})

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
        user = db.query(User).filter(User.email == email.lower()).first()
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
        user = db.query(User).filter(User.email == email.lower()).first()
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

        if not token_obj:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid reset token"
            )

        # Check if token is expired
        if datetime.now(timezone.utc) > token_obj.expires_at:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Reset token has expired"
            )

        # Mark token as used
        token_obj.is_used = True

        # Update password
        user.hashed_password = get_password_hash(new_password)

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
    ) -> User:
        """
        Change password for an authenticated user.
        """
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
        db.commit()
        db.refresh(user)

        log.info(f"Password changed for user: {user.email}")
        return user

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
