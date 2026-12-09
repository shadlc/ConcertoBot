"""微博模块"""

import base64
import html
import re
import traceback
from html.parser import HTMLParser
from urllib.parse import urlparse

import httpx

from src.base import Module
from src.utils import Utils


class _WeiboTextParser(HTMLParser):
    """把微博正文 HTML 转换为纯文本"""

    BLOCK_TAGS = {"br", "p", "div", "li", "blockquote"}

    def __init__(self):
        """初始化文本片段缓存"""
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_starttag(self, tag, attrs):
        """处理开始标签，保留换行和图片替代文本"""
        tag = tag.lower()
        if tag == "img":
            alt = dict(attrs).get("alt")
            if alt and alt.strip():
                self.parts.append(alt.strip())
            return
        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        """处理自闭合标签"""
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        """处理结束标签"""
        tag = tag.lower()
        if tag in self.BLOCK_TAGS and tag != "br":
            self.parts.append("\n")

    def handle_data(self, data):
        """收集正文文本"""
        self.parts.append(data)

    @property
    def text(self) -> str:
        """返回清理后的纯文本"""
        value = "".join(self.parts)
        value = re.sub(r"\n{3,}", "\n\n", value)
        lines = [re.sub(r"[ \t\f\v]+", " ", line).strip() for line in value.splitlines()]
        return "\n".join(line for line in lines if line).strip()


def _html_to_text(value: str) -> str:
    """解析微博正文 HTML"""
    if not value:
        return ""
    parser = _WeiboTextParser()
    parser.feed(value)
    parser.close()
    return parser.text


_RESERVED_SEGMENTS = (
    r"u|n|profile|follow|fans|album|info|status|video|show|search|message|comment|"
    r"repost|collection|praise|photo|music|movie|book|game|setting|login|signup|"
    r"groups|square|feed|tools|member|credit|level|medal|page|live|vip|pay|tag|hot|like|apps|app"
)


