"""Build the reviewed, self-contained Windows x64 client from the pinned public sources."""

import argparse
from pathlib import Path
import hashlib
import importlib.util
import json
import tarfile
import tempfile
import zipfile
from check_public import ROOT, PUBLIC_FILES, main as public_check

EXTRA = (
    "LICENSE",
    "windows_entry.py",
    "windows_check.py",
    "windows/dependencies.json",
    "server.py",
    "mcp_client.py",
    "setup_web.py",
    "gateway_server.py",
    "verify_mcp.py",
    "tests/offline_server.py",
    "tests/offline_shared.py",
    "scripts/check_large_transfers.py",
)
APP = sorted(
    set(EXTRA)
    | {
        n
        for n in PUBLIC_FILES
        if n.startswith("telegram_setup/") and not n.startswith("telegram_setup/conversation_guard/")
    }
)
CLIENT = (
    "START.cmd",
    "RUN.cmd",
    "DOT.cmd",
    "CHECK.cmd",
    "PATHS.cmd",
    "CODEX.cmd",
    "STATUS.cmd",
    "WINDOWS.md",
    "windows/install.py",
    "windows/files.json",
    "windows/launch.cmd",
    "scripts/create-client-file.html",
)
spec = importlib.util.spec_from_file_location("win_installer", ROOT / "windows/install.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


def write_index():
    for name in APP:
        path = ROOT / name
        if not path.is_file() or path.is_symlink() or name not in PUBLIC_FILES:
            raise RuntimeError("Unreviewed program file " + name)
    result = {n: installer.fingerprint(ROOT / n) for n in APP}
    (ROOT / "windows/files.json").write_text(
        json.dumps(result, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


def build(output, cache):
    public_check()
    manifest = json.loads((ROOT / "windows/files.json").read_text("utf-8"))
    assert manifest == {n: installer.fingerprint(ROOT / n) for n in APP}
    runtime = cache / "python.tar.gz"
    lock = installer.LOCK
    assert installer.fingerprint(runtime) == lock["python"]["sha256"]
    with tempfile.TemporaryDirectory(prefix="tg-vendor-check-") as temp:
        installer.unpack_upstream(Path(temp) / "source", cache)
    prefix = "Telegram-MCP-Windows/"
    seen = set()
    with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=7) as z:

        def add(name, data, stored=False):
            installer.member(Path("archive"), name)
            if name.casefold() in seen:
                raise ValueError("Repeated archive member: " + name)
            seen.add(name.casefold())
            info = zipfile.ZipInfo(prefix + name, (2026, 12, 21, 0, 0, 0))
            info.create_system = 3
            info.compress_type = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            z.writestr(info, data)

        add(
            "ПРОЧИТАЙТЕ.txt",
            (ROOT / "windows/QUICKSTART.txt")
            .read_text(encoding="utf-8")
            .replace("\n", "\r\n")
            .encode("utf-8-sig"),
        )
        for name in (*CLIENT, *APP):
            assert name in PUBLIC_FILES and not (ROOT / name).is_symlink()
            data = (ROOT / name).read_bytes()
            if name.endswith(".cmd"):
                data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            add(name, data)
        import io

        # Archive only the verified source subset. No local checkout or test configuration.
        stored = io.BytesIO()
        vendor = lock["upstream"]
        with (
            zipfile.ZipFile(installer.locked_file(vendor, cache)) as original,
            zipfile.ZipFile(stored, "w") as subset,
        ):
            for name, digest in vendor["files"].items():
                path = "telegram-mcp-" + vendor["commit"] + "/" + name
                content = original.read(path)
                assert hashlib.sha256(content).hexdigest() == digest
                info = zipfile.ZipInfo(path, (2026, 12, 21, 0, 0, 0))
                info.create_system = 3
                info.compress_type = zipfile.ZIP_DEFLATED
                subset.writestr(info, content)
        add("packages/telegram-source.zip", stored.getvalue(), True)
        for pkg in lock["packages"]:
            src = installer.locked_file(pkg, cache)
            add("packages/" + src.name, src.read_bytes(), True)
        with tarfile.open(runtime, "r:gz") as source:
            for member in source:
                if member.isdir():
                    continue
                if not member.isfile() or not member.name.startswith("python/"):
                    raise ValueError("Unsupported runtime entry")
                name = member.name[7:]
                if not name.startswith(("Lib/", "DLLs/")) and "/" in name:
                    continue
                if name.startswith(
                    ("Lib/site-packages/", "Lib/test/", "Lib/idlelib/", "Lib/ensurepip/")
                ) or name.endswith(".pyc"):
                    continue
                with source.extractfile(member) as f:
                    add("runtime/" + name, f.read())
    with zipfile.ZipFile(output) as z:
        assert z.testzip() is None
        assert all(
            n in seen
            for n in (
                "runtime/python.exe",
                "runtime/python311.dll",
                "runtime/license.txt",
                "packages/telegram-source.zip",
                "start.cmd",
            )
        )
        print("Verified", len(seen), "entries. Longest relative name", max(len(n) for n in seen))
    print(output.name, output.stat().st_size, installer.fingerprint(output))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--index", action="store_true")
    p.add_argument("--cache", type=Path)
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    if args.index:
        write_index()
    if args.out and args.cache:
        build(args.out, args.cache)
