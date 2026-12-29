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
import html
import json
import os
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast

if TYPE_CHECKING:
    from bs4.element import PageElement, Tag
    from parsehub.types import AnyMediaFile, AnyMediaRef, AnyParseResult


class Request(TypedDict, total=False):
    url: str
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


# A block is HTML, or the index of a file in ``files``. ``fold`` are the first and last+1 block of a long article.
class Result(TypedDict):
    title: str
    url: str
    blocks: list[str | int]
    fold: tuple[int, int] | None
    files: list[File]


LONG_TEXT, LONG_LINES = 500, 10  # a longer text is folded
CHUNK = 6000  # characters of one block of text; escaped, it stays under Telegram's 32768 bytes for a message
MAX_BLOCK = 30000  # bytes
# What Telegram takes as a photo: at most 10 MB, 10000 pixels in width and height together, 20 times as long as wide.
# It shrinks every photo to 2560 pixels on the longer side.
MAX_PHOTO, MAX_SIDES, MAX_RATIO = 10 * 1024 * 1024, 10000, 20
MIN_GIF = 10 * 1024  # Telegram refuses a message that shows a smaller GIF as an animation
# So a long screenshot is cut into pieces, to stay readable.
LONG_PICTURE_RATIO, LONG_PICTURE_HEIGHT, OVERLAP = 5, 2560, 100


class TooLarge(BaseException):
    """Raised through ParseHub's download, which retries every Exception, once the size of the file is known."""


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
            if isinstance(block, str) and len(block.encode()) > MAX_BLOCK:  # one huge element: keep its words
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


def ffmpeg(source: Path, target: Path, *options: str) -> bool:
    command = ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(source), *options, str(target)]
    return subprocess.run(command, check=False, stderr=subprocess.DEVNULL).returncode == 0 and target.stat().st_size > 0


def entry(kind: str, path: Path, width: int = 0, height: int = 0, duration: float = 0) -> File:
    # Some platforms give fractions of a second, which Telegram refuses.
    return File(kind=kind, path=str(path), size=path.stat().st_size, width=width, height=height,
                duration=round(duration))


def picture(path: Path) -> list[File]:
    """The picture in the forms Telegram takes it: converted to JPEG, a long one cut, or as a file."""
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = None  # long screenshots are larger than Pillow's guard against hostile files
    try:
        image = Image.open(path)
        image.load()
    except (OSError, SyntaxError, ValueError):
        converted = path.with_name(f"{path.stem}-c.jpg")
        if not ffmpeg(path, converted, "-frames:v", "1"):
            return [entry("document", path)]
        path, image = converted, Image.open(converted)
    width, height = image.size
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
    return f"文件太大，发不到 Telegram（{size / 1024 / 1024:.0f} MB，上限 {limit // 1024 // 1024} MB）"


async def cover(ref: AnyMediaRef, directory: Path, proxy: str | None) -> list[File]:
    """The still picture of a video that cannot be sent; none if there is none or it cannot be had."""
    from parsehub.errors import DownloadError
    from parsehub.utils.downloader import download

    if not ref.thumb_url:
        return []
    try:
        path = await download(ref.thumb_url, directory / "cover.jpg", proxy=proxy)
    except DownloadError:
        return []
    return picture(Path(path))


async def fetch(request: Request) -> Result:
    import httpx
    from parsehub import ParseHub
    from parsehub.types import Platform, RichTextParseResult
    from parsehub.utils.helpers import UA

    url, directory, limit = request.get("url", ""), Path(request.get("dir", "")), request.get("limit", 0)
    proxy = request.get("proxy")
    hub = ParseHub()
    # ParseHub fetches many files without headers of its own. Tencent is to see a browser, not httpx; others, such as
    # Weibo's picture server, refuse a browser that does not come from their own pages.
    if hub.get_platform(url) in (Platform.WEIXIN, Platform.WEIXIN_CHANNELS):
        httpx._client.USER_AGENT = UA
    result: AnyParseResult = await hub.parse(url, proxy=proxy, cookie=request.get("cookie"))
    refs: list[AnyMediaRef] = (
        list(result.media) if isinstance(result.media, Sequence) else [result.media] if result.media else [])

    async def progress(current: int, total: int, unit: str, *args: object, **kwargs: object) -> None:
        if unit == "bytes" and total > limit:
            raise TooLarge(total)

    files: list[File] = []
    shown: list[list[int | str]] = []
    downloaded: list[AnyMediaFile] = []
    try:
        if refs:
            media = (await result.download(directory, callback=progress, proxy=proxy)).media
            downloaded = list(media) if isinstance(media, Sequence) else [media]
    except TooLarge as error:  # known only for a post of one file
        kept = await cover(refs[0], directory, proxy)
        shown.append([too_large(cast(int, error.args[0]), limit), *range(len(kept))])
        files.extend(kept)
    for ref, item in zip(refs, downloaded):
        prepared = prepare(item)
        if (size := max(file["size"] for file in prepared)) > limit:
            prepared = await cover(ref, directory, proxy)
            note: list[int | str] = [too_large(size, limit)]
        else:
            note = []
        shown.append([*note, *range(len(files), len(files) + len(prepared))])
        files.extend(prepared)
    markdown = result.markdown_content if isinstance(result, RichTextParseResult) else ""
    by_url = {address: index for index, ref in enumerate(refs) for address in (ref.url, *ref.backup_urls)}
    platform = result.platform.display_name if result.platform else ""
    link = result.raw_url or url
    # Bilibili leaves a line "[图片]" in the text for each picture.
    content = "" if markdown else re.sub(r"(?m)^\[图片\]\n?", "", result.content).strip()
    blocks, fold = message(result.title, content, markdown, by_url, shown, link, platform)
    return Result(title=result.title, url=link, blocks=blocks, fold=fold, files=files)


def patterns() -> list[tuple[str, str]]:
    """For each platform its id and the pattern that its links match."""
    from parsehub import ParseHub

    return [(parser.__platform__.id, parser.__match__) for parser in ParseHub().parsers
            if parser.__platform__ and parser.__match__]


def end_with_parent(pipe: Callable[[], str]) -> None:
    """The middleware holds our stdin open. If EFB is killed, stop with all that was started here."""

    def watch() -> None:
        pipe()
        os.killpg(0, signal.SIGKILL)

    threading.Thread(target=watch, daemon=True).start()


def main() -> None:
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
