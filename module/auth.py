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
from typing import Callable, Dict, Optional, Tuple
from urllib.parse import urlencode, urljoin

import aiosmtplib
import jwt
import requests
import structlog
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from jwt import PyJWKClient
from jwt.exceptions import ImmatureSignatureError
from pydantic import BaseModel, EmailStr
from redis import Redis
from starlette.middleware.sessions import SessionMiddleware

try:
    from dotenv import load_dotenv  # type: ignore
except ImportError:  # pragma: no cover - optional dependency
    load_dotenv = None

if load_dotenv:
    load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
oauth_logger = logging.getLogger("oauth-app")
otp_logger = structlog.get_logger("auth-otp")

APPLE_AUTH_URL = "https://appleid.apple.com/auth/authorize"
APPLE_TOKEN_URL = "https://appleid.apple.com/auth/token"
APPLE_KEYS_URL = "https://appleid.apple.com/auth/keys"
APPLE_IDENTITY_ISSUER = "https://appleid.apple.com"
DEFAULT_ID_TOKEN_LEEWAY_SECONDS = 300  # Apple 時鐘常有秒級誤差

_jwk_client: PyJWKClient = PyJWKClient(APPLE_KEYS_URL)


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


class OAuthRegistry:
    def __init__(self) -> None:
        self._providers: Dict[str, OAuthProvider] = {}

    def register(self, provider: OAuthProvider) -> None:
        self._providers[provider.name] = provider

    def get(self, name: str) -> Optional[OAuthProvider]:
        return self._providers.get(name)

    def configured_providers(self) -> Dict[str, bool]:
        return {name: provider.is_configured() for name, provider in self._providers.items()}


registry = OAuthRegistry()

facebook_id_env = "FACEBOOK_CLIENT_ID" if os.environ.get("FACEBOOK_CLIENT_ID") else "FACEBOOK_APP_ID"
facebook_secret_env = (
    "FACEBOOK_CLIENT_SECRET" if os.environ.get("FACEBOOK_CLIENT_SECRET") else "FACEBOOK_APP_SECRET"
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


def register_auth(app: FastAPI) -> None:
    """Attach session middleware (if missing) and include auth routes."""
    has_session_middleware = any(m.cls is SessionMiddleware for m in app.user_middleware)
    if not has_session_middleware:
        app.add_middleware(SessionMiddleware, secret_key=session_secret, **session_settings)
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
        return {"authenticated": False}
    return {
        "authenticated": True,
        "provider": request.session.get("provider"),
        "profile": user,
    }


@auth_router.get("/{provider}/login")
async def start_login(provider: str, request: Request):
    provider_cfg = registry.get(provider)
    if provider_cfg is None:
        raise HTTPException(status_code=404, detail={"error": f"Unsupported provider '{provider}'"})
    if not provider_cfg.is_configured():
        return JSONResponse(
            status_code=500,
            content={
                "error": f"Provider '{provider}' is not configured",
                "missing_env": provider_cfg.missing_env(),
            },
        )

    state = secrets.token_urlsafe(16)
    request.session["oauth_state"] = state
    request.session["provider"] = provider
    redirect_uri = build_external_url(request, "oauth_callback", provider=provider)
    authorize_url = provider_cfg.build_authorize_url(state, redirect_uri)
    oauth_logger.info(
        "Starting OAuth login", extra={"provider": provider, "redirect_uri": redirect_uri}
    )
    return RedirectResponse(authorize_url)


@auth_router.api_route("/{provider}/callback", methods=["GET", "POST"])
async def oauth_callback(provider: str, request: Request):
    provider_cfg = registry.get(provider)
    if provider_cfg is None:
        raise HTTPException(status_code=404, detail={"error": f"Unsupported provider '{provider}'"})

    if request.method == "POST":
        params = await request.form()
    else:
        params = request.query_params

    expected_state = request.session.get("oauth_state")
    state = params.get("state")
    if not expected_state or state != expected_state:
        raise HTTPException(status_code=400, detail={"error": "Invalid state parameter"})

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
        raise HTTPException(status_code=400, detail={"error": "Missing authorization code"})

    raw_user_payload: Optional[str] = None
    if provider == AppleProviderConfig.name:
        raw_user_payload = params.get("user")

    redirect_uri = build_external_url(request, "oauth_callback", provider=provider)
    oauth_logger.info("Handling OAuth callback", extra={"provider": provider, "has_code": True})
    try:
        tokens = provider_cfg.exchange_code_for_tokens(code, redirect_uri)
        if raw_user_payload:
            tokens["_apple_raw_user"] = raw_user_payload
        userinfo = provider_cfg.fetch_userinfo(tokens)
    except requests.HTTPError as http_error:
        detail_payload: Dict[str, str] = {"error": "Provider request failed", "details": str(http_error)}
        if http_error.response is not None:
            try:
                detail_payload["provider_response"] = http_error.response.json()
            except ValueError:
                detail_payload["provider_response"] = http_error.response.text
        oauth_logger.error("Provider HTTP error", extra={"provider": provider, **detail_payload})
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
    oauth_logger.info("OAuth success", extra={"provider": provider, "user_keys": list(userinfo.keys())})
    return JSONResponse(
        {
            "provider": provider,
            "profile": userinfo,
            "tokens": request.session.get("tokens"),
        }
    )


@auth_router.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return {"ok": True}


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


async def send_email(to_email: str, subject: str, text: str, html: Optional[str] = None) -> None:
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
async def verify_otp(body: OTPVerifyBody):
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

    token = sign_jwt(email)
    otp_logger.info("otp_verified", email=email)
    return {"ok": True, "token": token}


__all__ = ["auth_router", "register_auth"]
