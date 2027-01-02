"""Matching, escaping, splitting, the upload limit, and that a restart neither loses a post nor brings it twice."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace

import efb_parsehub
import pytest
from efb_parsehub import Interrupted, ParseHubMiddleware, links, pack
from efb_parsehub.fetch import File, TooLarge, article_blocks, card_blocks, message, picture, video_card, within
from efb_telegram_master.outbound import RICH_MEDIA_KEY, RICH_MEDIA_TAGS
from ehforwarderbot import coordinator
from ehforwarderbot.chat import GroupChat
from ehforwarderbot.message import LinkAttribute
from PIL import Image


def said(text: str, card: str = "") -> SimpleNamespace:
    return SimpleNamespace(text=text, attributes=LinkAttribute("t", "d", None, card) if card else None)


def test_links_end_where_chinese_or_punctuation_starts() -> None:
    text = "看这个https://xhslink.com/a/Ab1，复制 (https://x.com/a/status/1?s=20). https://xhslink.com/a/Ab1"
    assert links(said(text)) == ["https://xhslink.com/a/Ab1", "https://x.com/a/status/1?s=20"]


def test_an_article_card_is_left_to_instant_view() -> None:
    article = "https://mp.weixin.qq.com/s/abc"
    assert links(said(article, card=article)) == []
    assert links(said(f"读 {article}")) == [article]
    assert links(said("", card="https://www.bilibili.com/video/BV1")) == ["https://www.bilibili.com/video/BV1"]


def test_everything_from_the_post_is_escaped() -> None:
    blocks, _ = message("<i>t</i>", 'a <tg-media/> & "b"', "", {}, [], 'https://x/?a=1&b="', "<P>")
    assert blocks == [
        "<p><b>&lt;i&gt;t&lt;/i&gt;</b></p>",
        '<p>a &lt;tg-media/&gt; &amp; "b"</p>',
        '<p><a href="https://x/?a=1&amp;b=&quot;">▎&lt;P&gt;</a></p>',
    ]


def test_a_bilibili_video_has_its_files_first_and_everything_from_it_escaped() -> None:
    view = {"bvid": "BV1", "aid": 2, "title": "<t>", "desc": "<d>", "owner": {"name": "<n>", "mid": 3},
            "pages": [{}, {}], "stat": {"view": 12345}, "pubdate": 1, "ctime": 1}
    blocks = card_blocks(video_card(view, "https://www.bilibili.com/video/BV1?p=2"), [[0], ["too large"]], None,
                         ("<c>", 4, "a\n<tg-media/>"))
    assert blocks == [
        0, "<p>too large</p>",
        '<p><a href="https://www.bilibili.com/video/BV1?p=2">&lt;t&gt;</a></p>',
        "<blockquote expandable>&lt;d&gt;</blockquote>",
        '<p><a href="https://space.bilibili.com/3">@&lt;n&gt;</a>:</p>',
        ("<blockquote expandable>发布视频<br>第2P/共2P<br>播放量:1.23万 弹幕:0 评论:0<br>点赞:0 投币:0 收藏:0 转发:0<br>"
         "发布日期:1970-01-01 08:00:01</blockquote>"),
        ('<blockquote expandable>🔝&gt; <a href="https://space.bilibili.com/4">@&lt;c&gt;</a>:<br>a<br>&lt;tg-media/&gt;'
         "</blockquote>"),
    ]


def test_article_keeps_pictures_in_their_places_and_loses_no_markup_balance() -> None:
    source = """## Head

