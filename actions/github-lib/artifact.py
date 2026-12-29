"""One file from one artifact of a finished run, read as hostile data.

The run that uploaded the artifact may be a fork's pull request: its
workflow and the artifact's bytes are the author's. Used by ci-status's
privileged job, before anything of it is parsed:

- the run is of the caller's own repository, and of the expected workflow
  file (workflow_run matches workflows by name, which a fork's workflow
  can take);
- the run has exactly one artifact of the name, of at most MAX bytes, as
  the API lists it, before anything is downloaded;
- the zip is downloaded through the API, its redirect followed without the
  token, and read at most MAX bytes; it must hold exactly the expected
  member: a plain name, a regular file (no symlink entry), at most MAX
  bytes uncompressed, checked while reading, not by the header alone.

Nothing is extracted to disk: the member's bytes are returned, so no path,
symlink or overwrite from the zip ever reaches the file system.
"""

import io
import stat
import urllib.error
import urllib.request
import zipfile
import zlib

MAX = 1 << 20     # bytes: of the artifact, its zip, and the member
TIMEOUT = 60


class Refused(ValueError):
    """An artifact this helper will not read; the message says why."""


def check_run(run: dict, repo: str, workflow: str) -> bool:
    """True if \\p run is \\p workflow's, in \\p repo; else raises
    Refused."""
    if not workflow:
        raise Refused("no run-workflow given: artifacts are not read")
    if run.get("path") != workflow:
        raise Refused(f"the run is of {run.get('path')!r}, not {workflow!r}")
    if (run.get("repository") or {}).get("full_name") != repo:
        raise Refused("the run is of another repository")
    return True


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def download(gh, artifact_id: int, opener=None) -> bytes:
    """The artifact's zip, through the API: the redirect to its storage is
    followed without the token, and at most MAX + 1 bytes are read."""
    from gh_rest import API
    req = urllib.request.Request(
        f"{API}/repos/{gh.repo}/actions/artifacts/{int(artifact_id)}/zip",
        headers={"Authorization": f"Bearer {gh.token}",
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"})
    open_ = opener or urllib.request.build_opener(NoRedirect).open
    try:
        with open_(req, timeout=TIMEOUT) as resp:
            return resp.read(MAX + 1)
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise
        url = e.headers.get("Location", "")
        e.close()
    if not url.startswith("https://"):
        raise Refused("the artifact's download is not an https URL")
    # Why: the URL is pre-signed; the token is not for its host.
    with urllib.request.urlopen(url, timeout=TIMEOUT) as resp:
        return resp.read(MAX + 1)


def member(data: bytes, name: str) -> bytes:
    """The one member \\p name of zip \\p data, checked."""
    if len(data) > MAX:
        raise Refused("the artifact's zip is too large")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        infos = zf.infolist()
    except (zipfile.BadZipFile, ValueError) as e:
        raise Refused(f"not a zip: {e}") from None
    if [i.filename for i in infos] != [name]:
        raise Refused(f"the zip holds {len(infos)} entries, not only "
                      f"{name!r}")
    info = infos[0]
    if "/" in info.filename or "\\" in info.filename:
        raise Refused("the member's name has a path")
    kind = stat.S_IFMT(info.external_attr >> 16)
    # A zip made on Windows, or by Python's writestr, has no file type:
    # only a type other than a regular file's is refused (a symlink).
    if info.is_dir() or kind and kind != stat.S_IFREG:
        raise Refused("the member is not a regular file")
    if info.file_size > MAX:
        raise Refused("the member is too large")
    try:
        with zf.open(info) as fh:
            got = fh.read(MAX + 1)
    except (zipfile.BadZipFile, zlib.error, NotImplementedError,
            RuntimeError, EOFError) as e:
        # A bad checksum or stream, a compression or encryption Python
        # does not read.
        raise Refused(f"the member does not read: {e}") from None
    if len(got) > MAX:
        raise Refused("the member is larger than its header says")
    return got


def fetch(gh, run: dict, name: str, file: str, opener=None):
    """Member \\p file of run \\p run's artifact \\p name, as bytes; None if
    the run has no such artifact. Raises Refused for anything odd."""
    got = gh.call("GET", f"actions/runs/{int(run['id'])}/artifacts"
                         f"?name={name}&per_page=100")
    arts = [a for a in got.get("artifacts", []) if a.get("name") == name]
    if not arts:
        return None
    if len(arts) != 1:
        raise Refused(f"{len(arts)} artifacts named {name!r}")
    a = arts[0]
    if a.get("expired"):
        return None
    size = a.get("size_in_bytes")
    if not isinstance(size, int) or size > MAX:
        raise Refused(f"artifact {name!r} is too large")
    return member(download(gh, a["id"], opener), file)
