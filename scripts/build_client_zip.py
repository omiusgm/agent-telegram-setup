"""Build a source-only package from an explicit, reviewed public Git tree."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import zipfile

from check_public import ROOT, PUBLIC_FILES, main as check_public


def git(*args):
    return subprocess.check_output(['git',*args],cwd=ROOT)


def build(destination):
    check_public()
    names = sorted(set(PUBLIC_FILES))
    tracked = git('ls-files','-z').decode().strip('\0').split('\0')
    if names != sorted(tracked) or git('status','--porcelain','--untracked-files=no'):
        raise ValueError('Commit only the reviewed public file set, then rebuild')
    spec={'format':1,'files':{}}
    prefix = 'Telegram-MCP/'
    with zipfile.ZipFile(destination,'x',compression=zipfile.ZIP_DEFLATED,compresslevel=8) as archive:
        for name in names:
            p=ROOT/name
            if p.is_symlink() or not p.is_file():
                raise ValueError('Unexpected source path')
            content=git('show','HEAD:'+name)
            if content!=p.read_bytes():
                raise ValueError('Source changed')
            # Previous client releases only, never inspect the user's data directory.
            hashes=set()
            for tag in ('86a6963','d63a78d','4943cd3','6dc6dcc','7bc0a39','0a9c48f'):
                previous=subprocess.run(['git','show',tag+':'+name],cwd=ROOT,capture_output=True)
                if previous.returncode==0:
                    hashes.add(hashlib.sha256(previous.stdout).hexdigest())
            spec['files'][name]={'sha256':hashlib.sha256(content).hexdigest(),
                                 'previous':sorted(hashes),'executable':bool(p.stat().st_mode & 0o111)}
            info=zipfile.ZipInfo(prefix+name,(2026,12,18,0,0,0))
            info.external_attr=(0o100755 if spec['files'][name]['executable'] else 0o100644)<<16
            info.compress_type=zipfile.ZIP_DEFLATED
            archive.writestr(info,content)
        info=zipfile.ZipInfo(prefix+'UPDATE.json',(2026,12,18,0,0,0))
        info.external_attr=0o100644<<16
        info.compress_type=zipfile.ZIP_DEFLATED
        archive.writestr(info,json.dumps(spec,sort_keys=True,ensure_ascii=False,indent=2)+'\n')
    with zipfile.ZipFile(destination) as archive:
        if archive.testzip() or len(archive.namelist())!=len(names)+1:
            raise ValueError('Invalid archive')
    print('Verified',len(names),'public files and update index')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination',type=Path)
    build(parser.parse_args().destination)