before **bold ![a](https://img/1.jpg) more** after <script>x()</script>

[![linked](https://img/2.jpg)](https://site/)

- one <img src="https://img/3.jpg">
- [two](javascript:alert(1))

| a | b |
|---|---|
| 1 | <tg-media/> |
"""
    refs = {f"https://img/{number}.jpg": number - 1 for number in (1, 2, 3)}
    assert article_blocks(source, refs) == [
        "<h2>Head</h2>",
        "<p>before <b>bold </b></p>", 0, "<p><b> more</b> after</p>",
        1,
        "<ul><li>one </li><li>two</li></ul>", 2,
        "<table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td></td></tr></table>",
    ]


def test_long_text_is_folded_and_an_unused_file_follows() -> None:
    blocks, fold = message("", "line\n" * 20, "", {}, [[0], ["too large"]], "u", "P")
    assert blocks[0] == "<blockquote expandable>" + "line<br>" * 20 + "</blockquote>"
    assert blocks[1:3] == [0, "<p>too large</p>"] and fold is None


def photo(size: int = 1, kind: str = "photo") -> File:
    return File(kind=kind, path="p", size=size, width=1, height=1, duration=0, thumbnail="")


def test_pack_continues_at_telegrams_limits() -> None:
    files = [photo() for _ in range(120)]
    parts = pack(["<p>title</p>", *range(120), "<p>source</p>"], None, files, 10**9)
    assert [len(used) for _, used in parts] == [50, 50, 20]
    assert all(html.count("<tg-media/>") == len(used) for html, used in parts)
    assert parts[0][0].startswith("<p>title</p>") and parts[-1][0].endswith("<p>source</p>")
    assert [len(used) for _, used in pack([0, 1, 2], None, [photo(6)] * 3, 10)] == [1, 1, 1]
    assert [len(used) for _, used in pack(list(range(7)), None, [photo(kind="animation")] * 7, 99)] == [5, 2]


def test_pack_folds_each_part_of_a_long_article() -> None:
    body = [f"<p>{number}{'x' * 20000}</p>" for number in range(3)]
    parts = pack(["<p>title</p>", *body, "<p>source</p>"], (1, 4), [], 10)
    assert len(parts) == 3
    assert all(len(html) <= 32768 and html.count("<blockquote expandable>") == html.count("</blockquote>") == 1
               for html, _ in parts)
    assert parts[-1][0].endswith("</blockquote><p>source</p>")
    assert "".join(html for html, _ in parts).count("x" * 20000) == 3
    chinese = ["<p>" + "长" * 4000 + "</p>"] * 3  # 36,000 bytes, of which Telegram would drop the end
    assert [len(html.encode()) <= 32768 for html, _ in pack(chinese, None, [], 10)] == [True, True]


def test_pack_counts_the_html_as_etm_sends_it() -> None:
    def sent(html: str, kind: str) -> str:  # what ETM makes of it
        tag = RICH_MEDIA_TAGS[efb_parsehub.MEDIA[kind]]
        for number in range(html.count("<tg-media/>")):
            html = html.replace("<tg-media/>", tag.format(number), 1)
        return f"<tg-collage>{html}</tg-collage>".replace("\n", "<br/>")

    files = [photo(kind="document") for _ in range(50)]
    text = ["<p>" + "长" * 3600 + "</p>", "<pre>" + "x\n" * 1000 + "</pre>"]  # about 33,000 bytes queued
    parts = pack([*text * 2, *range(50)], None, files, 10**9)
    assert len(parts) > 1 and all(len(sent(html, "document").encode()) <= 34996 for html, _ in parts)
    assert sum(len(used) for _, used in parts) == 50
    ascii_text = ["<p>" + "a" * 11000 + "</p>"] * 3  # 33,000 characters in fewer bytes than the limit
    assert [html.count("<p>") for html, _ in pack(ascii_text, None, [], 10)] == [2, 1]


class Database:
    """ETM's message log, with the messages that reached Telegram before."""

    def __init__(self) -> None:
        self.logged: set[str] = set()

    def get_source_message_logs(self, origin: str, source: str) -> list[str]:
        return [source] if source in self.logged else []


@pytest.fixture
def channel(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    master = SimpleNamespace(db=Database(), slave_messages=SimpleNamespace(is_silent=lambda message: False))
    monkeypatch.setattr(coordinator, "master", master, raising=False)
    monkeypatch.setattr(efb_parsehub.utils, "get_data_path", lambda module: tmp_path)
    monkeypatch.setattr(efb_parsehub.utils, "get_config_path", lambda module: tmp_path / "config.yaml")
    monkeypatch.setattr(ParseHubMiddleware, "warm_up", lambda self: None)
    monkeypatch.setattr(efb_parsehub, "connection_scope", lambda database: __import__("contextlib").nullcontext())
    return master


def arriving(master: SimpleNamespace, uid: str = "1") -> SimpleNamespace:
    chat = SimpleNamespace(module_id="slave", uid="chat", module_name="s", name="c", alias=None)
    return SimpleNamespace(uid=uid, text="https://x.com/a/status/1", attributes=None, chat=chat, edit=False,
                           author=SimpleNamespace(uid="friend", name="Friend", alias="F"), deliver_to=master)


def test_a_link_survives_a_restart_and_comes_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                  channel: SimpleNamespace) -> None:
    started: list[Path] = []
    monkeypatch.setattr(ParseHubMiddleware, "start", lambda self, job: started.append(job))
    monkeypatch.setattr(efb_parsehub, "chat_id_to_str", lambda chat: "slave chat")
    ParseHubMiddleware().process_message(arriving(channel))
    (job,) = started
    assert json.loads(job.read_text())["url"] == "https://x.com/a/status/1"
    (tmp_path / "work" / job.stem).mkdir(parents=True)  # EFB is killed during the fetch

    restarted = ParseHubMiddleware()
    assert started == [job, job] and not (tmp_path / "work").exists()
    restarted.process_message(arriving(channel))  # the slave channel delivers the message again
    assert len(started) == 2

    job.unlink()  # the post was sent
    channel.db.logged.add("1")
    restarted.process_message(arriving(channel))
    assert len(started) == 2 and not list((tmp_path / "jobs").iterdir())


def test_a_job_stays_only_when_it_was_interrupted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                  channel: SimpleNamespace) -> None:
    monkeypatch.setattr(ParseHubMiddleware, "platform", lambda self, url: "twitter")
    middleware = ParseHubMiddleware()
    job = tmp_path / "jobs" / "k.json"

    def outcome(fetch: object) -> bool:
        job.write_text(json.dumps({"url": "u"}))
        monkeypatch.setattr(middleware, "fetch", fetch)
        middleware.run(job)
        return job.exists()

    def interrupted(*args: object) -> None:
        raise Interrupted

    def broken(*args: object) -> None:
        raise ValueError

    assert outcome(interrupted)
    assert not outcome(lambda *args: {"error": "ParseError"})
    assert not outcome(broken)


def test_pictures_stay_photos_within_telegrams_bounds(tmp_path: Path) -> None:
    def shown(width: int, height: int) -> list[tuple[str, int, int]]:
        path = tmp_path / f"{width}x{height}.jpg"
        Image.new("RGB", (width, height)).save(path)
        return [(file["kind"], file["width"], file["height"]) for file in picture(path)]

    assert shown(800, 600) == [("photo", 800, 600)]
    assert shown(6000, 8000) == [("photo", 1920, 2560)]  # not a file box
    assert shown(3000, 100) == [("document", 3000, 100)]  # no photo is that flat
    pieces = shown(1000, 7000)  # a long screenshot, readable in pieces that overlap
    assert [kind for kind, _, _ in pieces] == ["photo"] * 4
    assert sum(height for _, _, height in pieces) == 7000 + 3 * 100


def test_a_link_is_taken_only_for_a_platforms_own_host(channel: SimpleNamespace) -> None:
    middleware = ParseHubMiddleware()
    middleware._patterns = [(platform, re.compile(pattern)) for platform, pattern in [  # ParseHub's
        ("xhs", r"^(http(s)?://)?.+(xiaohongshu|xhslink|rednote).(com|cn)/.+"),
        ("youtube", r"^(http(s)?://).*youtu(be|.be)?(\.com)?/(?!(live|post))(?!@).+")]]
    for url in ("https://www.xiaohongshu.com/explore/a1", "http://xhslink.com/a/Ab1", "https://www.rednote.com/x/y"):
        assert middleware.platform(url) == "xhs", url
    assert middleware.platform("https://youtu.be/abc") == "youtube"
    for url in ("http://127.0.0.1:8000/xiaohongshu.com/explore/a1", "https://evil.com/?u=xhslink.com/a",
                "https://xiaohongshu.com.evil.com/explore/a1", "https://evilxiaohongshu.com/explore/a1",
                "https://xiaohongshu.com@evil.com/explore/a1", "https://evil.com\\@xiaohongshu.com/explore/a1",
                "http://127.0.0.1/youtube.com/watch?v=1", "evil.com/xiaohongshu.com/explore/a1", "http://[x.youtu.be/a"):
        assert middleware.platform(url) is None, url


def test_a_download_is_given_up_once_a_file_is_over_the_limit(tmp_path: Path) -> None:
    async def endless() -> None:  # a server that names no length
        with (tmp_path / "video.part").open("wb") as file:
            while True:
                file.write(b"x" * 100)
                file.flush()
                await asyncio.sleep(0.05)

    async def short() -> str:
        return "done"

    async def run() -> str:
        with pytest.raises(TooLarge):
            await within(endless(), tmp_path, 1000)
        size = (tmp_path / "video.part").stat().st_size
        await asyncio.sleep(0.2)
        assert (tmp_path / "video.part").stat().st_size == size  # the download is no longer running
        return await within(short(), tmp_path / "other", 1000)

    assert asyncio.run(asyncio.wait_for(run(), 20)) == "done"


def test_a_resumed_job_keeps_the_senders_name(monkeypatch: pytest.MonkeyPatch, channel: SimpleNamespace) -> None:
    started: list[Path] = []
    monkeypatch.setattr(ParseHubMiddleware, "start", lambda self, job: started.append(job))
    monkeypatch.setattr(efb_parsehub, "chat_id_to_str", lambda chat: "slave chat")
    ParseHubMiddleware().process_message(arriving(channel))
    chat = GroupChat(module_id="slave", module_name="s", channel_emoji="e", uid="chat")  # the member is not listed
    author = ParseHubMiddleware.author(chat, json.loads(started[0].read_text()))
    assert (author.uid, author.name, author.alias) == ("friend", "Friend", "F")


def test_a_restart_in_the_hand_over_queues_no_part_twice(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                         channel: SimpleNamespace) -> None:
    channel.slave_messages.get_slave_msg_dest = lambda message: ("", (1, None))
    channel.db.resolve_source_member = lambda *args: None
    channel.bot_manager = SimpleNamespace(_local_mode=False)
    monkeypatch.setattr(efb_parsehub, "chat_id_to_str", lambda chat: "slave chat")
    middleware = ParseHubMiddleware()
    path = tmp_path / "jobs" / "k.json"
    job = {"sent": 0, "last": None}
    result = {"title": "t", "url": "u", "fold": None, "files": [], "failed": [], "blocks": ["<p>" + "x" * 20000 + "</p>"] * 3}
    queued: list[tuple[str, int | None]] = []

    def put(request: object, context: object, stream: object, *, first: bool) -> int:
        if len(queued) == stops_at:
            raise Interrupted
        queued.append((context.etm_msg.uid, request.predecessor_id))
        return 100 + len(queued)

    monkeypatch.setattr(middleware, "put", put)
    source = SimpleNamespace(uid="1", chat=arriving(channel).chat, author=arriving(channel).author)
    stops_at = 2
    with pytest.raises(Interrupted):
        middleware.enqueue(source, path, job, result)
    stops_at = 9
    middleware.enqueue(source, path, json.loads(path.read_text()), result)
    assert queued == [("parsehub.preview:k:0", None), ("parsehub.preview:k:1", 101), ("parsehub.preview:k:2", 102)]


def test_a_video_goes_to_etm_with_its_cover(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                             channel: SimpleNamespace) -> None:
    channel.slave_messages.get_slave_msg_dest = lambda message: ("", (1, None))
    channel.db.resolve_source_member = lambda *args: None
    channel.bot_manager = SimpleNamespace(_local_mode=False)
    monkeypatch.setattr(efb_parsehub, "chat_id_to_str", lambda chat: "slave chat")
    middleware = ParseHubMiddleware()
    (tmp_path / "v.mp4").write_bytes(b"video")
    (tmp_path / "c.jpg").write_bytes(b"cover")
    video = File(kind="video", path=str(tmp_path / "v.mp4"), size=5, width=16, height=9, duration=1,
                 thumbnail=str(tmp_path / "c.jpg"))
    result = {"title": "t", "url": "u", "fold": None, "files": [video], "failed": [], "blocks": [0]}
    sent: list[bytes] = []

    def put(request: object, context: object, stream: object, *, first: bool) -> int:
        (item,) = request.kwargs[RICH_MEDIA_KEY]
        sent.append(item.thumbnail.input_file_content.read())  # ETM copies the file while it is open
        return 1

    monkeypatch.setattr(middleware, "put", put)
    source = SimpleNamespace(uid="1", chat=arriving(channel).chat, author=arriving(channel).author)
    middleware.enqueue(source, tmp_path / "jobs" / "k.json", {"sent": 0, "last": None}, result)
    assert sent == [b"cover"]


def test_only_a_stop_of_the_service_keeps_the_job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                  channel: SimpleNamespace) -> None:
    channel.bot_manager = SimpleNamespace(_local_mode=False)
    middleware = ParseHubMiddleware()

    def ends(signal: str) -> object:
        middleware.command = ["sh", "-c", f"read line; kill -{signal} $$"]
        return middleware.fetch("u", "twitter", tmp_path / "work" / signal)

    for signal in ("TERM", "INT"):
        with pytest.raises(Interrupted):
            ends(signal)
    for signal in ("KILL", "SEGV"):  # out of memory, a crash: the same post would do it again
        assert "error" in ends(signal)
