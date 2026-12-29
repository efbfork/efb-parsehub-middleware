# efb-parsehub-middleware

EFB middleware that shows the post behind a shared link as a Telegram rich message, for
[EFB Telegram Master](https://github.com/Ovler-Young/efb-telegram-master) (the `dev` branch of this fork). Posts are
read with [ParseHub](https://github.com/z-mio/ParseHub), which knows Bilibili, Xiaohongshu, Weibo, Zhihu, Douyin, X,
YouTube, WeChat articles and others.

When a message from QQ, WeChat or another slave channel holds such a link, the message itself goes to Telegram as
usual. The post follows it in the same chat or topic:

- The title in bold, the text (a long one folded), pictures and videos, and a link to the source. An article keeps its
  pictures in their places.
- It is a message of its own. Text aggregation and pictures in a row never merge anything into it. It replies to the
  message with the link if ETM has sent that one by then, and it makes no sound.
- A post too long or too large for one Telegram message continues in the next: at most 32,768 bytes of text, 50 files
  and 5 GIFs each, and the upload limit of your Bot API server.
- A file over the upload limit (50 MB, or 2000 MB with `local_tdlib_api`) is left out, with a note and, for a video,
  its cover. Pictures too large for Telegram are shrunk, very long screenshots cut into pieces.
- A link that cannot be read leaves nothing in the chat, only a line in the log.
- A muted chat gets no post. Edited messages and links you send from Telegram are left alone. A WeChat article card
  is left to [mp-instantview](https://github.com/efbfork/efb-mp-instantview-middleware).
- A reply to the post in Telegram goes to the chat the link came from. `/rm` only marks it removed in Telegram, as the
  chat does not have it.
- A restart loses no post: each link is noted until ETM's queue has its post. What was being downloaded is fetched
  again after the next start.

Posts are sent beside the other messages of the chat, so a large video never holds them up. A text that arrives while
it uploads can therefore appear above the post.

## Install

```bash
pip install git+https://github.com/efbfork/efb-parsehub-middleware
```

Then add it to `middlewares` in your profile's `config.yaml`, after middlewares that block or rewrite messages:

```yaml
middlewares:
  - parsehub.preview
```

ParseHub needs Python 3.12 and packages that do not fit into EFB's environment. The middleware runs it with
[uv](https://docs.astral.sh/uv/) (installed with it) in an environment of its own, at low priority, one process for
each link. uv fetches Python 3.12 and the packages the first time EFB starts with the plugin, about 400 MB in uv's cache.
`ffmpeg` has to be on EFB's `PATH`.

## Configure

Nothing is required. For a platform that needs a cookie or a proxy, add it under its ParseHub id to
`<EFB data>/profiles/<profile>/parsehub.preview/config.yaml`:

```yaml
zhihu:
  cookie: "z_c0=..."
youtube:
  proxy: "http://127.0.0.1:7890"
```

## Development

```bash
uv sync
uv run pytest
uv run pyrefly check
```

`efb_parsehub/fetch.py` runs in the other environment and is checked against it:

```bash
uv sync --script efb_parsehub/fetch.py
uv run pyrefly check efb_parsehub/fetch.py --python-interpreter-path "$(uv python find --script efb_parsehub/fetch.py)"
```

To move to another ParseHub version, change it in the header of `fetch.py` and run
`uv lock --script efb_parsehub/fetch.py`.
