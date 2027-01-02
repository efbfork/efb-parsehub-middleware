# /// script
# requires-python = "==3.12.*"
# dependencies = ["parsehub==2.4.15"]
# ///
"""The part of the middleware that runs ParseHub, which needs Python 3.12, so uv starts it in an environment of its own.

``fetch.py platforms`` prints the patterns of the links ParseHub knows. Without an argument it reads one request (a line
of JSON) from stdin, parses and downloads the post behind the link, and writes ``result.json`` into the folder it was
given: the message as blocks of Telegram's rich HTML, and the files these blocks show.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Awaitable, Callable, Iterator, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict, cast
from urllib.parse import parse_qs, urlsplit

if TYPE_CHECKING:
    from bs4.element import PageElement, Tag
    from parsehub.provider_api.bilibili import BiliImage
    from parsehub.types import AnyMediaFile, AnyMediaRef, AnyParseResult


class Request(TypedDict, total=False):
    url: str
    platform: str  # the id of the platform it was taken for, whose cookie and proxy these are
    dir: str
    limit: int  # bytes; the largest file that can be uploaded
    cookie: str
    proxy: str


class File(TypedDict):
    kind: str  # photo, video, animation or document
    path: str
    size: int
    width: int
    height: int
    duration: int
    thumbnail: str  # the path of a video's preview, "" if the platform names none


# A block is HTML, or the index of a file in ``files``. ``fold`` are the first and last+1 block of a long article.
# ``failed`` names the kind of error for each file that could not be had.
class Result(TypedDict):
    title: str
    url: str
    blocks: list[str | int]
    fold: tuple[int, int] | None
    files: list[File]
    failed: list[str]


LONG_TEXT, LONG_LINES = 500, 10  # a longer text is folded
CHUNK = 6000  # characters of one block of text; escaped, it stays under Telegram's 32768 bytes for a message
MAX_BLOCK = 30000  # bytes
# What Telegram takes as a photo: at most 10 MB, 10000 pixels in width and height together, 20 times as long as wide.
# It shrinks every photo to 2560 pixels on the longer side.
MAX_PHOTO, MAX_SIDES, MAX_RATIO = 10 * 1024 * 1024, 10000, 20
MIN_GIF = 10 * 1024  # Telegram refuses a message that shows a smaller GIF as an animation
# So a long screenshot is cut into pieces, to stay readable.
LONG_PICTURE_RATIO, LONG_PICTURE_HEIGHT, OVERLAP = 5, 2560, 100
# A picture is decoded at 4 bytes a pixel, and converting holds several copies: one with more pixels could take all the
# memory, and the service with it, so it goes as a file.
MAX_PIXELS = 200_000_000
NOT_HAD = "文件下载失败"
# Downloads of one file before the post goes without it. Each is already up to four requests by ParseHub's own retries,
# and from kr_arm Xiaohongshu's picture server has broken all of them for a file that came a moment later.
ATTEMPTS = 3
# ParseHub's patterns mostly ask for a platform's name anywhere in an address, and what it then requests gets that
# platform's cookie. So the host has to be the platform's own: one of these names, or under one.
DOMAINS = {
    "bangumi": ("bgm.tv", "bangumi.tv", "chii.in"),
    "bilibili": ("bilibili.com", "bilibili.tv", "b23.tv", "bili2233.cn"),
    "coolapk": ("coolapk.com",),
    "douban": ("douban.com", "douc.cc"),
    "douyin": ("douyin.com", "iesdouyin.com"),
    "facebook": ("facebook.com",),
    "instagram": ("instagram.com",),
    "jandan": ("jandan.net",),
    "kuaishou": ("kuaishou.com", "chenzhongtech.com"),
    "medium": ("medium.com",),
    "pipix": ("pipix.com",),
    "snapchat": ("snapchat.com",),
    "threads": ("threads.com",),
    "tieba": ("tieba.baidu.com",),
    "tiktok": ("tiktok.com",),
    "toutiao": ("toutiao.com",),
    # ParseHub asks x.com for a link of the last three, never them.
    "twitter": ("x.com", "twitter.com", "fixupx.com", "fxtwitter.com", "vxtwitter.com"),
    "weibo": ("weibo.com", "weibo.cn"),
    "weixin": ("mp.weixin.qq.com",),
    "weixin_channels": ("weixin.qq.com",),
    "xhs": ("xiaohongshu.com", "xhslink.com", "xhslink.cn", "rednote.com"),
    "xiaoheihe": ("xiaoheihe.cn",),
    "youtube": ("youtube.com", "youtu.be"),
    "zhihu": ("zhihu.com",),
    "zuiyou": ("xiaochuankeji.cn", "izuiyou.com"),
}


class TooLarge(BaseException):
    """A file over the upload limit, with its size where the server says it, else 0. Not an Exception, so that it gets
    through ParseHub's download, which retries those."""


