"""进程内复用的 HTTP 客户端，避免每次请求重建 TCP/TLS 连接。

共享客户端不设默认 headers，超时/重定向/headers/cookies 均由调用方按请求传入；
aiohttp 池不带 cookie jar，保持与原先一次性 session 相同的无状态语义。
"""

from __future__ import annotations

import asyncio

import aiohttp
import httpx

_API_TIMEOUT = httpx.Timeout(15.0)

_api_client: httpx.AsyncClient | None = None
_api_loop: asyncio.AbstractEventLoop | None = None
_aiohttp_session: aiohttp.ClientSession | None = None
_aiohttp_loop: asyncio.AbstractEventLoop | None = None


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def get_api_client() -> httpx.AsyncClient:
    """共享 httpx 客户端：连接池 + 连接失败重试 2 次。"""
    global _api_client, _api_loop
    loop = _running_loop()
    if _api_client is None or _api_client.is_closed or _api_loop is not loop:
        _api_client = httpx.AsyncClient(
            timeout=_API_TIMEOUT,
            transport=httpx.AsyncHTTPTransport(retries=2),
        )
        _api_loop = loop
    return _api_client


def get_aiohttp_session() -> aiohttp.ClientSession:
    """共享 aiohttp 会话，供 B 站工具函数复用。"""
    global _aiohttp_session, _aiohttp_loop
    loop = _running_loop()
    if (
        _aiohttp_session is None
        or _aiohttp_session.closed
        or _aiohttp_loop is not loop
    ):
        _aiohttp_session = aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=15),
        )
        _aiohttp_loop = loop
    return _aiohttp_session


async def close_http_clients() -> None:
    """插件卸载时关闭共享客户端，失败不影响其它清理。"""
    global _api_client, _api_loop, _aiohttp_session, _aiohttp_loop
    client, _api_client, _api_loop = _api_client, None, None
    session, _aiohttp_session, _aiohttp_loop = _aiohttp_session, None, None
    if client is not None and not client.is_closed:
        try:
            await client.aclose()
        except Exception:
            pass
    if session is not None and not session.closed:
        try:
            await session.close()
        except Exception:
            pass
