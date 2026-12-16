"""The two 1.4.1 fixes: an installed copy serves the folder it is run from, and
the server listens on loopback unless --host says otherwise."""
import os
import shutil
import socket
import subprocess
import sys
import urllib.request

import servewise

PKG = os.path.dirname(servewise.__file__)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start(tmp_path, *args):
    """Run a copy of the package that lives away from any site, like an install."""
    lib = tmp_path / "lib"
    shutil.copytree(PKG, lib / "servewise",
                    ignore=shutil.ignore_patterns("__pycache__"))
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("<title>t</title>served", encoding="utf-8")
    port = free_port()
    env = dict(os.environ, PYTHONPATH=str(lib))
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "servewise", *args, str(port), "--no-scan"],
        cwd=site, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True)
    lines = [proc.stdout.readline().rstrip() for _ in range(3)]
    return proc, port, site, lines


def test_installed_copy_serves_the_working_directory(tmp_path):
    proc, port, site, lines = start(tmp_path)
    try:
        assert lines[1] == f"Serving {site}"
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read()
        assert b"served" in body
    finally:
        proc.kill()
        proc.wait(5)


def test_listens_on_loopback_by_default(tmp_path):
    proc, port, _site, _lines = start(tmp_path)
    try:
        if os.name == "nt":
            out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                                 capture_output=True, text=True).stdout
        else:
            out = subprocess.run(["ss", "-ltn"], capture_output=True, text=True).stdout
        listening = [l for l in out.splitlines() if f":{port} " in l + " "]
        assert listening, out
        assert all("127.0.0.1" in l for l in listening), listening
    finally:
        proc.kill()
        proc.wait(5)


def test_host_option_says_it_is_reachable(tmp_path):
    proc, _port, _site, _lines = start(tmp_path, "--host", "0.0.0.0")
    try:
        assert "reachable from the network" in proc.stdout.readline()
    finally:
        proc.kill()
        proc.wait(5)
