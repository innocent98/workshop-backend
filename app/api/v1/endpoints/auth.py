"""
Authentication endpoints.
Implements all 13 authentication endpoints from API documentation.
"""

from datetime import datetime, timezone
from typing import Optional

import firebase_admin
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.concurrency import run_in_threadpool
from firebase_admin import auth as firebase_auth
from firebase_admin import credentials
from slowapi.util import get_remote_address
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_optional_user_id
from app.core import attempt_limit
from app.core.config import settings
from app.core.logger import log
from app.core.rate_limit import limiter
from app.core.security import verify_password
from app.core.token_blacklist import blacklist_token
from app.db.models.service import Service, UserService
from app.db.models.user import User
from app.db.session import get_db
from app.schemas.auth import (
    ChangePasswordRequest,
    ChangePasswordResponse,
    CompleteProfileResponse,
    DeleteAccountRequest,
    DeleteAccountResponse,
    EmailChangeConfirmRequest,
    EmailChangeConfirmResponse,
    EmailChangeRequest,
    EmailChangeRequestResponse,
    ForgotPasswordResetRequest,
    ForgotPasswordResetResponse,
    ForgotPasswordSendCodeRequest,
    ForgotPasswordSendCodeResponse,
    ForgotPasswordVerifyCodeRequest,
    ForgotPasswordVerifyCodeResponse,
    GoogleSignInRequest,
    GoogleSignInResponse,
    LoginRequest,
    LoginResponse,
    LogoutResponse,
    MyServicesResponse,
    PersonalInfoRequest,
    PersonalInfoResponse,
    ResendOTPRequest,
    ResendOTPResponse,
    SelectServicesRequest,
    SelectServicesResponse,
    SendOTPRequest,
    SendOTPResponse,
    SetPasswordRequest,
    SetPasswordResponse,
    UpdateMyServicesRequest,
    UserResponse,
    VerifyOTPRequest,
    VerifyOTPResponse,
)
from app.services.account_deletion import DeletionBlocked, delete_account
from app.services.auth import AuthService
from app.services.notify import notify_user
from app.utils.email import send_email_changed_notice
from app.utils.file_upload import delete_image
from app.utils.masking import mask_email, mask_phone

router = APIRouter()

CHANGE_PASSWORD_SCOPE = "change_password"


# ============================================================================
# REGISTRATION ENDPOINTS
# ============================================================================


@router.post(
    "/register/personal-info",
    response_model=PersonalInfoResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Step 1: Submit Personal Information",
)
def register_personal_info(
    request: PersonalInfoRequest,
    db: Session = Depends(get_db),
):
    """
    Create user with personal information.
    This is the first step of the registration process.
    """
    user = AuthService.create_user_personal_info(
        db=db,
        full_name=request.full_name,
        email=request.email,
        phone_number=request.phone_number,
        user_type=request.user_type,
    )

    return PersonalInfoResponse(
        message="Personal information submitted successfully",
        user_id=str(user.id),
    )


@router.post(
    "/register/password",
    response_model=SetPasswordResponse,
    summary="Step 2: Set Password",
)
def register_set_password(
    request: SetPasswordRequest,
    db: Session = Depends(get_db),
):
    """
    Set password for the user.
    This is the second step of the registration process.
    """
    AuthService.set_user_password(
        db=db,
        user_id=request.user_id,
        password=request.password,
    )

    return SetPasswordResponse(
        message="Password set successfully",
    )


