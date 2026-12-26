import asyncio
import hashlib
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from astrbot.api import logger

from .constants import (
    API_PAGE,
    API_PAGE_PC,
    API_TBS,
    HEADERS,
    PAGE_PC_SALT,
    REG_TIEBA,
    SIGN_SALT,
    TIEBA_UA,
    TIMEOUT,
)
from .model import TiebaMedia, TiebaParseResult, TiebaReply
from . import protobuf_helper  # safe, never raises

if protobuf_helper.PROTO_AVAILABLE:
    from aiotieba.api.get_posts.protobuf.PbPageReqIdl_pb2 import PbPageReqIdl
    from aiotieba.api.get_posts.protobuf.PbPageResIdl_pb2 import PbPageResIdl

_PROTO_READY = protobuf_helper.PROTO_AVAILABLE
_PB_API = "https://tiebac.baidu.com/c/f/pb/page?cmd=302001"
_PB_BOUNDARY = "-*endfield-"
_HOT_MAX_PAGES = 3  # 热度序最多取 3 页(90 楼)做样本，再往上收益急速衰减
_BAIDU_IMAGE_HASH = re.compile(r"/([a-z0-9]{32,})\.")


class TiebaError(Exception):
    def __init__(self, msg: str):
        self.msg = msg
        super().__init__(msg)


