#!/usr/bin/env python3
"""Unit tests for artifact.py: a hostile artifact gets nothing read."""

import io
import stat
import sys
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import artifact  # noqa: E402

DATA = b'{"blind": [], "observed": ["S.A"]}\n' * 100
RUN = {"id": 5, "path": ".github/workflows/ci.yml",
       "repository": {"full_name": "o/r"}}


def zipped(*members, mode=stat.S_IFREG | 0o644):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members:
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            zf.writestr(info, data)
    return buf.getvalue()


class FakeGitHub:
    repo, token = "o/r", "secret-token"

    def __init__(self, arts):
        self.arts, self.paths = arts, []

    def call(self, method, path, body=None):
        self.paths.append(path)
        return {"artifacts": self.arts}


def art(size=100, name="observes-summary", **kw):
    return dict({"id": 9, "name": name, "size_in_bytes": size,
                 "expired": False}, **kw)


class TestCheckRun(unittest.TestCase):
    def test_only_the_expected_workflow_of_this_repository(self):
        self.assertTrue(artifact.check_run(RUN, "o/r",
                                           ".github/workflows/ci.yml"))
        for run, workflow in (
                (RUN, ""),
                (dict(RUN, path=".github/workflows/evil.yml"),
                 ".github/workflows/ci.yml"),
                (dict(RUN, repository={"full_name": "fork/r"}),
                 ".github/workflows/ci.yml")):
            with self.assertRaises(artifact.Refused):
                artifact.check_run(run, "o/r", workflow)


class TestMember(unittest.TestCase):
    def test_the_one_member(self):
        self.assertEqual(artifact.member(zipped(("summary.json", DATA)),
                                         "summary.json"), DATA)
        # A zip made on Windows carries no Unix mode.
        self.assertEqual(artifact.member(
            zipped(("summary.json", DATA), mode=0), "summary.json"),
            DATA)

    def test_refused(self):
        bad = {
            "symlink": zipped(("summary.json", "/etc/passwd"),
                              mode=stat.S_IFLNK | 0o777),
            "two": zipped(("summary.json", DATA), ("x", b"")),
            "path": zipped(("../summary.json", DATA)),
            "other": zipped(("other.json", DATA)),
            "big": zipped(("summary.json", b" " * (artifact.MAX + 1))),
            "not a zip": b"PK\x03\x04 nonsense",
        }
        for why, data in bad.items():
            with self.assertRaises(artifact.Refused, msg=why):
                artifact.member(data, "summary.json")

    def test_a_header_that_lies_about_the_size(self):
        data = bytearray(zipped(("summary.json", b"x" * 5000)))
        # Patch the central directory's uncompressed size to 10 bytes.
        cd = data.rindex(b"PK\x01\x02")
        data[cd + 24:cd + 28] = (10).to_bytes(4, "little")
        lf = data.index(b"PK\x03\x04")
        data[lf + 22:lf + 26] = (10).to_bytes(4, "little")
        with mock.patch.object(artifact, "MAX", 100):
            with self.assertRaises(artifact.Refused):
                artifact.member(bytes(data), "summary.json")

    def test_a_member_that_does_not_read(self):
        def deflated():
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("summary.json", DATA * 50)
            return bytearray(buf.getvalue())
        bad = deflated()
        lf = bad.index(b"PK\x03\x04")
        start = lf + 30 + len("summary.json")
        bad[start:start + 8] = b"\xff" * 8         # a broken stream
        method = deflated()
        for at in (method.index(b"PK\x03\x04") + 8,
                   method.rindex(b"PK\x01\x02") + 10):
            method[at:at + 2] = (99).to_bytes(2, "little")
        for why, data in (("stream", bad), ("method", method)):
            with self.assertRaises(artifact.Refused, msg=why):
                artifact.member(bytes(data), "summary.json")


class TestFetch(unittest.TestCase):
    def fetch(self, arts, payload=None):
        gh = FakeGitHub(arts)
        with mock.patch.object(artifact, "download",
                               return_value=payload) as dl:
            got = artifact.fetch(gh, RUN, "observes-summary", "summary.json")
        return got, dl, gh

    def test_listed_before_downloaded(self):
        data = zipped(("summary.json", b"{}"))
        got, dl, gh = self.fetch([art()], data)
        self.assertEqual(got, b"{}")
        self.assertEqual(gh.paths, ["actions/runs/5/artifacts?name="
                                    "observes-summary&per_page=100"])
        for arts in ([art(), art(id=10)], [art(size=artifact.MAX + 1)],
                     [art(size="1")]):
            with self.assertRaises(artifact.Refused):
                self.fetch(arts, data)
        got, dl, _ = self.fetch([art(size=artifact.MAX + 1)][:0])
        self.assertIsNone(got)
        dl.assert_not_called()
        got, dl, _ = self.fetch([art(expired=True)])
        self.assertIsNone(got)
        dl.assert_not_called()

    def test_the_redirect_is_followed_without_the_token(self):
        def opener(req, timeout):
            self.assertIn("secret-token", req.get_header("Authorization"))
            raise urllib.error.HTTPError(
                req.full_url, 302, "Found",
                {"Location": "https://blob.example/a.zip?sig=1"}, None)
        seen = []

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def urlopen(url, timeout):
            seen.append(url)
            return Resp(b"zipbytes")
        with mock.patch.object(artifact.urllib.request, "urlopen", urlopen):
            got = artifact.download(FakeGitHub([]), 9, opener)
        self.assertEqual(got, b"zipbytes")
        # A plain URL string: no headers, so no token, go to the host.
        self.assertEqual(seen, ["https://blob.example/a.zip?sig=1"])

    def test_a_redirect_that_is_not_https(self):
        def opener(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 302, "Found",
                                         {"Location": "http://x/a"}, None)
        with self.assertRaises(artifact.Refused):
            artifact.download(FakeGitHub([]), 9, opener)


if __name__ == "__main__":
    unittest.main()
