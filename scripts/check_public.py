"""Check the explicit publication set; never inspect local account data."""

import re
import json
import struct
import subprocess
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_FILES = (
    ".gitattributes",
    "windows/QUICKSTART.txt",
    "START.cmd",
    "DOT.cmd",
    "RUN.cmd",
    "telegram_setup/windows_dot.py",
    "CHECK.cmd",
    "PATHS.cmd",
    "CODEX.cmd",
    "STATUS.cmd",
    "WINDOWS.md",
    "windows/install.py",
    "windows/launch.cmd",

    "windows/dependencies.json",
    "windows/files.json",
    "tests/test_windows.py",
    "windows_entry.py",
    "windows_check.py",
    "scripts/build_windows.py",
    "telegram_setup/platform_io.py",
    "telegram_setup/windows_pipe.py",
    "telegram_setup/windows_runtime.py",

    "START.md",
    "scripts/build_client_zip.py",
    "scripts/check_large_transfers.py",
    "scripts/receive_attachment.py",
    "telegram_setup/action_audit.py",
    "telegram_setup/action_log.py",
    "telegram_setup/approved_text.py",
    "telegram_setup/approved_text_transport.py",
    "telegram_setup/bot_buttons.py",
    "telegram_setup/bot_control_policy.py",
    "telegram_setup/bounded_inspection.py",
    "telegram_setup/download_path_guard.py",
    "telegram_setup/inspection_worker.py",
    "telegram_setup/message_deletion.py",
    "telegram_setup/message_deletion_mcp.py",
    "telegram_setup/owner_peer_approval.py",
    "telegram_setup/owner_peer_file_approval.py",
    "telegram_setup/peer_files.py",
    "telegram_setup/peer_text_backend.py",
    "telegram_setup/personal.py",
    "telegram_setup/saved_video.py",
    "telegram_setup/sticker_controls.py",
    "telegram_setup/sticker_tools.py",
    "telegram_setup/story_controls.py",
    "telegram_setup/story_tools.py",
    "telegram_setup/telegram_provenance.py",
    "telegram_setup/transfer_jobs.py",
    "telegram_setup/transfer_limits.py",
    "tests/test_action_audit.py",
    "tests/test_approved_text.py",
    "tests/test_approved_text_gateway.py",
    "tests/test_bot_buttons.py",
    "tests/test_bot_control_policy.py",
    "tests/test_bounded_inspection.py",
    "tests/test_client_upgrade.py",
    "tests/test_download_path_guard.py",
    "tests/test_large_files.py",
    "tests/test_message_deletion.py",
    "tests/test_owner_peer_approval.py",
    "tests/test_peer_text_backend.py",
    "tests/test_receive_attachment.py",
    "tests/test_sticker_controls.py",
    "tests/test_sticker_tools.py",
    "tests/test_story_controls.py",
    "tests/test_telegram_provenance.py",
    "tests/test_transfer_jobs.py",
    "tests/test_zip_upgrade.py",
    "update_installation.py",
    ".gitignore", "README.md", "AGENTS.md", "LICENSE", "bootstrap.py", "server.py", "verify_mcp.py",
    "telegram_setup/__init__.py", "telegram_setup/config.py", "telegram_setup/login.py", "telegram_setup/server.py",
    "telegram_setup/permissions.py", "telegram_setup/access_guard.py", "tests/test_permissions.py",
    "tests/test_setup.py", "tests/offline_server.py", "scripts/check_public.py",
    "docs/agent-handoff.md", "docs/troubleshooting.md", "docs/sending.md", "docs/verification.md", "docs/permissions.md",
    "examples/global-AGENTS.md", "examples/mcp-config.toml", "scripts/create-client-file.html",
    "guard_server.py", "verify_guard.py", "tests/test_conversation_guard.py", "tests/fake_guard_upstream.py",
    "telegram_setup/conversation_guard/__init__.py", "telegram_setup/conversation_guard/__main__.py",
    "telegram_setup/conversation_guard/policy.py", "telegram_setup/conversation_guard/store.py",
    "telegram_setup/conversation_guard/broker.py", "telegram_setup/conversation_guard/server.py",
    "docs/conversation-guard.md", "docs/prompt-injection-research.md",
    "examples/guard-templates.json", "examples/guarded-mcp-config.toml",
    "telegram_setup/conversation_guard/reader.py", "telegram_setup/conversation_guard/errors.py",
    "tests/guard_fixtures.py", "tests/verify_read_draft.py", "tests/test_reader_boundary.py",
    "telegram_setup/relay.py", "telegram_setup/shared.py", "telegram_setup/client.py",
    "telegram_setup/history_pages.py", "telegram_setup/owned_inventory.py",
    "tests/test_shared.py", "tests/offline_shared.py", "tests/test_read_extensions.py",
    "docs/shared-connection.md", "docs/history-and-inventory.md", "docs/notes-migration.md",
    "docs/knowledge-catalog.md", "examples/knowledge-catalog.schema.json",
    "CHANGELOG.md", "mcp_client.py",
    "docs/linux-multi-agent-plan.md", "examples/remote-reader-codex.toml",
    "examples/remote-reader-claude.mcp.json",
    "gateway_server.py", "telegram_setup/agents.py", "telegram_setup/reader_gateway.py",
    "telegram_setup/gateway.py", "telegram_setup/dialog_pages.py",
    "tests/test_agent_gateway.py", "tests/test_gateway_http.py", "tests/test_dialog_pages.py",
    "examples/agents-readonly.json", "deploy/agent-telegram-backend.service",
    "deploy/agent-telegram-reader.service",
    "stage_linux.py", "docs/linux-service.md",
    "tests/offline_gateway.py", "tests/test_gateway_stdio.py",
    "tests/test_client_environment.py",
    "setup_web.py", "telegram_setup/web_setup.py", "telegram_setup/web_login.py",
    "telegram_setup/web_assets/index.html", "telegram_setup/web_assets/app.js",
    "telegram_setup/web_assets/style.css", "tests/test_web_setup.py", "tests/test_web_env_import.py",
    "TelegramSetup.app/Contents/Info.plist", "TelegramSetup.app/Contents/MacOS/run-setup",
    "scripts/create_linux_launcher.py",
    "docs/web-setup.md",
    "telegram_setup/saved_text.py", "tests/test_saved_text.py", "tests/offline_saved_text.py",
    "docs/saved-text-mvp.md",
    "docs/dot-client-guide.md", "docs/dot-agent-handoff.md", "docs/setup-flow-contract.md",
    "docs/dot-guide-steps.json", "scripts/build_dot_guide.py", "scripts/render_dot_guide.cjs",
    "docs/assets/dot-guide/00-route.svg", "docs/assets/dot-guide/00-route.png",
    "docs/assets/dot-guide/01-telegram.svg", "docs/assets/dot-guide/01-telegram.png",
    "docs/assets/dot-guide/02-tunnel.svg", "docs/assets/dot-guide/02-tunnel.png",
    "docs/assets/dot-guide/03-runtime-key.svg", "docs/assets/dot-guide/03-runtime-key.png",
    "docs/assets/dot-guide/04-polling.svg", "docs/assets/dot-guide/04-polling.png",
    "docs/assets/dot-guide/05-plugin.svg", "docs/assets/dot-guide/05-plugin.png",
    "docs/assets/dot-guide/06-dot-read.svg", "docs/assets/dot-guide/06-dot-read.png",
    "docs/assets/dot-guide/07-saved-text.svg", "docs/assets/dot-guide/07-saved-text.png",
    "docs/saved-files-and-search-plan.md", "tests/offline_file_transport.py",
    "tests/test_file_transport_contract.py",
    "telegram_setup/private_state.py", "telegram_setup/scoped_search.py", "telegram_setup/search_pages.py",
    "telegram_setup/file_transport.py", "telegram_setup/saved_files.py", "telegram_setup/file_gateway.py",
    "tests/test_scoped_search.py", "tests/test_search_pages.py", "tests/test_saved_files.py",
    "tests/test_search_files_stdio.py", "tests/offline_search_files.py", "docs/scoped-search-and-files.md",
    "telegram_setup/file_probe.py", "tests/test_file_probe.py",
    "telegram_setup/account_search.py", "tests/test_account_search.py",
    "telegram_setup/photos.py", "telegram_setup/photo_gateway.py", "docs/selected-photos.md",
    "tests/test_photos.py", "tests/test_photos_stdio.py", "tests/offline_photos.py",
    "telegram_setup/peer_profiles.py", "telegram_setup/peer_gateway.py", "docs/peer-profiles.md",
    "tests/test_peer_profiles.py", "tests/test_peer_stdio.py", "tests/offline_peer_profiles.py",
    "telegram_setup/attachment_gateway.py", "tests/test_attachments.py", "tests/test_attachment_stdio.py",
    "docs/attachments.md",
    'telegram_setup/source_intents.py',
    'telegram_setup/requested_sources.py',
    'tests/test_requested_sources.py',
    'docs/requested-sources.md',
    # Polls, BotFather guard and opt-in bot administration were published
    # after the original list; they must be checked as well.
    'docs/polls.md', 'docs/botfather-output-guard.md', 'docs/owned-bots.md',
    'telegram_setup/poll_backend.py', 'telegram_setup/poll_common.py',
    'telegram_setup/poll_gateway.py', 'telegram_setup/poll_receipts.py',
    'telegram_setup/sensitive_peer.py', 'telegram_setup/newbot_approval.py',
    'telegram_setup/newbot_backend.py', 'telegram_setup/newbot_gateway.py',
    'telegram_setup/newbot_protocol.py', 'telegram_setup/newbot_store.py',
    'telegram_setup/newbot_token_files.py', 'telegram_setup/newbot_worker.py',
    'telegram_setup/owned_bot_gateway.py', 'telegram_setup/owned_bots.py',
    'telegram_setup/owner_bot_notification_backend.py',
    'telegram_setup/owner_bot_notification_gateway.py', 'telegram_setup/owner_bot_notifications.py',
    'tests/offline_newbot_gateway.py', 'tests/offline_owned_bots.py',
    'tests/offline_owner_bot_gateway.py', 'tests/offline_polls.py', 'tests/offline_sensitive_gateway.py',
    'tests/test_newbot_barrier.py', 'tests/test_newbot_integration.py', 'tests/test_newbot_preflight.py', 'tests/test_newbot_protocol.py',
    'tests/test_newbot_store.py', 'tests/test_newbot_token_files.py', 'tests/test_newbot_worker.py',
    'tests/test_owned_bot_all_scope.py', 'tests/test_owned_bots.py',
    'tests/test_owner_bot_notifications.py', 'tests/test_polls.py', 'tests/test_sensitive_peer.py',
    # Onboarding guide and synthetic screenshots; PNGs contain image chunks only.
    'docs/start-here.md', 'docs/remote-owner-setup.md',
    'docs/assets/start-here/01-capabilities.png', 'docs/assets/start-here/02-login.png',
    'docs/assets/start-here/03-check.png', 'scripts/save_tunnel_key.py',
    'scripts/fake_setup_preview.py', 'scripts/capture_setup_guide.cjs',
    'tests/test_save_tunnel_key.py', 'tests/test_macos_launcher.py', 'tests/test_fake_setup_preview.py',
    'tests/test_public_guide.py', 'tests/test_linux_launcher.py',
    'telegram_setup/native_transcription.py', 'telegram_setup/native_transcription_gateway.py',
    'telegram_setup/native_voice_store.py', 'docs/native-transcription.md',
    'tests/offline_native_transcription.py', 'tests/test_native_transcription.py',
    'tests/test_native_transcription_stdio.py', 'tests/test_native_voice_store.py',
    'CONTRIBUTING.md',
    'SECURITY.md',
    'CODE_OF_CONDUCT.md',
    '.github/ISSUE_TEMPLATE/bug_report.yml',
    '.github/ISSUE_TEMPLATE/feature_request.yml',
    '.github/ISSUE_TEMPLATE/config.yml',
    '.github/pull_request_template.md',
    '.github/workflows/community.yml',
)
FORBIDDEN = (
    re.compile(r"/(?:Users|home)/[^\s/]+/"),
    re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])"),
    re.compile(r"\b(?:tunnel_[A-Za-z0-9]{16,}|org-[A-Za-z0-9]{12,})\b"),
    re.compile(r"\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b"),
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\b(?:ghp_|github_pat_|sk-)[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\+\d[\d ()-]{9,}\d"),
)


