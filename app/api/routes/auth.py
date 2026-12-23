from fastapi import APIRouter, Depends, Request, Response, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedUser, get_current_user
from app.core.database import get_db_session, get_redis_client
from app.schemas.auth import (
    LoginRequest,
    LogoutRequest,
    RefreshRequest,
    RegisterRequest,
    RegisterResponse,
    TokenPairResponse,
    UserResponse,
)
from app.schemas.iam import OrganizationResponse
from app.services.auth_service import (
    login_user,
    logout_session,
    refresh_session,
    register_user,
)

router = APIRouter(prefix="/api/v1/auth", tags=["Auth"])


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@router.post(
    "/register",
    response_model=RegisterResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new user and optional initial organization",
)
async def register(
    payload: RegisterRequest,
    request: Request,
    db: AsyncSession = Depends(get_db_session),
) -> RegisterResponse:
    user, organization = await register_user(
        db,
        email=payload.email,
        password=payload.password,
        full_name=payload.full_name,
        organization_name=payload.organization_name,
        ip_address=_client_ip(request),
    )
    return RegisterResponse(
        user=UserResponse.model_validate(user),
        organization=OrganizationResponse.model_validate(organization) if organization else None,
    )


@router.post(
    "/login",
    response_model=TokenPairResponse,
    summary="Authenticate with email and password",
)
async def login(
    payload: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db_session),
) -> TokenPairResponse:
    access_token, refresh_token, expires_in = await login_user(
        db,
        request.app.state.settings,
        email=payload.email,
        password=payload.password,
        ip_address=_client_ip(request),
    )
    return TokenPairResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=expires_in,
    )


@router.post(
    "/refresh",
    response_model=TokenPairResponse,
    summary="Rotate a refresh token and revoke the previous jti",
)
async def refresh(
    payload: RefreshRequest,
    request: Request,
    db: AsyncSession = Depends(get_db_session),
    redis_client: Redis = Depends(get_redis_client),
) -> TokenPairResponse:
    access_token, refresh_token, expires_in = await refresh_session(
        db,
        redis_client,
        request.app.state.settings,
        refresh_token=payload.refresh_token,
        ip_address=_client_ip(request),
    )
    return TokenPairResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=expires_in,
    )


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke current access token and optional refresh token",
)
async def logout(
    request: Request,
    payload: LogoutRequest | None = None,
    current: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    redis_client: Redis = Depends(get_redis_client),
) -> Response:
    await logout_session(
        db,
        redis_client,
        request.app.state.settings,
        user_id=current.user.id,
        access_jti=current.jti,
        access_expires_at=current.expires_at,
        refresh_token=payload.refresh_token if payload else None,
        ip_address=_client_ip(request),
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/me",
    response_model=UserResponse,
    summary="Return the authenticated user profile",
)
async def get_me(current: AuthenticatedUser = Depends(get_current_user)) -> UserResponse:
    return UserResponse.model_validate(current.user)
