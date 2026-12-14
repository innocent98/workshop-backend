"""
Admin business logic: dispute resolution and manual artisan verification override.

Every state-changing action writes an ``admin_audit_logs`` row in the SAME transaction
as the change, so there is never an unaudited admin mutation.
"""

from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import logger
from app.db.models.admin import AdminAuditLog, DisputeResolution, DisputeResolutionType
from app.db.models.artisan_profile import ArtisanProfile
from app.db.models.booking import Booking, BookingStatus
from app.db.models.payment import Payment, PaymentStatus
from app.db.models.review import Review, ReviewReport
from app.db.models.user import User, UserType
from app.schemas.admin import (
    AdminArtisanVerificationResponse,
    AdminReviewDetail,
    AdminReviewItem,
    AdminReviewReportItem,
    ResolveDisputeResponse,
)
from app.services.escrow import get_escrow_provider
from app.services.notify import notify_user
from app.services.provider_errors import ProviderError
from app.services.review_ratings import recalculate_artisan_rating


def _err(code: str, message: str, http_status: int) -> HTTPException:
    return HTTPException(status_code=http_status, detail={"code": code, "message": message})


def _now() -> datetime:
    return datetime.now(timezone.utc)


def audit(
    db: Session,
    admin: User,
    action: str,
    target_type: str,
    target_id,
    details: Optional[dict] = None,
):
    db.add(
        AdminAuditLog(
            admin_id=admin.id,
            action=action,
            target_type=target_type,
            target_id=str(target_id),
            details=details,
        )
    )
    logger.info(f"admin_action admin={admin.id} action={action} target={target_type}:{target_id}")


def _resolution_response(
    res: DisputeResolution, booking: Booking, already: bool
) -> ResolveDisputeResponse:
    accepted = res.refund_status if res.refund_status in ACCEPTED_REFUND_STATUSES else None
    return ResolveDisputeResponse(
        booking_id=booking.id,
        booking_status=booking.status.value,
        resolution=res.resolution,
        note=res.note,
        resolved_by=str(res.admin_id),
        resolved_at=res.created_at,
        payment_status=booking.payment.status.value if booking.payment else None,
        refund_reference=res.refund_reference,
        refund_status=accepted,
        already_resolved=already,
    )


# Paystack refund states. "requested" is OUR state: the intent is committed but Paystack's outcome
# is unknown. Accepted = Paystack has the refund (money is, or is on its way, back to the customer).
ACCEPTED_REFUND_STATUSES = ("pending", "processing", "processed", "needs-attention")
# A refund attempt (a Paystack call + a lookup, 30 s timeouts) counts as "in flight" this long;
# a retry is refused until the lease expires, so two attempts are never racing in normal operation.
REFUND_ATTEMPT_LEASE = timedelta(seconds=90)
_REFUND_RANK = {"requested": 0, "pending": 1, "processing": 2, "needs-attention": 3, "processed": 4}


def _normalise_refund_status(raw) -> str:
    value = str(raw or "pending").lower()
    return value if value in ACCEPTED_REFUND_STATUSES or value == "failed" else "pending"


def _find_refund(refunds) -> Optional[dict]:
    """First non-failed refund in a Paystack refund list (None if there is none)."""
    for item in refunds or []:
        if isinstance(item, dict) and _normalise_refund_status(item.get("status")) != "failed":
            return item
    return None


def _release(booking: Booking, now: datetime) -> None:
    # Admin override of the client's confirmation: the unchanged payout flow now sees
    # "confirmed and not disputed" and makes the money available.
    booking.completion_confirmed_by_client_at = now
    booking.completion_disputed_at = None
    booking.completion_dispute_reason = None
    booking.status = BookingStatus.COMPLETED
    # A released refund request closes a job the artisan never marked complete.
    booking.completed_at = booking.completed_at or now


def _is_refund_request(booking: Booking) -> bool:
    # completion_disputed_at is cleared on release, so dispute_type cannot be used here.
    return booking.completion_marked_by_artisan_at is None


