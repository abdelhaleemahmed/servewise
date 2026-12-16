"""Local dev server with caching disabled, for previewing built docs.

    python scripts/serve.py            # first free port from 8000, serves the hub
    python scripts/serve.py 8010       # start looking from 8010 instead
    python scripts/serve.py --check    # audit versions, print a report, exit
    python scripts/serve.py --root DIR # serve some other directory
    python scripts/serve.py --strict   # use exactly the port named, or fail
    python scripts/serve.py --host 0.0.0.0  # also reachable from the network

CANONICAL COPY: normally scripts/serve.py, but the audit treats the copy with the
highest __version__ as canonical, so a newer copy anywhere becomes the reference
rather than an older one at a fixed path. Every other copy is expected to match it.
The script checks that itself -- see "Version checking" below -- so a stale copy
announces itself instead of waiting to be noticed.

Six things it does that `python -m http.server` does not.

**It disables caching.** Every response carries `Cache-Control: no-store`, so an
edited stylesheet or JavaScript file takes effect on an ordinary reload. Without
that, a cached copy of an old asset is indistinguishable from a broken new one --
an expensive confusion when the asset is a diagram viewer or a theme override.

**It takes the first free port from 8000.** No collision, no "address already in
use", no two servers quietly sharing a port. The port it settled on is printed.

**It says who it is.** Every instance answers `GET /__serve_info` on loopback
with its version, its own file path, that file's hash, the directory it serves
and its pid. That is how one copy can ask another what it is.

**It checks its own version.** At startup, against the canonical file on disk and
against every other instance it can find, reporting anything that differs.

**It keeps reading notes** (1.3.0). A book whose pages load the notes widget
saves the reader's notes, bookmarks and "fix it" requests through it, loopback
only:

    GET  /__notes/<book>/                     every note of the book, by language and page
    GET  /__notes/<book>/<lang>/<page>.json   one page's notes
    PUT  /__notes/<book>/<lang>/<page>.json   replace them (JSON, from this server's pages)

They are stored in the book's notes worktree, worktrees/<book>-notes (branch
<book>-notes), as <lang>/<page>.json, and every save is committed there with a
message saying what changed. A book without that worktree has no notes: the
endpoints answer 404 and the widget keeps notes in the browser until it exists.

**It serves one read-aloud widget** (1.4.0). The hub keeps a single copy of the
read-aloud widget at vendor/tts/ (tts-widget.js, tts-widget.css, compromise.js),
which shared/conf_base.py loads on every page. A page built before that move asks
for its own copy, <book build>/_static/tts-widget.js; any such request is answered
with the hub's copy, so every book reads aloud with the same, current widget
without being rebuilt.

Why the port check is not a `try`/`except` around `bind()`
-----------------------------------------------------------

Because on Windows there is no exception to catch. `HTTPServer` sets
`allow_reuse_address = 1`, and Windows honours `SO_REUSEADDR` by letting a second
process bind a port that is *already being listened on*. Both sockets then hold
the port and which one answers a given request is undefined.

That is not theoretical. Two copies of this script, one serving the hub and one
serving a book's build output, were both bound to 8000. A request returned 200
with exactly the expected `no-store` header -- and served the wrong book. Nothing
failed, nothing logged, and "the server is up" looked verified. Only comparing the
response *body* revealed it.

So the port is probed with an outbound connection before binding, which behaves
the same on every platform. A socket in `TIME_WAIT` refuses a connection, so
restarting immediately after a shutdown still works.

Version checking
----------------

Two comparisons, because either alone has a hole:

* **Version string** catches a deliberately superseded copy.
* **Content hash** catches an edited copy whose version was not bumped -- which is
  the more common way duplicates drift, since nothing forces a bump.

A mismatch of either is reported. The canonical copy is the one with the highest
`__version__` among this file, the `scripts/serve.py` found by walking up, and every
running instance -- so a newer copy anywhere is the reference, not an older one at a
fixed path. `$SERVE_CANON` overrides this. A version tie whose contents differ is
reported as a conflict rather than guessed. A copy that cannot see a `scripts/serve.py`
above it still compares against the running instances; set `SERVE_CANON` to point at
the reference explicitly.

Running instances are found by scanning ports from 8000 and asking each one for
`/__serve_info`. An instance that answers HTTP but not that endpoint is either
something else entirely or a copy older than this mechanism; both are reported as
unknown, which is itself the signal to look.

Where to run it
---------------

The root is found by walking up from this file's location to the nearest
directory containing an `index.html` -- not the working directory. Every copy
then behaves the same with no arguments and no `cd`:

    python scripts/serve.py                # serves the hub (walks up one)
    python serve.py                        # at the repo root: serves the hub
    python docs/build/html/serve.py        # from a book's docs/: serves that book

If nothing above this file has an `index.html` -- the usual case for an
installed copy, which lives in site-packages -- it does the same walk from the
working directory instead, so `servewise` run inside a built site serves that
site. Whatever it settles on is printed on startup, and `--root` overrides it.

Who can reach it
----------------

It listens on 127.0.0.1 only (1.4.1), so the preview is visible on this machine
and nowhere else. `--host 0.0.0.0` opens it to the network on purpose, for
example to check a page on a phone.

Prefer `python docs/build/html/serve.py` over
`cd docs/build/html && python serve.py`. Both serve the same tree, but on Windows
a process whose working directory is inside `build/` prevents `rm -rf build`, so
`make clean` fails while the server is up.
"""
import concurrent.futures
import hashlib
import html
import json
import os
import re
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