def check_png(data):
    if not data.startswith(b'\x89PNG\r\n\x1a\n') or len(data) > 3000000:
        raise ValueError('invalid PNG header or size')
    offset, kinds = 8, []
    dimensions = None
    while offset < len(data):
        if offset + 12 > len(data):
            raise ValueError('truncated PNG')
        length = struct.unpack('>I', data[offset:offset+4])[0]
        end = offset + length + 12
        kind = data[offset+4:offset+8]
        if end > len(data) or kind not in (b'IHDR', b'IDAT', b'IEND'):
            raise ValueError('PNG contains unsupported or metadata chunks')
        if zlib.crc32(data[offset+4:end-4]) & 0xffffffff != struct.unpack('>I', data[end-4:end])[0]:
            raise ValueError('PNG chunk checksum mismatch')
        if kind == b'IHDR':
            if length != 13:
                raise ValueError('invalid PNG dimensions')
            dimensions = struct.unpack('>II', data[offset+8:offset+16])
        kinds.append(kind)
        offset = end
    if kinds.count(b'IHDR') != 1 or kinds[0] != b'IHDR' or kinds[-1] != b'IEND' or b'IDAT' not in kinds:
        raise ValueError('invalid PNG structure')
    if dimensions != (1200, 800):
        raise ValueError('unexpected teaching image dimensions')
    return dimensions