def _notify_release(booking: Booking) -> None:
    if _is_refund_request(booking):
        title = "Refund request reviewed"
        artisan_body = (
            "Support reviewed the customer's refund request and released the payment to you. "
            "It is now available."
        )
        customer_body = (
            "Support reviewed your refund request and released the payment to the artisan. "
            "You will not be refunded."
        )
    else:
        title = "Dispute resolved"
        artisan_body = "Support resolved the dispute in your favour. Your payment is now available."
        customer_body = "Support reviewed your dispute and released the payment to the artisan."
    data = {"booking_id": booking.id, "event": "dispute_resolved"}
    notify_user(booking.artisan_id, title, artisan_body, data)
    notify_user(booking.customer_id, title, customer_body, data)


def resolve_dispute(
    db: Session,
    admin: User,
    booking_id: int,
    resolution: str,
    note: str,
) -> ResolveDisputeResponse:
    """
    Resolve a disputed booking.

    release_to_artisan: one transaction (see ``_release``).

    refund_customer is a two-phase, intent-first flow so money can never be both refunded and paid
    out, whatever goes wrong with Paystack or the database:
      1. (txn, booking locked) validate and COMMIT a resolution row with refund_status='requested'.
         From here ``release_to_artisan`` is refused, and the booking stays disputed, so no payout
         path opens.
      2. Call Paystack with no lock held. On any error, reconcile with ``GET /refund`` instead of
         guessing: a refund found there is adopted; nothing found + a definite 4xx rejection rolls
         the intent back; anything else leaves the intent in place (``refund_unconfirmed``) and the
         admin retries (which reconciles first).
      3. (txn) mark payment refunded / booking cancelled and store Paystack's refund status.
    Paystack's async refund.* events then advance or revert it (``handle_refund_event``).

    Idempotent: repeating an accepted resolution returns it (``already_resolved=true``) without
    touching Paystack again. ``dispute_resolutions.booking_id`` is UNIQUE.
    """
    booking = db.query(Booking).filter(Booking.id == booking_id).with_for_update().first()
    if booking is None:
        raise _err("booking_not_found", "Booking not found", status.HTTP_404_NOT_FOUND)

    existing = (
        db.query(DisputeResolution).filter(DisputeResolution.booking_id == booking.id).first()
    )
    if existing:
        return _resolve_existing(db, admin, booking, existing, resolution, note)

    if booking.status != BookingStatus.DISPUTED or booking.completion_disputed_at is None:
        raise _err("not_disputed", "Booking has no open dispute.", status.HTTP_409_CONFLICT)

    record = DisputeResolution(
        booking_id=booking.id,
        admin_id=admin.id,
        resolution=resolution,
        note=note,
        disputed_at=booking.completion_disputed_at,
        dispute_reason=booking.completion_dispute_reason,
    )

    if resolution == DisputeResolutionType.RELEASE_TO_ARTISAN.value:
        _release(booking, _now())
        db.add(record)
        audit(db, admin, f"dispute.{resolution}", "booking", booking.id)
        return _commit_resolution(db, booking, record, resolution, release=True)

    _check_refundable(booking)
    record.refund_status = "requested"
    record.refund_attempt_at = _now()
    db.add(record)
    audit(db, admin, "dispute.refund_requested", "booking", booking.id)
    _commit_resolution(db, booking, record, resolution, release=False)
    return _run_refund(db, admin, booking.id)


def _check_refundable(booking: Booking) -> None:
    payment = booking.payment
    if payment is None or not payment.paystack_reference:
        raise _err(
            "payment_not_refundable",
            "Booking has no refundable payment.",
            status.HTTP_409_CONFLICT,
        )
    if payment.status != PaymentStatus.SUCCESS:
        raise _err(
            "payment_not_refundable",
            f"Payment is '{payment.status.value}'; only held funds can be refunded.",
            status.HTTP_409_CONFLICT,
        )


def _commit_resolution(db, booking, record, resolution, release: bool):
    booking_id = booking.id
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raced = (
            db.query(DisputeResolution).filter(DisputeResolution.booking_id == booking_id).first()
        )
        booking = db.get(Booking, booking_id)
        if raced and raced.resolution == resolution and release:
            return _resolution_response(raced, booking, already=True)
        raise _err(
            "already_resolved",
            "This dispute was just resolved by someone else.",
            status.HTTP_409_CONFLICT,
        )
    if release:
        db.refresh(record)
        db.refresh(booking)
        _notify_release(booking)
        return _resolution_response(record, booking, already=False)
    return None


