from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.security import OAuth2PasswordRequestForm

from app.api.deps import ContainerDep
from app.api.v1.schemas import TokenOut
from app.domain.errors import AuthenticationError, NotFoundError

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/token", summary="Exchange a username and password for an access token")
async def issue_token(
    request: Request, form: Annotated[OAuth2PasswordRequestForm, Depends()], container: ContainerDep
) -> TokenOut:
    if not container.tokens.issues_tokens:
        raise NotFoundError("Tokens are issued by the external identity provider.")
    limit = container.settings.login_limit_per_minute
    client = request.client.host if request.client else "unknown"
    username = form.username[:64]
    await container.limiter.check("login_ip", client, limit * 5)
    await container.limiter.check("login_user", container.pseudonymize("login", username), limit)

    async with container.uow() as uow:
        user = await uow.users.get(username)
    # The database connection is already back in the pool while the slow password hash is computed.
    valid = await container.passwords.verify(user.password_hash if user else None, form.password)
    success = user is not None and user.is_active and valid
    async with container.uow() as uow:
        await uow.audit.add(username, "login.succeeded" if success else "login.failed", "user", username)
        await uow.commit()
    if user is None or not success:
        raise AuthenticationError("The username or password is incorrect.")
    token, expires_in = container.tokens.issue(user.username, user.roles)
    return TokenOut(access_token=token, expires_in=expires_in)
