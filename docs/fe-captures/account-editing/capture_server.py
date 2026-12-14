"""
Run the real app for the account-editing capture walk-through (scratch DB, fake dev data).
Two stand-ins, both for services with no local equivalent:
  - outgoing mail: the SMTP send is recorded instead of sent (GET /__stub/mail);
  - Google token verification: POST /__stub/google registers claims for a token string.
Everything else is the real code path.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import uvicorn  # noqa: E402
from fastapi import Request  # noqa: E402

from app.api.v1.endpoints import auth as auth_endpoints  # noqa: E402
from app.main import app  # noqa: E402
from app.utils import email as email_utils  # noqa: E402

CLAIMS: dict = {}
MAIL: list = []
STATE = {"mail_fails": False}


def record_mail(to_email, subject, html_content, text_content=None):
    if STATE["mail_fails"]:
        return False
    MAIL.append({"to": to_email, "subject": subject, "text": text_content})
    return True


auth_endpoints.verify_google_claims = lambda token: CLAIMS[token]
email_utils.send_email_smtp = record_mail


@app.post("/__stub/google")
async def stub_google(request: Request):
    data = await request.json()
    CLAIMS[data["token"]] = data["claims"]
    return {"ok": True}


@app.post("/__stub/mail-fails")
async def stub_mail_fails(request: Request):
    STATE["mail_fails"] = (await request.json())["fails"]
    return {"ok": True}


@app.get("/__stub/mail")
def stub_mail():
    return MAIL


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8027, log_level="warning")
