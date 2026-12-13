import re
from dataclasses import dataclass, field
from typing import Optional, Any


@dataclass
class VideoInfo:
    url: str
    thumb_url: Optional[str] = None
    width: int = 0
    height: int = 0
    duration: float = 0
    bit_rate: list = field(default_factory=list)


@dataclass
class DouyinParseResult:
    success: bool
    title: str = ""
    author: str = ""
    aweme_id: str = ""
    media_type: str = ""  # video / image / multi_video
    duration: float = 0
    media_items: list = field(
        default_factory=list
    )  # [{"urls": [str,...], "type": "video"|"image"}] 保持原始顺序
    video_bit_rate: list = field(default_factory=list)  # bit_rate 数组，供降级下载使用
    cover_url: str = ""
    source: str = ""
    error: str = ""
    # 作品级不可用（已删除/仅作者可见）：换任何策略都是同一结论，不必继续尝试
    terminal: bool = False
    raw_data: Any = None  # 完整原始响应，供下载复用


@dataclass
class StrategyResult:
    success: bool
    parse_result: Optional[DouyinParseResult] = None
    error: str = ""
    failure_detail: dict = field(default_factory=dict)


_AUDIO_EXT_RE = re.compile(r"\.(mp3|m4a|aac|wav|flac|ogg)(\?|$)", re.I)


def _is_bytevc2(tier: dict) -> bool:
    """ByteVC2 为字节私有编码，标准客户端无法解码，需跳过。

    is_bytevc1 取值：0=H.264、1=HEVC、2=ByteVC2。
    """
    if not isinstance(tier, dict):
        return False
    if str(tier.get("is_bytevc2", "")).strip().lower() in {"1", "true"}:
        return True
    return str(tier.get("is_bytevc1", "")).strip().lower() == "2"


def _clean_video_url(url: str, *, normalize_playwm: bool = True) -> str | None:
    if not url or not isinstance(url, str):
        return None
    if not url.startswith("http"):
        return None
    if _AUDIO_EXT_RE.search(url):
        return None
    # 拒绝 video_id 本身是完整 URL 的情况（分享页/API 可能返回音乐 CDN 作为 video_id）
    if "video_id=" in url:
        after = url.split("video_id=", 1)[1]
        vid = after.split("&", 1)[0]
        if vid.startswith("http"):
            return None
    return url.replace("playwm", "play") if normalize_playwm else url


def _extract_urls_from_addr(
    play_addr: dict | None,
    *,
    include_uri_fallback: bool = True,
    normalize_playwm: bool = True,
) -> list[str]:
    """从 play_addr 提取所有候选 URL，含 url_list/urlList 两种 key + uri 兜底。"""
    if not isinstance(play_addr, dict):
        return []
    urls: list[str] = []
    for key in ("url_list", "urlList"):
        raw = play_addr.get(key)
        if isinstance(raw, list):
            for u in raw:
                cleaned = _clean_video_url(u, normalize_playwm=normalize_playwm)
                if cleaned and cleaned not in urls:
                    urls.append(cleaned)
    if not include_uri_fallback:
        return urls

    uri = play_addr.get("uri")
    if isinstance(uri, str) and uri and not uri.startswith(("http://", "https://")):
        for line in (0, 1, 2):
            fallback = (
                f"https://aweme.snssdk.com/aweme/v1/play/"
                f"?video_id={uri}&ratio=720p&line={line}"
            )
            if fallback not in urls:
                urls.append(fallback)
    return urls


def _extract_quality_urls(video: dict) -> list[str]:
    """按视频质量提取所有候选地址，跳过 ByteVC2。"""
    bit_rates = video.get("bit_rate") or []
    if not isinstance(bit_rates, list):
        bit_rates = []

    quality_candidates = [
        (item.get("play_addr"), item.get("bit_rate", 0))
        for item in bit_rates
        if isinstance(item, dict)
        and isinstance(item.get("play_addr"), dict)
        and not _is_bytevc2(item)
    ]
    quality_candidates.extend(
        (video.get(key), 0)
        for key in ("play_addr_265", "play_addr")
        if isinstance(video.get(key), dict)
    )

    sorted_candidates = sorted(
        quality_candidates,
        key=lambda candidate: (
            -(candidate[0].get("width", 0) * candidate[0].get("height", 0)),
            -candidate[0].get("data_size", 0),
            -candidate[1],
        ),
    )
    sorted_addrs = [addr for addr, _ in sorted_candidates]

    urls: list[str] = []
    for addr in sorted_addrs:
        for url in _extract_urls_from_addr(addr, include_uri_fallback=False):
            if url not in urls:
                urls.append(url)
    for addr in sorted_addrs:
        for url in _extract_urls_from_addr(addr):
            if url not in urls:
                urls.append(url)
    for url in _extract_urls_from_addr(
        video.get("download_addr"),
        include_uri_fallback=False,
        normalize_playwm=False,
    ):
        if url not in urls:
            urls.append(url)
    return urls