class OtherHost(Exception):
    """ParseHub would take the link for another platform, or ask a host that is not the platform's."""


def own_host(url: str, domains: tuple[str, ...]) -> bool:
    """Whether the link goes to one of these domains or to a host under one."""
    if not re.match(r"[A-Za-z][A-Za-z0-9+.-]*://", url):
        url = f"https://{url}"
    try:
        address = urlsplit(url).netloc
    except ValueError:
        return False
    # Only a name and a port: HTTP libraries disagree about where the host ends once there is an @ or a backslash.
    if not (found := re.fullmatch(r"([A-Za-z0-9.-]+)(?::[0-9]+)?", address)):
        return False
    host = found[1].lower().rstrip(".")
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)


def escape(text: str) -> str:
    return html.escape(text, quote=False)


def paragraph(text: str, tag: str = "p") -> str:
    lines = escape(text).replace("\n", "<br>")
    return f"<{tag}>{lines}</{tag.split()[0]}>"


def chunks(text: str) -> Iterator[str]:
    """The text in pieces of at most CHUNK characters, cut at a line break where there is one."""
    while len(text) > CHUNK:
        cut = text.rfind("\n", CHUNK // 2, CHUNK)
        cut = CHUNK if cut < 0 else cut
        yield text[:cut]
        text = text[cut:].removeprefix("\n")
    yield text


def is_long(text: str) -> bool:
    return len(text) > LONG_TEXT or text.count("\n") >= LONG_LINES


def html_bytes(block: str) -> int:
    """The size of a block in the HTML that ETM sends, which writes a line break as <br/>."""
    return len(block.encode()) + 4 * block.count("\n")


def text_blocks(text: str) -> list[str]:
    tag = "blockquote expandable" if is_long(text) else "p"
    return [paragraph(piece, tag) for piece in chunks(text)] if text else []


# Markdown of an article to blocks. A file is marked in the HTML by its ref's index between NULs, then taken out.
MARKER = re.compile("\x00([0-9]+)\x00")
INLINE = {"b": "b", "strong": "b", "i": "i", "em": "i", "u": "u", "ins": "u", "s": "s", "strike": "s", "del": "s",
          "code": "code", "sup": "sup", "sub": "sub", "mark": "mark"}
HEADINGS = {f"h{level}" for level in range(1, 7)}
MAX_COLUMNS = 20


def around(start: str, end: str, inner: str) -> str:
    """``inner`` inside the two tags, which are closed before each file and opened again after it."""
    pieces = re.split("(\x00[0-9]+\x00)", inner)
    return "".join(piece if MARKER.fullmatch(piece) or not piece.strip() else f"{start}{piece}{end}" for piece in pieces)


class Article:
    def __init__(self, refs: dict[str, int]):
        self.refs = refs  # by each address of a picture or video, the index of its ref

    def inline(self, node: PageElement) -> str:
        from bs4.element import Comment, NavigableString, Tag

        if isinstance(node, NavigableString):
            return "" if isinstance(node, Comment) else escape(re.sub(r"\s+", " ", str(node)))
        if not isinstance(node, Tag) or node.name in ("script", "style"):
            return ""
        if node.name in ("img", "video", "source"):
            index = self.refs.get(str(node.get("src") or ""))
            if index is not None:
                return f"\x00{index}\x00"
            if node.name == "img":
                return ""
        if node.name == "br":
            return "<br>"
        if node.name in ("ul", "ol"):
            items = (f"<li>{self.children(item)}</li>" for item in node.find_all("li", recursive=False))
            return f"<{node.name}>{''.join(items)}</{node.name}>"
        if node.name == "pre":
            return f"<pre>{escape(node.get_text().strip(chr(10)))}</pre>"
        inner = self.children(node)
        if node.name in INLINE:
            return around(f"<{INLINE[node.name]}>", f"</{INLINE[node.name]}>", inner)
        link = str(node.get("href") or "")
        if node.name == "a" and link.startswith(("http://", "https://")):
            return around(f'<a href="{html.escape(link)}">', "</a>", inner)
        return f"{inner}<br>" if node.name in ("p", "div") or node.name in HEADINGS else inner

    def children(self, node: Tag) -> str:
        return re.sub(r"(?:\s*<br>)+\s*$", "", "".join(self.inline(child) for child in node.children).strip())

    def blocks(self, node: PageElement) -> list[str | int]:
        """One top-level element of the article: its HTML, and the refs' indices where its files go."""
        from bs4.element import Tag

        name = node.name if isinstance(node, Tag) else ""
        if name == "hr":
            return ["<hr/>"]
        if isinstance(node, Tag) and name in {"p", "blockquote"} | HEADINGS:
            tag = name
        elif isinstance(node, Tag) and name == "table":
            return self.table(node)
        elif name in ("ul", "ol", "pre"):
            whole = self.inline(node)  # its files follow it
            return [MARKER.sub("", whole), *(int(index) for index in MARKER.findall(whole))]
        elif name in ("div", "figure", "section"):
            return [block for child in cast("Tag", node).children for block in self.blocks(child)]
        else:
            tag = "p"
        inner = self.children(node) if isinstance(node, Tag) and name == tag else self.inline(node).strip()
        out: list[str | int] = []
        for position, piece in enumerate(MARKER.split(inner)):
            if position % 2:
                out.append(int(piece))
            elif piece := re.sub(r"^(?:\s*<br>)+|(?:<br>\s*)+$", "", piece.strip()):
                out.append(f"<{tag}>{piece}</{tag}>")
        return out

    def table(self, node: Tag) -> list[str | int]:
        rows = [[(cell.name, self.children(cell)) for cell in row.find_all(["th", "td"], recursive=False)]
                for row in node.find_all("tr")]
        files = [int(index) for row in rows for _, cell in row for index in MARKER.findall(cell)]
        if any(len(row) > MAX_COLUMNS for row in rows):
            return [*(f"<p>{' | '.join(MARKER.sub('', cell) for _, cell in row)}</p>" for row in rows), *files]
        cells = "".join("<tr>" + "".join(f"<{tag}>{MARKER.sub('', cell)}</{tag}>" for tag, cell in row) + "</tr>"
                        for row in rows)
        return [f"<table>{cells}</table>", *files]


def article_blocks(source: str, refs: dict[str, int]) -> list[str | int]:
    from bs4 import BeautifulSoup
    from markdown import markdown

    soup = BeautifulSoup(markdown(source, extensions=["tables", "fenced_code", "sane_lists"]), "html.parser")
    article = Article(refs)
    out: list[str | int] = []
    for node in soup.children:
        for block in article.blocks(node):
            if isinstance(block, str) and html_bytes(block) > MAX_BLOCK:  # one huge element: keep its words
                out.extend(text_blocks(BeautifulSoup(block.replace("<br>", "\n"), "html.parser").get_text()))
            else:
                out.append(block)
    return out


def message(title: str, content: str, article: str, refs: dict[str, int], files: list[list[int | str]],
            url: str, platform: str) -> tuple[list[str | int], tuple[int, int] | None]:
    """The blocks of the post. ``files`` holds for each ref its files' indices, or a note instead of a file."""
    if title and not content and not article and is_long(title):  # some platforms give the text as the title
        title, content = "", title
    heading = escape(title).replace("\n", "<br>")
    blocks: list[str | int] = [f"<p><b>{heading}</b></p>"] if title and title != content else []

    def shown(index: int) -> list[str | int]:
        return [paragraph(item) if isinstance(item, str) else item for item in files[index]]

    fold = None
    used: set[int] = set()
    if article:
        start = len(blocks)
        for block in article_blocks(article, refs):
            if isinstance(block, str):
                blocks.append(block)
            elif block not in used:
                used.add(block)
                blocks.extend(shown(block))
        if sum(len(block) for block in blocks[start:] if isinstance(block, str)) > LONG_TEXT:
            fold = start, len(blocks)
    else:
        blocks.extend(text_blocks(content))
    for index in range(len(files)):
        if index not in used:
            blocks.extend(shown(index))
    blocks.append(f'<p><a href="{html.escape(url)}">▎{escape(platform)}</a></p>')
    return blocks, fold


# Bilibili's posts look as github.com/simonsmh/telegram-bili-feed-helper sends them: the files, the title as a link, the
# author, and what Bilibili says about the post and its pinned comment, each folded.
BEIJING = timezone(timedelta(hours=8))  # the time Bilibili's own pages show


class Card(TypedDict):
    link: str
    label: str  # the words of the link
    description: str  # of a video, above its author
    name: str  # the author's
    mid: int
    title: str  # of a dynamic
    text: str  # what stands under the author
    video: tuple[str, str] | None  # the address and title of the video that a dynamic is about
    comments: tuple[int, int]  # the oid and type of the comment area


def wan(number: int) -> str:
    return f"{number / 10000:.2f}万" if number >= 10000 else str(number)


def date(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def video_card(view: dict[str, Any], url: str) -> Card:
    """``view`` is a video as Bilibili's API gives it."""
    pages, stat = len(view.get("pages") or []), view.get("stat") or {}
    asked = parse_qs(urlsplit(url).query).get("p", ["1"])[0]
    page = int(asked) if asked.isdigit() and 1 <= int(asked) <= pages else 1
    lines = ["发布视频" + "".join(f"-{view[key]}" for key in ("tname", "tname_v2") if view.get(key))]
    if pages > 1:
        lines.append(f"第{page}P/共{pages}P")
    if stat.get("now_rank"):
        lines.append(f"当前排行榜第{stat['now_rank']}位")
    elif stat.get("his_rank"):
        lines.append(f"历史排行榜第{stat['his_rank']}位")
    for counts in ((("播放量", "view"), ("弹幕", "danmaku"), ("评论", "reply")),
                   (("点赞", "like"), ("投币", "coin"), ("收藏", "favorite"), ("转发", "share"))):
        lines.append(" ".join(f"{word}:{wan(stat.get(key, 0))}" for word, key in counts))
    published, uploaded = view.get("pubdate"), view.get("ctime")
    if published:
        lines.append(f"发布日期:{date(published)}")
    if uploaded and uploaded != published:
        lines.append(f"上传日期:{date(uploaded)}")
    description = (view.get("desc") or view.get("dynamic") or "").strip()
    part = f"?p={page}" if page > 1 else ""
    return Card(link=f"https://www.bilibili.com/video/{view['bvid']}{part}", label=view["title"],
                description="" if description == "-" else description, name=view["owner"]["name"],
                mid=view["owner"]["mid"], title="", text="\n".join(lines), video=None, comments=(view["aid"], 1))


def video_of(modules: dict[str, Any]) -> tuple[str, str] | None:
    """The address and title of the video that a dynamic is about."""
    video = (modules["module_dynamic"].get("major") or {}).get("archive")
    return (f"https://www.bilibili.com/video/{video['bvid']}", video["title"]) if video else None


def dynamic_card(item: dict[str, Any], title: str, content: str) -> Card:
    """``item`` is a dynamic as Bilibili's API gives it; ``title`` and ``content`` are what ParseHub read in it."""
    modules = item["modules"]
    author, stat = modules["module_author"], modules.get("module_stat") or {}
    counts = " ".join(f"{word}:{wan((stat.get(key) or {}).get('count', 0))}"
                      for word, key in (("转发", "forward"), ("评论", "comment"), ("点赞", "like")))
    video = video_of(modules)
    return Card(link=f"https://t.bilibili.com/{item['id_str']}", label=f"{author['name']}的动态", description="",
                name=author["name"], mid=author["mid"], title="" if video else title,  # the video's link has it
                text=f"{content}\n{counts}".strip(), video=video,
                comments=(int(item["basic"]["comment_id_str"]), item["basic"]["comment_type"]))


def music_card(music: dict[str, Any]) -> Card:
    return Card(link=f"https://www.bilibili.com/audio/au{music['id']}", label=music["title"], description="",
                name=music["uname"], mid=music["uid"], title="", text=(music.get("intro") or "").strip(),
                video=None, comments=(music["id"], 14))


def folded(text: str) -> list[str]:
    return [paragraph(piece, "blockquote expandable") for piece in chunks(text)] if text else []


def user_link(name: str, mid: int) -> str:
    return f'<a href="https://space.bilibili.com/{mid}">@{escape(name)}</a>'


def said_by(mark: str, name: str, mid: int, text: str) -> list[str]:
    """Another one's words, folded, after their name."""
    first, *rest = chunks(text)
    lines = escape(first).replace("\n", "<br>")
    return [f"<blockquote expandable>{escape(mark)}{user_link(name, mid)}:<br>{lines}</blockquote>",
            *(block for piece in rest for block in folded(piece))]


class Forwarded(TypedDict):
    said: tuple[str, int, str]  # a name, the user's number and what they wrote
    video: tuple[str, str] | None  # its address and title, if it is a video that is forwarded


def link_line(link: str, label: str) -> str:
    return f'<p><a href="{html.escape(link)}">{escape(label)}</a></p>'


def card_blocks(card: Card, files: list[list[int | str]], forwarded: Forwarded | None,
                pinned: tuple[str, int, str] | None) -> list[str | int]:
    """The message. ``pinned`` is a name, the user's number and what they wrote."""
    blocks: list[str | int] = [paragraph(item) if isinstance(item, str) else item for refs in files for item in refs]
    blocks.append(link_line(card["link"], card["label"]))
    blocks.extend(folded(card["description"]))
    blocks.append(f"<p>{user_link(card['name'], card['mid'])}:</p>")
    if card["title"]:
        blocks.append(f"<p><b>{escape(card['title'])}</b></p>")
    blocks.extend(folded(card["text"]))
    if card["video"]:
        blocks.append(link_line(*card["video"]))
    if forwarded:
        blocks.extend(said_by("//", *forwarded["said"]))
        if forwarded["video"]:
            blocks.append(link_line(*forwarded["video"]))
    if pinned:
        blocks.extend(said_by("🔝> ", *pinned))
    return blocks


async def pinned_comment(oid: int, kind: int, proxy: str | None) -> tuple[str, int, str] | None:
    """The comment pinned to the post; None if there is none or it cannot be had."""
    from parsehub.provider_api.bilibili import BiliAPI

    try:
        async with BiliAPI(proxy=proxy) as api:
            b3, b4 = await api.get_buvid()
            client = api._get_client()
            client.cookies.update({"buvid3": b3, "buvid4": b4})
            answer = await client.get("https://api.bilibili.com/x/v2/reply/main", params={"oid": oid, "type": kind},
                                      headers={"Referer": "https://www.bilibili.com/client"})
            top = answer.json()["data"]["top_replies"]
            if not top:
                return None
            return top[0]["member"]["uname"], int(top[0]["member"]["mid"]), top[0]["content"]["message"]
    except Exception:  # noqa: BLE001 - the post stands without it
        return None


def cleaned(content: str) -> str:
    """A post's text without the line "[图片]" that Bilibili leaves in it for each picture."""
    return re.sub(r"(?m)^\[图片\]\n?", "", content).strip()


def pictures(modules: dict[str, Any], images: Sequence[BiliImage]) -> list[AnyMediaRef]:
    """The pictures that ParseHub read in a dynamic, or else the cover of the video, song, live room and so on that it is
    about, which ParseHub drops if there are words too."""
    from parsehub.types import ImageRef, LivePhotoRef

    if images:
        return [LivePhotoRef(url=image.url, video_url=image.live_url, width=image.width, height=image.height)
                if image.live_url else ImageRef(url=image.url, width=image.width, height=image.height)
                for image in images]
    major = modules["module_dynamic"].get("major") or {}
    body = major.get(major.get("type", "").removeprefix("MAJOR_TYPE_").lower()) or {}
    return [ImageRef(url=body["cover"])] if body.get("cover") else []


def forwarded_post(item: dict[str, Any]) -> tuple[Forwarded | None, list[AnyMediaRef]]:
    """What a dynamic forwards, of which ParseHub reads nothing, and its pictures."""
    from parsehub.parsers.parser.bilibili import BiliParse
    from parsehub.provider_api.bilibili import BiliDynamic

    if not (original := item.get("orig")):
        return None, []
    try:
        post = BiliDynamic.parse({"item": original})
        modules = original["modules"]
        author, video = modules["module_author"], video_of(modules)
        # For a video without words of its own ParseHub gives the video's title, which the link shows.
        title = "" if video and post.title == video[1] else post.title
        words = "\n".join(part for part in (title, cleaned(BiliParse.hashtag_handler(post.content or ""))) if part)
        forwarded = Forwarded(said=(author["name"], author["mid"], words), video=video)
    except Exception:  # noqa: BLE001 - it is deleted or of a kind ParseHub does not read
        return None, []
    return forwarded, pictures(modules, post.images or [])


def bilibili_post(seen: dict[str, Any], url: str, title: str, content: str, refs: list[AnyMediaRef],
                  ) -> tuple[Card | None, Forwarded | None]:
    """The card of a Bilibili post and what it forwards, from what Bilibili answered ParseHub. Pictures that the post
    shows and ParseHub left out are added to ``refs``. No card for a post that was read another way (yt-dlp)."""
    if view := seen.get("video"):
        return video_card(view, url), None
    if music := seen.get("music"):
        return music_card(music), None
    if not (item := seen.get("dynamic")):
        return None, None
    if not refs:
        refs.extend(pictures(item["modules"], []))
    forwarded, added = forwarded_post(item)
    refs.extend(added)
    return dynamic_card(item, title, content), forwarded


def ffmpeg(source: Path, target: Path, *options: str) -> bool:
    command = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(source), *options, str(target)]
    return subprocess.run(command, check=False, stderr=subprocess.DEVNULL).returncode == 0 and target.stat().st_size > 0


def entry(kind: str, path: Path, width: int = 0, height: int = 0, duration: float = 0) -> File:
    # Some platforms give fractions of a second, which Telegram refuses.
    return File(kind=kind, path=str(path), size=path.stat().st_size, width=width, height=height,
                duration=round(duration), thumbnail="")


def picture(path: Path) -> list[File]:
    """The picture in the forms Telegram takes it: converted to JPEG, a long one cut, or as a file."""
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = None  # long screenshots are larger than Pillow's guard against hostile files
    try:
        image = Image.open(path)
        if image.width * image.height <= MAX_PIXELS:
            image.load()
    except (OSError, SyntaxError, ValueError):
        converted = path.with_name(f"{path.stem}-c.jpg")
        if not ffmpeg(path, converted, "-frames:v", "1"):
            return [entry("document", path)]
        path, image = converted, Image.open(converted)
    width, height = image.size
    if width * height > MAX_PIXELS:
        return [entry("document", path, width, height)]
    if image.format == "GIF" and getattr(image, "is_animated", False):
        return [entry("animation" if path.stat().st_size >= MIN_GIF else "document", path, width, height)]
    if max(width, height) > MAX_RATIO * min(width, height):
        if height < width or height <= LONG_PICTURE_HEIGHT:  # too flat or thin for a photo, and nothing to cut
            return [entry("document", path, width, height)]
    long = height > LONG_PICTURE_RATIO * width and height > LONG_PICTURE_HEIGHT
    large = width + height > MAX_SIDES or path.stat().st_size > MAX_PHOTO
    if image.format in ("JPEG", "PNG") and not long and not large:
        return [entry("photo", path, width, height)]
    if image.mode != "RGB":
        rgba = image.convert("RGBA")
        image = Image.new("RGB", rgba.size, "white")
        image.paste(rgba, mask=rgba)
    if long:
        piece = min(2 * width, LONG_PICTURE_HEIGHT)
        pieces: list[File] = []
        for number, top in enumerate(range(0, height - OVERLAP, piece - OVERLAP)):
            part = path.with_name(f"{path.stem}-{number:03}.jpg")
            image.crop((0, top, width, min(top + piece, height))).save(part, quality=92)
            pieces.append(entry("photo", part, width, min(piece, height - top)))
        return pieces
    if large:  # Telegram shows no photo larger than this anyway
        image.thumbnail((LONG_PICTURE_HEIGHT, LONG_PICTURE_HEIGHT))
    path = path.with_name(f"{path.stem}-c.jpg")
    image.save(path, quality=92)
    return [entry("photo", path, *image.size)]


def video(path: Path, width: int, height: int, duration: float, kind: str = "video") -> list[File]:
    """The video in an MP4 container, which Telegram plays; the streams are copied."""
    if path.suffix.lower() != ".mp4":
        remuxed = path.with_name(f"{path.stem}-r.mp4")
        if ffmpeg(path, remuxed, "-c", "copy", "-movflags", "+faststart"):
            path = remuxed
    # The file knows its length; ParseHub leaves it out for some videos and gives milliseconds for Douyin's.
    command = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
               "stream=width,height:format=duration", "-of", "default=noprint_wrappers=1", str(path)]
    lines = subprocess.run(command, check=False, capture_output=True, text=True).stdout.split()
    found = {name: float(value) for name, _, value in (line.partition("=") for line in lines) if value != "N/A"}
    return [entry(kind, path, width or int(found.get("width", 0)), height or int(found.get("height", 0)),
                  found.get("duration", duration))]


