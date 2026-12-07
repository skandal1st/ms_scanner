import secrets
import time
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from jose import jwt, JWTError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from pydantic import BaseModel
import redis.asyncio as aioredis

from app.db.session import get_db
from app.db.models import User, Integration, OAuthState
from app.api.deps import get_current_user
from app.core.security import (
    create_access_token, create_refresh_token,
    encrypt_token, decrypt_token, decode_token,
)
from app.core.config import settings
from app.services.ms_installations import PRIMARY_APP_ID, installation_query, signing_key, vendor_uid
from app.core.logging import logger
import httpx

LAUNCH_TOKEN_TTL_SECONDS = 60
LAUNCH_TOKEN_PREFIX = "ms_launch:"

router = APIRouter(prefix="/auth", tags=["auth"])


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class RefreshRequest(BaseModel):
    refresh_token: str


@router.post("/refresh", response_model=TokenResponse)
async def refresh(body: RefreshRequest, db: AsyncSession = Depends(get_db)):
    """Обновить пару токенов по refresh-токену.

    Нужен, чтобы кладовщика не выкидывало при истечении короткого access-токена
    (иначе пришлось бы заново открывать приложение из МойСклад каждый час).
    """
    invalid = HTTPException(status_code=401, detail="Недействительный refresh-токен")
    try:
        payload = decode_token(body.refresh_token)
    except JWTError:
        raise invalid
    if payload.get("type") != "refresh":
        raise invalid
    user_id = payload.get("sub")
    if not user_id:
        raise invalid

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        raise invalid

    return _issue_tokens(str(user_id))


@router.get("/moysklad/login")
async def moysklad_login(db: AsyncSession = Depends(get_db)):
    state = secrets.token_urlsafe(32)
    oauth_state = OAuthState(
        state=state,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
    )
    db.add(oauth_state)
    await db.commit()

    url = (
        f"{settings.MOYSKLAD_OAUTH_URL}"
        f"?client_id={settings.MOYSKLAD_CLIENT_ID}"
        f"&response_type=code"
        f"&redirect_uri={settings.MOYSKLAD_REDIRECT_URI}"
        f"&state={state}"
    )
    return RedirectResponse(url)


@router.get("/moysklad/callback")
async def moysklad_callback(code: str, state: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(OAuthState).where(
            OAuthState.state == state,
            OAuthState.expires_at > datetime.now(timezone.utc),
        )
    )
    oauth_state = result.scalar_one_or_none()
    if not oauth_state:
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            settings.MOYSKLAD_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": settings.MOYSKLAD_REDIRECT_URI,
                "client_id": settings.MOYSKLAD_CLIENT_ID,
                "client_secret": settings.MOYSKLAD_CLIENT_SECRET,
            },
        )
        if resp.status_code != 200:
            raise HTTPException(status_code=400, detail="Failed to get МойСклад token")
        token_data = resp.json()

    # Получаем info об аккаунте
    ms_token = token_data["access_token"]
    async with httpx.AsyncClient() as client:
        me_resp = await client.get(
            f"{settings.MOYSKLAD_API_BASE}/context/employee",
            headers={"Authorization": f"Bearer {ms_token}"},
        )

    # Находим или создаём пользователя по МС аккаунту
    account_id = None
    account_name = None
    if me_resp.status_code == 200:
        me = me_resp.json()
        account_id = me.get("accountId")
        account_name = me.get("name")

    if not account_id:
        raise HTTPException(401, "МойСклад не подтвердил аккаунт")
    result = await db.execute(installation_query(account_id, PRIMARY_APP_ID))
    integration = result.scalar_one_or_none()

    if integration:
        user_id = integration.user_id
        integration.moysklad_token = encrypt_token(ms_token)
    else:
        user = User(email=f"ms_{account_id}@moysklad.ru", password_hash="")
        db.add(user)
        await db.flush()
        user_id = user.id
        integration = Integration(
            user_id=user_id,
            moysklad_token=encrypt_token(ms_token),
            moysklad_account_id=account_id,
            moysklad_account_name=account_name,
        )
        db.add(integration)

    await db.delete(oauth_state)
    await db.commit()

    # JWT не отдаём в query-параметрах (утечка в историю браузера, Referer, логи).
    # Кладём пользователя под одноразовый launch_token и редиректим на /launch —
    # он обменяет код на JWT через POST /auth/launch (тот же безопасный путь, что
    # и в iframe-флоу).
    launch_token = await _issue_launch_token(str(user_id))
    base = settings.MOYSKLAD_REDIRECT_URI.replace("/auth/callback", "")
    return RedirectResponse(f"{base}/launch?t={launch_token}")


def _issue_tokens(user_id: str) -> TokenResponse:
    return TokenResponse(
        access_token=create_access_token({"sub": user_id}),
        refresh_token=create_refresh_token({"sub": user_id}),
    )


async def _issue_launch_token(user_id: str) -> str:
    """Одноразовый код (Redis, TTL 60с), который обменивается на JWT через
    POST /auth/launch. Используется и iframe-лаунчером, и OAuth-callback'ом —
    чтобы JWT никогда не светился в URL (история браузера, Referer, логи)."""
    launch_token = secrets.token_urlsafe(32)
    redis = aioredis.from_url(settings.REDIS_URL)
    try:
        await redis.set(
            f"{LAUNCH_TOKEN_PREFIX}{launch_token}",
            user_id,
            ex=LAUNCH_TOKEN_TTL_SECONDS,
        )
    finally:
        await redis.aclose()
    return launch_token


class MsLaunchRequest(BaseModel):
    contextKey: str
    appId: str = PRIMARY_APP_ID


