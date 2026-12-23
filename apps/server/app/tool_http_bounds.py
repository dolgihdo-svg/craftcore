"""Domain-neutral bounds helpers for already opened outbound responses.

This module must never acquire tool-specific behavior, credential handling,
URL construction, authentication, readiness state machines, tool dispatch,
or domain response interpretation.
"""

import json
from http.client import HTTPResponse
from urllib.request import HTTPRedirectHandler


class BoundedResponseTooLargeError(RuntimeError):
    """Signal that a response exceeded its configured byte limit."""


class NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def decode_bounded_response(response: HTTPResponse, response_limit: int) -> tuple[int, object]:
    body = response.read(response_limit + 1)
    if len(body) > response_limit:
        raise BoundedResponseTooLargeError("Response exceeded the configured limit.")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    return response.status, payload


def bounded_scalar(value: object, limit: int = 2_000) -> object:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return str(value)[:limit]


def bounded_json(payload: object, limit: int) -> tuple[str, bool]:
    value = _serialize_json(payload)
    if len(value) <= limit:
        return value, False

    maximum = max((len(item) for item in _iter_strings(payload)), default=0)
    low = 0
    high = maximum
    bounded = _serialize_json(_truncate_strings(payload, 0))
    while low <= high:
        candidate_limit = (low + high) // 2
        candidate = _serialize_json(_truncate_strings(payload, candidate_limit))
        if len(candidate) <= limit:
            bounded = candidate
            low = candidate_limit + 1
        else:
            high = candidate_limit - 1
    return bounded, True


def _serialize_json(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _iter_strings(value: object):  # type: ignore[no-untyped-def]
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_strings(item)


def _truncate_strings(value: object, limit: int) -> object:
    if isinstance(value, str):
        return value[:limit]
    if isinstance(value, dict):
        return {key: _truncate_strings(item, limit) for key, item in value.items()}
    if isinstance(value, list):
        return [_truncate_strings(item, limit) for item in value]
    return value
