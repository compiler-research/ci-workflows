"""GitHub REST calls and the escaping that text from a pull request needs
before it goes into a comment or a workflow command.

Used by actions/clang-tidy-review/post.py.
"""

import json
import os
import re
import unicodedata
import urllib.request

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
# Who github.token's comments are by.
BOT = "github-actions[bot]"
MAX_TEXT = 1000       # characters of one message or note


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


def escape(text: str) -> str:
    """text as a workflow command's message."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


class GitHub:
    def __init__(self, repo: str, token: str):
        self.repo, self.token = repo, token

    def call(self, method: str, path: str, body=None):
        req = urllib.request.Request(
            f"{API}/repos/{self.repo}/{path}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read() or b"null")

    def all(self, path: str) -> list:
        out, page = [], 1
        while True:
            got = self.call("GET", f"{path}?per_page=100&page={page}")
            out += got
            if len(got) < 100:
                return out
            page += 1