def prepare(downloaded: AnyMediaFile) -> list[File]:
    from parsehub.types import AniFile, ImageFile, LivePhotoFile, VideoFile

    path = Path(downloaded.path)
    if isinstance(downloaded, VideoFile):
        return video(path, downloaded.width, downloaded.height, downloaded.duration)
    if isinstance(downloaded, LivePhotoFile) and downloaded.video_path:
        clip = Path(downloaded.video_path)
        return video(clip, downloaded.width, downloaded.height, downloaded.duration)
    if isinstance(downloaded, (ImageFile, LivePhotoFile)):
        return picture(path)
    if isinstance(downloaded, AniFile):
        with path.open("rb") as file:
            gif = file.read(4) == b"GIF8"  # some "GIFs" are MP4 videos
        if gif:
            return picture(path)
        return video(path, downloaded.width, downloaded.height, downloaded.duration, "animation")
    return [entry("document", path)]  # music


def too_large(size: int, limit: int) -> str:
    known = f"{size / 1024 / 1024:.0f} MB，" if size else ""
    return f"文件太大，发不到 Telegram（{known}上限 {limit // 1024 // 1024} MB）"


def sizes(directory: Path) -> list[tuple[str, int]]:
    """The files under the folder and their sizes. One that is renamed or removed meanwhile is left out."""
    found: list[tuple[str, int]] = []
    for folder, _, names in os.walk(directory):
        for name in names:
            path = os.path.join(folder, name)
            try:
                found.append((path, os.stat(path).st_size))
            except FileNotFoundError:
                pass
    return sorted(found)