class Weibo(Module):
    """微博模块"""

    ID = "Weibo"
    NAME = "微博模块"
    HELP = {
        0: [
            "本模块用于解析微博正文、图片、视频和转发内容，回复链接、并@机器人即可获取内容",
        ],
        2: [
            "发送微博链接并@机器人 | 获取微博内容",
            "回复微博链接并@机器人 | 获取微博内容",
        ],
    }

    GLOBAL_CONFIG = {
        "user_agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) "
            "Version/16.6 Mobile/15E148 Safari/604.1"
        ),
        "api": "https://m.weibo.cn/statuses/show?id={bid}",
        "extend_api": "https://m.weibo.cn/statuses/extend?id={bid}",
        "cookie": "",
        "api_timeout": 15,
        "image_timeout": 20,
        "video_timeout": 60,
        "max_image_count": 30,
        "max_image_bytes": 10 * 1024 * 1024,
        "max_video_count": 3,
        "max_video_bytes": 100 * 1024 * 1024,
        "download_video": True,
        "max_nested_posts": 1,
        "expand_long_text": True,
    }
    POST_PATTERN = (
        r"(?i)https?://(?:"
        r"(?:www\.)?weibo\.com/status/[A-Za-z0-9]{5,32}"
        r"|(?:www\.)?weibo\.com/\d{5,20}/"
        r"(?!(?:" + _RESERVED_SEGMENTS + r")(?:[/?#]|$))"
        r"[A-Za-z0-9]{5,32}"
        r"|m\.weibo\.cn/(?:detail|status)/[A-Za-z0-9]{5,32}"
        r")"
    )
    VIDEO_KEYS = (
        "mp4_720p_mp4",
        "mp4_hd_url",
        "stream_url_hd",
        "stream_url",
        "mp4_sd_url",
        "mp4_ld_mp4",
    )
    GIF_TYPES = {"gif", "gifvideos"}

    @Utils.listener(
        lambda self: self.at_or_private()
        and self.au(2)
        and (self.is_reply() or self.match(self.POST_PATTERN))
    )
    def weibo_download(self):
        """解析并发送微博正文和媒体"""
        url = self._get_weibo_url()
        if not url:
            return
        self.handled = True
        try:
            if not self.is_private():
                Utils.set_emoji(self.robot, self.event.msg_id, 124)
            caption, image_data, video_items = self.retry(
                self.get_media,
                url,
                failed_ok=False,
            )
            if not self.is_private():
                Utils.set_emoji(self.robot, self.event.msg_id, 66)
            return self._reply_weibo_media(caption, image_data, video_items)
        except Exception as e:  # pylint: disable=broad-exception-caught
            self.errorf(traceback.format_exc())
            nodes = self.node(f"URL：{url}\n错误：{e}")
            self.robot.admin_notify("微博内容处理失败", nodes, self.event)
            return self.reply(self._brief_error(e), reply=True)

    @staticmethod
    def _brief_error(err: Exception) -> str:
        """异常提示返回"""
        if isinstance(err, httpx.TimeoutException):
            return "微博解析失败：连接超时，稍后再试"
        if isinstance(err, httpx.HTTPStatusError) and err.response.status_code == 432:
            return "微博解析失败：请求被限流，稍后再试"
        if isinstance(err, httpx.HTTPError):
            return "微博解析失败：连接中断，稍后再试"
        if isinstance(err, ReferenceError):
            return "微博解析失败：没取到微博内容，可能已删除或需要登录"
        return "微博解析失败：处理异常"

    def _reply_weibo_media(
        self,
        caption: str,
        image_data: list[str],
        video_items: list[dict],
    ):
        """文字与图片共用节点，视频分别使用独立节点"""
        videos = [item for item in video_items if item.get("data")]
        video_count = sum(1 for item in video_items if item.get("url") or item.get("data"))
        has_video = video_count > 0
        media_count = len(image_data) + video_count
        # 与 Twitter 模块一致：0 个或超过 2 个媒体时保留正文，1-2 个媒体不保留；
        # 只要微博带视频，就不再附带正文。
        text_parts = [caption] if caption and not has_video and not 0 < media_count <= 2 else []
        text_parts.extend(f"[CQ:image,file=base64://{data}]" for data in image_data)
        messages = ["\n".join(text_parts)] if text_parts else []
        messages.extend(f"[CQ:video,file=base64://{item['data']}]" for item in videos)
        links = self._get_fallback_links(video_items)
        if links:
            messages.append("\n".join(links))
        if not messages and caption:
            messages.append(caption)
        if not messages:
            raise ReferenceError("微博中未找到可发送的图文或视频")
        if media_count > 2:
            result = self.reply_forward([self.node(msg) for msg in messages], caption, "微博")
        else:
            # 与 Twitter 模块一致：图文消息引用回复，含视频时不引用，合并转发不带 reply
            results = [self.reply(message, reply=not has_video) for message in messages]
            result = next((item for item in results if not Utils.status_ok(item)), results[-1])
        if Utils.status_ok(result):
            return result

        # 统一处理图文和视频发送失败时的链接回退
        fallback = [caption] if caption else []
        fallback.extend(
            Utils.get_img_url(self.robot, f"base64://{data}")
            for data in image_data
        )
        fallback.extend(item["page"] for item in video_items if item.get("page"))
        return self.reply("\n".join(fallback), reply=True)

    @staticmethod
    def _get_fallback_links(video_items: list[dict]) -> list[str]:
        """为未成功下载的视频或文章生成网页链接提示"""
        links = []
        seen = set()
        for item in video_items:
            page = item.get("page")
            if item.get("data") or not page or page in seen:
                continue
            seen.add(page)
            links.append(f"{item.get('title') or '视频'}：{page}")
        return links

    def _get_weibo_url(self) -> str:
        """从当前消息或被回复消息中提取微博链接"""
        messages = [self.event.text]
        if self.is_reply() and (reply := self.get_reply()):
            messages.append(reply)
        for message in messages:
            match = re.search(self.POST_PATTERN, str(message), re.IGNORECASE)
            if match:
                return match.group(0)
        return ""

    def get_media(self, url: str) -> tuple[str, list[str], list[dict]]:
        """读取微博正文、图片和视频"""
        bid = self._parse_post_url(url)
        status = self._get_status(bid)
        captions, image_items, video_items = self._collect_status_content(status)
        image_items = list(dict.fromkeys(image_items))[: int(self.config["max_image_count"])]
        image_data, fallback_videos = self._download_images_as_base64(image_items, url)
        for fallback in fallback_videos:
            video_items.append({"url": fallback, "page": "", "title": "动图"})

        video_items = video_items[: int(self.config["max_video_count"])]
        for item in video_items:
            video_url = item.get("url")
            if video_url and self.config.get("download_video", True):
                item["data"] = self._download_video_as_base64(video_url, url)
        return "\n".join(captions), image_data, video_items

    def _get_status(self, bid: str) -> dict:
        """调用微博移动端接口读取单条微博数据"""
        payload = self._request_json(self.config["api"].format(bid=bid))
        if not isinstance(payload, dict):
            raise ReferenceError("微博接口响应格式错误")
        if payload.get("ok") not in (1, "1"):
            message = payload.get("msg") or "未知错误"
            raise ReferenceError(f"微博接口返回失败: {message}")
        status = payload.get("data")
        if not isinstance(status, dict):
            raise ReferenceError("微博接口未返回微博数据")
        return status

    def _request_json(self, url: str):
        """携带移动端请求头访问微博接口"""
        with httpx.Client(
            headers=self._build_headers(),
            follow_redirects=True,
            timeout=self.config["api_timeout"],
        ) as client:
            response = client.get(url)
            response.raise_for_status()
            return response.json()

    def _build_headers(self) -> dict[str, str]:
        """构造微博移动端接口所需的请求头"""
        headers = {
            "User-Agent": self.config["user_agent"],
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://m.weibo.cn/",
            "MWeibo-Pwa": "1",
            "X-Requested-With": "XMLHttpRequest",
        }
        cookie = self.config.get("cookie")
        if isinstance(cookie, str) and cookie.strip():
            headers["Cookie"] = cookie.strip()
        return headers

    def _get_long_text(self, bid: str) -> str:
        """展开长微博正文"""
        try:
            payload = self._request_json(self.config["extend_api"].format(bid=bid))
        except (httpx.HTTPError, ValueError) as error:
            self.printf(f"长微博展开失败: {error}", level="DEBUG")
            return ""
        if not isinstance(payload, dict) or payload.get("ok") not in (1, "1"):
            return ""
        data = payload.get("data")
        if not isinstance(data, dict):
            return ""
        content = data.get("longTextContent") or data.get("longText") or ""
        return content if isinstance(content, str) else ""

    def _get_status_text(self, status: dict) -> str:
        """读取微博正文，长微博自动展开"""
        text = status.get("text")
        text = text if isinstance(text, str) else ""
        if text and status.get("isLongText") and self.config.get("expand_long_text", True):
            bid = status.get("bid") or status.get("mblogid")
            if bid:
                long_text = self._get_long_text(str(bid))
                if long_text:
                    text = long_text
        return _html_to_text(text)

    @staticmethod
    def _get_author(status: dict) -> str:
        """读取微博作者昵称"""
        user = status.get("user")
        if not isinstance(user, dict):
            return ""
        name = user.get("screen_name")
        return name.strip() if isinstance(name, str) and name.strip() else ""

    @staticmethod
    def _get_image_items(status: dict) -> list[tuple[str, str]]:
        """读取微博图片地址，动图同时返回视频备用地址"""
        image_items = []
        seen = set()
        for pic in status.get("pics") or []:
            if not isinstance(pic, dict):
                continue
            large = pic.get("large") if isinstance(pic.get("large"), dict) else {}
            url = large.get("url") or pic.get("url") or ""
            if not isinstance(url, str) or not url.strip():
                continue
            url = Weibo._absolute_url(url)
            if url in seen:
                continue
            seen.add(url)
            fallback = ""
            pic_type = str(pic.get("type", "")).lower()
            if pic_type in Weibo.GIF_TYPES:
                video_src = pic.get("videoSrc") or pic.get("video_src") or ""
                if isinstance(video_src, str) and video_src.startswith(("http://", "https://")):
                    fallback = Weibo._absolute_url(video_src)
            image_items.append((url, fallback))
        return image_items

    def _get_video_items(self, status: dict) -> list[dict]:
        """读取微博视频直链和视频页地址"""
        page_info = status.get("page_info")
        if not isinstance(page_info, dict):
            return []
        item = {}
        for source in (page_info.get("media_info"), page_info.get("urls")):
            if not isinstance(source, dict) or item.get("url"):
                continue
            for key in self.VIDEO_KEYS:
                url = source.get(key)
                if isinstance(url, str) and url.startswith(("http://", "https://")):
                    item["url"] = self._absolute_url(url)
                    break
        page_url = page_info.get("page_url")
        if isinstance(page_url, str) and page_url.strip():
            item["page"] = self._absolute_url(page_url)
        title = page_info.get("title") or page_info.get("page_title")
        if isinstance(title, str) and title.strip():
            item["title"] = title.strip()
        return [item] if item else []

    @staticmethod
    def _get_page_pic(status: dict) -> str:
        """读取视频或文章卡片的封面图"""
        page_info = status.get("page_info")
        if not isinstance(page_info, dict):
            return ""
        page_pic = page_info.get("page_pic")
        if not isinstance(page_pic, dict):
            return ""
        url = page_pic.get("url") or page_pic.get("url_ori") or page_pic.get("url_default") or ""
        if not isinstance(url, str) or not url.strip():
            return ""
        return Weibo._absolute_url(url)

    def _collect_status_content(
        self,
        status: dict,
        depth: int = 0,
    ) -> tuple[list[str], list[tuple[str, str]], list[dict]]:
        """收集当前微博及转发微博的内容，避免重复解析媒体逻辑"""
        captions = []
        caption_parts = []
        if author := self._get_author(status):
            caption_parts.append(author)
        if text := self._get_status_text(status):
            caption_parts.append(text)

        image_items = self._get_image_items(status)
        video_items = self._get_video_items(status)
        if not image_items and not video_items and (page_pic := self._get_page_pic(status)):
            image_items.append((page_pic, ""))
        if caption_parts:
            captions.append("\n".join(caption_parts))

        if depth < int(self.config["max_nested_posts"]):
            nested_post = self._get_nested_post(status)
            if nested_post:
                nested_captions, nested_images, nested_videos = self._collect_status_content(
                    nested_post,
                    depth + 1,
                )
                if nested_captions:
                    captions.append(f"转发：\n{chr(10).join(nested_captions)}")
                image_items.extend(nested_images)
                video_items.extend(nested_videos)
        return captions, image_items, video_items

    @staticmethod
    def _get_nested_post(status: dict) -> dict | None:
        """读取微博常见的转发微博字段"""
        nested = status.get("retweeted_status")
        if isinstance(nested, dict):
            return nested
        return None

    def _parse_post_url(self, url: str) -> str:
        """从微博链接中提取微博 ID"""
        match = re.search(self.POST_PATTERN, url, re.IGNORECASE)
        if not match:
            raise ValueError("无效的微博链接")
        path = urlparse(match.group(0)).path.rstrip("/")
        return path.rsplit("/", 1)[-1]

    @staticmethod
    def _absolute_url(url: str) -> str:
        """补全微博返回的相对地址"""
        token = html.unescape(url).strip()
        if token.startswith("//"):
            return "https:" + token
        if token.startswith("/"):
            return "https://m.weibo.cn" + token
        return token

    def _download_images_as_base64(
        self,
        image_items: list[tuple[str, str]],
        referer: str,
    ) -> tuple[list[str], list[str]]:
        """下载微博图片并转换为 Base64，失效动图回退到视频地址"""
        headers = {
            "User-Agent": self.config["user_agent"],
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            "Referer": referer,
        }
        image_data = []
        fallback_videos = []
        max_bytes = int(self.config["max_image_bytes"])
        with httpx.Client(
            headers=headers,
            follow_redirects=True,
            timeout=self.config["image_timeout"],
        ) as client:
            for image_url, fallback_video in image_items:
                try:
                    response = client.get(image_url)
                    response.raise_for_status()
                    if "/images/default_d_" in urlparse(str(response.url)).path:
                        raise ValueError("图片已失效")
                    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                    if content_type and not content_type.startswith("image/"):
                        raise ValueError(f"响应类型不是图片: {content_type}")
                    if len(response.content) > max_bytes:
                        raise ValueError(f"图片超过 {max_bytes // (1024 * 1024)} MB 限制")
                    image_data.append(base64.b64encode(response.content).decode("ascii"))
                except (httpx.HTTPError, OSError, ValueError) as error:
                    self.printf(f"图片下载失败: {image_url[:120]}: {error}", level="DEBUG")
                    if fallback_video:
                        fallback_videos.append(fallback_video)
        return image_data, fallback_videos

    def _download_video_as_base64(self, video_url: str, referer: str) -> str:
        """下载微博视频并转换为 Base64，微博视频 CDN 必须携带 Referer"""
        headers = {
            "User-Agent": self.config["user_agent"],
            "Accept": "video/mp4,video/*;q=0.9,*/*;q=0.8",
            "Referer": referer,
        }
        max_bytes = int(self.config["max_video_bytes"])
        try:
            with httpx.Client(
                headers=headers,
                follow_redirects=True,
                timeout=self.config["video_timeout"],
            ) as client:
                with client.stream("GET", video_url) as response:
                    response.raise_for_status()
                    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                    if content_type.startswith(("text/", "application/json")):
                        raise ValueError(f"响应类型不是视频: {content_type}")
                    content_length = response.headers.get("Content-Length")
                    if content_length and int(content_length) > max_bytes:
                        raise ValueError(f"视频超过 {max_bytes // (1024 * 1024)} MB 限制")
                    buffer = bytearray()
                    for chunk in response.iter_bytes():
                        buffer.extend(chunk)
                        if len(buffer) > max_bytes:
                            raise ValueError(f"视频超过 {max_bytes // (1024 * 1024)} MB 限制")
                    return base64.b64encode(bytes(buffer)).decode("ascii")
        except (httpx.HTTPError, OSError, ValueError) as error:
            self.printf(f"视频下载失败: {video_url[:120]}: {error}", level="DEBUG")
            return ""
