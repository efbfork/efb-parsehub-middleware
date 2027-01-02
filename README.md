# efb-parsehub-middleware

EFB middleware that shows the post behind a shared link as a Telegram rich message, for
[EFB Telegram Master](https://github.com/Ovler-Young/efb-telegram-master) (the `dev` branch of this fork). Posts are
read with [ParseHub](https://github.com/z-mio/ParseHub), which knows Bilibili, Xiaohongshu, Weibo, Zhihu, Douyin, X,
YouTube, WeChat articles and others.

When a message from QQ, WeChat or another slave channel holds a link to one of these platforms' own domains, the message
itself goes to Telegram as usual. The post follows it in the same chat or topic:

- The title in bold, the text (a long one folded), pictures and videos, and a link to the source. An article keeps its
  pictures in their places.
- A Bilibili post looks as [telegram-bili-feed-helper](https://github.com/simonsmh/telegram-bili-feed-helper) sends it:
  pictures or video first, then the title as a link to the post, the author, and folded blocks with the description,
  the counts and date (in Beijing time) and the pinned comment. A forwarding dynamic has the words and pictures of what
  it forwards.
- A video over 10 MB has the platform's cover as its preview, with an ETM that keeps thumbnails; Telegram takes the
  first frame of a smaller one itself.
- It is a message of its own. Text aggregation and pictures in a row never merge anything into it. It replies to the
  message with the link if ETM has sent that one by then, and it makes no sound.
- A post too long or too large for one Telegram message continues in the next. Each holds at most 32,768 characters of
  text, 34,996 bytes of HTML with its tags and addresses (about 11,600 Chinese characters), 500 blocks, 50 files and
  5 GIFs, and no more bytes of files than your Bot API server takes.
- A file over the upload limit (50 MB, or 2000 MB with `local_tdlib_api`) is left out, with a note and, where there is
  one, its cover. The same goes for a file that cannot be downloaded after several attempts. The rest of the post is
  sent.
- Pictures too large for Telegram are shrunk, very long screenshots cut into pieces. A picture over 200 megapixels is
  sent as a file.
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

Nothing is required, but some platforms give no posts without settings:

- Zhihu needs the cookie of a signed-in account, with `d_c0` in it.
- WeChat Channels needs a cookie of [yuanbao.tencent.com](https://yuanbao.tencent.com).
- YouTube refuses the addresses of many servers ("Sign in to confirm you're not a bot"). A proxy or a cookie gets past
  that.

Add them under the platform's ParseHub id to `<EFB data>/profiles/<profile>/parsehub.preview/config.yaml`:

```yaml
zhihu:
  cookie: "d_c0=...; z_c0=..."
weixin_channels:
  cookie: "..."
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
`uv lock --script efb_parsehub/fetch.py`. Then check the two places in `fetch.py` that make up for faults in this
version (Bilibili videos and Weibo GIFs), and the methods of its Bilibili client whose answers
`patch_bilibili` keeps, and give a platform it adds its domains in `DOMAINS`; without them its links
are not taken.
