# ServeWise — a safe local preview server for built sites

`servewise` is a tiny, dependency-free local web server for previewing a built
static site (Hugo, Sphinx, Jekyll, MkDocs, plain HTML). It is `python -m
http.server` with the four things that bite you during a real preview session
fixed. One file, standard library only.

```bash
pip install https://github.com/abdelhaleemahmed/servewise/releases/download/v1.4.1/servewise-1.4.1-py3-none-any.whl
cd build                  # your built site
servewise                 # serve it, cache off, on the first free port, this machine only
```

Or grab the **single file**,
[`servewise/server.py`](https://github.com/abdelhaleemahmed/servewise/blob/main/servewise/server.py),
drop it into your build output and run it. No install needed:

```bash
python build/serve.py
```

## Why not just `python -m http.server`?

Four things `servewise` does that the stdlib server does not:

**1. It disables caching.** Every response carries
`Cache-Control: no-store, no-cache, must-revalidate, max-age=0`, so an edited
stylesheet or script takes effect on an ordinary reload. Without that, a cached
copy of an old asset is indistinguishable from a broken new one — an expensive
confusion when the asset is a diagram viewer or a theme override.

**2. It takes the first free port from 8000.** No collision, no "address already
in use", and — importantly — no two servers quietly sharing a port. The port it
settled on is printed.

**3. It says who it is.** Every instance answers `GET /__serve_info` on loopback
with its version, file path, file hash, the directory it serves, and its pid — so
one copy can ask another what it is.

**4. It checks its own version.** ServeWise is one file, made to be copied and
adjusted, so copies end up scattered across a machine. At startup (and on demand
with `--check`), it compares itself — by **version string and by content hash** —
against the canonical copy on disk and against **every running copy**, and
reports anything that differs, with each copy's version and path. A clean run
stays quiet.

## The bug that made port safety non-negotiable

The obvious way to pick a port is `try: bind() except: next port`. On Windows
there is **no exception to catch**: `HTTPServer` sets `allow_reuse_address`, and
Windows honours `SO_REUSEADDR` by letting a second process bind a port that is
*already being listened on*. Both sockets hold the port, and which one answers a
given request is undefined.

That is not theoretical. Two copies of this server — one serving the hub, one
serving a book's build output — were both bound to 8000. A request returned `200`
with exactly the expected `no-store` header, and served **the wrong site**.
Nothing failed, nothing logged, and "the server is up" looked verified. Only
comparing the response *body* revealed it.

So `servewise` probes the port with an **outbound connection** before binding,
which behaves the same on every platform. (A socket in `TIME_WAIT` refuses the
connection, so restarting immediately after a shutdown still works.)

## Usage

```bash
servewise                 # first free port from 8000; serves the nearest built site
servewise 8010            # start the search at 8010 instead
servewise --strict 8010   # use exactly 8010, or fail (don't wander to another port)
servewise --root DIR      # serve some other directory
servewise --host 0.0.0.0  # also reachable from the network (default: this machine only)
servewise --check         # audit versions across copies + running instances, then exit
servewise --no-scan       # skip the network scan of other instances at startup
```

`python -m servewise …` and the `servewise` command are equivalent; the single
file runs as `python server.py …`.

### Where it serves from

The root is found by **walking up from the script to the nearest directory that
contains an `index.html`** — not the working directory. So every copy behaves the
same with no arguments and no `cd`. An installed copy lives in site-packages, far
from any site, so when nothing above the script has an `index.html` it does the
same walk from the working directory: run `servewise` inside a built site and it
serves that site. Whatever it settles on is printed on startup, and `--root`
overrides it.

### Who can reach it

It listens on `127.0.0.1` only, so the preview is visible on this machine and
nowhere else. `--host 0.0.0.0` opens it to the network on purpose, for example to
check a page on a phone, and says so when it starts.

> Tip (Windows): prefer `python path/to/build/serve.py` over
> `cd build && python serve.py`. A process whose working directory is inside
> `build/` prevents `rm -rf build`, so a clean rebuild fails while the server is
> up. `servewise` serves the same tree without that trap.

## Version checking, briefly

ServeWise is one file, made to be copied into each build output and adjusted on
the spot, so copies drift: one gets edited without a version bump, or a
superseded one lingers. The audit compares this copy, a `scripts/serve.py` found
above it, and **every running copy**:

- the **version string** flags a superseded copy;
- the **content hash** flags a copy edited without a version bump.

The **canonical** copy is the one with the **highest version**, wherever it is,
so a newer copy anywhere becomes the reference (since 1.2.0). Two copies with the
same version but different contents are reported as a **conflict** rather than
guessed. `SERVE_CANON=<path>` names the canonical copy explicitly. Each copy
that differs is listed with its version and path, followed by the command that
refreshes it.

## Extras for a books hub

Two features serve a multi-book documentation hub. On an ordinary site they stay
out of the way: their URLs answer 404.

- **Reading notes** (1.3.0). Pages that load a notes widget save the reader's
  notes and bookmarks through `GET`/`PUT /__notes/<book>/…`, from this machine
  only. They are stored as JSON in the book's notes worktree,
  `worktrees/<book>-notes` (branch `<book>-notes`), and each save is committed
  there. A book without that worktree has no notes.
- **One read-aloud widget** (1.4.0). A request for a book's own
  `_static/tts-widget.js` is answered with the hub's single copy from
  `vendor/tts/`, so every book uses the same, current widget without a rebuild.

## Changes

- **1.4.1:** listens on `127.0.0.1` only (`--host` opens it to the network);
  an installed copy serves the site in the folder it is run from.
- **1.4.0:** one shared read-aloud widget for every book.
- **1.3.0:** reading notes.
- **1.2.0:** the highest version is the canonical copy.
- **1.1.0:** first release.

## Requirements

Python 3.8+ and nothing else — it is standard library only.

## License

MIT — see [LICENSE](LICENSE).
