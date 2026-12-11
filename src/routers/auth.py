import asyncio

from fastapi import APIRouter, Depends, HTTPException, Response
from starlette import status

from src.models import AuthUser, LoginRequest, SignupRequest
from src.services.auth import (
    SESSION_COOKIE_NAME,
    SESSION_TTL,
    create_session_token,
    get_current_user,
    hash_password,
    is_secure_cookie_env,
    verify_password,
)
from src.services.users import (
    EmailAlreadyRegistered,
    UsernameAlreadyRegistered,
    create_user,
    get_user_by_username,
)

router = APIRouter(prefix="/auth")


def _set_session_cookie(
    response: Response, user_id: int, email: str, username: str
) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=create_session_token(user_id, email, username),
        httponly=True,
        # None is required for the native mobile app's cross-origin
        # (capacitor://localhost -> https://irltransit.com) cookie auth, but
        # browsers reject SameSite=None without Secure=True, so it must stay
        # conditional - a blanket "none" would silently break cookie auth in
        # local (non-HTTPS) dev. See main.py's csrf_guard() for the CSRF
        # protection this trades away SameSite=Lax's default protection for.
        samesite="none" if is_secure_cookie_env() else "lax",
        secure=is_secure_cookie_env(),
        # Derived from SESSION_TTL, not a separate literal - the JWT's own
        # exp claim already uses SESSION_TTL, so a mismatch here would let
        # the cookie outlive (or expire before) the token it carries.
        max_age=int(SESSION_TTL.total_seconds()),
    )


@router.post("/signup", status_code=status.HTTP_201_CREATED)
async def signup(body: SignupRequest, response: Response) -> AuthUser:
    # bcrypt hashing is CPU-bound (~100-300ms at this cost factor) - run it
    # off the event loop like the DB call below, or every other concurrent
    # request on this worker (including every open SSE connection's 30s
    # poll tick) stalls for that whole window.
    password_hash = await asyncio.to_thread(hash_password, body.password)
    try:
        user_id = await asyncio.to_thread(
            create_user, body.email, body.username, password_hash
        )
    except EmailAlreadyRegistered:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Email already registered"
        )
    except UsernameAlreadyRegistered:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Username already taken"
        )
    _set_session_cookie(response, user_id, body.email, body.username)
    return AuthUser(email=body.email, username=body.username)


@router.post("/login")
async def login(body: LoginRequest, response: Response) -> AuthUser:
    user = await asyncio.to_thread(get_user_by_username, body.username)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )
    # bcrypt is CPU-bound - see signup()'s identical reasoning above.
    password_ok = await asyncio.to_thread(
        verify_password, body.password, str(user["password_hash"])
    )
    if not password_ok:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )
    # The account's own stored casing, not body.username - lookup is
    # case-insensitive (see get_user_by_username), so echoing back
    # whatever case the client happened to type would show a different
    # username than the one on the account across two logins.
    stored_username = str(user["username"])
    _set_session_cookie(response, int(user["id"]), str(user["email"]), stored_username)
    return AuthUser(email=str(user["email"]), username=stored_username)


@router.post("/logout")
async def logout(response: Response) -> dict[str, bool]:
    # Must match _set_session_cookie's attributes, not just its name - a
    # browser silently ignores a Set-Cookie that tries to delete an
    # existing Secure cookie unless the deleting response is itself marked
    # Secure too (RFC 6265bis's "Leave Secure Cookies Alone"). Without
    # this, logout would appear to work (the client clears its own `user`
    # state) while the actual session cookie survived untouched in prod
    # until its 30-day expiry.
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        httponly=True,
        samesite="none" if is_secure_cookie_env() else "lax",
        secure=is_secure_cookie_env(),
    )
    return {"ok": True}


@router.get("/me")
async def me(user: AuthUser = Depends(get_current_user)) -> AuthUser:
    return user
