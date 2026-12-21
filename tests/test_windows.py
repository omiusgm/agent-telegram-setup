"""No live users or Windows secrets. Tests run on developer hosts as well as Windows."""

import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from mcp.server.fastmcp.exceptions import ToolError
from telethon import errors, functions

from telegram_setup.config import ROOT, UPSTREAM, UPSTREAM_COMMIT
from telegram_setup.download_path_guard import validate_windows_name
from telegram_setup.transfer_limits import _in_transfer, wait_for_file_reads
from telegram_setup.windows_dot import gateway_parameters, profile, scope
from telegram_setup.windows_runtime import check_distribution, register_codex, server_parameters
from telegram_setup import web_setup


class WindowsTests(unittest.TestCase):
    def test_vendor_manifest_matches_reviewed_checkout(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            vendor = root / "upstream"
            vendor.mkdir()
            (root / "windows").mkdir()
            source = ROOT / "windows/dependencies.json"
            (root / "windows/dependencies.json").write_bytes(source.read_bytes())
            doc = json.loads(source.read_text())
            self.assertEqual(doc["upstream"]["commit"], UPSTREAM_COMMIT)
            self.assertEqual(48, len(doc["packages"]))
            for name in doc["upstream"]["files"]:
                dest = vendor / name
                dest.parent.mkdir(exist_ok=True, parents=True)
                dest.write_bytes((UPSTREAM / name).read_bytes())
            check_distribution(root, vendor, UPSTREAM_COMMIT)
            (vendor / "mcp_errors.log").touch()
            check_distribution(root, vendor, UPSTREAM_COMMIT)
            (vendor / "not-in-release.py").touch()
            with self.assertRaises(RuntimeError):
                check_distribution(root, vendor, UPSTREAM_COMMIT)
            (vendor / "not-in-release.py").unlink()
            (vendor / "main.py").write_bytes(b"")
            with self.assertRaises(RuntimeError):
                check_distribution(root, vendor, UPSTREAM_COMMIT)

    def test_only_listed_application_code_is_bundled(self):
        manifest = json.loads((ROOT / "windows/files.json").read_text("utf-8"))
        for path, expected in manifest.items():
            self.assertFalse({".upstream", ".git", ".local", ".env", ".venv"} & set(Path(path).parts))
            self.assertEqual(hashlib.sha256((ROOT / path).read_bytes()).hexdigest(), expected, path)
        self.assertTrue(
            {"server.py", "windows_entry.py", "gateway_server.py", "telegram_setup/windows_pipe.py"}
            <= set(manifest)
        )

    def test_windows_filenames(self):
        for name in (r"C:\Загрузки\Наш файл.mp4", r"subfolder\видео.mov", "архив.zip"):
            validate_windows_name(name)
        for name in (
            r"\\server\share\file.txt",
            "C:local",
            "file.txt:extra",
            "a/NUL.txt",
            "prn",
            r"\absolute",
            "file.",
            "dir /file.txt",
            r"\\?\C:\temp\1",
            "x/../y",
            "abc\0",
        ):
            with self.subTest(name=name), self.assertRaises(ToolError):
                validate_windows_name(name)

    def test_codex_does_not_replace_unknown_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            original = b'[mcp_servers.telegram-personal]\ncommand = "prior"\nargs = ["x"]\n'
            path.write_bytes(original)
            with self.assertRaises(ValueError):
                register_codex(path)
            self.assertEqual(original, path.read_bytes())
            self.assertFalse(list(path.parent.glob("*.bak")))

    def test_codex_preserves_content_and_is_repeatable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            original = b'# keep\n[mcp_servers.other]\ncommand = "other"\n'
            path.write_bytes(original)
            self.assertEqual(register_codex(path), "configured")
            self.assertTrue(path.read_bytes().startswith(original))
            self.assertEqual(register_codex(path), "already_configured")
            self.assertEqual([p.read_bytes() for p in path.parent.glob("*.bak")], [original])
            row = tomllib.loads(path.read_text(encoding="utf-8"))["mcp_servers"]["telegram-personal"]
            self.assertEqual(row["args"], server_parameters()["args"])
            self.assertEqual(row["tool_timeout_sec"], 43500)

    def test_dot_scope_and_no_implicit_writes(self):
        minimal = profile({"enabled": ["read"]}, "11,-22", 5, [])
        self.assertFalse(minimal["all_chats"])
        self.assertFalse(minimal["all_contacts"])
        self.assertFalse(minimal["include_phones"])
        self.assertFalse(any("send" in key for key in minimal["actions"]))
        self.assertEqual(minimal["chat_ids"], [-22, 11])
        self.assertTrue(scope("ВСЕ")[0])
        for raw in ("", "0", "1,,2", "x", "https://example.org"):
            with self.assertRaises(ValueError):
                scope(raw)
        for n in (0, 366, -5):
            with self.assertRaises(ValueError):
                profile({"enabled": ["read"]}, "11", n, [])
        self.assertEqual(gateway_parameters()["args"][-3:], ["--agent", "dot", "--use-grants"])

    def test_dot_file_send_needs_separate_grant(self):
        config = dict(enabled=["read", "agent-peer-file"])
        with self.assertRaises(ValueError):
            profile(config, "42", 30, ["agent-peer-file"])
        config["peer_file_authorization"] = "owner-delegated"
        self.assertNotIn("send-peer-file", profile(config, "42", 30, [])["actions"])
        row = profile(config, "42", 30, ["agent-peer-file"])
        self.assertIn("send-peer-file", row["actions"])
        self.assertNotIn("send-peer-text", row["actions"])

    def test_delegation_needs_separate_wizard_approval(self):
        c = web_setup.SetupController()
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("telegram_setup.web_setup.private_dir", return_value=Path(tmp)),
            patch.object(web_setup.host, "WINDOWS", True),
            patch.object(c, "start_job") as job,
        ):
            with self.assertRaisesRegex(ValueError, "confirm_dot_writes"):
                c.install({"enabled": ["read", "agent-peer-file"]})
            job.assert_not_called()
            c.install({"enabled": ["read", "agent-peer-file"], "confirm_dot_writes": True})
            job.assert_called_once()

    def test_getfile_waits_without_retrying_writes(self):
        class Client:
            count = 0

            async def _call(self, sender, request):
                self.count += 1
                if self.count == 1:
                    raise errors.FloodWaitError(request=request, capture=4)
                return b"ok"

        async def check():
            client = Client()
            wait_for_file_reads(client)
            wait_for_file_reads(client)
            get = functions.upload.GetFileRequest(location=None, offset=0, limit=524288)
            send = functions.upload.SaveBigFilePartRequest(
                file_id=1, file_part=0, file_total_parts=1, bytes=b"x"
            )
            with self.assertRaises(errors.FloodWaitError):
                await client._call(None, get)
            token = _in_transfer.set(True)
            try:
                client.count = 0
                with self.assertRaises(errors.FloodWaitError):
                    await client._call(None, send)
                client.count = 0
                with patch("asyncio.sleep") as pause:
                    self.assertEqual(await client._call(None, get), b"ok")
                    pause.assert_awaited_once_with(5)
            finally:
                _in_transfer.reset(token)

        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
