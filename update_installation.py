"""Apply the client ZIP to an existing source directory. Preview unless --apply."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile

ROOT = Path(__file__).resolve().parent
CHECKS = ('server.py', 'telegram_setup/server.py', 'telegram_setup/config.py', 'bootstrap.py')


def digest(p):
    with p.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()


def validate(base, key):
    relative = Path(key)
    if (relative.is_absolute() or '..' in relative.parts or not relative.parts or
            any(x.startswith('.') and x not in {'.gitignore','.github'} for x in relative.parts)
            or any(x in {'private','files','secrets','credentials.json'} for x in relative.parts)
            or '\\' in key):
        raise ValueError('Unsafe package entry')
    p = base/relative
    if p.is_symlink() or p.resolve()!=p:
        raise ValueError('Review symbolic link: '+key)
    if p.exists() and (not p.is_file() or p.stat().st_nlink!=1 or p.stat().st_uid!=os.getuid()):
        raise ValueError('Review local file: '+key)
    return p


def plan(source, target):
    if (target == source or source in target.parents or target in source.parents or
            not all(validate(target,k).is_file() for k in CHECKS)):
        raise ValueError('Use a separate, existing agent-telegram-setup directory')
    spec = json.loads((source/'UPDATE.json').read_text())
    if spec.get('format') != 1 or not set(CHECKS) <= spec['files'].keys():
        raise ValueError('Invalid update index')
    changes = []
    conflicts = []
    for name,info in spec['files'].items():
        src = validate(source, name)
        if digest(src)!=info['sha256']:
            raise ValueError('Archive integrity failure: '+name)
        if name.startswith('.github/'):
            continue
        dest = validate(target, name)
        old = digest(dest) if dest.exists() else None
        if old == info['sha256']:
            continue
        if old is not None and old not in info['previous']:
            conflicts.append(name)
        else:
            changes.append((name,old,info['sha256'],info.get('executable',False)))
    if conflicts:
        raise ValueError('Local changes preserved. Review these files before updating: '+', '.join(conflicts))
    return changes


@contextmanager
def stopped(target):
    home=Path(os.environ.get('AGENT_TELEGRAM_HOME',target/'.local')).expanduser().resolve()
    if not home.is_dir() or home.stat().st_uid!=os.getuid():
        raise ValueError('Check AGENT_TELEGRAM_HOME and the selected installation')
    lock=home/'client.lock'
    fd=os.open(lock,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'r+') as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('Unexpected lock type')
        fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield


def apply(source, target, changes):
    with stopped(target):
        if plan(source,target)!=changes:
            raise ValueError('Source changed since preview')
        if not changes:
            return None
        backup=Path(tempfile.mkdtemp(dir=target.parent,prefix='.telegram-before-update-'))
        (backup/'changes.json').write_text(json.dumps(changes))
        written=[]
        try:
            for key,old,expected,executable in changes:
                dest=validate(target,key)
                src=validate(source,key)
                if (digest(dest) if dest.exists() else None)!=old:
                    raise ValueError('Concurrent change: '+key)
                if old:
                    (backup/key).parent.mkdir(parents=True,exist_ok=True)
                    shutil.copy2(dest,backup/key)
                    if digest(backup/key)!=old:
                        raise ValueError('Backup verification failed: '+key)
                dest.parent.mkdir(parents=True,exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=dest.parent,delete=False) as tmp:
                    temp=Path(tmp.name)
                    with src.open('rb') as stream:
                        shutil.copyfileobj(stream,tmp)
                    os.fchmod(tmp.fileno(),0o755 if executable else 0o644)
                if digest(temp)!=expected:
                    raise ValueError('Update verification failed: '+key)
                os.replace(temp,dest)
                written.append((dest,key,old))
            if plan(source,target):
                raise ValueError('Update did not complete')
        except BaseException:
            for dest,key,old in reversed(written):
                if old:
                    shutil.copy2(backup/key,dest)
                else:
                    (backup/'added'/key).parent.mkdir(parents=True,exist_ok=True)
                    dest.rename(backup/'added'/key)
            raise
        return backup


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('installation',type=Path)
    parser.add_argument('--apply',action='store_true',help='Requires the correct data home and stopped MCP')
    args=parser.parse_args()
    os.umask(0o077)
    try:
        if not (ROOT/'UPDATE.json').is_file():
            raise ValueError('This helper is for the release ZIP. For a clean Git installation use git pull --ff-only.')
        dest=args.installation.expanduser().resolve(strict=True)
        changes=plan(ROOT,dest)
        result={'files_to_update':len(changes),'applied':False,'login_changed':False}
        if args.apply and changes:
            result.update(backup=str(apply(ROOT,dest,changes)),applied=True)
        print(json.dumps(result,ensure_ascii=False))
    except BlockingIOError:
        parser.error('Telegram MCP is running. Stop its clients and backend before applying.')
    except (OSError,ValueError,KeyError) as exc:
        parser.error(str(exc))


if __name__=='__main__':
    main()