def _resolve_existing(
    db: Session,
    admin: User,
    booking: Booking,
    existing: DisputeResolution,
    resolution: str,
    note: str,
) -> ResolveDisputeResponse:
    release = resolution == DisputeResolutionType.RELEASE_TO_ARTISAN.value
    existing_is_release = existing.resolution == DisputeResolutionType.RELEASE_TO_ARTISAN.value

    if existing_is_release:
        db.rollback()
        if release:
            return _resolution_response(existing, booking, already=True)
        raise _err(
            "already_resolved",
            "This dispute was already resolved as 'release_to_artisan'.",
            status.HTTP_409_CONFLICT,
        )

    # existing resolution is a refund
    if release:
        if existing.refund_status != "failed":
            db.rollback()
            raise _err(
                "refund_in_progress",
                "A refund exists for this booking (confirmed, or its outcome is still being "
                "reconciled), so the payment cannot be released to the artisan.",
                status.HTTP_409_CONFLICT,
            )
        # Paystack confirmed the refund FAILED, so the money is still held: allow releasing.
        _release(booking, _now())
        existing.resolution = DisputeResolutionType.RELEASE_TO_ARTISAN.value
        existing.note = note
        existing.admin_id = admin.id
        existing.refund_status = None
        audit(db, admin, "dispute.release_after_failed_refund", "booking", booking.id)
        return _commit_resolution(db, booking, existing, existing.resolution, release=True)

    if existing.refund_status in ("requested", "failed"):
        now = _now()
        if (
            existing.refund_status == "requested"
            and existing.refund_attempt_at is not None
            and now - existing.refund_attempt_at < REFUND_ATTEMPT_LEASE
        ):
            db.rollback()
            raise _err(
                "refund_attempt_in_progress",
                "A refund attempt for this booking was started moments ago and may still be "
                "running. Wait a minute, then retry to reconcile.",
                status.HTTP_409_CONFLICT,
            )
        # Retry: claim a new attempt under the booking lock (reconcile-first inside _run_refund).
        existing.refund_status = "requested"
        existing.refund_attempt_at = now
        existing.note = note
        audit(db, admin, "dispute.refund_retry", "booking", booking.id)
        db.commit()
        return _run_refund(db, admin, booking.id)

    db.rollback()
    return _resolution_response(existing, booking, already=True)


def _run_refund(db: Session, admin: User, booking_id: int) -> ResolveDisputeResponse:
    """Phase 2+3. The intent row (refund_status='requested') is already committed."""
    booking = db.get(Booking, booking_id)
    payment = booking.payment
    reference = payment.paystack_reference
    booking_ref = booking.booking_reference
    db.rollback()  # no transaction / lock held across the HTTP calls below

    data: Optional[dict] = None
    try:
        data = get_escrow_provider().refund(
            reference,
            idempotency_key=f"refund-booking-{booking_id}",
            customer_note="Refund for a disputed booking",
            merchant_note=f"Dispute resolution for booking {booking_ref}",
        )
    except ProviderError as exc:
        logger.error(f"Refund call failed booking={booking_id}: {exc.message[:200]}")
        definite = (
            exc.status_code is not None
            and 400 <= exc.status_code < 500
            and exc.status_code not in (408, 429)
        )
        try:
            data = _find_refund(get_escrow_provider().list_refunds(reference))
        except ProviderError:
            raise _err(
                "refund_unconfirmed",
                "Could not confirm the refund with Paystack. The refund is recorded as requested, "
                "so the payment cannot be released; retry to reconcile.",
                status.HTTP_502_BAD_GATEWAY,
            )
        if data is None:
            if definite:
                _mark_refund_failed(db, booking_id)
                raise _err(
                    "refund_failed",
                    "Paystack rejected the refund. Nothing was refunded; you can try again.",
                    status.HTTP_502_BAD_GATEWAY,
                )
            raise _err(
                "refund_unconfirmed",
                "Paystack did not answer and no refund was found. The refund is recorded as "
                "requested, so the payment cannot be released; retry to reconcile.",
                status.HTTP_502_BAD_GATEWAY,
            )
    return _complete_refund(db, admin, booking_id, data)


def _mark_refund_failed(db: Session, booking_id: int) -> None:
    """A definite Paystack rejection with no refund found: mark the attempt failed (never delete the
    row, a concurrent attempt may still complete). Under the booking lock; only from 'requested'."""
    db.query(Booking).filter(Booking.id == booking_id).with_for_update().first()
    record = db.query(DisputeResolution).filter(DisputeResolution.booking_id == booking_id).first()
    if (
        record is not None
        and record.resolution == DisputeResolutionType.REFUND_CUSTOMER.value
        and record.refund_status == "requested"
    ):
        record.refund_status = "failed"
    db.commit()