async def within[T](download: Awaitable[T], directory: Path, limit: int) -> T:
    """``download``, given up as soon as a file under ``directory`` is over the limit. ParseHub counts no bytes for
    yt-dlp's files, and a response need not say its length."""
    task = asyncio.ensure_future(download)
    while not (await asyncio.wait([task], timeout=1))[0]:
        if any(size > limit for _, size in sizes(directory)):
            task.cancel()  # ParseHub ends its yt-dlp on this
            await asyncio.wait([task])
            raise TooLarge(0)
    return task.result()


async def cover(ref: AnyMediaRef, target: Path, proxy: str | None) -> list[File]:
    """The still picture of a video that cannot be sent; none if there is none or it cannot be had."""
    from parsehub.utils.downloader import download

    if not ref.thumb_url:
        return []
    try:
        return picture(Path(await download(ref.thumb_url, target, proxy=proxy)))
    except Exception:  # noqa: BLE001 - the note stands without it
        return []


async def thumbnail(ref: AnyMediaRef, target: Path, proxy: str | None) -> str:
    """The platform's own cover of a video, as Telegram takes a thumbnail: a JPEG of at most 320 pixels. Without one it
    is the video's first frame, often black, for a video over 10 MB; a smaller one Telegram reads itself. "" if there is
    no cover or it cannot be had."""
    from parsehub.utils.downloader import download
    from PIL import Image

    if not ref.thumb_url:
        return ""
    try:
        path = Path(await download(ref.thumb_url, target, proxy=proxy))
        with Image.open(path) as image:
            small = image.convert("RGB")
        small.thumbnail((320, 320))
        small.save(path, "JPEG")
    except Exception:  # noqa: BLE001 - the video goes without it
        return ""
    return str(path)


