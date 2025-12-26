import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from sqlalchemy import Column, Integer, String, DateTime, Boolean, Index
from sqlalchemy.orm import Session
from uuid import uuid4
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urljoin, urlparse

import aiosmtplib
import jwt
import requests
import structlog
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from jwt import PyJWKClient
from jwt.exceptions import ImmatureSignatureError
from pydantic import BaseModel, EmailStr, Field, validator
from redis import Redis
from starlette.middleware.sessions import SessionMiddleware
from database import Base, SessionLocal, engine
from models import UserProfile

try:
    from dotenv import load_dotenv  # type: ignore
except ImportError:  # pragma: no cover - optional dependency
    load_dotenv = None

if load_dotenv:
    load_dotenv()

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)
oauth_logger = logging.getLogger("oauth-app")
otp_logger = structlog.get_logger("auth-otp")

APPLE_AUTH_URL = "https://appleid.apple.com/auth/authorize"
APPLE_TOKEN_URL = "https://appleid.apple.com/auth/token"
APPLE_KEYS_URL = "https://appleid.apple.com/auth/keys"
APPLE_IDENTITY_ISSUER = "https://appleid.apple.com"
DEFAULT_ID_TOKEN_LEEWAY_SECONDS = 300  # Apple 時鐘常有秒級誤差

# -------- Route A (JWT + Refresh Token) settings --------
ACCESS_TOKEN_MINUTES = int(os.getenv("ACCESS_TOKEN_MINUTES", "0"))  # 0 代表不設定 exp
REFRESH_TOKEN_DAYS = int(os.getenv("REFRESH_TOKEN_DAYS", "0"))      # 0 代表不過期
SESSION_PERSISTENT_DAYS = int(os.getenv("SESSION_PERSISTENT_DAYS", "3650"))
COOKIE_ACCESS_NAME = os.getenv("COOKIE_ACCESS_NAME", "app_at")
COOKIE_REFRESH_NAME = os.getenv("COOKIE_REFRESH_NAME", "app_rt")
COOKIE_DOMAIN = os.getenv("COOKIE_DOMAIN")  # 可選，跨子網域時設定
REFRESH_PEPPER = os.getenv("REFRESH_PEPPER", "dev-refresh-pepper").encode("utf-8")

_jwk_client: PyJWKClient = PyJWKClient(APPLE_KEYS_URL)


