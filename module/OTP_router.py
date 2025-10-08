import os
import hashlib
import secrets
import time
import base64
from datetime import datetime, timedelta, timezone
from typing import Optional
from email.message import EmailMessage
import structlog
from fastapi import FastAPI, HTTPException, Depends, Request, APIRouter
from pydantic import BaseModel, EmailStr
from redis import Redis
import hmac
import aiosmtplib
import jwt
from dotenv import load_dotenv

load_dotenv()

logger = structlog.get_logger()


def env_flag(key: str) -> Optional[bool]:
    """Parse boolean-ish environment variable; returns None if unset."""
    value = os.getenv(key)
    if value is None:
        return None
    return value.strip().lower() in {"1", "true", "t", "yes", "y", "on"}


# --- Config ---
APP_ENV = os.getenv("APP_ENV", "dev")
JWT_SECRET = os.getenv("JWT_SECRET", "dev-secret")
JWT_ISSUER = os.getenv("JWT_ISSUER", "otp-service")
JWT_EXPIRE_MINUTES = int(os.getenv("JWT_EXPIRE_MINUTES", "15"))

SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USERNAME = os.getenv("SMTP_USERNAME")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
SMTP_FROM = os.getenv("SMTP_FROM")

_env_use_tls = env_flag("SMTP_USE_TLS")
if _env_use_tls is None:
    SMTP_USE_TLS = SMTP_PORT == 465
else:
    SMTP_USE_TLS = _env_use_tls

_env_starttls = env_flag("SMTP_STARTTLS")
if _env_starttls is None:
    SMTP_STARTTLS = not SMTP_USE_TLS
else:
    SMTP_STARTTLS = _env_starttls and not SMTP_USE_TLS

OTP_TTL_SECONDS = int(os.getenv("OTP_TTL_SECONDS", "300"))
OTP_LENGTH = int(os.getenv("OTP_LENGTH", "6"))
OTP_DAILY_LIMIT = int(os.getenv("OTP_DAILY_LIMIT", "10"))
OTP_REQUEST_COOLDOWN_SECONDS = int(
    os.getenv("OTP_REQUEST_COOLDOWN_SECONDS", "60"))
OTP_MAX_ATTEMPTS = int(os.getenv("OTP_MAX_ATTEMPTS", "5"))
OTP_PEPPER = os.getenv("OTP_PEPPER", "dev-pepper").encode("utf-8")

# --- Redis ---
redis = Redis(host="localhost", port=6379, db=0, decode_responses=True)

router = APIRouter(prefix="/api/otp", tags=["OTP"])


def email_key(email: str) -> str:
    norm = email.strip().lower().encode("utf-8")
    return hashlib.sha256(norm).hexdigest()


def otp_key(h: str) -> str:
    return f"otp:{h}"


def attempts_key(h: str) -> str:
    return f"otp:attempts:{h}"


def throttle_key(h: str) -> str:
    return f"otp:throttle:req:{h}"


def daily_key(h: str) -> str:
    day = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d")
    return f"otp:daily:{h}:{day}"


def gen_otp(n: int) -> str:
    # 以密碼學安全隨機數產生固定長度數字 OTP（避免 leading zero 被截斷）
    return "".join(str(secrets.randbelow(10)) for _ in range(n))


def otp_digest(email: str, code: str) -> str:
    # 綁定 email，避免離線撞碼；lowercase 保持一致
    msg = f"{email.strip().lower()}|{code.strip()}".encode("utf-8")
    return hmac.new(OTP_PEPPER, msg, hashlib.sha256).hexdigest()


def consteq(a: str, b: str) -> bool:
    return hmac.compare_digest(a, b)


async def send_email(
        to_email: str,
        subject: str,
        text: str,
        html: Optional[str] = None,
) -> None:
    msg = EmailMessage()
    msg["From"] = SMTP_FROM
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(text)  # 純文字供舊式客戶端使用
    if html:
        msg.add_alternative(html, subtype="html")

    send_kwargs = dict(
        hostname=SMTP_HOST,
        port=SMTP_PORT,
        username=SMTP_USERNAME,
        password=SMTP_PASSWORD,
    )
    if SMTP_USE_TLS:
        send_kwargs["use_tls"] = True
    elif SMTP_STARTTLS:
        send_kwargs["start_tls"] = True

    await aiosmtplib.send(msg, **send_kwargs)


def sign_jwt(email: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "iss": JWT_ISSUER,
        "sub": email,
        "auth": "otp",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=JWT_EXPIRE_MINUTES)).timestamp()),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


class ReqBody(BaseModel):
    email: EmailStr


class VerifyBody(BaseModel):
    email: EmailStr
    code: str


@router.post("/request")
async def request_otp(body: ReqBody, request: Request):
    email = body.email.strip().lower()
    h = email_key(email)

    # 節流：每次請求間隔
    if redis.exists(throttle_key(h)):
        return {"ok": True}  # 模糊回應

    # 今日寄送上限
    dk = daily_key(h)
    count = int(redis.get(dk) or 0)
    if count >= OTP_DAILY_LIMIT:
        return {"ok": True}  # 模糊回應

    # 產生 OTP 並存雜湊（bcrypt）
    code = gen_otp(OTP_LENGTH)
    digest = otp_digest(email, code)

    # 寫入 Redis（覆蓋舊的，達到一次性）
    redis.setex(otp_key(h), OTP_TTL_SECONDS, digest)
    redis.setex(attempts_key(h), OTP_TTL_SECONDS, 0)
    redis.setex(throttle_key(h), OTP_REQUEST_COOLDOWN_SECONDS, 1)
    # 今日計數 +1（到午夜過期）
    if not redis.exists(dk):
        # 設定到本地午夜（粗略法：設 24h；若需更精準，計算剩餘秒數）
        redis.setex(dk, 24 * 3600, 1)
    else:
        redis.incr(dk)

    # 寄信（錯了只記 log，不透出）
    subject = "[Pray Like Incense] Your OTP Code"
    text = (
        f"Your OTP code is: {code}\n"
        f"It expires in {OTP_TTL_SECONDS // 60} minutes.\n"
        "If you did not request this, you can ignore this email."
    )
    html = f"""\
<html>
  <body style="font-family: Arial, sans-serif; color: #1a1a1a;">
    <p>Your OTP code is: <strong style="font-size: 24px; letter-spacing: 4px;">{code}</strong></p>
    <p>It expires in {OTP_TTL_SECONDS // 60} minutes.</p>
    <p>If you did not request this, you can ignore this email.</p>
  </body>
</html>
"""
    try:
        await send_email(email, subject, text, html=html)
        logger.info("otp_sent", email=email)
    except Exception:
        logger.warn("otp_send_issue", email=email)

    return {"ok": True}


@router.post("/verify")
async def verify_otp(body: VerifyBody):
    email = body.email.strip().lower()
    code = body.code.strip()
    h = email_key(email)

    hashed = redis.get(otp_key(h))
    if not hashed:
        return {"ok": False}

    # 檢查嘗試次數
    ak = attempts_key(h)
    attempts = int(redis.get(ak) or 0)
    if attempts >= OTP_MAX_ATTEMPTS:
        return {"ok": False}

    # 驗證 OTP
    ok = consteq(otp_digest(email, code), hashed)

    # 增加嘗試次數
    redis.incr(ak)

    if not ok:
        return {"ok": False}

    # 成功：刪除 OTP 與 attempts（一次性）
    redis.delete(otp_key(h))
    redis.delete(ak)

    token = sign_jwt(email)
    logger.info("otp_verified", email=email)
    return {"ok": True, "token": token}
