"""Bind legacy row numbers to the identities seen by the editor, including copy targets."""
import json
from collections import Counter
from contextvars import ContextVar
from urllib.parse import unquote

from fastapi import HTTPException, Request

_refs = ContextVar('multi_account_refs', default=None)


def conflict():
    return HTTPException(status_code=409, detail='账号列表或配置已变更，请刷新后重试')


async def account_request(request: Request):
    index = request.path_params.get('account_index')
    if index is None:
        yield
        return
    raw = request.headers.get('X-OAS-Account-Refs')
    explicit = request.query_params.get('identifier')
    try:
        if raw is not None:
            values = json.loads(unquote(raw))
            if not isinstance(values, dict) or not all(isinstance(v, str) and v.strip() for v in values.values()):
                raise ValueError
            refs = {int(k): v.strip() for k, v in values.items()}
        elif explicit:  # Older, already identity-aware switch / quick-schedule calls.
            refs = {int(index): explicit.strip()}
        elif request.method == 'GET':
            refs = None
        else:
            raise conflict()
        if refs is not None and (int(index) not in refs or explicit and refs[int(index)] != explicit.strip()):
            raise conflict()
    except (ValueError, TypeError):
        raise conflict() from None
    token = _refs.set(refs)
    try:
        yield
    finally:
        _refs.reset(token)


def check_row(index, identifier):
    refs = _refs.get()
    if refs is not None and refs.get(index) != identifier.strip():
        raise conflict()


def validate_refs(section):
    refs = _refs.get()
    if not refs:
        return
    ids = Counter(a.public_account_identifier.strip() for a in section.account_list)
    if any(index <= 0 or ids[key] != 1 for index, key in refs.items()):
        raise conflict()


def resolve_row(section, index):
    refs = _refs.get()
    if refs is not None:
        key = refs.get(index)
        rows = [a for a in section.account_list if a.public_account_identifier.strip() == key]
        if len(rows) != 1:
            raise conflict()
        return rows[0]
    # Internal callers and old read-only clients can still use a current display index.
    rows = [a for a in section.account_list if a.public_account_identifier.strip()]
    if not 1 <= index <= len(rows):
        raise HTTPException(status_code=404, detail='运行账号不存在')
    return rows[index - 1]
