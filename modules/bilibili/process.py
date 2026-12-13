import asyncio
import os
import re

from astrbot.api import logger

from .constants import REG_B23, REG_AV
from .parser import (
    extract_bili_video_id,
    parse_av,
    parse_b23,
    parse_video,
    UnsupportedBiliLinkError,
)
from .utils import parse_page_number
from .download import (
    download_video_with_login,
    download_video_no_login,
)
from ..download_io import DownloadLimitExceeded, SizePrecheckExceeded

_SIZE_EXCEPTIONS = (asyncio.CancelledError, SizePrecheckExceeded, DownloadLimitExceeded)


def _safe_filename(text: str, max_len: int = 40) -> str:
    text = text.strip()
    text = re.sub(r'[\\/:*?"<>|]', "", text)
    text = re.sub(r"\s+", "_", text)
    text = text[:max_len] if len(text) > max_len else text
    return text.strip("_")


def _make_base_name(author: str, title: str, unique_id: str) -> str:
    parts = [
        p
        for p in [_safe_filename(author, 20), _safe_filename(title, 30), unique_id]
        if p
    ]
    return "_".join(parts)


async def process_bili_video(
    url: str,
    download_flag: bool = True,
    quality: int = 80,
    use_login: bool = True,
    event=None,
    download_dir: str | None = None,
    max_size_mb: float | None = None,
) -> dict:
    logger.debug(f"开始处理 B站 链接: {url}")

    page = parse_page_number(url) or 1
    video_info = None
    try:
        if REG_B23.search(url):
            video_info = await parse_b23(url)
        elif video_id := extract_bili_video_id(url):
            parser = parse_av if REG_AV.fullmatch(video_id) else parse_video
            video_info = await parser(video_id, page)
        else:
            logger.warning("不支持的链接格式")
            return {"error": "不支持的链接格式"}
    except UnsupportedBiliLinkError as e:
        return {"error": str(e)}
    except Exception as e:
        logger.error(f"解析链接时发生错误: {e}")
        return {"error": f"解析链接时发生错误: {e}"}

    if not video_info:
        logger.warning("解析视频信息失败")
        return {"error": "解析视频信息失败"}

    bvid = video_info.bvid
    cid = video_info.cid
    stats = video_info.stats
    title = video_info.title
    owner_name = video_info.owner_name
    page = video_info.page

    if download_dir is None:
        download_dir = "data/plugins/astrbot_plugin_video_analysis/downloads/bilibili"

    base = (
        _make_base_name(owner_name, title, video_info.unique_id)
        if (title or owner_name)
        else video_info.unique_id
    )
    cached_file = os.path.join(download_dir, f"{base}.mp4")
    if os.path.exists(cached_file):
        logger.info(f"本地已存在视频文件：{cached_file}，跳过下载")
        return {
            "video_path": cached_file,
            "title": title,
            "cover": video_info.cover,
            "duration": video_info.duration,
            "stats": stats,
            "bvid": bvid,
            "cid": cid,
            "page": page,
            "view_count": stats["view"],
            "like_count": stats["like"],
            "danmaku_count": stats["danmaku"],
            "coin_count": stats["coin"],
            "favorite_count": stats["favorite"],
        }

    filename = None
    if download_flag:
        if use_login:
            logger.debug("调用 Bilibili API 进行下载 (需登录凭证)...")
            try:
                filename = await download_video_with_login(
                    bvid,
                    cid,
                    download_dir,
                    quality=quality,
                    title=title,
                    owner_name=owner_name,
                    max_size_mb=max_size_mb,
                    duration=video_info.duration,
                    page=page,
                )
            except _SIZE_EXCEPTIONS:
                # 取消 / 超限异常交给上层降档，不作普通失败处理
                raise
            except Exception as e:
                logger.warning(f"高清下载失败: {e}")
                logger.debug("尝试降级到 360p 无需登录模式...")
                try:
                    filename = await download_video_no_login(
                        bvid,
                        cid,
                        download_dir,
                        quality=16,
                        title=title,
                        owner_name=owner_name,
                        max_size_mb=max_size_mb,
                        duration=video_info.duration,
                        page=page,
                    )
                    logger.debug(f"360p 降级下载成功: {filename}")
                except _SIZE_EXCEPTIONS:
                    raise
                except Exception as fallback_e:
                    logger.error(f"360p 降级下载也失败: {fallback_e}")
                    return {"error": f"360p 降级下载也失败: {fallback_e}"}
        else:
            logger.debug("未启用登录，尝试下载 360p...")
            try:
                filename = await download_video_no_login(
                    bvid,
                    cid,
                    download_dir,
                    quality=16,
                    title=title,
                    owner_name=owner_name,
                    max_size_mb=max_size_mb,
                    duration=video_info.duration,
                    page=page,
                )
            except _SIZE_EXCEPTIONS:
                raise
            except Exception as e:
                logger.warning(f"360p 下载失败: {e}")
                return {"error": f"360p 下载失败: {e}"}

    if not filename and download_flag:
        logger.warning("下载失败，无法获取视频文件。")
        return {"error": "下载失败，无法获取视频文件 (未知错误)"}

    return {
        "title": video_info.title,
        "cover": video_info.cover,
        "duration": video_info.duration,
        "stats": stats,
        "video_path": filename,
        "view_count": stats["view"],
        "like_count": stats["like"],
        "danmaku_count": stats["danmaku"],
        "coin_count": stats["coin"],
        "favorite_count": stats["favorite"],
        "bvid": bvid,
        "cid": cid,
        "page": page,
    }