def _record_refund_conflict(db: Session, record, booking_id: int, data: dict) -> None:
    """Paystack refunded the customer but the dispute was already released to the artisan: money
    went both ways. Never overwrite the release; surface it (critical log + audit row per refund).
    """
    ref = str(data.get("id")) if data.get("id") is not None else None
    logger.critical(
        f"REFUND CONFLICT booking={booking_id}: Paystack refund {ref} exists but the dispute was "
        f"released to the artisan. Manual reconciliation required."
    )
    if record is None:
        db.rollback()
        return
    seen = (
        db.query(AdminAuditLog)
        .filter(
            AdminAuditLog.action == "refund.conflict", AdminAuditLog.target_id == str(booking_id)
        )
        .all()
    )
    if not any((a.details or {}).get("refund_reference") == ref for a in seen):
        db.add(
            AdminAuditLog(
                admin_id=record.admin_id,
                action="refund.conflict",
                target_type="booking",
                target_id=str(booking_id),
                details={"refund_reference": ref},
            )
        )
    db.commit()


def _apply_accepted_refund(booking: Booking, payment: Payment, record, status_value: str, now):
    """Paystack has the refund: money is (being) returned to the customer."""
    if _REFUND_RANK.get(record.refund_status or "", -1) <= _REFUND_RANK[status_value]:
        record.refund_status = status_value
    payment.status = PaymentStatus.REFUNDED
    payment.refunded_at = payment.refunded_at or now
    booking.status = BookingStatus.CANCELLED
    booking.cancelled_at = booking.cancelled_at or now
    booking.cancellation_reason = f"Refunded after dispute: {record.note}"


def _complete_refund(
    db: Session, admin: User, booking_id: int, data: dict
) -> ResolveDisputeResponse:
    booking = db.query(Booking).filter(Booking.id == booking_id).with_for_update().first()
    db.expire_all()  # re-read under the lock: a concurrent attempt / release may have run
    record = db.query(DisputeResolution).filter(DisputeResolution.booking_id == booking_id).first()
    payment = booking.payment
    refund_status = _normalise_refund_status(data.get("status"))

    if record is None or record.resolution != DisputeResolutionType.REFUND_CUSTOMER.value:
        # Late success after the dispute was released: do NOT overwrite the release.
        _record_refund_conflict(db, record, booking_id, data)
        raise _err(
            "refund_conflict",
            "The refund went through at Paystack, but this dispute was already released to the "
            "artisan. Nothing was changed; reconcile manually (see the audit log).",
            status.HTTP_409_CONFLICT,
        )

    record.refund_reference = str(data["id"]) if data.get("id") is not None else None
    if refund_status == "failed":
        if record.refund_status == "requested":
            record.refund_status = "failed"
        db.commit()
        raise _err(
            "refund_failed",
            "Paystack reported the refund as failed. Nothing was refunded; you can retry.",
            status.HTTP_502_BAD_GATEWAY,
        )

    # Paystack's word wins: also adopts a refund that a concurrent attempt had marked 'failed'.
    _apply_accepted_refund(booking, payment, record, refund_status, _now())
    audit(
        db,
        admin,
        "dispute.refund_customer",
        "booking",
        booking_id,
        {"refund_reference": record.refund_reference, "refund_status": record.refund_status},
    )
    db.commit()
    db.refresh(record)
    db.refresh(booking)
    if _is_refund_request(booking):
        customer_body = "Your refund request was approved and your payment is being refunded."
        artisan_body = (
            "Support approved the customer's refund request and cancelled the booking. "
            "Do not continue the job."
        )
    else:
        customer_body = "Your dispute was resolved and your payment is being refunded."
        artisan_body = "Support resolved the dispute and refunded the customer."
    data = {"booking_id": booking.id, "event": "dispute_refunded"}
    notify_user(booking.customer_id, "Refund issued", customer_body, data)
    notify_user(booking.artisan_id, "Dispute resolved", artisan_body, data)
    return _resolution_response(record, booking, already=False)