def check_svg(text):
    if '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper() or '@import' in text:
        raise ValueError('active SVG content')
    root = ET.fromstring(text)
    allowed = {'svg', 'title', 'desc', 'style', 'g', 'rect', 'circle', 'line', 'polyline', 'path', 'polygon', 'text', 'tspan'}
    for node in root.iter():
        if node.tag.rsplit('}', 1)[-1] not in allowed:
            raise ValueError('unsupported SVG element')
        for key, value in node.attrib.items():
            if key.lower().startswith('on') or key.rsplit('}', 1)[-1] == 'href' or 'url(' in value:
                raise ValueError('external or active SVG attribute')
    if 'url(' in text or root.get('viewBox') != '0 0 1200 800':
        raise ValueError('unexpected SVG resources or canvas')
    if 'Учебная иллюстрация' not in text or 'условные данные' not in text:
        raise ValueError('missing teaching illustration label')


def check_guide_index():
    data = json.loads((ROOT / 'docs/dot-guide-steps.json').read_text())
    steps = data.get('steps', [])
    if len(steps) != 8 or len({row['id'] for row in steps}) != 8:
        raise ValueError('invalid guide step map')
    for row in steps:
        if row.get('kind') != 'teaching_illustration' or row.get('uses_real_account_data') is not False:
            raise ValueError('illustration provenance missing')
        for key in ('image', 'editable_source', 'guide'):
            target, _, anchor = row[key].partition('#')
            path = (ROOT / 'docs' / target).resolve()
            if not path.is_relative_to((ROOT / 'docs').resolve()) or not path.is_file():
                raise ValueError('guide path missing or outside docs')
            if 'docs/' + target not in PUBLIC_FILES:
                raise ValueError('guide references a non-public file')
            if anchor and f'id="{anchor}"' not in path.read_text():
                raise ValueError('guide anchor missing')