@router.post(
    "/register/send-otp",
    response_model=SendOTPResponse,
    summary="Step 3a: Send OTP for Email Verification",
)
@limiter.limit("3/10minutes")
async def register_send_otp(
    body: SendOTPRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Send OTP code to user's email for verification.
    This is the third step of the registration process.
    """
    success = await AuthService.send_verification_otp(
        db=db,
        user_id=body.user_id,
        email=body.email,
        client=get_remote_address(request),
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to send OTP email"
        )

    return SendOTPResponse(
        message="OTP sent successfully to your email",
    )


@router.post(
    "/register/verify-otp",
    response_model=VerifyOTPResponse,
    summary="Step 3b: Verify OTP",
)
@limiter.limit("5/10minutes")
def register_verify_otp(
    body: VerifyOTPRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Verify the OTP code sent to user's email.
    This is the third step of the registration process.
    """
    AuthService.verify_otp(
        db=db,
        user_id=body.user_id,
        otp_code=body.otp_code,
        client=get_remote_address(request),
    )

    return VerifyOTPResponse(
        message="Email verified successfully",
    )


@router.post(
    "/register/services",
    response_model=SelectServicesResponse,
    summary="Step 4: Select Services",
)
def register_select_services(
    request: SelectServicesRequest,
    db: Session = Depends(get_db),
    caller_id: Optional[str] = Depends(get_optional_user_id),
):
    """
    Select services (artisan provides / client needs).
    This is the fourth step of the registration process.
    """
    AuthService.select_user_services(
        db=db,
        user_id=request.user_id,
        user_type=request.user_type,
        service_names=request.services,
        caller_id=caller_id,
    )

    return SelectServicesResponse(
        message="Services selected successfully",
    )


@router.post(
    "/register/profile",
    response_model=CompleteProfileResponse,
    summary="Step 5: Upload Profile Picture & Bio",
)
async def register_complete_profile(
    user_id: str = Form(...),
    bio: Optional[str] = Form(None),
    profile_picture: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
    caller_id: Optional[str] = Depends(get_optional_user_id),
):
    """
    Complete profile with optional bio and profile picture.
    This is the final step of the registration process.
    Marks registration as completed.
    """
    user = await AuthService.complete_user_profile(
        db=db,
        user_id=user_id,
        bio=bio,
        profile_picture=profile_picture,
        caller_id=caller_id,
    )

    body = UserResponse.model_validate(user)
    if caller_id != str(user.id):
        # Contact details go only to the signed-in owner.
        body = body.model_copy(
            update={
                "email": mask_email(body.email),
                "phone_number": mask_phone(body.phone_number),
            }
        )

    return CompleteProfileResponse(message="Registration completed successfully", user=body)


# ============================================================================
# LOGIN ENDPOINTS
# ============================================================================


@router.post(
    "/login",
    response_model=LoginResponse,
    summary="Standard Login",
)
@limiter.limit("5/15minutes")
def login(
    body: LoginRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Login with email and password.
    Returns access token and user information.
    """
    access_token, user = AuthService.login_user(
        db=db,
        email=body.email,
        password=body.password,
    )

    return LoginResponse(
        message="Login successful",
        token=access_token,
        user=UserResponse.model_validate(user),
    )


def verify_google_claims(google_token: str) -> dict:
    """Verify a Firebase ID token and return its claims (raises HTTPException on failure)."""
    if not settings.FCM_SERVICE_ACCOUNT_FILE:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Firebase service account is not configured",
        )

    try:
        if not firebase_admin._apps:
            cred = credentials.Certificate(settings.FCM_SERVICE_ACCOUNT_FILE)
            firebase_admin.initialize_app(cred)

        return firebase_auth.verify_id_token(google_token)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Google token",
        )


@router.post(
    "/google",
    response_model=GoogleSignInResponse,
    summary="Google Sign-In",
)
def google_sign_in(
    request: GoogleSignInRequest,
    db: Session = Depends(get_db),
):
    """
    Sign in with Google OAuth.
    Creates new user if doesn't exist, otherwise logs in.
    """
    claims = verify_google_claims(request.google_token)

    google_id = claims.get("uid")
    email = claims.get("email")
    full_name = claims.get("name") or (email.split("@")[0] if email else "Google User")
    picture = claims.get("picture")

    if not google_id or not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Google token is missing required user identity fields",
        )

    if claims.get("email_verified") is not True:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This sign-in has no verified email address",
        )

    access_token, user, is_new_user = AuthService.google_sign_in(
        db=db,
        google_id=google_id,
        email=email,
        full_name=full_name,
        user_type=request.user_type,
        profile_picture_url=picture,
    )

    return GoogleSignInResponse(
        message="Google sign-in successful",
        token=access_token,
        is_new_user=is_new_user,
        user=UserResponse.model_validate(user),
    )


@router.get(
    "/me/services",
    response_model=MyServicesResponse,
    summary="Get current user's selected services",
)
def get_my_services(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    services = (
        db.query(Service.name)
        .join(UserService, UserService.service_id == Service.id)
        .filter(UserService.user_id == current_user.id)
        .order_by(Service.name)
        .all()
    )
    return MyServicesResponse(services=[row[0] for row in services])


@router.put(
    "/me/services",
    response_model=MyServicesResponse,
    summary="Replace current user's selected services",
)
def replace_my_services(
    body: UpdateMyServicesRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    AuthService.replace_user_services(db, current_user, body.services)
    return MyServicesResponse(services=body.services)


# ============================================================================
# PASSWORD RECOVERY ENDPOINTS
# ============================================================================


@router.post(
    "/forgot-password/send-code",
    response_model=ForgotPasswordSendCodeResponse,
    summary="Step 1: Request Password Reset Code",
)
@limiter.limit("3/10minutes")
async def forgot_password_send_code(
    body: ForgotPasswordSendCodeRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Send password reset code to user's email.
    This is the first step of password recovery.
    """
    await AuthService.send_password_reset_code(
        db=db,
        email=body.email,
        client=get_remote_address(request),
    )

    return ForgotPasswordSendCodeResponse(
        message="Password reset code sent to your email",
    )


@router.post(
    "/forgot-password/verify-code",
    response_model=ForgotPasswordVerifyCodeResponse,
    summary="Step 2: Verify Password Reset Code",
)
@limiter.limit("10/10minutes")
def forgot_password_verify_code(
    body: ForgotPasswordVerifyCodeRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Verify password reset code.
    Returns a reset token if code is valid.
    This is the second step of password recovery.
    """
    reset_token = AuthService.verify_password_reset_code(
        db=db,
        email=body.email,
        code=body.code,
        client=get_remote_address(request),
    )

    return ForgotPasswordVerifyCodeResponse(
        message="Code verified successfully",
        reset_token=reset_token,
    )


@router.post(
    "/forgot-password/reset",
    response_model=ForgotPasswordResetResponse,
    summary="Step 3: Reset Password",
)
def forgot_password_reset(
    request: ForgotPasswordResetRequest,
    db: Session = Depends(get_db),
):
    """
    Reset password using the reset token.
    This is the final step of password recovery.
    """
    AuthService.reset_password(
        db=db,
        email=request.email,
        reset_token=request.reset_token,
        new_password=request.new_password,
    )

    return ForgotPasswordResetResponse(
        message="Password reset successfully",
    )


@router.post(
    "/change-password",
    response_model=ChangePasswordResponse,
    summary="Change Password",
)
def change_password(
    body: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Change password for authenticated user. Every earlier session ends; the response carries a
    new token for this one.

    Wrong current passwords are counted per USER (5 per 15 minutes, then 429 ``too_many_attempts``)
    so a stolen token cannot be used to guess the password here.
    """
    _begin_credential_attempt(CHANGE_PASSWORD_SCOPE, current_user)
    try:
        token = AuthService.change_password(
            db=db,
            user=current_user,
            current_password=body.current_password,
            new_password=body.new_password,
        )
    except HTTPException as exc:
        if exc.detail != "Current password is incorrect":
            attempt_limit.release_attempt(CHANGE_PASSWORD_SCOPE, str(current_user.id))
        raise
    except Exception:
        attempt_limit.release_attempt(CHANGE_PASSWORD_SCOPE, str(current_user.id))
        raise
    attempt_limit.clear(CHANGE_PASSWORD_SCOPE, str(current_user.id))

    return ChangePasswordResponse(
        message="Password changed successfully",
        token=token,
    )


# ============================================================================
# ACCOUNT DELETION
# ============================================================================

DELETE_SCOPE = "account_delete"
REAUTH_MAX_AGE_SECONDS = 300  # a Google re-auth must come from a sign-in in the last 5 minutes


def _coded_error(code: str, message: str, http_status: int, **extra) -> HTTPException:
    return HTTPException(
        status_code=http_status, detail={"code": code, "message": message, **extra}
    )


def _begin_credential_attempt(scope: str, user: User) -> None:
    """
    Count one credential attempt for ``user`` BEFORE checking it (atomic, so concurrent guesses
    cannot all pass a read-then-write check). 429 when the budget is used up. Fails CLOSED when
    Redis is down: 503 ``limiter_unavailable``, never an unlimited guessing window. (Sign-in has
    its own per-IP limiter and stays fail-open.)
    """
    try:
        allowed = attempt_limit.begin_attempt(scope, str(user.id), fail_closed=True)
    except attempt_limit.LimiterUnavailable:
        raise _coded_error(
            "limiter_unavailable",
            "This action is temporarily unavailable. Please try again in a few minutes.",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if not allowed:
        raise _coded_error(
            "too_many_attempts",
            "Too many incorrect attempts. Please try again in a few minutes.",
            status.HTTP_429_TOO_MANY_REQUESTS,
        )


def _reauthenticate(
    scope: str,
    user: User,
    password: Optional[str],
    google_token: Optional[str],
    action: str,
) -> None:
    """Re-authenticate; wrong credentials are also counted per USER (5 per 15 min)."""
    _begin_credential_attempt(scope, user)
    try:
        _check_credentials(user, password, google_token, action)
    except HTTPException as exc:
        if not (
            isinstance(exc.detail, dict)
            and exc.detail.get("code") in ("invalid_password", "invalid_reauth")
        ):
            attempt_limit.release_attempt(scope, str(user.id))  # not a bad credential
        raise
    except Exception:
        attempt_limit.release_attempt(scope, str(user.id))
        raise
    # Correct credential: not a failure (a later 409 blocker must not eat into the budget).
    attempt_limit.release_attempt(scope, str(user.id))


def _check_credentials(
    user: User, password: Optional[str], google_token: Optional[str], action: str
) -> None:
    """The account password, or for a Google-only account a fresh Google sign-in."""
    if user.hashed_password:
        if not password:
            raise _coded_error("password_required", f"Enter your password to {action}.", 400)
        if not verify_password(password, user.hashed_password):
            raise _coded_error("invalid_password", "The password is incorrect.", 403)
        return

    # Google-only account: needs a FRESH Firebase ID token for the same Google user.
    if not google_token:
        raise _coded_error("reauth_required", f"Sign in with Google again to {action}.", 400)
    try:
        claims = verify_google_claims(google_token)
    except Exception:  # any verification failure is "not re-authenticated", never a 500
        raise _coded_error("invalid_reauth", "The Google sign-in could not be verified.", 403)
    if not user.google_id or claims.get("uid") != user.google_id:
        raise _coded_error(
            "invalid_reauth", "That Google account does not match this account.", 403
        )
    auth_time = claims.get("auth_time")
    if not isinstance(auth_time, (int, float)) or (
        datetime.now(timezone.utc).timestamp() - auth_time > REAUTH_MAX_AGE_SECONDS
    ):
        raise _coded_error("reauth_required", f"Sign in with Google again to {action}.", 403)


@router.delete(
    "/me",
    response_model=DeleteAccountResponse,
    summary="Delete my account",
)
@limiter.limit("10/15minutes")
def delete_my_account(
    request: Request,
    background_tasks: BackgroundTasks,
    body: DeleteAccountRequest = Body(default_factory=DeleteAccountRequest),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Delete the authenticated user's account (soft delete + anonymise; financial records are kept).

    Re-authentication: ``password`` for accounts with a password, otherwise a fresh Google
    (Firebase) ``google_token`` for the same Google user. Refused with 409 while there are
    accepted/paid/in-progress/disputed bookings, an unfinished withdrawal, or earnings not yet
    withdrawn. Admin accounts cannot be self-deleted.
    """
    _reauthenticate(
        DELETE_SCOPE, current_user, body.password, body.google_token, "delete your account"
    )
    if current_user.is_admin:
        raise _coded_error("admin_account", "Admin accounts cannot be deleted from the app.", 409)

    # Lock the user row so a concurrent request cannot race the checks below.
    user = db.query(User).filter(User.id == current_user.id).with_for_update().one()
    # Revoke the presented token explicitly; every other token dies because the account is inactive.
    auth_header = request.headers.get("Authorization", "")
    token = auth_header.split(" ")[1] if auth_header.startswith("Bearer ") else None

    try:
        result = delete_account(db, user)
    except DeletionBlocked as exc:
        blockers = exc.blockers
        raise _coded_error(
            blockers[0]["code"],
            "Your account cannot be deleted yet: " + " ".join(b["message"] for b in blockers),
            status.HTTP_409_CONFLICT,
            blockers=blockers,
        )
    attempt_limit.clear(DELETE_SCOPE, str(user.id))
    if token:
        blacklist_token(token)
    for image_url in result["image_urls"]:
        background_tasks.add_task(delete_image, image_url)
    for user_id, title, body_text, data in result["notify"]:
        notify_user(user_id, title, body_text, data)

    return DeleteAccountResponse(message="Your account has been deleted.")


# ============================================================================
# EMAIL CHANGE
# ============================================================================


@router.post(
    "/me/email/change-request",
    response_model=EmailChangeRequestResponse,
    summary="Change email, step 1: send a code to the new address",
)
@limiter.limit("5/10minutes")
async def request_email_change(
    body: EmailChangeRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Re-authenticate as for account deletion, then email a code to the new address.
    The account keeps its current address until the code is confirmed.
    """
    # Password hashing and Google verification block, so they run off the event loop.
    await run_in_threadpool(
        _reauthenticate,
        CHANGE_PASSWORD_SCOPE,  # one password-guess budget for both, not one each
        current_user,
        body.password,
        body.google_token,
        "change your email",
    )
    await AuthService.request_email_change(
        db=db, user=current_user, new_email=body.new_email, client=get_remote_address(request)
    )
    return EmailChangeRequestResponse(
        message="We sent a 6-digit code to your new email address.",
        new_email=body.new_email,
    )


@router.post(
    "/me/email/change-confirm",
    response_model=EmailChangeConfirmResponse,
    summary="Change email, step 2: confirm the code",
)
@limiter.limit("10/10minutes")
def confirm_email_change(
    body: EmailChangeConfirmRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Change the address. Returns a new token: every token issued before stops working.
    The old address is told about the change.
    """
    token, user, old_email, google_removed = AuthService.confirm_email_change(
        db=db, user=current_user, code=body.code, client=get_remote_address(request)
    )
    background_tasks.add_task(send_email_changed_notice, old_email, mask_email(user.email))
    return EmailChangeConfirmResponse(
        message="Your email address has been changed.",
        token=token,
        user=UserResponse.model_validate(user),
        google_sign_in_removed=google_removed,
    )


# ============================================================================
# UTILITY ENDPOINTS
# ============================================================================


@router.post(
    "/resend-otp",
    response_model=ResendOTPResponse,
    summary="Resend OTP",
)
@limiter.limit("3/10minutes")
async def resend_otp(
    body: ResendOTPRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Resend OTP for email verification or password reset.
    """
    await AuthService.resend_otp(
        db=db,
        email=body.email,
        otp_type=body.type,
        client=get_remote_address(request),
    )

    return ResendOTPResponse(
        message="OTP sent successfully",
        retry_after=60,
    )


@router.post(
    "/logout",
    response_model=LogoutResponse,
    summary="Logout",
)
def logout(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """
    Logout user by blacklisting their current token.
    The token will be invalid until it naturally expires.
    """
    # Extract token from Authorization header
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.split(" ")[1]

        # Blacklist the token
        blacklist_token(token)

        log.info(f"User logged out: {current_user.email}")

    return LogoutResponse(message="Logged out successfully")
