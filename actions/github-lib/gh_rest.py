"""GitHub REST calls and the escaping that text from a pull request needs
before it goes into a comment or a workflow command.

Used by actions/clang-tidy-review/post.py, actions/ci-status and
actions/bot-commands.
"""

import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.request

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
# Who github.token's comments are by.
BOT = "github-actions[bot]"
MAX_TEXT = 1000       # characters of one message or note
# GitHub's answers worth asking again, once: it is busy or limiting rate.
# Only for calls that do the same when made twice: a POST is not retried
# unless its caller says it is safe to make twice.
RETRY = {429, 500, 502, 503, 504}
IDEMPOTENT = {"GET", "PATCH"}
# A wait GitHub asks for beyond this is not waited out: the job has better
# use for the time, and the caller copes without the answer.
MAX_RETRY_AFTER = 30


def retry_after(e: Exception):
    """Seconds to wait before asking again after \\p e, or None."""
    if not isinstance(e, urllib.error.HTTPError):
        return 5    # no answer: the connection failed or timed out
    after = (e.headers or {}).get("Retry-After")
    # A 403 with Retry-After is GitHub's secondary rate limit.
    if e.code not in RETRY and not (e.code == 403 and after):
        return None
    wait = int(after) if after and after.isdigit() else 5
    return wait if wait <= MAX_RETRY_AFTER else None


def hidden(c: str) -> bool:
    """Control and format characters: bidi overrides, zero-width ones."""
    return unicodedata.category(c) in ("Cc", "Cf")


def code(text: str) -> str:
    """text as one inline code span: no mention, link or markup survives."""
    text = " ".join(text.split())  # a blank line would end the span
    text = "".join(c for c in text if not hidden(c))
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + "…"
    # Longer runs say nothing three backticks do not, and the fence is then
    # at most four.
    text = re.sub("`{4,}", "```", text)
    fence = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
    return f"{fence} {text} {fence}"


# GitHub links a mention, a reference, an emoji shortcode or a URL only
# within one run of text, and an HTML comment ends the run without showing:
# @<!-- -->user is not a mention. A backslash or an entity does not stop
# any of them, as GitHub's /markdown answers.
SPLIT = "<!-- -->"
# What Markdown or HTML reads as markup, escaped with a backslash; $, which
# GitHub reads as math whatever escapes or splits it, goes in a code span.
MARKUP = re.compile(r"([\\`*_\[\]<>!|~&])")
MATH = re.compile(r"\$+")
# Where to split: after @ and #, after the colon of a URL scheme or an
# emoji shortcode, after www, after the dash of GH-1 and of a reference a
# repository configures, like JIRA-12; and every six characters of a run of
# hex digits long enough to be a commit: seven with a digit and a letter,
# twelve of digits or letters alone, so "1234567" and "effaced" stay.
LINK = re.compile(r"[@#]|(?<=[A-Za-z0-9]):(?=//)|:(?=[\w+-]+:)"
                  r"|(?i:www)(?=\.)|(?<![A-Za-z0-9])[A-Za-z]+-(?=\d)")
HEX = re.compile(r"(?<![0-9A-Za-z])(?:(?=[0-9a-fA-F]*[0-9])"
                 r"(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,}"
                 r"|[0-9a-fA-F]{12,})(?![0-9A-Za-z])")
# A block a line could start: a list item, a heading, a setext underline.
LEAD = re.compile(r"^(?:(?=[-+=#])|\d+(?=[.)]))")


def inert(text: str) -> str:
    """text as Markdown that shows it as it is, on one line: it cannot
    mention, reference, link, format or reorder. At most about MAX_TEXT
    characters of it."""
    text = "".join(c for c in " ".join(text.split()) if not hidden(c))
    cut = len(text) > MAX_TEXT
    text = text[:MAX_TEXT]
    text = MARKUP.sub(r"\\\1", text)
    text = LEAD.sub(lambda m: m[0] + "\\", text)
    text = HEX.sub(lambda m: SPLIT.join(m[0][i:i + 6]
                                        for i in range(0, len(m[0]), 6)),
                   text)
    text = LINK.sub(lambda m: m[0] + SPLIT, text)
    # Last: a code span's backticks are not to be escaped, and the splits
    # keep them from joining an escaped one's; none first on the line,
    # which would make it an HTML block.
    text = MATH.sub(lambda m: SPLIT * bool(m.start()) + f"`{m[0]}`{SPLIT}",
                    text)
    return text + "…" * cut


def escape(text: str, prop: bool = False) -> str:
    """text as a workflow command's message, or with prop, a property."""
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


class GitHub:
    """Calls under /repos/<repo>/, or from the API root for a path that
    starts with a slash."""

    def __init__(self, repo: str, token: str):
        self.repo, self.token = repo, token

    def call(self, method: str, path: str, body=None, retry=True,
             safe=False):
        """\\p safe: made twice, the call does what it does once."""
        url = API + (path if path.startswith("/")
                     else f"/repos/{self.repo}/{path}")
        req = urllib.request.Request(
            url, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read() or b"null")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            wait = retry_after(e) if retry and (
                safe or method in IDEMPOTENT) else None
            if wait is None:
                raise
            time.sleep(wait)
            return self.call(method, path, body, retry=False)

    def all(self, path: str, key: str = "") -> list:
        """Every page of a list, or of the list under \\p key."""
        out, page = [], 1
        while True:
            got = self.call("GET", f"{path}?per_page=100&page={page}")
            got = got[key] if key else got
            out += got
            if len(got) < 100:
                return out
            page += 1