def unreviewed_tracked_files():
    """Flag newly tracked files without reading any unlisted file contents."""
    marker = ROOT / '.git'
    if not marker.exists() and not marker.is_symlink():
        return []  # Exported archives have no Git index to inspect.
    result = subprocess.run(['git', 'ls-files', '-z'], cwd=ROOT, check=True,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    names = [part.decode('utf-8', 'surrogateescape') for part in result.stdout.split(b'\0') if part]
    return sorted(set(names) - set(PUBLIC_FILES))


def main():
    failures = []
    for relative in PUBLIC_FILES:
        path = ROOT / relative
        if not path.is_file() or path.is_symlink():
            failures.append(relative + ": missing or symlink")
            continue
        if path.suffix == '.png':
            try:
                check_png(path.read_bytes())
            except (ValueError, struct.error):
                failures.append(relative + ': invalid teaching PNG or embedded metadata')
            continue
        text = path.read_text(encoding="utf-8")
        if any(pattern.search(text) for pattern in FORBIDDEN):
            failures.append(relative + ": possible private value (content not printed)")
        if path.suffix == '.svg':
            try:
                check_svg(text)
            except (ValueError, ET.ParseError):
                failures.append(relative + ': invalid or active teaching SVG')
        if path.suffix == ".md":
            for target in re.findall(r"\]\(([^\s)]+)\)", text):
                if "://" in target or target.startswith("#"):
                    continue
                if not (path.parent / target.split("#", 1)[0]).resolve().is_file():
                    failures.append(relative + ": broken relative link")
    try:
        check_guide_index()
    except (OSError, ValueError, KeyError):
        failures.append('docs/dot-guide-steps.json: invalid step/image/link mapping')
    try:
        missing = unreviewed_tracked_files()
        if missing:
            failures.append(f'{len(missing)} tracked file(s) outside the explicit public set; contents were not read')
    except (OSError, subprocess.SubprocessError):
        failures.append('Could not verify the tracked public file list')
    if failures:
        raise SystemExit("\n".join(failures))
    print(f"Public check passed: {len(PUBLIC_FILES)} explicit files, no flagged values or broken local links")


if __name__ == "__main__":
    main()

