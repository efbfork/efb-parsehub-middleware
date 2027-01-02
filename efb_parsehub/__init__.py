"""EFB middleware that shows the post behind a shared link as a Telegram rich message.

It runs inside the EFB process next to EFB Telegram Master (ETM). A message passes on at once; each link in it that
ParseHub knows is fetched in the background by ``fetch.py``, in a process and Python environment of its own, and the
post is handed to ETM's queue as a message of its own.

For each link there is a small file in ``jobs/`` from the moment the message passes until ETM's queue has the post, so
that a restart loses none. It holds ids, the address, the sender's name, and how much of the post ETM has.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from contextlib import ExitStack
from html import unescape
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast, override

from efb_telegram_master.bot_manager import QueuedDbLogContext
from efb_telegram_master.db import database
from efb_telegram_master.db_runtime import connection_scope
from efb_telegram_master.message import ETMMsg
from efb_telegram_master.outbound import (
    RICH_MEDIA_KEY,
    RICH_MEDIA_TAGS,
    QueuePersistenceError,
    QueueRequest,
    SchedulerStoppedError,
)
from efb_telegram_master.utils import chat_id_to_str
from ehforwarderbot import Message, MsgType, coordinator, utils
from ehforwarderbot.chat import SelfChatMember
from ehforwarderbot.message import LinkAttribute
from ehforwarderbot.middleware import Middleware
from ehforwarderbot.status import MessageRemoval, Status
from ehforwarderbot.types import ChatID, InstanceID, MessageID, ModuleID
from peewee import Database
from ruamel.yaml import YAML
from telegram import InputFile, InputMedia, InputMediaAnimation, InputMediaDocument, InputMediaPhoto, InputMediaVideo
from uv import find_uv_bin

from .fetch import DOMAINS, File, Result, html_bytes, kill_tree, own_host, sizes

if TYPE_CHECKING:
    from efb_telegram_master import TelegramChannel
    from efb_telegram_master.chat import ETMChatMember, ETMChatType

__version__ = "0.1.0"

log = logging.getLogger(__name__)

FETCH = Path(__file__).with_name("fetch.py")
# Printable ASCII without < > and ": a link in Chinese text ends where the Chinese starts.
LINK = re.compile(r"https?://[!#-;=?-~]+")
TRAILING = ".,;:!?)]}'"
# Telegram's limits for one rich message. More than 32,768 characters of visible text are refused. HTML over 34,996 bytes,
# as ETM sends it with every tag and address, is cut without an error and the files after the cut are lost. 5 is the
# number of uploaded GIFs that ETM found it always takes.
MAX_FILES, MAX_CHARS, MAX_BYTES, MAX_BLOCKS, MAX_ANIMATIONS = 50, 32768, 34996, 500, 5
TAG = re.compile(r"<[^>]*>")
MEDIA = {"photo": InputMediaPhoto, "video": InputMediaVideo, "animation": InputMediaAnimation,
         "document": InputMediaDocument}
FOLD = ("<blockquote expandable>", "</blockquote>")
BLOCK_TAG = re.compile(r"<(?:li|tr|p|h[1-6]|blockquote|pre|table|ul|ol)\b")
# How a fetch ends when the service is being stopped, from uv or from nice. Another signal is a crash or the kernel
# taking memory back, which the same post would bring again after every start.
STOPPED = (-signal.SIGTERM, -signal.SIGINT, 128 + signal.SIGTERM, 128 + signal.SIGINT)
CHECK = 30  # seconds between two looks at a running fetch
# A fetch whose folder has not changed for this long hangs: ParseHub's own requests give up within seconds, and a large
# download or conversion writes all the time.
STALL = 600
# ETM's database is a peewee proxy, which forwards every call to the Database that ETM opens.
DB = cast(Database, database)


class Job(TypedDict):
    channel: str
    chat: str
    message: str
    author: str
    own: bool  # the author is the user
    name: str  # the author's name and alias, for a chat that does not list them after a restart
    alias: str | None
    url: str
    sent: int  # how many messages of the post ETM's queue has
    last: int | None  # the queue row of the last of them


class Interrupted(Exception):
    """The fetch could not be finished for a reason that passes with a restart, so the job stays."""


def links(message: Message) -> list[str]:
    attributes = message.attributes
    card = attributes.url if isinstance(attributes, LinkAttribute) else ""
    found = [link.rstrip(TRAILING) for link in LINK.findall(f"{message.text}\n{card}")]
    if "mp.weixin.qq.com" in card:  # catbaron.mp_instantview makes a page of such a card
        found = [link for link in found if "mp.weixin.qq.com" not in link]
    return list(dict.fromkeys(found))


def save(path: Path, job: Job) -> None:
    path.with_suffix(".tmp").write_text(json.dumps(job), "utf-8")
    path.with_suffix(".tmp").replace(path)


def pack(blocks: list[str | int], fold: tuple[int, int] | None, files: list[File],
         max_bytes: int) -> list[tuple[str, list[File]]]:
    """The post as messages: the HTML of each, with a slot for each of its files, and these files."""
    parts: list[tuple[str, list[File]]] = []
    pieces: list[tuple[str, bool]] = []  # each with whether it is folded
    used: list[File] = []
    text = chars = count = size = animations = 0

    def close() -> None:
        html, folding = "", False
        for piece, folded in pieces:
            if folded != folding:
                html, folding = html + FOLD[folding], folded
            html += piece
        parts.append((html + (FOLD[1] if folding else ""), list(used)))
        pieces.clear()
        used.clear()

    for position, block in enumerate(blocks):
        file = None if isinstance(block, str) else files[block]
        piece = block if isinstance(block, str) else "<tg-media/>"
        if file is None:
            length, shown = html_bytes(piece), len(unescape(TAG.sub("", piece.replace("<br>", "\n"))))
        else:  # the tag ETM puts into the slot, and at most a collage around it
            tag = RICH_MEDIA_TAGS[MEDIA[file["kind"]]].format(MAX_FILES - 1)
            length, shown = len(tag) + len("<tg-collage></tg-collage>"), 0
        number = 1 if file else max(1, len(BLOCK_TAG.findall(piece)))
        animation = 1 if file and file["kind"] == "animation" else 0
        bytes_ = file["size"] if file else 0
        if pieces and (text + length + len("".join(FOLD)) > MAX_BYTES or chars + shown > MAX_CHARS
                       or count + number >= MAX_BLOCKS
                       or len(used) + bool(file) > MAX_FILES or animations + animation > MAX_ANIMATIONS
                       or size + bytes_ > max_bytes):
            close()
            text = chars = count = size = animations = 0
        pieces.append((piece, bool(fold) and fold[0] <= position < fold[1]))
        if file:
            used.append(file)
        text, chars, count = text + length, chars + shown, count + number
        size, animations = size + bytes_, animations + animation
    close()
    return parts


class ParseHubMiddleware(Middleware):
    """Passes every message through unchanged and sends the posts behind its links after it."""

    middleware_id = ModuleID("parsehub.preview")
    middleware_name = "ParseHub link previews"
    __version__ = __version__

    def __init__(self, instance_id: InstanceID | None = None) -> None:
        super().__init__(instance_id)
        path = utils.get_config_path(self.middleware_id)
        config = (YAML(typ="safe").load(path) if path.exists() else None) or {}
        # For a platform that needs them: {platform id: {"cookie": …, "proxy": …}}
        self.settings = cast("dict[str, dict[str, str]]", config)
        data = utils.get_data_path(self.middleware_id)
        self.jobs, self.work = data / "jobs", data / "work"
        shutil.rmtree(self.work, ignore_errors=True)  # what a killed EFB left
        self.jobs.mkdir(parents=True, exist_ok=True)
        self.command = ["nice", "-n", "19", find_uv_bin(), "run", "--quiet", "--frozen", "--script", str(FETCH)]
        self.environment = {name: value for name, value in os.environ.items()
                            if name not in ("PYTHONPATH", "VIRTUAL_ENV")}
        self._patterns: list[tuple[str, re.Pattern[str]]] | None = None
        self._patterns_lock = threading.Lock()
        threading.Thread(target=self.warm_up, name="parsehub environment", daemon=True).start()
        for leftover in self.jobs.glob("*.tmp"):
            leftover.unlink()
        for job in sorted(self.jobs.glob("*.json"), key=lambda path: path.stat().st_mtime):
            self.start(job)

    @property
    def master(self) -> TelegramChannel:
        return cast("TelegramChannel", coordinator.master)

    def warm_up(self) -> None:
        """uv fetches Python's packages at the first start, not at the first link."""
        try:
            self.patterns()
        except Interrupted as error:
            log.error("ParseHub cannot be started: %s", error)

    def patterns(self) -> list[tuple[str, re.Pattern[str]]]:
        with self._patterns_lock:
            if self._patterns is None:
                done = subprocess.run([*self.command, "platforms"], capture_output=True, text=True, check=False,
                                      env=self.environment)
                if done.returncode:
                    raise Interrupted(f"exit {done.returncode}: {done.stderr[-2000:]}")
                known = cast("list[tuple[str, str]]", json.loads(done.stdout.splitlines()[-1]))
                self._patterns = [(platform, re.compile(pattern)) for platform, pattern in known]
            return self._patterns

    def platform(self, url: str) -> str | None:
        found = next((platform for platform, pattern in self.patterns() if pattern.match(url)), None)
        return found if found and own_host(url, DOMAINS.get(found, ())) else None

    @override
    def process_message(self, message: Message) -> Message | None:
        if message.deliver_to is coordinator.master and not message.edit:
            try:
                self.take(message)
            except Exception:  # the message itself has to get through
                log.exception("A message's links could not be noted")
        return message

    @override
    def process_status(self, status: Status) -> Status | None:
        # The remote chat does not have the post, so there is nothing to remove there. ETM then only marks it removed.
        if isinstance(status, MessageRemoval) and str(status.message.uid).startswith(f"{self.middleware_id}:"):
            return None
        return status

    def take(self, message: Message) -> None:
        found = links(message)
        if found and self._patterns is not None:  # before that, the job sorts them out
            found = [url for url in found if self.platform(url)]
        if not found or self.master.slave_messages.is_silent(message) is None:  # muted: not in Telegram at all
            return
        chat = chat_id_to_str(chat=message.chat)
        with connection_scope(DB):
            if self.master.db.get_source_message_logs(chat, str(message.uid)):
                return  # delivered again: it was seen before the last restart
        for url in found:
            job = Job(channel=str(message.chat.module_id), chat=str(message.chat.uid), message=str(message.uid),
                      author=str(message.author.uid), own=isinstance(message.author, SelfChatMember),
                      name=message.author.name, alias=message.author.alias, url=url, sent=0, last=None)
            key = hashlib.sha256("\0".join((chat, job["message"], url)).encode()).hexdigest()[:24]
            path = self.jobs / f"{key}.json"
            if not path.exists():
                save(path, job)
                self.start(path)

    def start(self, job: Path) -> None:
        threading.Thread(target=self.run, args=(job,), name=f"parsehub {job.stem}", daemon=True).start()

    def run(self, path: Path) -> None:
        work = self.work / path.stem
        platform = "?"
        try:
            job = cast(Job, json.loads(path.read_text("utf-8")))
            platform = self.platform(job["url"]) or ""
            if platform:
                result = self.fetch(job["url"], platform, work)
                if "error" in result:
                    log.warning("%s: the post behind a link is not shown (%s)", platform, result["error"])
                else:
                    if failed := cast(Result, result)["failed"]:
                        log.warning("%s: %d files of a post could not be had (%s)", platform, len(failed),
                                    ", ".join(sorted(set(failed))))
                    self.send(job, path, cast(Result, result))
                    log.info("%s: a post is handed to ETM", platform)
        except Interrupted:
            log.warning("%s: a fetch was interrupted; it is made again after the next start", platform)
            return
        except Exception as error:  # noqa: BLE001 - whatever it is, no post; the log names only its kind
            log.warning("%s: the post behind a link is not shown (%s)", platform, type(error).__name__)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        path.unlink(missing_ok=True)

    @property
    def max_upload(self) -> int:
        """The bytes a message may upload: a local Bot API server takes 2000 MB, Telegram's own takes 50 MB."""
        return (2000 if self.master.bot_manager._local_mode else 50) * 1024 * 1024

    def fetch(self, url: str, platform: str, work: Path) -> dict[str, object]:
        """Run ``fetch.py`` for the link and return its result."""
        work.mkdir(parents=True)
        request = {**self.settings.get(platform, {}), "url": url, "platform": platform, "dir": str(work),
                   "limit": self.max_upload}
        child = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, text=True, cwd=work, start_new_session=True,
                                 env={**self.environment, "TMPDIR": str(work)})
        assert child.stdin
        try:
            child.stdin.write(json.dumps(request) + "\n")
            child.stdin.flush()  # and stays open: fetch.py ends itself when it closes
            state, since = None, time.monotonic()
            while True:
                try:
                    child.wait(CHECK)
                    break
                except subprocess.TimeoutExpired:
                    seen = sizes(work)
                    if seen != state:
                        state, since = seen, time.monotonic()
                    elif time.monotonic() - since > STALL:
                        kill_tree(child.pid)
                        child.wait()
                        raise TimeoutError from None
        finally:
            child.stdin.close()
        if child.returncode in STOPPED:
            raise Interrupted
        if child.returncode:
            return {"error": f"exit {child.returncode}"}
        return cast("dict[str, object]", json.loads((work / "result.json").read_text("utf-8")))

    def send(self, job: Job, path: Path, result: Result) -> None:
        """Hand the post to ETM's queue, where it stays until it is sent."""
        master = self.master
        try:
            with connection_scope(DB):
                chat = master.chat_manager.get_chat(ModuleID(job["channel"]), ChatID(job["chat"]))
                if chat is None:
                    raise LookupError("the chat is gone")
                source = ETMMsg(uid=MessageID(job["message"]), chat=chat, author=self.author(chat, job),
                                type=MsgType.Text, deliver_to=master)
                self.enqueue(source, path, job, result)
        except Exception as error:
            # While ETM stops, its queue and database fail in several ways.
            if (isinstance(error, (SchedulerStoppedError, QueuePersistenceError))
                    or getattr(master, "_stop_polling_called", False) or master.bot_manager._outbound_scheduler.stopping):
                raise Interrupted from error
            raise

    @staticmethod
    def author(chat: ETMChatType, job: Job) -> ETMChatMember:
        if job["own"]:
            return chat.self or chat.add_self()
        for member in chat.members:
            if member.uid == job["author"]:
                return member
        # ETM keeps the member as it is given here, so with the name the message came with.
        return chat.add_member(name=job["name"], alias=job["alias"], uid=ChatID(job["author"]))

    def enqueue(self, source: Message, path: Path, job: Job, result: Result) -> None:
        master = self.master
        _header, (chat_id, thread) = master.slave_messages.get_slave_msg_dest(source)
        assert chat_id is not None  # a message always has a chat to go to
        origin, topic = chat_id_to_str(chat=source.chat), str(thread) if thread is not None else None
        place: dict[str, object] = {"chat_id": int(chat_id), "disable_notification": True}
        if thread is not None:
            place["message_thread_id"] = thread
        reply: dict[str, object] = {}
        try:
            linked = master.db.resolve_source_member(origin, str(source.uid), str(chat_id), topic)
        except ValueError:  # several messages show it
            linked = None
        if linked:
            reply = {"reply_to_message_id": int(linked[0].master_msg_id.split(".")[1]),
                     "allow_sending_without_reply": True}

        for number, (text, files) in enumerate(pack(result["blocks"], result["fold"], result["files"], self.max_upload)):
            if number < job["sent"]:
                continue  # ETM has it from before a restart
            # ETM records the post as a message of the link's sender, so that a reply to it reaches that chat.
            post = ETMMsg(uid=MessageID(f"{self.middleware_id}:{path.stem}:{number}"),
                          text=f"{result['title']}\n{result['url']}".strip(), chat=source.chat, author=source.author,
                          type=MsgType.Text, deliver_to=master)
            with ExitStack() as opened:  # ETM makes its own copies of the files
                media: list[InputMedia] = []
                for file in files:
                    handle = opened.enter_context(Path(file["path"]).open("rb"))
                    upload = InputFile(handle, filename=Path(file["path"]).name, read_file_handle=False)
                    if file["kind"] == "video":  # Telegram shows a large one as a square without its shape
                        preview = InputFile(opened.enter_context(Path(file["thumbnail"]).open("rb")),
                                            filename="thumbnail.jpg", read_file_handle=False
                                            ) if file["thumbnail"] else None
                        media.append(InputMediaVideo(upload, width=file["width"] or None,
                                                     height=file["height"] or None,
                                                     duration=file["duration"] or None, thumbnail=preview))
                    elif file["kind"] == "animation":
                        media.append(InputMediaAnimation(upload))
                    elif file["kind"] == "document":
                        media.append(InputMediaDocument(upload))
                    else:
                        media.append(InputMediaPhoto(upload))
                kwargs = {**place, **(reply if not number else {}), "text": text, RICH_MEDIA_KEY: media,
                          "read_timeout": 120, "write_timeout": 120, "_slave_id": origin,
                          # ETM sends a low row beside its topic's others: an upload holds up no other message.
                          "_send_mode": "low"}
                request = QueueRequest("send_message", (), kwargs, predecessor_id=job["last"])
                job["last"] = self.put(request, QueuedDbLogContext(post), (origin, int(chat_id), topic), first=not number)
            job["sent"] = number + 1
            save(path, job)

    def put(self, request: QueueRequest, context: QueuedDbLogContext, stream: tuple[str, int, str | None], *,
            first: bool) -> int:
        bot = self.master.bot_manager
        aggregation = bot.live_aggregation
        # As ETM does for a message of its own: the texts after it start anew below it, and it follows those before.
        if first and (self.master.flag("text_aggregation") or stream in aggregation.streams):
            with aggregation.independent(stream):
                aggregation.close_source_routes(stream)
                return int(bot._enqueue_requests([request], db_log_context=context)[0])
        return int(bot._enqueue_requests([request], db_log_context=context)[0])
