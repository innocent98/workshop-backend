"""Partial masking of contact details."""


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


def mask_phone(phone: str) -> str:
    return "*" * max(len(phone) - 2, 0) + phone[-2:]