def handle_refund_event(db: Session, event: str, data: dict) -> Optional[str]:
    """
    Apply a Paystack ``refund.*`` webhook event (pending / processing / processed / failed) to the
    matching dispute resolution. Returns the resulting refund_status, or None if the event is not
    one of ours. Called from the Paystack webhook (payments.py), which verifies the signature first.

    * Never moves a refund backwards (a late ``pending`` after ``processed`` is ignored) and a
      ``processed`` refund is final.
    * ``failed`` means the money did not go back: payment -> success, booking -> disputed again, so
      the admin can retry the refund or release instead. It is only applied after Paystack's refund
      list confirms no live refund exists (``_failed_event_is_confirmed``).

    Event payload keys are taken from Paystack's refund object (``transaction_reference`` or
    ``transaction.reference``, ``id``, ``status``); NOT VERIFIED against a live webhook.
    """
    if not event or not event.startswith("refund."):
        return None
    new = _normalise_refund_status(event.split(".", 1)[1] or (data or {}).get("status"))
    data = data or {}
    tx = data.get("transaction_reference") or (data.get("transaction") or {}).get("reference")
    if not tx:
        return None

    payment = db.query(Payment).filter(Payment.paystack_reference == str(tx)).first()
    if payment is None:
        return None
    record = (
        db.query(DisputeResolution)
        .filter(DisputeResolution.booking_id == payment.booking_id)
        .first()
    )
    if record is None:
        return None

    accepted_event = new in ACCEPTED_REFUND_STATUSES
    if record.resolution != DisputeResolutionType.REFUND_CUSTOMER.value:
        # The dispute was released to the artisan; a live refund event means money went both ways.
        if accepted_event:
            _record_refund_conflict(db, record, payment.booking_id, data)
        else:
            db.rollback()
        return None

    if record.refund_status == "processed":
        return record.refund_status  # final: nothing can move it
    observed_status = record.refund_status
    if new == "failed" and not _failed_event_is_confirmed(record, data, str(tx)):
        db.rollback()
        return record.refund_status

    adoption_confirmed = True
    if accepted_event and observed_status in ("requested", "failed"):
        adoption_confirmed = _accepted_event_is_confirmed(data, str(tx))

    booking = db.query(Booking).filter(Booking.id == payment.booking_id).with_for_update().first()
    db.refresh(record)
    db.refresh(payment)
    current = record.refund_status
    if record.resolution != DisputeResolutionType.REFUND_CUSTOMER.value or current == "processed":
        db.rollback()
        return current
    if accepted_event and current in ("requested", "failed") and not adoption_confirmed:
        db.rollback()  # adopting would cancel the booking: not without Paystack's confirmation
        return current
    if new == "failed" and (
        current != observed_status
        or current not in ("pending", "processing", "needs-attention")
        or _names_other_refund(record, data)
    ):
        # Re-checked UNDER the lock: a retry started (status 'requested', a refund call in flight)
        # or the record moved on since Paystack was consulted, so this event is stale.
        db.rollback()
        return current

    if new == "failed":
        record.refund_status = "failed"
        payment.status = PaymentStatus.SUCCESS
        payment.refunded_at = None
        booking.status = BookingStatus.DISPUTED
        booking.cancelled_at = None
        booking.cancellation_reason = None
        db.add(
            AdminAuditLog(
                admin_id=record.admin_id,
                action="refund.failed_event",
                target_type="booking",
                target_id=str(booking.id),
                details={"refund_reference": record.refund_reference},
            )
        )
        logger.warning(f"Refund failed event booking={booking.id}: dispute reopened")
    elif current in ("requested", "failed"):
        # Paystack has the refund even though our own call never confirmed it (or a concurrent
        # attempt had marked the row failed): adopt it, so the booking is not left stuck.
        if data.get("id") is not None:
            record.refund_reference = str(data["id"])
        _apply_accepted_refund(booking, payment, record, new, _now())
        audit_target = booking.id
        db.add(
            AdminAuditLog(
                admin_id=record.admin_id,
                action="refund.adopted_from_event",
                target_type="booking",
                target_id=str(audit_target),
                details={"refund_reference": record.refund_reference, "refund_status": new},
            )
        )
    elif _REFUND_RANK.get(current or "", -1) <= _REFUND_RANK[new]:
        record.refund_status = new
    if data.get("id") is not None and not record.refund_reference:
        record.refund_reference = str(data["id"])
    result = record.refund_status
    db.commit()
    return result


