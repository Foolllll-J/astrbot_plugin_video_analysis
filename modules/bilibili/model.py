def page_unique_id(bvid: str, page: int) -> str:
    return bvid if page <= 1 else f"{bvid}_p{page}"


class BiliVideoInfo:
    def __init__(
        self,
        aid: int,
        cid: int,
        bvid: str,
        title: str,
        cover: str,
        duration: int,
        stats: dict,
        owner_name: str = "",
        page: int = 1,
    ):
        self.aid = aid
        self.cid = cid
        self.bvid = bvid
        self.title = title
        self.cover = cover
        self.duration = duration
        self.stats = stats
        self.owner_name = owner_name
        self.page = page

    @property
    def unique_id(self) -> str:
        """文件名与缓存键用：分P 需与首P 区分，避免互相覆盖。"""
        return page_unique_id(self.bvid, self.page)

    def to_dict(self) -> dict:
        return {
            "aid": self.aid,
            "cid": self.cid,
            "bvid": self.bvid,
            "title": self.title,
            "cover": self.cover,
            "duration": self.duration,
            "stats": self.stats,
            "owner_name": self.owner_name,
            "page": self.page,
        }