def patch_bilibili() -> dict[str, Any]:
    """Bilibili answers for a video with 412 to a client without the buvid cookies, which ParseHub 2.4.15 does not send.

    Also keep what Bilibili answers about the post, of which ParseHub passes on only title, text and files: the dict
    that is returned gets it under ``video``, ``dynamic`` or ``music``.
    """
    from parsehub.provider_api.bilibili import BiliAPI, BiliDynamic

    info, song, parse = BiliAPI.get_video_info, BiliAPI.get_music_info, BiliDynamic.parse
    seen: dict[str, Any] = {}

    async def once(api: BiliAPI, url: str) -> object:
        b3, b4 = await api.get_buvid()
        api._get_client().cookies.update({"buvid3": b3, "buvid4": b4})
        return await info(api, url)

    async def retried(api: BiliAPI, url: str) -> object:
        # Now and then the answer is 412 with them too, and the next request, with new ones, passes.
        for _ in range(ATTEMPTS - 1):
            try:
                return await once(api, url)
            except Exception as error:  # noqa: BLE001 - ParseHub raises a plain Exception for it
                if "风控" not in str(error):
                    raise
                await api.aclose()
        return await once(api, url)

    async def video_info(api: BiliAPI, url: str) -> object:
        answer = cast("dict[str, Any]", await retried(api, url))
        if data := answer.get("data"):
            seen["video"] = data["View"]
        return answer

    async def music_info(api: BiliAPI, url: str) -> object:
        answer = await song(api, url)
        if data := answer.get("data"):
            seen["music"] = data
        return answer

    def dynamic(data: dict[str, Any]) -> BiliDynamic:
        seen.setdefault("dynamic", data["item"])  # the first is the post, a later one what it forwards
        return parse(data)

    # The methods are replaced on purpose.
    setattr(BiliAPI, "get_video_info", video_info)  # noqa: B010
    setattr(BiliAPI, "get_music_info", music_info)  # noqa: B010
    setattr(BiliDynamic, "parse", dynamic)  # noqa: B010
    return seen