def _names_other_refund(record: DisputeResolution, data: dict) -> bool:
    event_id = data.get("id")
    return bool(
        record.refund_reference
        and event_id is not None
        and str(event_id) != record.refund_reference
    )


def _accepted_event_is_confirmed(data: dict, tx: str) -> bool:
    """Adopting a refund from an event (our own call never confirmed it) marks the payment refunded
    and cancels the booking, so it is only done when Paystack's refund list shows a live
    (non-failed) refund for the transaction, matching the event's refund id when it has one. If the
    lookup fails nothing changes: the row stays and release stays blocked."""
    try:
        refunds = get_escrow_provider().list_refunds(tx)
    except ProviderError:
        logger.warning("refund event not adopted: could not confirm with Paystack")
        return False
    event_id = data.get("id")
    for item in refunds or []:
        if not isinstance(item, dict) or _normalise_refund_status(item.get("status")) == "failed":
            continue
        if event_id is None or str(item.get("id")) == str(event_id):
            return True
    logger.info("refund event not adopted: Paystack lists no matching live refund")
    return False


def _failed_event_is_confirmed(record: DisputeResolution, data: dict, tx: str) -> bool:
    """
    A ``refund.failed`` event reopens the dispute (the artisan could then be released), so it is
    never trusted on its own. A late event for an EARLIER failed refund must not undo a retry that
    is live, so: ignore it when it names a different refund than the one we hold, and otherwise
    ask Paystack: only reopen if Paystack lists no non-failed refund for the transaction. If the
    lookup itself fails, do nothing (the refund row stays, so release stays blocked).
    """
    event_id = data.get("id")
    if (
        record.refund_reference
        and event_id is not None
        and str(event_id) != record.refund_reference
    ):
        logger.info(f"Ignoring refund.failed for superseded refund {event_id}")
        return False
    try:
        live = _find_refund(get_escrow_provider().list_refunds(tx))
    except ProviderError:
        logger.warning("refund.failed not applied: could not confirm with Paystack")
        return False
    if live is not None:
        logger.info("Ignoring refund.failed: Paystack lists a live refund for the transaction")
        return False
    return True


def _artisan_profile(db: Session, user_id: UUID) -> ArtisanProfile:
    user = db.query(User).filter(User.id == user_id).first()
    if user is None or user.user_type != UserType.ARTISAN:
        raise _err("artisan_not_found", "Artisan not found", status.HTTP_404_NOT_FOUND)
    profile = (
        db.query(ArtisanProfile).filter(ArtisanProfile.user_id == user.id).with_for_update().first()
    )
    if profile is None:
        profile = ArtisanProfile(user_id=user.id)
        db.add(profile)
        db.flush()
    return profile


def _verification_response(profile: ArtisanProfile) -> AdminArtisanVerificationResponse:
    return AdminArtisanVerificationResponse(
        user_id=str(profile.user_id),
        is_verified=profile.is_verified,
        verification_status=profile.verification_status,
        verification_method=profile.verification_method,
        verified_at=profile.verified_at,
        verification_failure_reason=profile.verification_failure_reason,
    )


def admin_verify_artisan(db: Session, admin: User, user_id: UUID, note: Optional[str]):
    profile = _artisan_profile(db, user_id)
    profile.is_verified = True
    profile.verified_at = _now()
    profile.verified_by = admin.id
    profile.verification_status = "verified"
    profile.verification_method = "admin"
    profile.verification_failure_reason = None
    audit(db, admin, "artisan.verify", "user", user_id, {"note": note})
    db.commit()
    db.refresh(profile)
    notify_user(
        user_id,
        "You're verified",
        "Your artisan account has been verified.",
        {"event": "verification_approved"},
    )
    return _verification_response(profile)


def admin_reject_artisan(db: Session, admin: User, user_id: UUID, note: str):
    profile = _artisan_profile(db, user_id)
    profile.is_verified = False
    profile.verified_at = None
    profile.verified_by = admin.id
    profile.verification_status = "failed"
    profile.verification_method = "admin"
    profile.verification_failure_reason = note
    audit(db, admin, "artisan.reject", "user", user_id, {"note": note})
    db.commit()
    db.refresh(profile)
    notify_user(
        user_id,
        "Verification declined",
        "Your verification was declined. Open the app to see why and retry.",
        {"event": "verification_rejected"},
    )
    return _verification_response(profile)


