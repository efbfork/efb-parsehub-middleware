"""Matching, escaping, splitting, and that a restart neither loses a post nor brings it twice."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import efb_parsehub
import pytest
from efb_parsehub import Interrupted, ParseHubMiddleware, links, pack
from efb_parsehub.fetch import File, article_blocks, message, picture
from ehforwarderbot import coordinator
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
    return File(kind=kind, path="p", size=size, width=1, height=1, duration=0)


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
                           author=SimpleNamespace(uid="friend"), deliver_to=master)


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