async def fetch(request: Request) -> Result:
    import httpx
    from parsehub import ParseHub
    from parsehub.types import AniRef, Platform, RichTextParseResult
    from parsehub.utils.helpers import UA, match_url

    url, directory, limit = request.get("url", ""), Path(request.get("dir", "")), request.get("limit", 0)
    proxy = request.get("proxy")
    hub = ParseHub()
    platform = hub.get_platform(url)
    # ParseHub picks a link out of the string once more, which need not be all of it, and asks that one.
    asked = match_url(url) or url
    if not platform or platform.id != request.get("platform") or not own_host(asked, DOMAINS.get(platform.id, ())):
        raise OtherHost
    # ParseHub fetches many files without headers of its own. Tencent is to see a browser, not httpx; others, such as
    # Weibo's picture server, refuse a browser that does not come from their own pages.
    if platform in (Platform.WEIXIN, Platform.WEIXIN_CHANNELS):
        httpx._client.USER_AGENT = UA
    seen = patch_bilibili()
    result: AnyParseResult = await hub.parse(url, proxy=proxy, cookie=request.get("cookie"))
    refs: list[AnyMediaRef] = (
        list(result.media) if isinstance(result.media, Sequence) else [result.media] if result.media else [])
    markdown = result.markdown_content if isinstance(result, RichTextParseResult) else ""
    link = result.raw_url or url
    content = "" if markdown else cleaned(result.content)
    card, forwarded = None, None
    if platform is Platform.BILIBILI:
        card, forwarded = bilibili_post(seen, link, result.title, content, refs)

    async def progress(current: int, total: int, unit: str, *args: object, **kwargs: object) -> None:
        if unit == "bytes" and total > limit:
            raise TooLarge(total)

    for ref in refs:
        # Weibo's GIFs are MP4 files, which ParseHub 2.4.15 saves as .gif and then fails to read as pictures.
        if isinstance(ref, AniRef) and ".mp4" in ref.url:
            ref.ext = "mp4"

    gate = asyncio.Semaphore(4)  # as many files at a time as ParseHub takes
    failed: list[str] = []

    async def one(number: int, ref: AnyMediaRef) -> AnyMediaFile | str:
        """The file, or the note that takes its place. Each is downloaded as a post of its own: ParseHub reports the
        bytes of a single file only, gives up a whole post for one file, and can so repeat just that one."""
        post = copy.copy(result)
        post.media = ref
        kind = ""
        async with gate:
            for attempt in range(ATTEMPTS):
                folder = directory / f"{number:03}-{attempt}"
                try:
                    download = post.download(folder, callback=progress, proxy=proxy)
                    media = (await within(download, folder, limit)).media
                    return media[0] if isinstance(media, Sequence) else media
                except TooLarge as error:
                    shutil.rmtree(folder, ignore_errors=True)
                    return too_large(cast(int, error.args[0]), limit)
                except Exception as error:  # noqa: BLE001 - whatever it is, the rest of the post is sent
                    shutil.rmtree(folder, ignore_errors=True)
                    kind = type(error).__name__
        failed.append(kind)
        return NOT_HAD

    downloaded = await asyncio.gather(*(one(number, ref) for number, ref in enumerate(refs)))
    files: list[File] = []
    shown: list[list[int | str]] = []
    for number, (ref, item) in enumerate(zip(refs, downloaded)):
        note, prepared = item if isinstance(item, str) else "", list[File]()
        if not isinstance(item, str):
            try:
                prepared = prepare(item)
            except Exception as error:  # noqa: BLE001 - a file that cannot be read is like one that cannot be had
                failed.append(type(error).__name__)
                note = NOT_HAD
            else:
                if (size := max(file["size"] for file in prepared)) > limit:
                    note = too_large(size, limit)
                elif prepared[0]["kind"] == "video":
                    prepared[0]["thumbnail"] = await thumbnail(ref, directory / f"thumbnail-{number}.jpg", proxy)
        if note:
            prepared = await cover(ref, directory / f"cover-{number}.jpg", proxy)
        shown.append([*([note] if note else []), *range(len(files), len(files) + len(prepared))])
        files.extend(prepared)
    fold = None
    if card:
        pinned = await pinned_comment(*card["comments"], proxy)
        blocks = card_blocks(card, shown, forwarded, pinned)
    else:
        by_url = {address: index for index, ref in enumerate(refs) for address in (ref.url, *ref.backup_urls)}
        name = result.platform.display_name if result.platform else ""
        blocks, fold = message(result.title, content, markdown, by_url, shown, link, name)
    return Result(title=result.title, url=link, blocks=blocks, fold=fold, files=files, failed=failed)


