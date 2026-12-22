import re
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from astrbot.api import logger

from .constants import (
    REG_B23,
    REG_BV,
    REG_AV,
    REG_BILI_LIVE,
    REG_BILI_DYNAMIC,
    REG_BILI_SPACE,
    REG_BILI_BANGUMI,
)
from .model import BiliVideoInfo
from ..http_client import get_aiohttp_session
from .utils import (
    fetch_video_info,
    format_number,
    build_request_cookies,
    parse_page_number,
)


class UnsupportedBiliLinkError(Exception):
    pass


def extract_bili_video_id(url: str) -> str | None:
    path, _, query = url.split("#", 1)[0].partition("?")
    match = (
        REG_BV.search(path)
        or REG_AV.search(path)
        or REG_BV.search(query)
        or REG_AV.search(query)
    )
    return match.group() if match else None


def _extract_aid(raw: str) -> str | None:
    s = str(raw or "").strip().lower()
    if not s.startswith("av"):
        return None
    m = re.search(r"\d+", s)
    return m.group(0) if m else None


# av 号 → BV 号确定性转换（B站现行算法，兼容新旧 av 号，非网络请求）
_AV2BV_ALPHABET = "FcwAPNKTMug3GV5Lj7EJnHpWsx4tb8haYeviqBz6rkCy12mUSDQX9RdoZf"
_AV2BV_XOR = 23442827791579
_AV2BV_MAX_AID = 1 << 51
_AV2BV_ENCODE_MAP = (8, 7, 0, 5, 1, 3, 2, 4, 6)


def av2bv(av: str) -> str | None:
    """将 av 号（如 av116781352032938）转换为规范 BV 号；无法解析时返回 None。"""
    match = REG_AV.search(str(av or ""))
    if not match:
        return None
    try:
        aid = int(match.group(0)[2:])
    except (ValueError, IndexError):
        return None
    if aid > _AV2BV_MAX_AID:
        return None
    bvid = [""] * 9
    tmp = (_AV2BV_MAX_AID | aid) ^ _AV2BV_XOR
    for i in range(9):
        bvid[_AV2BV_ENCODE_MAP[i]] = _AV2BV_ALPHABET[tmp % 58]
        tmp //= 58
    return "BV1" + "".join(bvid)


async def parse_av(av_str: str, page: int = 1) -> BiliVideoInfo | None:
    """av 解析：优先本地算法转 BV；算法失败/失效时回退官方 aid API。"""
    bvid = av2bv(av_str)
    if bvid:
        info = await parse_video(bvid, page)
        if info:
            return info
    return await parse_video(av_str, page)


def _normalize_cover(url: str) -> str:
    url = str(url or "").strip()
    if not url:
        return ""
    return url if url.startswith("http") else f"https:{url}"


async def parse_video(bvid: str, page: int = 1) -> BiliVideoInfo | None:
    bvid = str(bvid or "").strip()
    page = max(page, 1)
    cookies = await build_request_cookies()
    if REG_AV.fullmatch(bvid):
        data = await fetch_video_info(aid=_extract_aid(bvid), cookies=cookies)
    else:
        data = await fetch_video_info(bvid=bvid, cookies=cookies)
    if data.get("code") != 0:
        logger.warning(
            f"Bilibili API 返回错误: code={data.get('code')}, message={data.get('message', '')}"
        )
        return None

    info = data["data"]
    bvid = info.get("bvid", bvid)
    stats = {
        "view": format_number(info["stat"]["view"]),
        "like": format_number(info["stat"]["like"]),
        "danmaku": format_number(info["stat"]["danmaku"]),
        "coin": format_number(info["stat"]["coin"]),
        "favorite": format_number(info["stat"]["favorite"]),
    }

    owner_name = (info.get("owner") or {}).get("name", "")

    # 分P：cid 与时长必须取 pages[] 对应项，view 接口顶层是首P cid、合集总时长
    pages = info.get("pages") or []
    if page > 1 and page > len(pages):
        raise UnsupportedBiliLinkError(f"该 Bilibili 视频没有第 {page} P")
    part = (pages[page - 1] or {}) if pages else {}
    cid = part.get("cid") or info["cid"]
    duration = part.get("duration") or info["duration"]
    cover = info["pic"]
    if page > 1:
        cover = _normalize_cover(part.get("first_frame")) or cover

    return BiliVideoInfo(
        aid=info["aid"],
        cid=cid,
        bvid=bvid,
        title=info["title"],
        cover=cover,
        duration=duration,
        stats=stats,
        owner_name=owner_name,
        page=page,
    )


async def resolve_bili_short_link(url: str) -> str | None:
    match = REG_B23.search(url)
    if not match:
        return None

    try:
        timeout = aiohttp.ClientTimeout(total=8)
        session = get_aiohttp_session()
        short_url = f"https://{match.group('short')}"
        async with session.head(
            short_url, allow_redirects=True, timeout=timeout
        ) as response:
            real_url = str(response.url)
        if REG_B23.search(real_url):
            async with session.get(
                short_url, allow_redirects=True, timeout=timeout
            ) as response:
                real_url = str(response.url)
    except (aiohttp.ClientError, TimeoutError) as e:
        logger.warning(f"B23 短链解析网络错误: {e}")
        return None

    if REG_B23.search(real_url):
        return None
    page = parse_page_number(url)
    if page is None:
        return real_url

    parts = urlsplit(real_url)
    query = f"p={page}&{parts.query}" if parts.query else f"p={page}"
    return urlunsplit(parts._replace(query=query))


async def parse_b23(short_url: str) -> BiliVideoInfo | None:
    real_url = await resolve_bili_short_link(short_url)
    if not real_url:
        return None

    for pattern, label in (
        (REG_BILI_LIVE, "直播间"),
        (REG_BILI_DYNAMIC, "动态"),
        (REG_BILI_SPACE, "个人空间"),
        (REG_BILI_BANGUMI, "番剧/影视"),
    ):
        if pattern.search(real_url):
            raise UnsupportedBiliLinkError(f"该链接为 Bilibili {label}，当前不支持解析下载")

    video_id = extract_bili_video_id(real_url)
    if not video_id:
        return None
    page = parse_page_number(real_url) or 1
    parser = parse_av if REG_AV.fullmatch(video_id) else parse_video
    return await parser(video_id, page)