class TiebaParser:
    def __init__(self, max_replies: int = 20, sort: str = "time"):
        self.max_replies = max_replies
        self.sort = sort
        self._proxy: str | None = None

    @staticmethod
    def match(url: str) -> bool:
        return bool(re.search(REG_TIEBA, url))

    @staticmethod
    def get_kz(url: str) -> str:
        if m := re.search(r"/p/(\d+)", url):
            return m.group(1)
        raise TiebaError("无法从 URL 中提取帖子 ID")

    # ── helpers shared by both paths ──────────────────────────

    # 碎片类型，口径对齐 aiotieba api/get_posts/_classdef.py
    _TEXT_TYPES = frozenset({0, 9, 18, 27, 40})
    _EMOJI_TYPES = frozenset({2, 11})
    _IMAGE_TYPES = frozenset({3, 20})
    _AT_TYPE = 4
    _LINK_TYPE = 1

    @staticmethod
    def _frag(item, name: str) -> Any:
        if isinstance(item, dict):
            return item.get(name, "")
        return getattr(item, name, "")

    @staticmethod
    def _normalize_url(url: str | None) -> str:
        url = (url or "").strip()
        if url.startswith("http://"):
            url = "https://" + url[7:]
        return url

    @classmethod
    def _image_src(cls, item) -> str:
        src = (
            cls._frag(item, "origin_src")
            or cls._frag(item, "big_cdn_src")
            or cls._frag(item, "cdn_src")
            or cls._frag(item, "src")
        )
        return cls._normalize_url(src)

    @classmethod
    def _image_urls(cls, content_list) -> list[str]:
        urls: list[str] = []
        for item in content_list:
            if cls._frag(item, "type") not in cls._IMAGE_TYPES:
                continue
            src = cls._image_src(item)
            if src:
                urls.append(src)
        return urls

    @staticmethod
    def _dedupe_images(urls: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for url in urls:
            if not url:
                continue
            parsed = urlsplit(url)
            host = parsed.hostname or ""
            key = url
            if host.endswith((".baidu.com", ".bdstatic.com")):
                if match := _BAIDU_IMAGE_HASH.search(parsed.path):
                    key = match.group(1)
            if key not in seen:
                seen.add(key)
                out.append(url)
        return out

    @classmethod
    def _extract_content(cls, content_list) -> str:
        parts: list[str] = []
        for item in content_list:
            t = cls._frag(item, "type")
            if t in cls._TEXT_TYPES:
                parts.append(cls._frag(item, "text") or "")
            elif t in cls._EMOJI_TYPES:
                name = cls._frag(item, "c") or cls._frag(item, "text") or ""
                if name:
                    parts.append(f"\u3010{name}\u3011")
            elif t == cls._AT_TYPE:
                parts.append(cls._frag(item, "text") or "")
            elif t == cls._LINK_TYPE:
                parts.append(cls._frag(item, "link") or cls._frag(item, "text") or "")
        return "".join(parts)

    @staticmethod
    def _extract_author_name(info) -> str:
        if isinstance(info, dict):
            return info.get("name_show", "") or info.get("name", "")
        return info.name_show or info.name

    # ── protobuf path ─────────────────────────────────────────

    async def _fetch_page(self, kz: int, pn: int) -> Any:
        req = PbPageReqIdl()
        req.data.common._client_type = 2
        req.data.common._client_version = "12.64.1.1"
        req.data.kz = kz
        req.data.pn = pn
        req.data.rn = 30  # 服务端单页上限 30，传更大无效
        req.data.r = 0  # 楼内只有 0(时间正序) / 1(时间倒序) 生效，热度序服务端不支持
        req.data.lz = 0
        req.data.with_floor = 1
        req.data.floor_rn = 3

        body = req.SerializeToString()
        boundary = _PB_BOUNDARY
        part_body = (
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="data"; filename="file"\r\n'
                f"Content-Type: application/octet-stream\r\n\r\n"
            ).encode()
            + body
            + f"\r\n--{boundary}--\r\n".encode()
        )

        async with httpx.AsyncClient(proxy=self._proxy, timeout=TIMEOUT) as cli:
            resp = await cli.post(
                _PB_API,
                content=part_body,
                headers={
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "x_bd_data_type": "protobuf",
                    "User-Agent": TIEBA_UA,  # 避免 httpx 默认 UA 成为风控指纹
                },
            )
        res = PbPageResIdl()
        res.ParseFromString(resp.content)
        if res.error.errorno:
            msg = res.error.errmsg or "获取帖子内容失败"
            raise TiebaError(msg)
        return res.data

    async def _fetch_hot_pages(self, kz: int, first: Any) -> list[Any]:
        """热度序需要更大样本：并发补取后续页，单页失败只丢那一页"""
        if not first.page.has_more:
            return []
        last_page = min(first.page.total_page or _HOT_MAX_PAGES, _HOT_MAX_PAGES)
        tasks = [self._fetch_page(kz, pn) for pn in range(2, last_page + 1)]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        return [d for d in results if not isinstance(d, Exception)]

    @staticmethod
    def _merge_pages(data: Any, extras: list[Any]) -> None:
        seen = {p.id for p in data.post_list}
        for extra in extras:
            for post in extra.post_list:
                if post.id not in seen:
                    data.post_list.append(post)
                    seen.add(post.id)
            data.user_list.extend(extra.user_list)

    async def _fetch_protobuf(self, url: str) -> Any:
        kz = int(self.get_kz(url))
        data = await self._fetch_page(kz, 1)
        if self.sort == "hot":
            self._merge_pages(data, await self._fetch_hot_pages(kz, data))
        return data

    def _parse_protobuf(self, data) -> TiebaParseResult:
        user_map: dict[int, str] = {
            u.id: self._extract_author_name(u) for u in data.user_list if u.id
        }
        post_list = list(data.post_list)
        if not post_list:
            return TiebaParseResult(success=False, error="帖子列表为空")

        op_post = post_list[0]
        oti = data.thread.origin_thread_info
        title = data.thread.title or oti.title or ""
        op_author = user_map.get(op_post.author_id, "")
        forum_name = data.forum.name or ""
        # 首楼正文以 origin_thread_info 为准，正文里的 @ 与话题只在它里面
        op_content_list = oti.content or op_post.content
        # 贴吧自动加在首楼开头的 @楼主 碎片，丢弃
        if op_content_list and self._frag(op_content_list[0], "type") == self._AT_TYPE:
            op_content_list = list(op_content_list)[1:]
        content = self._extract_content(op_content_list)
        op_agree_num = (
            data.thread.agree.agree_num if data.thread.HasField("agree") else 0
        )

        op_image_urls = self._dedupe_images(
            self._image_urls(op_content_list)
            + self._image_urls(op_post.content)
            + [
                self._normalize_url(m.big_pic or m.small_pic or m.water_pic)
                for m in oti.media
            ]
        )
        media_items: list[TiebaMedia] = [TiebaMedia(url=u) for u in op_image_urls]
        image_urls: list[str] = list(op_image_urls)

        all_replies: list[TiebaReply] = []
        for post in post_list[1:]:
            if post.chat_content.bot_uk:  # 楼内 AI 机器人楼层
                continue
            floor = post.floor or 0
            r_content = self._extract_content(post.content)
            r_media: list[TiebaMedia] = [
                TiebaMedia(url=u) for u in self._image_urls(post.content)
            ]
            # 纯图楼层文本为空，不能因正文为空就整楼丢弃
            if not r_content.strip() and not r_media:
                continue
            if len(all_replies) >= self.max_replies and self.sort != "hot":
                break
            r_author = user_map.get(post.author_id, "")
            r_agree_num = post.agree.agree_num if post.HasField("agree") else 0
            all_replies.append(
                TiebaReply(
                    floor=floor,
                    author=r_author,
                    content=r_content,
                    agree_num=r_agree_num,
                    media_items=r_media,
                )
            )

        if self.sort == "hot":
            all_replies.sort(key=lambda r: r.agree_num, reverse=True)
        replies = all_replies[: self.max_replies]

        return TiebaParseResult(
            success=True,
            title=title,
            content=content,
            author=op_author,
            forum_name=forum_name,
            tieba_id=str(data.thread.id),
            media_type="video" if False else ("image" if image_urls else "text"),
            media_items=media_items,
            image_urls=image_urls,
            video_url="",
            cover_url="",
            create_time=op_post.time,
            replies=replies,
            agree_num=op_agree_num,
        )

    # ── JSON fallback path ────────────────────────────────────

    @staticmethod
    def gen_sign(params: dict[str, Any], salt: str = SIGN_SALT) -> str:
        items = sorted(params.items())
        base_str = "".join(f"{k}={v}" for k, v in items)
        return hashlib.md5((base_str + salt).encode("utf-8")).hexdigest()

    async def _fetch_tbs(self) -> str:
        async with httpx.AsyncClient(proxy=self._proxy, headers=HEADERS) as cli:
            resp = await cli.get(API_TBS)
            resp.raise_for_status()
            data = resp.json()
        if tbs := data.get("tbs"):
            return str(tbs)
        raise TiebaError("获取 tbs 失败")

    async def _fetch_json(self, url: str) -> dict[str, Any]:
        kz = self.get_kz(url)
        tbs = await self._fetch_tbs()

        page_data = {
            "kz": kz,
            "pn": "1",
            "lz": "0",
            "r": "2",
            "tbs": tbs,
            "rn": "30",
            "floor_rn": "3",
            "with_floor": "1",
            "st_type": "tb_frslist",
            "back": "0",
            "mark": "0",
            "scr_dip": "320",
            "scr_h": "1920",
            "scr_w": "1080",
        }
        page_data["sign"] = self.gen_sign(page_data, SIGN_SALT)

        pc_data = {
            "pn": "1",
            "lz": "0",
            "r": "2",
            "mark_type": "0",
            "back": "0",
            "fr": "personalize_page",
            "kz": kz,
            "session_request_times": "1",
            "tbs": tbs,
            "subapp_type": "pc",
            "_client_type": "20",
        }
        pc_data["sign"] = self.gen_sign(pc_data, PAGE_PC_SALT)

        async with httpx.AsyncClient(
            proxy=self._proxy, timeout=TIMEOUT, headers=HEADERS
        ) as cli:
            r1 = await cli.post(API_PAGE, data=page_data)
            r2 = await cli.post(API_PAGE_PC, data=pc_data)
            result_page: dict[str, Any] = r1.json()
            result_pc: dict[str, Any] = r2.json()

        if result_page.get("error_code"):
            msg = result_page.get("error_msg") or "获取帖子内容失败"
            raise TiebaError(msg)

        result_page["_user_list_pc"] = result_pc.get("user_list", [])
        oti = result_pc.get("thread", {}).get("origin_thread_info", {})
        result_page["_media_pc"] = oti.get("media", [])
        result_page["_fname_pc"] = oti.get("fname", "")
        if not result_page.get("forum", {}).get("name"):
            result_page["forum"] = {"name": result_page["_fname_pc"]}
        return result_page

    def _parse_json(self, raw: dict[str, Any]) -> TiebaParseResult:
        post_list = raw.get("post_list", [])
        if not post_list:
            return TiebaParseResult(success=False, error="帖子列表为空")

        op_post = post_list[0]
        title = op_post.get("title", "") or raw.get("thread", {}).get("title", "")

        user_map: dict[int, str] = {}
        for u in raw.get("_user_list_pc", []):
            uid = u.get("id")
            if uid:
                user_map[uid] = self._extract_author_name(u)

        op_author_info = op_post.get("author", {})
        op_author_id = op_author_info.get("id")
        author = user_map.get(op_author_id) or self._extract_author_name(op_author_info)
        forum_name = raw.get("forum", {}).get("name", "")
        content = self._extract_content(op_post.get("content", []))
        op_agree = raw.get("thread", {}).get("agree", {})
        op_agree_num = op_agree.get("agree_num", 0) if isinstance(op_agree, dict) else 0

        media_items: list[TiebaMedia] = []
        image_urls: list[str] = []
        for om in raw.get("_media_pc", []):
            url_big = self._normalize_url(om.get("big_pic"))
            url_small = self._normalize_url(om.get("small_pic"))
            url_water = self._normalize_url(om.get("water_pic"))
            url = url_big or url_small or url_water
            if url:
                thumb_url = url_small if url_big and url_small else url_water
                media_items.append(
                    TiebaMedia(
                        url=url,
                        thumb_url=(thumb_url or None) if thumb_url != url else None,
                        width=om.get("width", 0),
                        height=om.get("height", 0),
                    )
                )
                image_urls.append(url)
        # origin_thread_info.media 缺失时退回正文里带的图
        if not image_urls:
            image_urls = self._dedupe_images(
                self._image_urls(op_post.get("content", []))
            )
            media_items = [TiebaMedia(url=u) for u in image_urls]

        all_replies: list[TiebaReply] = []
        for p in post_list[1:]:
            floor = p.get("floor", 0)
            p_content = p.get("content", [])
            r_content = self._extract_content(p_content)
            r_media: list[TiebaMedia] = [
                TiebaMedia(url=u) for u in self._image_urls(p_content)
            ]
            if not r_content.strip() and not r_media:
                continue
            if len(all_replies) >= self.max_replies and self.sort != "hot":
                break
            r_author_id = p.get("author", {}).get("id")
            r_author = user_map.get(r_author_id) or self._extract_author_name(
                p.get("author", {})
            )
            r_agree = p.get("agree", {})
            r_agree_num = (
                r_agree.get("agree_num", 0) if isinstance(r_agree, dict) else 0
            )
            all_replies.append(
                TiebaReply(
                    floor=floor,
                    author=r_author,
                    content=r_content,
                    agree_num=r_agree_num,
                    media_items=r_media,
                )
            )

        if self.sort == "hot":
            all_replies.sort(key=lambda r: r.agree_num, reverse=True)
        replies = all_replies[: self.max_replies]

        return TiebaParseResult(
            success=True,
            title=title,
            content=content,
            author=author,
            forum_name=forum_name,
            tieba_id=str(raw.get("thread", {}).get("id", "")),
            media_type="video" if False else ("image" if image_urls else "text"),
            media_items=media_items,
            image_urls=image_urls,
            video_url="",
            cover_url="",
            create_time=op_post.get("time", 0),
            replies=replies,
            agree_num=op_agree_num,
        )

    # ── main ──────────────────────────────────────────────────

    async def parse(self, url: str) -> TiebaParseResult:
        if _PROTO_READY:
            try:
                data = await self._fetch_protobuf(url)
                return self._parse_protobuf(data)
            except TiebaError:
                logger.warning("贴吧 protobuf 解析失败，降级到 JSON")
            except Exception as e:
                logger.warning(f"贴吧 protobuf 异常，降级到 JSON: {e}")

        try:
            raw = await self._fetch_json(url)
            return self._parse_json(raw)
        except TiebaError as e:
            return TiebaParseResult(success=False, error=e.msg)
        except Exception as e:
            return TiebaParseResult(success=False, error=f"贴吧解析失败: {e}")