def patterns() -> list[tuple[str, str]]:
    """For each platform its id and the pattern that its links match."""
    from parsehub import ParseHub

    return [(parser.__platform__.id, parser.__match__) for parser in ParseHub().parsers
            if parser.__platform__ and parser.__match__]


def kill_tree(pid: int) -> None:
    """Kill the process and all it has started, also what has a session of its own, as ParseHub's yt-dlp has."""
    children: dict[int, list[int]] = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            parent = int(stat.read_text().rsplit(")", 1)[1].split()[1])
        except OSError:
            continue
        children.setdefault(parent, []).append(int(stat.parent.name))
    found = [pid]
    for process in found:
        found.extend(children.get(process, []))
    for process in reversed(found):  # the process itself last: it may be the caller
        try:
            os.kill(process, signal.SIGKILL)
        except ProcessLookupError:
            pass


def end_with_parent(pipe: Callable[[], str]) -> None:
    """The middleware holds our stdin open. If EFB is killed, stop with all that was started here."""

    def watch() -> None:
        pipe()
        kill_tree(os.getpid())

    threading.Thread(target=watch, daemon=True).start()


def main() -> None:
    # Out of memory, the kernel is to take this process or one it starts, which inherit the score, and not EFB.
    with contextlib.suppress(OSError):  # there is no /proc outside Linux
        Path("/proc/self/oom_score_adj").write_text("1000")
    if sys.argv[1:] == ["platforms"]:
        print(json.dumps(patterns()))
        return
    request = cast(Request, json.loads(sys.stdin.readline()))
    end_with_parent(sys.stdin.read)
    try:
        answer: object = asyncio.run(fetch(request))
    except Exception as error:  # noqa: BLE001 - its kind goes to EFB's log; the address and the text stay here
        answer = {"error": type(error).__name__}
    Path(request.get("dir", ""), "result.json").write_text(json.dumps(answer), "utf-8")


if __name__ == "__main__":
    main()