def _normalize_email(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    candidate = value.strip().lower()
    return candidate or None


def _email_from_user_payload(user_payload: Any) -> Optional[str]:
    if isinstance(user_payload, dict):
        email_val = user_payload.get("email")
        if isinstance(email_val, str):
            return _normalize_email(email_val)
    return None


def _normalize_user_id(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    candidate = value.strip()
    return candidate or None


def _is_user_id_taken(db: Session, user_id: Optional[str], exclude_email: Optional[str] = None) -> bool:
    normalized_id = _normalize_user_id(user_id)
    if not normalized_id:
        return False
    query = db.query(UserProfile).filter(UserProfile.user_id == normalized_id)
    if exclude_email:
        query = query.filter(UserProfile.email != exclude_email)
    return query.first() is not None


def _resolve_first_login(db: Session, email: Optional[str]) -> bool:
    normalized = _normalize_email(email)
    if not normalized:
        return False
    profile = db.query(UserProfile).filter(UserProfile.email == normalized).one_or_none()
    if profile is None:
        return True
    if not _normalize_user_id(profile.user_id):
        return True
    if not profile.name or not profile.name.strip():
        return True
    return False


def _load_profile(db: Session, email: Optional[str]) -> Optional[UserProfile]:
    normalized = _normalize_email(email)
    if not normalized:
        return None
    return db.query(UserProfile).filter(UserProfile.email == normalized).one_or_none()


def _session_first_login(request: Request, user_payload: Any) -> bool:
    cached = request.session.get("first_login")
    if cached is not None:
        return bool(cached)
    email = _email_from_user_payload(user_payload)
    if not email:
        return False
    db = SessionLocal()
    try:
        return _resolve_first_login(db, email)
    finally:
        db.close()


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)

def _hash_refresh(raw: str) -> str:
    # 將 refresh token 以 HMAC-SHA256(pepper, raw) 儲存，避免明碼落地
    return hmac.new(REFRESH_PEPPER, raw.encode("utf-8"), hashlib.sha256).hexdigest()

def _cookie_common_kwargs():
    kwargs = {
        "httponly": True,
        "secure": session_settings.get("https_only", False),
        "samesite": session_settings.get("same_site", "lax"),
        "path": "/",
    }
    if COOKIE_DOMAIN:
        kwargs["domain"] = COOKIE_DOMAIN
    return kwargs


def _persistent_max_age_seconds() -> Optional[int]:
    if SESSION_PERSISTENT_DAYS <= 0:
        return None
    return SESSION_PERSISTENT_DAYS * 24 * 3600


def _resolve_access_cookie_max_age() -> Optional[int]:
    if ACCESS_TOKEN_MINUTES > 0:
        return ACCESS_TOKEN_MINUTES * 60
    return _persistent_max_age_seconds()


def _resolve_refresh_cookie_max_age() -> Optional[int]:
    if REFRESH_TOKEN_DAYS > 0:
        return REFRESH_TOKEN_DAYS * 24 * 3600
    return _persistent_max_age_seconds()

def set_access_cookie(resp: Response, token: str):
    resp.set_cookie(
        key=COOKIE_ACCESS_NAME,
        value=token,
        max_age=_resolve_access_cookie_max_age(),
        **_cookie_common_kwargs(),
    )

def set_refresh_cookie(resp: Response, token: str):
    resp.set_cookie(
        key=COOKIE_REFRESH_NAME,
        value=token,
        max_age=_resolve_refresh_cookie_max_age(),
        **_cookie_common_kwargs(),
    )

def clear_auth_cookies(resp: Response):
    for k in (COOKIE_ACCESS_NAME, COOKIE_REFRESH_NAME):
        resp.delete_cookie(key=k, path="/", domain=COOKIE_DOMAIN)


def _load_apple_private_key() -> str:
    pk = os.environ.get("APPLE_PRIVATE_KEY")
    if pk:
        return pk.replace("\\n", "\n")
    path = os.environ.get("APPLE_PRIVATE_KEY_PATH")
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as file:
            return file.read()
    raise RuntimeError("APPLE_PRIVATE_KEY or APPLE_PRIVATE_KEY_PATH must be set")


def build_apple_client_secret() -> str:
    team_id = os.environ.get("APPLE_TEAM_ID", "")
    key_id = os.environ.get("APPLE_KEY_ID", "")
    client_id = os.environ.get("APPLE_CLIENT_ID", "")
    if not all([team_id, key_id, client_id]):
        raise RuntimeError("Missing APPLE_TEAM_ID / APPLE_KEY_ID / APPLE_CLIENT_ID")

    private_key = _load_apple_private_key()
    now = int(time.time())
    payload = {
        "iss": team_id,
        "iat": now,
        "exp": now + 60 * 60 * 24 * 180,
        "aud": "https://appleid.apple.com",
        "sub": client_id,
    }
    headers = {"kid": key_id, "alg": "ES256"}
    return jwt.encode(payload, private_key, algorithm="ES256", headers=headers)


def _resolve_leeway() -> int:
    leeway_raw = os.environ.get("APPLE_ID_TOKEN_LEEWAY", "")
    if not leeway_raw:
        return DEFAULT_ID_TOKEN_LEEWAY_SECONDS
    try:
        return max(0, int(leeway_raw))
    except ValueError:
        return DEFAULT_ID_TOKEN_LEEWAY_SECONDS


def _decode_id_token(id_token: str, audience: str) -> Dict[str, object]:
    if not id_token:
        raise RuntimeError("Apple token response missing id_token")
    if not audience:
        raise RuntimeError("APPLE_CLIENT_ID not configured")
    signing_key = _jwk_client.get_signing_key_from_jwt(id_token)
    try:
        return jwt.decode(
            id_token,
            signing_key.key,
            audience=audience,
            algorithms=["RS256"],
            issuer=APPLE_IDENTITY_ISSUER,
            leeway=_resolve_leeway(),
        )
    except ImmatureSignatureError:
        payload_preview = jwt.decode(id_token, options={"verify_signature": False})
        iat = payload_preview.get("iat")
        skew = None
        if isinstance(iat, (int, float)):
            skew = int(iat) - int(time.time())
        oauth_logger.warning(
            "Apple id_token iat ahead of local clock, skipping iat validation",
            extra={"skew_seconds": skew},
        )
        return jwt.decode(
            id_token,
            signing_key.key,
            audience=audience,
            algorithms=["RS256"],
            issuer=APPLE_IDENTITY_ISSUER,
            options={"verify_iat": False},
        )


def apple_userinfo_from_tokens(tokens: Dict[str, str]) -> Dict[str, object]:
    client_id = os.environ.get("APPLE_CLIENT_ID", "")
    userinfo = _decode_id_token(tokens.get("id_token", ""), client_id)

    raw_user = tokens.get("_apple_raw_user")
    if raw_user:
        try:
            parsed_user = json.loads(raw_user)
        except json.JSONDecodeError:
            parsed_user = {"raw_user": raw_user}
        if isinstance(parsed_user, dict):
            userinfo = {**parsed_user, "id_token_payload": userinfo}
        else:
            userinfo = {"user": parsed_user, "id_token_payload": userinfo}
    return userinfo


@dataclass
class AppleProviderConfig:
    name: str = "apple"
    client_id: Optional[str] = os.environ.get("APPLE_CLIENT_ID")
    scope: str = "name email"
    authorize_url: str = APPLE_AUTH_URL
    token_url: str = APPLE_TOKEN_URL
    required_env: Tuple[str, ...] = ("APPLE_TEAM_ID", "APPLE_KEY_ID", "APPLE_CLIENT_ID")
    client_secret_factory: Callable[[], str] = staticmethod(build_apple_client_secret)
    userinfo_fetcher: Callable[[Dict[str, str]], Dict[str, object]] = staticmethod(
        apple_userinfo_from_tokens
    )


@dataclass
class OAuthProvider:
    name: str
    client_id: Optional[str]
    client_secret: Optional[str]
    authorize_url: str
    token_url: str
    userinfo_url: str
    scope: str
    extra_authorize_params: Dict[str, str] = field(default_factory=dict)
    extra_token_params: Dict[str, str] = field(default_factory=dict)
    required_env: Tuple[str, ...] = ()
    client_secret_factory: Optional[Callable[[], str]] = None
    userinfo_fetcher: Optional[Callable[[Dict[str, str]], Dict[str, object]]] = None

    def is_configured(self) -> bool:
        return all(os.environ.get(name) for name in self.required_env)

    def missing_env(self) -> list[str]:
        return [name for name in self.required_env if not os.environ.get(name)]

    def build_authorize_url(self, state: str, redirect_uri: str) -> str:
        query = {
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": self.scope,
            "state": state,
        }
        query.update(self.extra_authorize_params)
        return f"{self.authorize_url}?{urlencode(query)}"

    def exchange_code_for_tokens(self, code: str, redirect_uri: str) -> Dict[str, str]:
        client_secret = self.client_secret
        if not client_secret and self.client_secret_factory:
            client_secret = self.client_secret_factory()

        data: Dict[str, str] = {
            "code": code,
            "client_id": self.client_id or "",
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
        if client_secret:
            data["client_secret"] = client_secret
        data.update(self.extra_token_params)
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        response = requests.post(self.token_url, data=data, headers=headers, timeout=10)
        response.raise_for_status()
        tokens = response.json()
        if "access_token" not in tokens and not self.userinfo_fetcher:
            raise RuntimeError("Provider response missing access_token")
        return tokens

    def fetch_userinfo(self, tokens: Dict[str, str]) -> Dict[str, object]:
        if self.userinfo_fetcher:
            return self.userinfo_fetcher(tokens)

        access_token = tokens.get("access_token")
        if not access_token:
            raise RuntimeError("Provider response missing access_token")
        response = requests.get(
            self.userinfo_url,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )
        response.raise_for_status()
        return response.json()


#
# -------------------- Refresh Token DB Model --------------------
class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    id = Column(Integer, primary_key=True, autoincrement=True)
    subject = Column(String(320), nullable=False)  # email 或 provider sub
    jti = Column(String(64), nullable=False)       # 與 access token 對應的 jti
    token_hash = Column(String(64), nullable=False, unique=True)
    issued_at = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked = Column(Boolean, default=False, nullable=False)
    meta = Column(String(255), nullable=True)      # 可放 UA/IP 等

    __table_args__ = (
        Index("ix_refresh_subject", "subject"),
        Index("ix_refresh_expires_at", "expires_at"),
    )

# 確保資料表存在（使用者可能未呼叫 create_tables）
Base.metadata.create_all(bind=engine)

# -------------------- JWT (access) 與 Refresh 發行/驗證 --------------------
def sign_access_jwt(sub: str, jti: Optional[str] = None) -> str:
    now = _now_utc()
    payload = {
        "iss": JWT_ISSUER,
        "sub": sub,
        "auth": "app",
        "iat": int(now.timestamp()),
        "jti": jti or uuid4().hex,
    }
    if ACCESS_TOKEN_MINUTES > 0:
        payload["exp"] = int((now + timedelta(minutes=ACCESS_TOKEN_MINUTES)).timestamp())
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")

def _new_refresh_record(db: Session, subject: str) -> Tuple[str, RefreshToken]:
    raw = uuid4().hex + uuid4().hex  # 64 hex chars
    now = _now_utc()
    expires_at = (
        now + timedelta(days=REFRESH_TOKEN_DAYS)
        if REFRESH_TOKEN_DAYS > 0
        else datetime.max.replace(tzinfo=timezone.utc)
    )
    rec = RefreshToken(
        subject=subject,
        jti=uuid4().hex,
        token_hash=_hash_refresh(raw),
        issued_at=now,
        expires_at=expires_at,
        revoked=False,
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return raw, rec

def mint_token_pair(db: Session, subject: str) -> Tuple[str, str]:
    # 回傳 (access_token, refresh_token)
    at = sign_access_jwt(subject)
    rt_raw, _ = _new_refresh_record(db, subject)
    return at, rt_raw

def verify_and_rotate_refresh(db: Session, rt_raw: str, subject_hint: Optional[str] = None) -> Tuple[str, str]:
    h = _hash_refresh(rt_raw)
    rec: Optional[RefreshToken] = db.query(RefreshToken).filter_by(token_hash=h).one_or_none()
    now = _now_utc()
    if not rec or rec.revoked:
        raise HTTPException(status_code=401, detail={"error": "invalid_refresh"})
    expires_at = rec.expires_at
    if not isinstance(expires_at, datetime):
        raise HTTPException(status_code=401, detail={"error": "invalid_refresh"})
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at < now:
        raise HTTPException(status_code=401, detail={"error": "invalid_refresh"})
    if subject_hint and rec.subject != subject_hint:
        # 釣魚防護：subject 不一致時拒絕
        raise HTTPException(status_code=401, detail={"error": "mismatched_subject"})
    # 旋轉：撤銷舊的，發新的
    rec.revoked = True
    db.add(rec); db.commit()
    new_at = sign_access_jwt(rec.subject)
    new_rt_raw, _ = _new_refresh_record(db, rec.subject)
    return new_at, new_rt_raw

def revoke_refresh_by_raw(db: Session, rt_raw: Optional[str]):
    if not rt_raw:
        return
    h = _hash_refresh(rt_raw)
    rec: Optional[RefreshToken] = db.query(RefreshToken).filter_by(token_hash=h).one_or_none()
    if rec and not rec.revoked:
        rec.revoked = True
        db.add(rec); db.commit()

class OAuthRegistry:
    def __init__(self) -> None:
        self._providers: Dict[str, OAuthProvider] = {}

    def register(self, provider: OAuthProvider) -> None:
        self._providers[provider.name] = provider

    def get(self, name: str) -> Optional[OAuthProvider]:
        return self._providers.get(name)

    def configured_providers(self) -> Dict[str, bool]:
        return {
            name: provider.is_configured() for name, provider in self._providers.items()
        }


registry = OAuthRegistry()

facebook_id_env = (
    "FACEBOOK_CLIENT_ID" if os.environ.get("FACEBOOK_CLIENT_ID") else "FACEBOOK_APP_ID"
)
facebook_secret_env = (
    "FACEBOOK_CLIENT_SECRET"
    if os.environ.get("FACEBOOK_CLIENT_SECRET")
    else "FACEBOOK_APP_SECRET"
)
facebook_client_id = os.environ.get(facebook_id_env)
facebook_client_secret = os.environ.get(facebook_secret_env)

registry.register(
    OAuthProvider(
        name="google",
        client_id=os.environ.get("GOOGLE_CLIENT_ID"),
        client_secret=os.environ.get("GOOGLE_CLIENT_SECRET"),
        authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
        token_url="https://oauth2.googleapis.com/token",
        userinfo_url="https://openidconnect.googleapis.com/v1/userinfo",
        scope="openid email profile",
        extra_authorize_params={"access_type": "offline", "prompt": "consent"},
        required_env=("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"),
    ),
)
registry.register(
    OAuthProvider(
        name="apple",
        client_id=os.environ.get("APPLE_CLIENT_ID"),
        client_secret=None,  # 不用固定密鑰，token 交換時動態產生 JWT
        authorize_url=AppleProviderConfig.authorize_url,
        token_url=AppleProviderConfig.token_url,
        userinfo_url="",  # Apple 無 userinfo endpoint
        scope=AppleProviderConfig.scope,
        # Apple 要求 name/email scope 時使用 response_mode=form_post
        extra_authorize_params={"response_mode": "form_post"},
        required_env=AppleProviderConfig.required_env,
        client_secret_factory=AppleProviderConfig.client_secret_factory,
        userinfo_fetcher=AppleProviderConfig.userinfo_fetcher,
    )
)
registry.register(
    OAuthProvider(
        name="facebook",
        client_id=facebook_client_id,
        client_secret=facebook_client_secret,
        authorize_url="https://www.facebook.com/v19.0/dialog/oauth",
        token_url="https://graph.facebook.com/v19.0/oauth/access_token",
        userinfo_url="https://graph.facebook.com/v19.0/me?fields=id,name,email,picture",
        scope="public_profile,email",
        extra_authorize_params={"response_type": "code"},
        required_env=(facebook_id_env, facebook_secret_env),
    )
)

auth_router = APIRouter(prefix="/auth", tags=["Auth"])

session_secret = os.environ.get("SESSION_SECRET") or secrets.token_hex(32)
external_base_url = os.environ.get("BASE_URL")


def resolve_session_settings() -> dict:
    settings: Dict[str, object] = {"same_site": "lax", "https_only": False}
    if external_base_url and external_base_url.lower().startswith("https://"):
        settings.update({"same_site": "none", "https_only": True})
    return settings


session_settings = resolve_session_settings()


TRIBE_LABELS: Dict[int, str] = {
    1: "Judah",
    2: "Reuben",
    3: "Gad",
    4: "Asher",
    5: "Naphtali",
    6: "Manasseh",
    7: "Simeon",
    8: "Levi",
    9: "Issachar",
    10: "Zebulun",
    11: "Joseph",
    12: "Benjamin)",
}


TRIBE_OPTIONS: List[Dict[str, object]] = [
    {"code": code, "label": label} for code, label in TRIBE_LABELS.items()
]


def _sanitize_redirect_target(target: Optional[str]) -> Optional[str]:
    if not target:
        return None
    candidate = target.strip()
    if not candidate:
        return None
    parsed = urlparse(candidate)
    if parsed.scheme or parsed.netloc:
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            return None
        if not parsed.netloc:
            return None
        return candidate
    if not candidate.startswith("/"):
        candidate = "/" + candidate
    return candidate


REDIRECT_SESSION_KEY = "redirect_to"
DEFAULT_REDIRECT_TARGET = _sanitize_redirect_target(
    os.getenv("AUTH_SUCCESS_REDIRECT_URL")
)
if DEFAULT_REDIRECT_TARGET is None:
    DEFAULT_REDIRECT_TARGET = "/"


def _build_redirect_url(request: Request, target: str) -> str:
    if target.startswith("http://") or target.startswith("https://"):
        return target
    base = (
        external_base_url.rstrip("/") + "/" if external_base_url else str(request.base_url)
    )
    return urljoin(base, target.lstrip("/"))


def _resolve_redirect_url(request: Request, target: Optional[str]) -> str:
    sanitized = _sanitize_redirect_target(target)
    if sanitized:
        return _build_redirect_url(request, sanitized)
    return _build_redirect_url(request, DEFAULT_REDIRECT_TARGET)


def register_auth(app: FastAPI) -> None:
    """Attach session middleware (if missing) and include auth routes."""
    has_session_middleware = any(
        m.cls is SessionMiddleware for m in app.user_middleware
    )
    if not has_session_middleware:
        app.add_middleware(
            SessionMiddleware, secret_key=session_secret, **session_settings
        )
    app.include_router(auth_router)


def build_external_url(request: Request, route_name: str, **params: str) -> str:
    if external_base_url:
        path = request.app.url_path_for(route_name, **params)
        return urljoin(external_base_url.rstrip("/") + "/", path.lstrip("/"))
    return str(request.app.url_path_for(route_name, **params))


@auth_router.get("/providers")
async def providers():
    return registry.configured_providers()


@auth_router.get("/session")
async def session_info(request: Request):
    user = request.session.get("user")
    if not user:
        return {"authenticated": False, "first_login": False}
    first_login = _session_first_login(request, user)
    stored_profile = None
    if not first_login:
        email = _email_from_user_payload(user)
        if email:
            db = SessionLocal()
            try:
                profile_obj = _load_profile(db, email)
                if profile_obj:
                    stored_profile = profile_obj.to_dict()
            finally:
                db.close()
    return {
        "authenticated": True,
        "provider": request.session.get("provider"),
        "profile": user,
        "first_login": first_login,
        "account": stored_profile,
    }


def _require_authenticated_email(request: Request) -> str:
    user = request.session.get("user")
    email = _email_from_user_payload(user)
    if email:
        return email

    # Fallback for token-based clients without session data (e.g., mobile app)
    token = None
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.lower().startswith("bearer "):
        token = auth_header.split(" ", 1)[1].strip()
    if not token:
        token = request.cookies.get(COOKIE_ACCESS_NAME)
    if token:
        try:
            payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"], issuer=JWT_ISSUER)
            sub = payload.get("sub")
            normalized = _normalize_email(sub)
            if normalized:
                return normalized
        except Exception:
            pass

    raise HTTPException(status_code=401, detail={"error": "unauthorized"})


class ProfileUpsertBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    user_id: str = Field(..., min_length=1, max_length=120)


class TribeSelectBody(BaseModel):
    tribe: int = Field(..., ge=1, le=12, description="選擇的支派編號 (1-12)")

    @validator("tribe")
    def validate_tribe(cls, value: int) -> int:
        if value not in TRIBE_LABELS:
            raise ValueError("invalid_tribe")
        return value


class DeleteAccountBody(BaseModel):
    confirm: bool = Field(
        ...,
        description="Set to true to delete the signed-in account and clear the session.",
    )


@auth_router.get("/profile")
async def get_profile(request: Request):
    email = _require_authenticated_email(request)
    db = SessionLocal()
    try:
        profile_obj = _load_profile(db, email)
        profile_data = profile_obj.to_dict() if profile_obj else None
    finally:
        db.close()
    return {"ok": True, "profile": profile_data}


@auth_router.get("/profile/tribes")
async def list_tribes():
    return {"ok": True, "tribes": TRIBE_OPTIONS}


@auth_router.get("/profile/check-user-id")
async def check_user_id(user_id: str = Query(..., min_length=1, max_length=120)):
    candidate = _normalize_user_id(user_id)
    if not candidate:
        raise HTTPException(status_code=400, detail={"error": "invalid_user_id"})
    db = SessionLocal()
    try:
        taken = _is_user_id_taken(db, candidate)
    finally:
        db.close()
    return {"ok": True, "exists": taken}


@auth_router.post("/profile")
async def upsert_profile(body: ProfileUpsertBody, request: Request):
    email = _require_authenticated_email(request)
    name = body.name.strip()
    user_id = _normalize_user_id(body.user_id)
    if not name:
        raise HTTPException(status_code=400, detail={"error": "invalid_name"})
    if not user_id:
        raise HTTPException(status_code=400, detail={"error": "invalid_user_id"})
    db = SessionLocal()
    try:
        profile_obj = _load_profile(db, email)
        if _is_user_id_taken(db, user_id, exclude_email=email if profile_obj else None):
            raise HTTPException(status_code=409, detail={"error": "user_id_taken"})
        if profile_obj is None:
            profile_obj = UserProfile(email=email, name=name, user_id=user_id)
            db.add(profile_obj)
        else:
            profile_obj.name = name
            profile_obj.user_id = user_id
            db.add(profile_obj)
        db.commit()
        db.refresh(profile_obj)
        profile_data = profile_obj.to_dict()
    finally:
        db.close()
    stored_user = request.session.get("user") or {}
    if isinstance(stored_user, dict):
        stored_user.setdefault("email", email)
        stored_user["name"] = name
        stored_user["user_id"] = user_id
        request.session["user"] = stored_user
    request.session["first_login"] = False
    return {"ok": True, "profile": profile_data}


@auth_router.post("/profile/tribe")
async def select_tribe(body: TribeSelectBody, request: Request):
    email = _require_authenticated_email(request)
    db = SessionLocal()
    try:
        profile_obj = _load_profile(db, email)
        if profile_obj is None:
            raise HTTPException(status_code=404, detail={"error": "profile_not_found"})
        if profile_obj.tribe:
            raise HTTPException(status_code=409, detail={"error": "tribe_already_selected"})
        profile_obj.tribe = body.tribe
        db.add(profile_obj)
        db.commit()
        db.refresh(profile_obj)
        profile_data = profile_obj.to_dict()
    finally:
        db.close()
    stored_user = request.session.get("user") or {}
    if isinstance(stored_user, dict):
        stored_user.setdefault("email", email)
        stored_user["tribe"] = body.tribe
        request.session["user"] = stored_user
    return {"ok": True, "profile": profile_data}


@auth_router.delete("/account")
async def delete_account(request: Request, body: DeleteAccountBody):
    if not body.confirm:
        raise HTTPException(
            status_code=400, detail={"error": "confirmation_required"}
        )
    email = _require_authenticated_email(request)
    db = SessionLocal()
    message = "Account already removed."
    deleted = False
    try:
        profile_obj = _load_profile(db, email)
        if profile_obj is not None:
            db.delete(profile_obj)
            db.commit()
            deleted = True
            message = "Account deleted and session cleared."
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=500, detail={"error": "delete_failed", "message": str(exc)}
        )
    finally:
        db.close()
    request.session.clear()
    return {
        "ok": True,
        "deleted": deleted,
        "message": message,
    }


@auth_router.get("/{provider}/login")
async def start_login(
    provider: str, request: Request, redirect_to: Optional[str] = None
):
    provider_cfg = registry.get(provider)
    if provider_cfg is None:
        raise HTTPException(
            status_code=404, detail={"error": f"Unsupported provider '{provider}'"}
        )
    if not provider_cfg.is_configured():
        return JSONResponse(
            status_code=500,
            content={
                "error": f"Provider '{provider}' is not configured",
                "missing_env": provider_cfg.missing_env(),
            },
        )

    redirect_target = _sanitize_redirect_target(redirect_to)
    if redirect_target:
        request.session[REDIRECT_SESSION_KEY] = redirect_target
    else:
        request.session.pop(REDIRECT_SESSION_KEY, None)

    state = secrets.token_urlsafe(16)
    request.session["oauth_state"] = state
    request.session["provider"] = provider
    redirect_uri = build_external_url(request, "oauth_callback", provider=provider)
    authorize_url = provider_cfg.build_authorize_url(state, redirect_uri)
    oauth_logger.info(
        "Starting OAuth login",
        extra={"provider": provider, "redirect_uri": redirect_uri},
    )
    return RedirectResponse(authorize_url)


async def _handle_oauth_callback(provider: str, request: Request):
    provider_cfg = registry.get(provider)
    if provider_cfg is None:
        raise HTTPException(
            status_code=404, detail={"error": f"Unsupported provider '{provider}'"}
        )

    if request.method == "POST":
        params = await request.form()
    else:
        params = request.query_params

    expected_state = request.session.get("oauth_state")
    state = params.get("state")
    if not expected_state or state != expected_state:
        raise HTTPException(
            status_code=400, detail={"error": "Invalid state parameter"}
        )

    error = params.get("error")
    if error:
        return JSONResponse(
            status_code=400,
            content={
                "error": error,
                "description": params.get("error_description"),
            },
        )

    code = params.get("code")
    if not code:
        raise HTTPException(
            status_code=400, detail={"error": "Missing authorization code"}
        )

    raw_user_payload: Optional[str] = None
    if provider == AppleProviderConfig.name:
        raw_user_payload = params.get("user")

    redirect_uri = build_external_url(request, "oauth_callback", provider=provider)
    oauth_logger.info(
        "Handling OAuth callback", extra={"provider": provider, "has_code": True}
    )
    first_login = False
    try:
        tokens = provider_cfg.exchange_code_for_tokens(code, redirect_uri)
        if raw_user_payload:
            tokens["_apple_raw_user"] = raw_user_payload
        userinfo = provider_cfg.fetch_userinfo(tokens)
        # 取用戶識別（優先 email，否則使用 provider 的 sub/id）
        subject = None
        if isinstance(userinfo, dict):
            subject = userinfo.get("email") or userinfo.get("sub") or userinfo.get("id")
        if not subject:
            subject = f"{provider}:{uuid4().hex}"

        # 發 access/refresh 並以 HttpOnly Cookie 回應（Route A）
        db = SessionLocal()
        try:
            access_token, refresh_token = mint_token_pair(db, str(subject))
            login_email = _email_from_user_payload(userinfo)
            if login_email is None and isinstance(subject, str):
                login_email = _normalize_email(subject)
            first_login = _resolve_first_login(db, login_email)
        finally:
            db.close()
    except requests.HTTPError as http_error:
        detail_payload: Dict[str, str] = {
            "error": "Provider request failed",
            "details": str(http_error),
        }
        if http_error.response is not None:
            try:
                detail_payload["provider_response"] = http_error.response.json()
            except ValueError:
                detail_payload["provider_response"] = http_error.response.text
        oauth_logger.error(
            "Provider HTTP error", extra={"provider": provider, **detail_payload}
        )
        return JSONResponse(status_code=502, content=detail_payload)
    except Exception as exc:  # pragma: no cover
        oauth_logger.exception("OAuth flow failed", extra={"provider": provider})
        return JSONResponse(
            status_code=500, content={"error": "OAuth flow failed", "details": str(exc)}
        )

    request.session["user"] = userinfo
    request.session["tokens"] = {
        k: v for k, v in tokens.items() if k != "access_token" and not k.startswith("_")
    }
    oauth_logger.info(
        "OAuth success",
        extra={"provider": provider, "user_keys": list(userinfo.keys())},
    )
    redirect_target = request.session.pop(REDIRECT_SESSION_KEY, None)
    redirect_url = _resolve_redirect_url(request, redirect_target)
    resp = RedirectResponse(redirect_url, status_code=303)
    set_access_cookie(resp, access_token)
    set_refresh_cookie(resp, refresh_token)
    request.session["first_login"] = first_login
    return resp


@auth_router.get("/{provider}/callback", name="oauth_callback")
async def oauth_callback_get(provider: str, request: Request):
    return await _handle_oauth_callback(provider, request)


@auth_router.post("/{provider}/callback", name="oauth_callback_post")
async def oauth_callback_post(provider: str, request: Request):
    return await _handle_oauth_callback(provider, request)



@auth_router.post("/refresh")
async def refresh_token(request: Request):
    # 從 Cookie 取 refresh token
    rt = request.cookies.get(COOKIE_REFRESH_NAME)
    if not rt:
        raise HTTPException(status_code=401, detail={"error": "missing_refresh"})
    db = SessionLocal()
    try:
        # 可選：若你維持 session 中有 user/email，可做 subject_hint 強化
        subject_hint = None
        sess_user = request.session.get("user")
        if isinstance(sess_user, dict):
            subject_hint = sess_user.get("email") or sess_user.get("sub") or sess_user.get("id")
        at, new_rt = verify_and_rotate_refresh(db, rt, subject_hint=subject_hint)
    finally:
        db.close()
    resp = JSONResponse({"ok": True, "authenticated": True, "app_token": at})
    set_access_cookie(resp, at)
    set_refresh_cookie(resp, new_rt)
    return resp


@auth_router.post("/logout")
async def logout(request: Request):
    # 撤銷 refresh token
    rt = request.cookies.get(COOKIE_REFRESH_NAME)
    db = SessionLocal()
    try:
        revoke_refresh_by_raw(db, rt)
    finally:
        db.close()

    request.session.clear()
    resp = JSONResponse({"ok": True})
    clear_auth_cookies(resp)
    return resp


# -------------------- OTP endpoints --------------------


def env_flag(key: str) -> Optional[bool]:
    """Parse boolean-ish environment variable; returns None if unset."""
    value = os.getenv(key)
    if value is None:
        return None
    return value.strip().lower() in {"1", "true", "t", "yes", "y", "on"}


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
OTP_REQUEST_COOLDOWN_SECONDS = int(os.getenv("OTP_REQUEST_COOLDOWN_SECONDS", "60"))
OTP_MAX_ATTEMPTS = int(os.getenv("OTP_MAX_ATTEMPTS", "5"))
OTP_PEPPER = os.getenv("OTP_PEPPER", "dev-pepper").encode("utf-8")

redis = Redis(host="localhost", port=6379, db=0, decode_responses=True)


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
    to_email: str, subject: str, text: str, html: Optional[str] = None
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


class OTPRequestBody(BaseModel):
    email: EmailStr


class OTPVerifyBody(BaseModel):
    email: EmailStr
    code: str


@auth_router.post("/otp/request")
async def request_otp(body: OTPRequestBody):
    email = body.email.strip().lower()
    h = email_key(email)

    if redis.exists(throttle_key(h)):
        return {"ok": True}  # 模糊回應

    dk = daily_key(h)
    count = int(redis.get(dk) or 0)
    if count >= OTP_DAILY_LIMIT:
        return {"ok": True}  # 模糊回應

    code = gen_otp(OTP_LENGTH)
    digest = otp_digest(email, code)

    redis.setex(otp_key(h), OTP_TTL_SECONDS, digest)
    redis.setex(attempts_key(h), OTP_TTL_SECONDS, 0)
    redis.setex(throttle_key(h), OTP_REQUEST_COOLDOWN_SECONDS, 1)

    if not redis.exists(dk):
        redis.setex(dk, 24 * 3600, 1)
    else:
        redis.incr(dk)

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
        otp_logger.info("otp_sent", email=email)
    except Exception:  # pragma: no cover - best effort logging
        otp_logger.warning("otp_send_issue", email=email)

    return {"ok": True}


@auth_router.post("/otp/verify")
async def verify_otp(body: OTPVerifyBody, request: Request):
    email = body.email.strip().lower()
    code = body.code.strip()
    h = email_key(email)

    hashed = redis.get(otp_key(h))
    if not hashed:
        return {"ok": False}

    ak = attempts_key(h)
    attempts = int(redis.get(ak) or 0)
    if attempts >= OTP_MAX_ATTEMPTS:
        return {"ok": False}

    ok = consteq(otp_digest(email, code), hashed)

    redis.incr(ak)

    if not ok:
        return {"ok": False}

    redis.delete(otp_key(h))
    redis.delete(ak)

    # Route A：發 access/refresh token 並設 HttpOnly Cookie
    db = SessionLocal()
    first_login = False
    try:
        access_token, refresh_token = mint_token_pair(db, email)
        first_login = _resolve_first_login(db, email)
    finally:
        db.close()

    otp_logger.info("otp_verified", email=email)
    resp = JSONResponse(
        {
            "ok": True,
            "authenticated": True,
            "app_token": access_token,
            "first_login": first_login,
        }
    )
    set_access_cookie(resp, access_token)
    set_refresh_cookie(resp, refresh_token)
    request.session["user"] = {"email": email}
    request.session["provider"] = request.session.get("provider") or "otp"
    request.session["first_login"] = first_login
    return resp



# -------------------- Protected endpoint helper --------------------
from fastapi import Depends, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

bearer = HTTPBearer(auto_error=False)

def get_current_subject(request: Request, cred: Optional[HTTPAuthorizationCredentials] = Depends(bearer)) -> str:
    # When called as a dependency FastAPI resolves `cred` to HTTPAuthorizationCredentials.
    # When invoked manually (e.g. helper call inside api.py) the default value is the raw
    # `Depends` instance, so guard attribute access to avoid crashes.
    token = getattr(cred, "credentials", None) if cred else None
    if not token:
        token = request.cookies.get(COOKIE_ACCESS_NAME)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"], issuer=JWT_ISSUER)
    except Exception:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    sub = payload.get("sub")
    if not sub:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    return str(sub)

__all__ = ["auth_router", "register_auth", "get_current_subject"]
