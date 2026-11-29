"""Account-authenticated routing to independent household applications."""
import base64
import binascii
import hashlib
import hmac
import json
import re
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from secrets import token_bytes

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse

ROUNDS = 600_000
USERNAME = r'^[a-zA-Z0-9_-]{1,64}$'
FAMILY_ID = r'^[a-z0-9_-]{1,64}$'
DUMMY_RECORD = '0' * 32 + ':' + '0' * 64


class Account(BaseModel):
    model_config = ConfigDict(extra='forbid')
    family: str = Field(pattern=FAMILY_ID)
    password_hash: str = Field(pattern=r'^[0-9a-f]{32}:[0-9a-f]{64}$')
    read_only: bool = False


def password_hash(password, salt=None):
    salt = token_bytes(16) if salt is None else salt
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, ROUNDS)
    return f'{salt.hex()}:{digest.hex()}'


def authenticate(header, accounts):
    scheme, _, encoded = header.partition(' ')
    if scheme.lower() != 'basic' or len(encoded) > 2048:
        return None
    try:
        user, separator, password = base64.b64decode(encoded, validate=True).decode().partition(':')
    except (binascii.Error, UnicodeError):
        return None
    if not separator:
        return None
    account = accounts.get(user)
    expected = account.password_hash if account else DUMMY_RECORD
    salt = bytes.fromhex(expected.split(':', 1)[0])
    matches = hmac.compare_digest(password_hash(password, salt), expected)
    return account if matches else None


def create_household_app(factory, account_file, data_directory, inspection_seconds=3600):
    import anyio
    from starlette.datastructures import Headers

    with open(account_file, encoding='utf-8-sig') as handle:
        accounts = {username: Account.model_validate(value) for username, value in json.load(handle).items()}
    if not accounts or any(not re.fullmatch(USERNAME, username) for username in accounts):
        raise ValueError('Provide at least one account and use ASCII letters, digits, _ or - for usernames')
    directory = Path(data_directory)
    directory.mkdir(parents=True, exist_ok=True)
    families = {
        family: factory(directory / f'family-{family}.db', inspection_seconds=inspection_seconds)
        for family in {account.family for account in accounts.values()}
    }

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            for family in families.values():
                await stack.enter_async_context(family.router.lifespan_context(family))
            yield

    control = FastAPI(lifespan=lifespan)

    async def dispatch(scope, receive, send):
        if scope['type'] != 'http':
            return await control(scope, receive, send)
        headers = Headers(scope=scope)
        account = await anyio.to_thread.run_sync(authenticate, headers.get('authorization', ''), accounts)
        if account is None:
            response = JSONResponse({'detail': 'Authentication required'}, status_code=401,
                                    headers={'WWW-Authenticate': 'Basic realm="HomeStock", charset="UTF-8"',
                                             'Cache-Control': 'no-store'})
            return await response(scope, receive, send)
        if scope['method'] not in ('GET', 'HEAD', 'OPTIONS'):
            origin = headers.get('origin')
            expected_origin = f"{scope['scheme']}://{headers.get('host', '')}"
            if headers.get('sec-fetch-site') == 'cross-site' or (origin and origin != expected_origin):
                response = JSONResponse({'detail': 'Cross-origin writes are disabled'}, status_code=403)
                return await response(scope, receive, send)
            if account.read_only:
                response = JSONResponse({'detail': 'This account has read-only access'}, status_code=403)
                return await response(scope, receive, send)

        async def private_send(message):
            if message['type'] == 'http.response.start':
                message['headers'] = [
                    (key, value) for key, value in message.get('headers', [])
                    if key.lower() != b'cache-control'
                ] + [(b'cache-control', b'no-store')]
            await send(message)

        await families[account.family](scope, receive, private_send)

    return dispatch


if __name__ == '__main__':
    from getpass import getpass

    entered = getpass('HomeStock password: ')
    confirmed = getpass('Confirm password: ')
    if len(entered) < 12 or entered != confirmed:
        raise SystemExit('Use a password of at least 12 characters and matching confirmation.')
    print(password_hash(entered))