__version__ = "1.4.1"

HOST = "127.0.0.1"
BASE_PORT = 8000        # where the search for a free port starts
SCAN = 30               # how many ports to consider, for both search and audit
INFO_PATH = "/__serve_info"
NOTES_PATH = "/__notes/"
NOTES_MAX = 2 * 1024 * 1024     # bytes in one PUT
TTS_DIR = ("vendor", "tts")     # the hub's one read-aloud widget (1.4.0)
_TTS_OLD = re.compile(r"/_static/(tts-widget\.js|tts-widget\.css|compromise\.js)$")

SELF = os.path.abspath(__file__)


# -- identity ----------------------------------------------------------------

def file_hash(path):
    """sha256 of a file, or None. Short form is enough to compare by eye."""
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None


def file_version(path):
    """The `__version__` declared in a Python file, without importing it."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            m = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']',
                          fh.read(), re.M)
        return m.group(1) if m else None
    except OSError:
        return None


def self_info(root=None):
    return {
        "tool": "serve.py",
        "version": __version__,
        "sha256": file_hash(SELF),
        "path": SELF,
        "root": root,
        "pid": os.getpid(),
    }


def find_canonical(start=None):
    """The canonical scripts/serve.py, or None if this copy cannot see it."""
    override = os.environ.get("SERVE_CANON")
    if override:
        return override if os.path.isfile(override) else None

    here = os.path.dirname(start or SELF)
    for _ in range(6):
        candidate = os.path.join(here, "scripts", "serve.py")
        if os.path.isfile(candidate):
            return candidate
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    return None


# -- talking to other instances ----------------------------------------------

def port_in_use(port, host=HOST, timeout=0.3):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((host, port)) == 0


def ask(port, host=HOST, timeout=0.8):
    """Ask whatever is on `port` who it is.

    Returns a dict from /__serve_info, or {"unknown": ...} for something that
    answers HTTP but not that endpoint, or None if nothing is listening.
    """
    if not port_in_use(port, host):
        return None
    try:
        with urllib.request.urlopen(f"http://{host}:{port}{INFO_PATH}",
                                    timeout=timeout) as r:
            data = json.loads(r.read(4096).decode("utf-8", "replace"))
        if isinstance(data, dict) and data.get("tool") == "serve.py":
            data["port"] = port
            return data
    except Exception:
        pass
    return {"port": port, "unknown": describe_port(port, host)}


def describe_port(port, host=HOST, timeout=0.8):
    """What is holding `port`, for something that is not one of ours."""
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/", timeout=timeout) as r:
            head = r.read(8192).decode("utf-8", "replace")
            server = r.headers.get("Server", "")
    except urllib.error.HTTPError as exc:
        return f"an HTTP server (answered {exc.code} at /)"
    except Exception:
        return "listening, but not answering HTTP"

    m = re.search(r"<title>(.*?)</title>", head, re.S | re.I)
    if m:
        # Unescape, because a raw `&mdash;` in a diagnostic reads as a bug in the
        # diagnostic. Keep the part before the separator -- Sphinx renders
        # `<page> - <project>`. Then drop non-ASCII: an em dash arrived as a
        # replacement character on a cp1252 console, and a diagnostic that looks
        # broken undermines itself.
        title = " ".join(html.unescape(m.group(1)).split())
        title = re.split(r"\s+[—–-]\s+", title)[0]
        title = title.encode("ascii", "ignore").decode("ascii").strip()
        if len(title) > 48:
            title = title[:48].rsplit(" ", 1)[0] + "..."
        if title:
            return f'"{title}"'
    return f"an HTTP server ({server})" if server else "an HTTP server"


def scan(base=BASE_PORT, count=SCAN, host=HOST):
    """Every instance found on ports [base, base+count). Concurrent: one pass
    over 30 ports costs about as long as the slowest single probe."""
    found = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        futures = {pool.submit(ask, p, host): p
                   for p in range(base, base + count)}
        for fut in concurrent.futures.as_completed(futures):
            info = fut.result()
            if info:
                found.append(info)
    return sorted(found, key=lambda i: i["port"])


# -- the audit ---------------------------------------------------------------

def _ver_key(v):
    """A sortable key for a dotted version string; missing/garbled sorts lowest."""
    if not v:
        return ()
    out = []
    for part in str(v).split("."):
        try:
            out.append(int(part))
        except ValueError:
            out.append(-1)
    return tuple(out)


def audit(base=BASE_PORT, count=SCAN, quiet=False):
    """Compare every known copy -- this file, the canonical file found by walking
    up, and every running instance -- against the canonical, and report those that
    differ. The canonical is the copy with the HIGHEST __version__ (not a fixed
    path), so a newer copy anywhere becomes the reference. SERVE_CANON=<path>
    overrides. A version tie whose contents differ is reported as a conflict rather
    than guessed. Returns (lines, differing_paths, unknown_count, conflict,
    canonical_path)."""
    lines = []

    candidates = [{"label": "this copy", "path": SELF,
                   "version": __version__, "sha256": file_hash(SELF)}]
    canon_file = find_canonical()
    if canon_file and os.path.abspath(canon_file) != SELF:
        candidates.append({"label": "on disk", "path": os.path.abspath(canon_file),
                           "version": file_version(canon_file),
                           "sha256": file_hash(canon_file)})

    instances = [i for i in scan(base, count) if i.get("pid") != os.getpid()]
    for i in instances:
        if "unknown" not in i:
            candidates.append({"label": f":{i['port']}", "path": i.get("path"),
                               "version": i.get("version"), "sha256": i.get("sha256")})

    override = os.environ.get("SERVE_CANON")
    conflict = False
    if override and os.path.isfile(override):
        canon = {"label": "SERVE_CANON", "path": os.path.abspath(override),
                 "version": file_version(override), "sha256": file_hash(override)}
    else:
        best = max((_ver_key(c["version"]) for c in candidates), default=())
        top = [c for c in candidates if _ver_key(c["version"]) == best]
        conflict = len({c["sha256"] for c in top}) > 1
        canon = top[0]

    def _same(ver, sha):
        return ver == canon["version"] and sha == canon["sha256"]

    lines.append(f"canonical      {canon['version'] or '?':6} "
                 f"{(canon['sha256'] or '?')[:12]}  {canon['path']}  ({canon['label']})")

    differing = []
    tc = candidates[0]
    mark = "" if _same(tc["version"], tc["sha256"]) else "   <-- DIFFERS"
    lines.append(f"this copy      {tc['version'] or '?':6} "
                 f"{(tc['sha256'] or '?')[:12]}  {tc['path']}{mark}")
    if mark:
        differing.append(tc["path"])

    if canon_file is None:
        lines.append("on disk        NOT LOCATED -- no scripts/serve.py above this "
                     "file (set SERVE_CANON).")

    if not instances:
        lines.append(f"running        none found on ports {base}-{base + count - 1}")
    else:
        lines.append(f"running        {len(instances)} on ports "
                     f"{base}-{base + count - 1}")
        for i in instances:
            if "unknown" in i:
                lines.append(f"  :{i['port']:<5} ?      {'?':12}  {i['unknown']}")
                continue
            m = "" if _same(i.get("version"), i.get("sha256")) else "   <-- DIFFERS"
            lines.append(f"  :{i['port']:<5} {i.get('version','?'):6} "
                         f"{(i.get('sha256') or '?')[:12]}  {i.get('path')}{m}")
            if m and i.get("path"):
                differing.append(i.get("path"))

    unknown = sum(1 for i in instances if "unknown" in i)
    canon_abs = os.path.abspath(canon["path"])
    differing = [p for p in dict.fromkeys(differing)
                 if p and os.path.abspath(p) != canon_abs]
    return lines, differing, unknown, conflict, canon["path"]


def print_audit(base=BASE_PORT, count=SCAN):
    lines, differing, unknown, conflict, canon_path = audit(base, count)
    print("serve.py version audit")
    for line in lines:
        print("  " + line)
    if conflict:
        print("\n  CONFLICT: copies share the top version but differ in content.")
        print("  Bump __version__ in the copy that should win (or set SERVE_CANON), "
              "then re-run.")
    if differing:
        print("\n  These differ from the canonical copy. Refresh each with:")
        for path in dict.fromkeys(differing):
            print(f"    copy {canon_path} -> {path}")
    elif not conflict:
        print()
        print("  Every copy that identified itself is consistent.")

    if unknown:
        # Not counted as a failure: something else entirely may legitimately
        # be on one of these ports. But it cannot be called consistent
        # either -- a serve.py older than this mechanism looks like this.
        print(f"  {unknown} instance(s) did not answer {INFO_PATH}: either "
              f"not serve.py, or a copy older than {__version__}.")
        print("  Worth a look before assuming all is well.")
    return 1 if (differing or conflict) else 0


# -- the server --------------------------------------------------------------

def choose_port(port, strict=False, scan_count=SCAN):
    """The first free port at or after `port`, or None."""
    if not port_in_use(port):
        return port

    print(f"port {port} is in use by {describe_port(port)}", file=sys.stderr)
    if strict:
        print("  --strict given, so not moving. Free the port, or name another "
              "one.", file=sys.stderr)
        return None

    for candidate in range(port + 1, port + scan_count):
        if not port_in_use(candidate):
            print(f"  using port {candidate} instead", file=sys.stderr)
            return candidate

    print(f"  no free port between {port + 1} and {port + scan_count - 1}",
          file=sys.stderr)
    return None


def find_root(start, levels=3):
    """The nearest directory at or above `start` holding an index.html.

    The script lives in more than one place: scripts/, the repo root, and inside
    a book build output. "Serve the directory I am in" is right for two of those
    and would make the scripts/ copy serve a directory of shell scripts.

    Bounded, and the directory chosen is printed on startup, so the result is
    never a guess the user cannot see. --root overrides it entirely.
    """
    here = os.path.abspath(start)
    for _ in range(levels + 1):
        if os.path.isfile(os.path.join(here, "index.html")):
            return here
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    return os.path.abspath(start)


# -- reading notes (1.3.0) ------------------------------------------------------

_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_LANG = re.compile(r"^[a-z]{2}$")
_PAGE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]*$")
_notes_lock = threading.Lock()


def worktree_branch(d):
    """The branch checked out in the worktree at d, read from its git files (no git call)."""
    try:
        with open(os.path.join(d, ".git"), encoding="utf-8") as fh:
            gitdir = fh.read().split("gitdir:", 1)[1].strip()
        with open(os.path.join(d, gitdir, "HEAD"), encoding="utf-8") as fh:
            head = fh.read().strip()
    except (OSError, IndexError):
        return None
    return head[len("ref: refs/heads/"):] if head.startswith("ref: refs/heads/") else None


def notes_dir(root, book):
    """The book's notes worktree, or None when the book keeps no notes.

    It must have the branch <book>-notes checked out: a book whose own slug ends in
    -notes has a worktree with the same kind of name, and notes must never be
    written into a book."""
    if not _SLUG.match(book):
        return None
    d = os.path.join(root, "worktrees", book + "-notes")
    return d if os.path.isdir(d) and worktree_branch(d) == book + "-notes" else None


def notes_file(root, book, lang, page):
    d = notes_dir(root, book)
    if not d or not _LANG.match(lang) or not _PAGE.match(page) or ".." in page.split("/"):
        return None
    return os.path.join(d, lang, page + ".json")


def notes_change(old, new):
    """One line saying what a save changed, for the commit message."""
    o = {n.get("id"): n for n in old}
    w = {n.get("id"): n for n in new}
    both = [i for i in w if i in o]
    nrep = lambda n: len(n.get("replies") or [])
    counts = [
        ("added", sum(1 for i in w if i not in o)),
        ("deleted", sum(1 for i in o if i not in w)),
        ("resolved", sum(1 for i in both if w[i].get("status") == "resolved" != o[i].get("status"))),
        ("reopened", sum(1 for i in both if w[i].get("status") == "open" and o[i].get("status") == "resolved")),
        ("replied", sum(1 for i in both if nrep(w[i]) > nrep(o[i]))),
        ("edited", sum(1 for i in both if w[i].get("modified") != o[i].get("modified")
                       and w[i].get("status") == o[i].get("status") and nrep(w[i]) == nrep(o[i]))),
    ]
    return ", ".join("%s %d" % (k, v) for k, v in counts if v) or "re-anchored"


def notes_commit(d, path, message):
    rel = os.path.relpath(path, d)
    subprocess.run(["git", "-C", d, "add", "-A", "--", rel], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    r = subprocess.run(["git", "-C", d, "commit", "-q", "-m", message, "--", rel], check=False,
                       capture_output=True, text=True)
    if r.returncode and "nothing to commit" not in r.stdout + r.stderr:
        # the note is saved on disk either way; say why git did not record it
        print("notes: saved %s but git commit failed: %s" % (rel, (r.stderr or r.stdout).strip()[:300]),
              file=sys.stderr)


def make_handler(root):
    class NoCacheHandler(SimpleHTTPRequestHandler):
        def end_headers(self):
            self.send_header("Cache-Control",
                             "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            super().end_headers()

        def do_GET(self):
            if self.path.split("?", 1)[0] == INFO_PATH:
                return self.send_info()
            if self.path.startswith(NOTES_PATH):
                return self.notes_get()
            return super().do_GET()

        def do_PUT(self):
            if self.path.startswith(NOTES_PATH):
                return self.notes_put()
            self.send_error(405, "PUT is only for /__notes/")

        # -- reading notes ---------------------------------------------------
        def send_json(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def notes_route(self):
            p = self.path.split("?", 1)[0]
            m = re.match(r"^/__notes/([^/]+)/(?:([a-z]{2})/(.+)\.json)?$", p)
            return (m.group(1), m.group(2), m.group(3)) if m else None

        def notes_get(self):
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return self.send_json(403, {"error": "notes are loopback-only"})
            r = self.notes_route()
            if not r:
                return self.send_json(404, {"error": "no such notes path"})
            book, lang, page = r
            d = notes_dir(root, book)
            if not d:
                return self.send_json(404, {"error": "this book keeps no notes (no worktrees/%s-notes)" % book})
            if not lang:
                langs = {}
                for lg in sorted(os.listdir(d)):
                    if not _LANG.match(lg) or not os.path.isdir(os.path.join(d, lg)):
                        continue
                    for dp, _, files in os.walk(os.path.join(d, lg)):
                        for fn in files:
                            if fn.endswith(".json"):
                                full = os.path.join(dp, fn)
                                pg = os.path.relpath(full, os.path.join(d, lg))[:-5].replace(os.sep, "/")
                                try:
                                    with open(full, encoding="utf-8") as fh:
                                        langs.setdefault(lg, {})[pg] = json.load(fh)
                                except ValueError:
                                    pass
                return self.send_json(200, {"book": book, "langs": langs})
            f = notes_file(root, book, lang, page)
            if not f:
                return self.send_json(400, {"error": "bad page"})
            if not os.path.exists(f):
                return self.send_json(200, {"notes": []})
            with open(f, encoding="utf-8") as fh:
                return self.send_json(200, json.load(fh))

        def notes_put(self):
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return self.send_json(403, {"error": "notes are loopback-only"})
            host, origin = self.headers.get("Host", ""), self.headers.get("Origin", "")
            if origin and origin not in ("http://" + host,):
                return self.send_json(403, {"error": "notes are written only from this server's pages"})
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self.send_json(415, {"error": "JSON only"})
            r = self.notes_route()
            f = notes_file(root, *r) if r and r[1] else None
            if not f:
                return self.send_json(404, {"error": "no notes worktree for this book, or a bad page"})
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > NOTES_MAX:
                return self.send_json(413, {"error": "empty or too large"})
            try:
                doc = json.loads(self.rfile.read(n))
                assert isinstance(doc, dict) and isinstance(doc.get("notes"), list)
            except (ValueError, AssertionError):
                return self.send_json(400, {"error": "not a notes document"})
            d = notes_dir(root, r[0])
            with _notes_lock:
                old = []
                if os.path.exists(f):
                    try:
                        with open(f, encoding="utf-8") as fh:
                            old = json.load(fh).get("notes", [])
                    except ValueError:
                        pass
                msg = "reader: %s/%s: %s" % (r[1], r[2], notes_change(old, doc["notes"]))
                if not doc["notes"]:
                    if os.path.exists(f):
                        os.remove(f)
                        notes_commit(d, f, msg)
                    return self.send_json(200, {"saved": 0})
                os.makedirs(os.path.dirname(f), exist_ok=True)
                tmp = f + ".tmp"
                with open(tmp, "w", encoding="utf-8", newline="\n") as out:
                    json.dump(doc, out, ensure_ascii=False, indent=2, sort_keys=True)
                    out.write("\n")
                os.replace(tmp, f)
                notes_commit(d, f, msg)
            return self.send_json(200, {"saved": len(doc["notes"])})

        def send_info(self):
            # Loopback only. The payload contains filesystem paths and a pid,
            # and the server binds every interface, so this must not be
            # answerable from the network.
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                self.send_error(403, "info is loopback-only")
                return
            body = json.dumps(self_info(root), indent=1).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def translate_path(self, path):
            # An old per-book copy of the read-aloud widget is answered with the
            # hub's one copy, when the hub has it (1.4.0).
            m = _TTS_OLD.search(path.split("?", 1)[0].split("#", 1)[0])
            if m:
                canon = os.path.join(root, *TTS_DIR, m.group(1))
                if os.path.isfile(canon):
                    return canon
            return super().translate_path(path)

        def send_head(self):
            # `worktrees/` holds per-book git worktrees (dev checkouts), which
            # live inside the repo but are NOT part of the published hub. Never
            # serve them, so each book appears once — under its integrated
            # `books/<slug>/` path, not also under `worktrees/<slug>/`.
            path = self.path.split("?", 1)[0].split("#", 1)[0]
            if path == "/worktrees" or path.startswith("/worktrees/"):
                self.send_error(404, "Not serving worktrees (dev checkouts)")
                return None
            return super().send_head()

    return lambda *a, **k: NoCacheHandler(*a, directory=root, **k)


def main():
    argv = sys.argv[1:]
    strict = "--strict" in argv
    no_scan = "--no-scan" in argv
    check_only = "--check" in argv

    host = HOST
    if "--host" in argv:
        i = argv.index("--host")
        host = argv[i + 1]
        del argv[i:i + 2]

    root = None
    if "--root" in argv:
        i = argv.index("--root")
        root = os.path.abspath(argv[i + 1])
        del argv[i:i + 2]
    positional = [a for a in argv if not a.startswith("-")]
    port = int(positional[0]) if positional else BASE_PORT

    if check_only:
        return print_audit(port)

    if root is None:
        root = find_root(os.path.dirname(SELF))
        if not os.path.isfile(os.path.join(root, "index.html")):
            # An installed copy lives in site-packages, far from any site:
            # look from where the user is standing instead.
            root = find_root(os.getcwd())
    if not os.path.isfile(os.path.join(root, "index.html")):
        print(f"warning: no index.html in {root}", file=sys.stderr)
        print("         build the docs first, or pass --root", file=sys.stderr)

    # Version check before serving. Cheap locally; the scan is concurrent and
    # skippable. Only anomalies are printed -- a clean run stays quiet.
    lines, differing, _unknown, conflict, canon_path = audit(
        BASE_PORT, 0 if no_scan else SCAN)
    if differing or conflict:
        print("serve.py version mismatch", file=sys.stderr)
        for line in lines:
            print("  " + line, file=sys.stderr)
        if differing:
            print("  refresh with:", file=sys.stderr)
            for path in dict.fromkeys(differing):
                print(f"    copy {canon_path} -> {path}", file=sys.stderr)
        print("  (--check for the full report)\n", file=sys.stderr)

    chosen = choose_port(port, strict=strict)
    if chosen is None:
        return 2

    # Bind to loopback by default: a preview is for this machine. (Binding ""
    # would answer every network interface.) --host widens it deliberately.
    with ThreadingHTTPServer((host, chosen), make_handler(root)) as srv:
        print(f"serve.py {__version__}   {SELF}")
        print(f"Serving {root}")
        print(f"  http://{HOST}:{chosen}/    (cache disabled)")
        if host != HOST:
            print(f"  listening on {host}: reachable from the network")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\nstopped")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
