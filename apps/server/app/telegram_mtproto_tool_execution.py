"""Telegram MTProto Tool Execution Phase 1 (docs/decisions/
telegram-mtproto-tool-execution-phase1-adr.md SS5.4/SS15): mirrors the role
telegram_bot_tool_execution.py already has for telegram_bot -- the thin
module main.py's endpoints call into, which itself talks only to the
connection boundary (telegram_mtproto_connection.py), never to
os.getenv(TELEGRAM_MTPROTO_*) or any session path directly.

No Tool Invocation Action is registered for any of these functions (ADR
SS4/SS5.1) -- they are reachable only from the bounded backend/API surface
main.py wires up, never from an agent, Chat Run, or MCP Tool.
"""

from .models import TelegramMtprotoStatusResult
from .telegram_mtproto_connection import telegram_mtproto_connection


async def get_telegram_mtproto_status() -> TelegramMtprotoStatusResult:
    return await telegram_mtproto_connection.status()


async def start_telegram_mtproto_login(*, phone: str) -> TelegramMtprotoStatusResult:
    return await telegram_mtproto_connection.start_login(phone=phone)


async def submit_telegram_mtproto_code(*, code: str) -> TelegramMtprotoStatusResult:
    return await telegram_mtproto_connection.submit_code(code=code)


async def submit_telegram_mtproto_password(*, password: str) -> TelegramMtprotoStatusResult:
    return await telegram_mtproto_connection.submit_password(password=password)


async def cancel_telegram_mtproto_login() -> TelegramMtprotoStatusResult:
    return await telegram_mtproto_connection.cancel_login()
