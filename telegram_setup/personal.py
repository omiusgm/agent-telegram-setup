"""Preview or apply the owner's chosen local and fixed-stdio profile. No Telegram login."""
import argparse
import json
import os
from pathlib import Path
import shutil
import tempfile
import time

from .agents import AgentRegistry, AccessDenied
from .config import private_dir, prepare_private
from .permissions import validate_settings, load_settings, save_settings

LOCAL = {
    'files': {'read','media','download'},
    'personal': {'read','media','download','send-text','send-files','saved-video',
                 'bot-buttons','stickers','stories','transcribe'},
}
REMOTE = {
    'files': ({'agent-attachments'}, {'read-attachments'}),
    'personal': ({'agent-attachments','saved-files','agent-profiles','agent-voice',
                  'agent-poll-read','agent-poll-create','agent-poll-close','agent-bot-read'},
                 {'read-attachments','send-saved-file','download-saved-file','send-saved-text',
                  'public-search','read-profiles','read-avatars','read-polls','create-polls',
                  'close-own-polls','read-owned-bots'}),
}


def selection(current, profile, row=None, *, peer_sends=False):
    """Add selected features. Never extend expiry, chat IDs, contacts or bot targets."""
    updated = dict(current)
    enabled = set(current['enabled']) | LOCAL[profile]
    if 'transcribe' in enabled and not current.get('transcription_engine'):
        updated['transcription_engine'] = 'telegram'
    if row is not None:
        row = dict(row)
        caps, grants = REMOTE[profile]
        enabled.update(caps)
        actions = set(row['actions']) | grants
        if peer_sends:
            if profile != 'personal':
                raise ValueError('Peer messages need the personal profile')
            enabled.update(('agent-peer-text','agent-peer-file'))
            actions.update(('send-peer-text','send-peer-file'))
            updated.update(peer_text_authorization='owner-delegated',
                           peer_file_authorization='owner-delegated')
            if 'peer_file_grants' in updated:
                updated['peer_file_grants'] = ['dot']
        row['actions'] = sorted(actions)
    elif peer_sends:
        raise ValueError('Select the existing dot profile first')
    updated['enabled'] = sorted(enabled)
    return validate_settings(updated), row


def run(args):
    folder = private_dir()
    permissions = folder/'permissions.json'
    if not permissions.is_file() and 'AGENT_TELEGRAM_ACCESS' not in os.environ:
        raise ValueError('Choose permissions with bootstrap.py first')
    if permissions.is_symlink():
        raise ValueError('Review the permissions file path')
    current = load_settings()
    if permissions.exists() and set(json.loads(permissions.read_bytes())) - set(current):
        raise ValueError('Unknown settings found. Review before changing permissions.')
    registry = AgentRegistry(folder/'agents.json')
    data = before = None
    if args.agent:
        if args.peer_sends and args.agent != 'dot':
            raise ValueError('Peer sends require the fixed dot profile')
        registry.profile(args.agent)
        data = registry.load()
        before = data['agents'][args.agent]
        if not before['enabled'] or (before.get('expires_at') is not None and before['expires_at'] <= time.time()):
            raise AccessDenied('agent_disabled_or_expired')
    settings, row = selection(current, args.profile, before, peer_sends=args.peer_sends)
    plan = {'local_add': sorted(set(settings['enabled']) - set(current['enabled'])),
            'engine': settings['transcription_engine'], 'agent':args.agent,
            'agent_add': sorted(set(row['actions'])-set(before['actions'])) if row else [],
            'chat_scope_changed':False, 'contacts_changed':False,
            'owner_delegated_sends':args.peer_sends, 'applied':False}
    if not args.apply or (settings == current and before == row):
        return plan
    if load_settings() != current or (data is not None and registry.load() != data):
        raise ValueError('Concurrent configuration change')
    backup = Path(tempfile.mkdtemp(dir=prepare_private(),prefix='before-profile-'))
    if permissions.is_file():
        shutil.copyfile(permissions,backup/'permissions.json')
    if data is not None:
        shutil.copyfile(registry.path,backup/'agents.json')
    try:
        save_settings(settings)
        if data is not None:
            data['agents'][args.agent] = row
            registry.save(data)
            registry.profile(args.agent)
        if load_settings()!=settings:
            raise ValueError('Settings did not persist')
    except BaseException:
        if (backup/'permissions.json').exists():
            os.replace(backup/'permissions.json', permissions)
        elif permissions.exists():
            permissions.rename(backup/'failed-permissions.json')
        if (backup/'agents.json').exists():
            os.replace(backup/'agents.json', registry.path)
        raise
    return dict(plan, applied=True, backup=backup.name, restart_required=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile',choices=LOCAL,default='personal')
    parser.add_argument('--agent',help='Existing fixed stdio identity. No new chat grants.')
    parser.add_argument('--peer-sends',action='store_true',
                        help='Explicit owner choice for delegated Dot messages/files in permitted chats')
    parser.add_argument('--apply',action='store_true',help='Only after the account owner approves this plan')
    args = parser.parse_args(argv)
    try:
        print(json.dumps(run(args), ensure_ascii=False, indent=2))
    except (ValueError, RuntimeError, OSError, AccessDenied) as exc:
        parser.error('Cannot update this profile. Check the installation, existing grants and expiration. '
                     +type(exc).__name__)


if __name__ == '__main__':
    main()