class MsLaunchResponse(BaseModel):
    launch_token: str
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    employee_name: str | None = None
    account_name: str | None = None


class LaunchExchangeRequest(BaseModel):
    launch_token: str


def _build_vendor_jwt(app_id: str = PRIMARY_APP_ID) -> str:
    """JWT Разработчик→МойСклад: sub=appUid + iat + exp + jti, HS256(secretKey)."""
    now = int(time.time())
    payload = {
        "sub": vendor_uid(app_id),
        "iat": now,
        "exp": now + 60,
        "jti": secrets.token_urlsafe(24),
    }
    return jwt.encode(
        payload, signing_key(app_id), algorithm="HS256"
    )


@router.post("/ms-launch", response_model=MsLaunchResponse)
async def moysklad_launch(
    body: MsLaunchRequest, db: AsyncSession = Depends(get_db)
):
    """
    Лаунчер из iframe МойСклада. По contextKey проверяет, что пользователь имеет
    активированное решение, и выдаёт одноразовый launch_token (TTL 60s в Redis).
    Сам JWT не возвращаем — фронт-лаунчер откроет новую вкладку, та обменяет
    launch_token на JWT через /auth/launch. Это нужно, чтобы JWT не светился
    в URL новой вкладки (история, Referer, логи).
    """
    if not vendor_uid(body.appId) or not signing_key(body.appId):
        raise HTTPException(503, "Vendor API не настроен на сервере")

    vendor_jwt = _build_vendor_jwt(body.appId)
    url = f"{settings.MOYSKLAD_VENDOR_BASE}/context/{body.contextKey}"
    # httpx retries only connection errors and connection timeouts here.
    transport = httpx.AsyncHTTPTransport(retries=1)
    try:
        async with httpx.AsyncClient(timeout=15, transport=transport) as client:
            resp = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {vendor_jwt}",
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip",
                },
            )
    except httpx.TransportError as exc:
        logger.warning("ms_launch.context_unreachable", error_type=type(exc).__name__)
        raise HTTPException(503, "МойСклад временно недоступен. Повторите попытку.") from exc

    if resp.status_code == 429 or resp.status_code >= 500:
        logger.warning("ms_launch.context_unavailable", status=resp.status_code)
        raise HTTPException(503, "МойСклад временно недоступен. Повторите попытку.")

    if resp.status_code != 200:
        logger.warning(
            "ms_launch.context_failed",
            status=resp.status_code,
            body=resp.text[:300],
        )
        raise HTTPException(
            status_code=401, detail="Не удалось получить контекст из МойСклад"
        )

    ctx = resp.json()
    if ((ctx.get("appId") and ctx["appId"] != body.appId)
            or (ctx.get("appUid") and ctx["appUid"] != vendor_uid(body.appId))):
        raise HTTPException(403, "Контекст выдан для другой версии решения")
    account_id = ctx.get("accountId")
    if not account_id:
        meta = ctx.get("meta") or {}
        href = meta.get("href") or ""
        if "/employee/" in href:
            account_id = href.rsplit("/employee/", 1)[0].rsplit("/", 1)[-1]
    if not account_id:
        logger.warning("ms_launch.no_account_id", ctx_keys=list(ctx.keys()))
        raise HTTPException(401, "В контексте нет accountId")

    result = await db.execute(
        installation_query(account_id, body.appId)
    )
    integration = result.scalar_one_or_none()
    if integration is None:
        # Vendor API ещё не активировал решение на этом аккаунте
        logger.warning("ms_launch.no_integration", account_id=account_id)
        raise HTTPException(
            403,
            "Решение не активировано на вашем аккаунте. "
            "Установите приложение через каталог решений МойСклад.",
        )

    employee_name = ctx.get("name") or ctx.get("fullName")
    user_id = str(integration.user_id)
    launch_token = await _issue_launch_token(user_id)

    logger.info(
        "ms_launch.issued",
        account_id=account_id,
        user_id=user_id,
        employee=employee_name,
    )
    iframe_tokens = _issue_tokens(user_id)
    return MsLaunchResponse(
        launch_token=launch_token,
        access_token=iframe_tokens.access_token,
        refresh_token=iframe_tokens.refresh_token,
        employee_name=employee_name,
        account_name=integration.moysklad_account_name,
    )


@router.post("/launch", response_model=TokenResponse)
async def exchange_launch_token(body: LaunchExchangeRequest):
    """
    Обмен одноразового launch_token на JWT-пару. Вызывается новой вкладкой
    после window.open из iframe-лаунчера. Токен удаляется атомарно (GETDEL),
    повторный обмен невозможен.
    """
    redis = aioredis.from_url(settings.REDIS_URL)
    try:
        user_id = await redis.getdel(f"{LAUNCH_TOKEN_PREFIX}{body.launch_token}")
    finally:
        await redis.aclose()

    if not user_id:
        raise HTTPException(401, "Ссылка устарела или уже использована")

    if isinstance(user_id, bytes):
        user_id = user_id.decode()

    logger.info("launch.exchanged", user_id=user_id)
    return _issue_tokens(user_id)


class RelaunchResponse(BaseModel):
    launch_token: str


@router.post("/relaunch", response_model=RelaunchResponse)
async def relaunch(current_user: User = Depends(get_current_user)):
    """Выдать свежий одноразовый launch_token авторизованному пользователю iframe.

    Нужен, чтобы из лаунчера можно было открыть несколько разделов (отгрузка,
    приёмка) — каждый в своей вкладке. launch_token из /auth/ms-launch одноразовый
    (GETDEL при обмене), поэтому на каждую кнопку берём новый по JWT самого iframe.
    """
    launch_token = await _issue_launch_token(str(current_user.id))
    return RelaunchResponse(launch_token=launch_token)