def _first_image_url(node) -> str | None:
    """从 str / url_list / 含 url_list 的对象中取一个可用图片地址。"""
    if isinstance(node, str):
        return node if node.startswith("http") else None
    if isinstance(node, list):
        for url in reversed(node):
            if isinstance(url, str) and url.startswith("http"):
                return url
        return None
    if isinstance(node, dict):
        for key in ("url_list", "urlList", "url"):
            got = _first_image_url(node.get(key))
            if got:
                return got
    return None


def _extract_image_url(item: dict) -> str | None:
    """图集条目的静态图：优先自身 url_list，缺失时退回 clip 封面。"""
    got = _first_image_url(item)
    if got:
        return got
    video = item.get("video")
    if isinstance(video, dict):
        for key in ("cover", "origin_cover", "dynamic_cover"):
            got = _first_image_url(video.get(key))
            if got:
                return got
    return None


def _flag_on(value) -> bool:
    """把 0/1、bool、"0"/"false" 这类字段统一成布尔。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    try:
        return int(value) != 0
    except (TypeError, ValueError):
        return str(value).strip().lower() in {"true", "yes"}


def parse_aweme_detail(
    aweme_detail: dict, aweme_id: str, source: str
) -> DouyinParseResult:
    if not aweme_detail:
        return DouyinParseResult(
            success=False, error="aweme_detail 为空", source=source
        )

    status = aweme_detail.get("status")
    if isinstance(status, dict) and (
        _flag_on(status.get("is_delete")) or _flag_on(status.get("private_status"))
    ):
        return DouyinParseResult(
            success=False,
            error="作品已删除或仅作者可见",
            aweme_id=aweme_id,
            source=source,
            terminal=True,
        )

    media_type = "unknown"
    media_items: list[dict] = []

    if aweme_detail.get("images") and len(aweme_detail["images"]) > 0:
        media_type = "image"
        has_video_segment = False
        for item in aweme_detail["images"]:
            if not isinstance(item, dict):
                continue
            video = item.get("video")
            play_addr = video.get("play_addr") if isinstance(video, dict) else None
            still = _extract_image_url(item)
            urls = _extract_urls_from_addr(play_addr, include_uri_fallback=not still)
            if urls and still:
                urls = _extract_urls_from_addr(play_addr)
            if urls:
                has_video_segment = True
                media_items.append({"urls": urls, "type": "video"})
            elif still:
                media_items.append({"urls": [still], "type": "image"})
        if has_video_segment:
            media_type = "multi_video"
    elif aweme_detail.get("image_post_info"):
        media_type = "image"
        for image in aweme_detail["image_post_info"].get("images", []):
            display_image = image.get("display_image", {})
            for key in ("url_list", "urlList"):
                raw = display_image.get(key)
                if isinstance(raw, list) and raw:
                    img_url = raw[-1]
                    if isinstance(img_url, str) and img_url.startswith("http"):
                        media_items.append({"urls": [img_url], "type": "image"})
                    break
    elif aweme_detail.get("video"):
        media_type = "video"
        video = aweme_detail["video"]
        # bit_rate 与顶层播放地址统一按实际质量排序，ByteVC2 仅作为末级回退。
        merged = _extract_quality_urls(video)
        if not merged:
            urls_265 = _extract_urls_from_addr(video.get("play_addr_265"))
            urls = _extract_urls_from_addr(video.get("play_addr"))
            merged = (urls_265 or []) + (urls or [])
        if merged:
            media_items.append({"urls": merged, "type": "video"})

    duration = 0
    video_bit_rate: list = []
    video_data = aweme_detail.get("video", {})
    if video_data:
        duration_ms = video_data.get("duration", 0) or 0
        duration = duration_ms / 1000 if duration_ms else 0
        rates = video_data.get("bit_rate")
        if isinstance(rates, list):
            video_bit_rate = [rate for rate in rates if isinstance(rate, dict)]

    desc = aweme_detail.get("desc", "")
    author = aweme_detail.get("author", {}).get("nickname", "N/A")

    return DouyinParseResult(
        success=True,
        title=desc or "抖音作品",
        author=author,
        aweme_id=aweme_id,
        media_type=media_type,
        duration=duration,
        media_items=media_items,
        video_bit_rate=video_bit_rate,
        source=source,
        raw_data=aweme_detail,
    )
