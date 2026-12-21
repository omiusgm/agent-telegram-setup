"""Windows x64 launcher, isolated dependency installer, and local check. Python standard library only."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = ROOT / "windows"
LOCK = json.loads((WINDOWS / "dependencies.json").read_text("utf-8"))
RUNTIME = ROOT / "runtime"
PACKAGES = ROOT / "packages"
SAFE_ARGS = ["-E", "-s", "-B", "-X", "utf8"]


def require(value, reason):
    if not value:
        raise ValueError(reason)


def fingerprint(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def member(root, name):
    p = PureWindowsPath(name)
    require(
        name
        and not p.drive
        and not p.root
        and ".." not in p.parts
        and "\\" not in name
        and ":" not in name
        and all(not PureWindowsPath(s).is_reserved() and not s.endswith((" ", ".")) for s in p.parts),
        "Invalid archive member",
    )
    return root.joinpath(*p.parts)


def checked_dir(path):
    path = path.absolute()
    if os.name == "nt":
        require(len(path.drive) == 2, "A local Windows profile is required")
        for entry in (*reversed(path.parents), path):
            try:
                info = entry.lstat()
            except FileNotFoundError:
                continue
            require(
                not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT, "Redirected install path"
            )
    path.mkdir(parents=True, exist_ok=True)
    return path


def locked_file(meta, cache):
    name = meta["url"].rsplit("/", 1)[-1] if "version" in meta else "telegram-source.zip"
    bundled = PACKAGES / name
    target = bundled if bundled.is_file() else cache / name
    if not target.exists():
        require(
            meta["url"].startswith(("https://files.pythonhosted.org/", "https://codeload.github.com/")),
            "Unexpected download host",
        )
        temp = target.with_suffix(".part-" + uuid.uuid4().hex)
        try:
            with urllib.request.urlopen(meta["url"], timeout=120) as response, temp.open("xb") as f:
                require(response.url.startswith("https://"), "Non-TLS package source")
                left = meta.get("size", 16 * 1024**2)
                while b := response.read(256 * 1024):
                    left -= len(b)
                    require(left >= 0, "Package too large")
                    f.write(b)
            if "sha256" in meta:
                require(fingerprint(temp) == meta["sha256"], "Package hash mismatch")
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    if "sha256" in meta:
        require(
            target.stat().st_size == meta["size"] and fingerprint(target) == meta["sha256"],
            "Damaged dependency " + name,
        )
    return target


def write_member(dest, source):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("xb") as output:
        shutil.copyfileobj(source, output, 1024 * 256)


def unpack_dependencies(target, cache):
    site = target / "Lib/site-packages"
    site.mkdir(parents=True, exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        wheels = list(pool.map(lambda pkg: locked_file(pkg, cache), LOCK["packages"]))
    for item in wheels:
        if item.name == "pyaes-1.6.1.tar.gz":
            # This distribution has no wheel. Copy the fixed pure-Python files only.
            with tarfile.open(item, "r:gz") as src:
                for name in (
                    "pyaes/__init__.py",
                    "pyaes/aes.py",
                    "pyaes/blockfeeder.py",
                    "pyaes/util.py",
                    "LICENSE.txt",
                ):
                    info = src.getmember("pyaes-1.6.1/" + name)
                    require(info.isfile(), "Unexpected pyaes content")
                    out = name if name != "LICENSE.txt" else "pyaes/LICENSE.txt"
                    with src.extractfile(info) as raw:
                        write_member(site / out, raw)
            continue
        require(item.suffix == ".whl", "Expected a wheel")
        with zipfile.ZipFile(item) as z:
            for info in z.infolist():
                if info.is_dir() or ".data/scripts/" in info.filename:
                    continue
                require(
                    ".data/" not in info.filename and not stat.S_ISLNK(info.external_attr >> 16),
                    "Unexpected wheel layout",
                )
                with z.open(info) as raw:
                    write_member(member(site, info.filename), raw)


def unpack_upstream(target, cache):
    spec = LOCK["upstream"]
    src = locked_file(spec, cache)
    target.mkdir()
    with zipfile.ZipFile(src) as z:
        for name, sha in spec["files"].items():
            info = z.getinfo("telegram-mcp-" + spec["commit"] + "/" + name)
            require(info.file_size < 8 * 1024**2, "Vendor file too large")
            data = z.read(info)
            require(hashlib.sha256(data).hexdigest() == sha, "Pinned source mismatch")
            dest = member(target, name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)


def install(home, *, offline=False):
    checked_dir(home)
    manifest = json.loads((WINDOWS / "files.json").read_text("utf-8"))
    revision = fingerprint(WINDOWS / "files.json")[:16]
    key = fingerprint(WINDOWS / "dependencies.json")[:16]
    runtimes = checked_dir(home / "runtimes")
    versions = checked_dir(home / "versions")
    cache = checked_dir(home / "cache")
    python = runtimes / key / "python.exe"
    app = versions / revision
    if offline:
        require(
            PACKAGES.is_dir()
            and (PACKAGES / "telegram-source.zip").is_file()
            and all((PACKAGES / d["url"].split("/")[-1]).is_file() for d in LOCK["packages"]),
            "Offline packages are missing",
        )
    for name, digest in manifest.items():
        src = member(ROOT, name)
        require(
            src.is_file() and not src.is_symlink() and fingerprint(src) == digest, "Changed source " + name
        )
    if not python.is_file():
        print("Preparing Windows runtime. This may take a minute.", flush=True)
        with tempfile.TemporaryDirectory(dir=runtimes, prefix=".setup-") as work:
            stage = Path(work) / "python"
            shutil.copytree(RUNTIME, stage)
            unpack_dependencies(stage, cache)
            stage.rename(python.parent)
    if not app.is_dir():
        print("Installing the checked Telegram MCP sources.", flush=True)
        with tempfile.TemporaryDirectory(dir=versions, prefix=".setup-") as work:
            stage = Path(work) / "app"
            for name in manifest:
                target = member(stage, name)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(member(ROOT, name), target)
            unpack_upstream(stage / ".upstream", cache)
            stage.rename(app)
    for name, digest in manifest.items():
        require(fingerprint(member(app, name)) == digest, "Installed program file changed")
    return python, app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=("setup", "check", "codex", "status", "paths", "install", "run", "dot"),
        default="setup",
        nargs="?",
    )
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    require(
        os.name == "nt" and sys.version_info[:3] == (3, 11, 16) and sys.maxsize > 2**32,
        "Use Windows x64 and the provided START.cmd",
    )
    import msvcrt

    home = checked_dir(Path(os.environ["LOCALAPPDATA"]) / "AgentEzh" / "TelegramMCP")
    with (home / "install.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError("A Telegram MCP installation is already in progress") from None
        python, app = install(home, offline=args.offline)
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("AGENT_TELEGRAM_", "TELEGRAM_", "PYTHON"))
    }
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
    return subprocess.run(
        [str(python), *SAFE_ARGS, str(app / "windows_entry.py"), args.action], cwd=app, env=env
    ).returncode


if __name__ == "__main__":
    try:
        code = main()
    except Exception as exc:
        print(
            "Windows setup failed.",
            type(exc).__name__,
            str(exc) if isinstance(exc, (ValueError, RuntimeError)) else "",
            file=sys.stderr,
        )
        print(
            "Check the ZIP, local disk space and access to LocalAppData. Existing sign-in was preserved.",
            file=sys.stderr,
        )
        code = 1
    raise SystemExit(code)
