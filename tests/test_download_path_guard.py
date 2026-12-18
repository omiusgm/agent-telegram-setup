import asyncio
from pathlib import Path
import tempfile
import unittest

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from telegram_setup.download_path_guard import install_download_path_guard, validate_download_path


class DownloadPathGuardTests(unittest.TestCase):
    def test_rule_names_suffix_replacement_and_config_dirs_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ["AGENTS.md", "agents.TXT", "SKILL.pdf", "CLAUDE", "GEMINI.txt",
                         "INSTRUCTIONS.docx", "AGENTS.override.txt", "CLAUDE.local.pdf",
                         ".codex/config.toml", "notes/.claude/rules/a.md", ".agents/a.txt", ".git/config"]:
                with self.subTest(name=name), self.assertRaises(ToolError):
                    validate_download_path(name, files_root=root)
            for name in [None, "", "telegram-document.txt", "my-agents.md", "report.pdf", "notes/guide.md"]:
                validate_download_path(name, files_root=root)

    def test_trusted_installation_ancestor_is_not_downloaded_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / ".codex" / "trusted" / "files"
            root.mkdir(parents=True)
            validate_download_path(str(root / "report.pdf"), files_root=root)
            with self.assertRaises(ToolError):
                validate_download_path(str(root / ".codex" / "config.toml"), files_root=root)

    def test_symlink_into_rule_filename_or_config_dir_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            (base / "notes.txt").symlink_to(base / "AGENTS.md")
            (base / ".codex").mkdir()
            (base / "normal").symlink_to(base / ".codex", target_is_directory=True)
            for name in ["notes.txt", "normal/config.toml"]:
                with self.subTest(name=name), self.assertRaises(ToolError):
                    validate_download_path(name, files_root=root)

    def test_tool_schema_and_original_wrapper_retained_denial_does_not_call_original(self):
        async def run():
            with tempfile.TemporaryDirectory() as root:
                mcp = FastMCP("synthetic")
                calls = []

                @mcp.tool()
                async def download_media(chat_id: int, message_id: int, file_path: str | None = None) -> str:
                    calls.append((chat_id, message_id, file_path))
                    return "original-account-wrapper-was-called"

                original_tool = mcp._tool_manager.get_tool("download_media")
                schema = original_tool.parameters.copy()
                metadata = original_tool.fn_metadata
                install_download_path_guard(mcp, files_root=root)
                install_download_path_guard(mcp, files_root=root)
                self.assertIs(mcp._tool_manager.get_tool("download_media"), original_tool)
                self.assertEqual(original_tool.parameters, schema)
                self.assertIs(original_tool.fn_metadata, metadata)
                with self.assertRaises(ToolError):
                    await original_tool.fn(1, 2, "AGENTS.txt")
                self.assertEqual(calls, [])
                self.assertEqual(await original_tool.fn(1, 2, "telegram-document.txt"),
                                 "original-account-wrapper-was-called")
                self.assertEqual(calls, [(1, 2, "telegram-document.txt")])
                self.assertFalse(install_download_path_guard(FastMCP("no-download"), files_root=root))
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