# ------------------------------------------------------------------ reviews


def review_item(review: Review) -> AdminReviewItem:
    return AdminReviewItem(
        id=review.id,
        booking_id=review.booking_id,
        rating=review.rating,
        review_text=review.review_text,
        is_anonymous=review.is_anonymous,
        customer_id=str(review.customer_id),
        customer_name=review.customer.full_name if review.customer else None,
        artisan_id=str(review.artisan_id),
        artisan_name=review.artisan.full_name if review.artisan else None,
        is_flagged=review.is_flagged,
        flag_source=review.flag_source,
        flag_reason=review.flag_reason,
        flagged_at=review.flagged_at,
        open_report_count=review.open_report_count or 0,
        created_at=review.created_at,
    )


def review_detail(db: Session, review: Review) -> AdminReviewDetail:
    reports = (
        db.query(ReviewReport)
        .filter(ReviewReport.review_id == review.id)
        .order_by(ReviewReport.created_at.asc(), ReviewReport.id.asc())
        .all()
    )
    return AdminReviewDetail(
        **review_item(review).model_dump(),
        reports=[
            AdminReviewReportItem(
                id=r.id,
                reporter_id=str(r.reporter_id),
                reporter_name=r.reporter.full_name if r.reporter else None,
                reason=r.reason,
                details=r.details,
                created_at=r.created_at,
                resolved_at=r.resolved_at,
            )
            for r in reports
        ],
    )


def _locked_review(db: Session, review_id: int) -> Review:
    review = db.query(Review).filter(Review.id == review_id).with_for_update().first()
    if review is None:
        raise _err("review_not_found", "Review not found", status.HTTP_404_NOT_FOUND)
    return review


def _resolve_open_reports(db: Session, review: Review, now: datetime) -> int:
    resolved = (
        db.query(ReviewReport)
        .filter(ReviewReport.review_id == review.id, ReviewReport.resolved_at.is_(None))
        .update({ReviewReport.resolved_at: now}, synchronize_session=False)
    )
    review.open_report_count = 0
    return resolved


def admin_flag_review(db: Session, admin: User, review_id: int, note: str) -> AdminReviewItem:
    """Hide a review (flag it) and take it out of the artisan's public rating. Also confirms an
    auto-flag or settles open reports: flagging an already-flagged review is allowed (it records
    the admin's decision and closes the reports)."""
    review = _locked_review(db, review_id)
    now = _now()
    was_flagged = review.is_flagged
    review.is_flagged = True
    review.flag_source = "admin"
    review.flag_reason = note
    review.flagged_at = now
    resolved = _resolve_open_reports(db, review, now)
    recalculate_artisan_rating(db, review.artisan_id)
    audit(
        db,
        admin,
        "review.flag",
        "review",
        review_id,
        {"note": note, "was_flagged": was_flagged, "reports_resolved": resolved},
    )
    db.commit()
    db.refresh(review)
    return review_item(review)


def admin_unflag_review(db: Session, admin: User, review_id: int, note: str) -> AdminReviewItem:
    """Restore a hidden review into the public listing and the artisan's rating, or dismiss open
    reports on a review that was never hidden. Nothing to do on either → 409."""
    review = _locked_review(db, review_id)
    if not review.is_flagged and not review.open_report_count:
        raise _err(
            "review_not_flagged",
            "This review is not flagged and has no open reports.",
            status.HTTP_409_CONFLICT,
        )
    now = _now()
    was_flagged = review.is_flagged
    review.is_flagged = False
    review.flag_source = None
    review.flag_reason = None
    review.flagged_at = None
    resolved = _resolve_open_reports(db, review, now)
    recalculate_artisan_rating(db, review.artisan_id)
    audit(
        db,
        admin,
        "review.unflag",
        "review",
        review_id,
        {"note": note, "was_flagged": was_flagged, "reports_resolved": resolved},
    )
    db.commit()
    db.refresh(review)
    if was_flagged:
        # The artisan was never told about this review while it was hidden: announce it now.
        notify_user(
            review.artisan_id,
            "New review",
            f"You received a {review.rating:g}-star review.",
            {
                "booking_id": str(review.booking_id),
                "review_id": str(review.id),
                "event": "review_received",
            },
        )
    return review_item(review)
