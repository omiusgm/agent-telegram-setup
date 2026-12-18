from pathlib import Path
import fcntl
import hashlib
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from update_installation import plan, apply, CHECKS


class ZipTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src=Path(tmp.name).resolve()/'delivery'
        self.dest=self.src.parent/'current'
        self.state=self.dest/'.local'
        index={}
        for name in (*CHECKS,'scripts/extra.py'):
            for root in (self.src,self.dest):
                (root/name).parent.mkdir(parents=True,exist_ok=True)
            (self.src/name).write_bytes(b'new')
            if name in CHECKS:
                (self.dest/name).write_bytes(b'published')
            index[name]=dict(sha256=hashlib.sha256(b'new').hexdigest(),
                             previous=[hashlib.sha256(b'published').hexdigest()])
        (self.src/'UPDATE.json').write_text(json.dumps(dict(format=1,files=index)))
        self.state.mkdir(mode=0o700)
        (self.state/'marker').write_bytes(b'synthetic')
        env=patch.dict(os.environ,AGENT_TELEGRAM_HOME=str(self.state))
        env.start()
        self.addCleanup(env.stop)

    def test_backup_preservation_and_repeat(self):
        changes=plan(self.src,self.dest)
        self.assertEqual(len(changes),len(CHECKS)+1)
        backup=apply(self.src,self.dest,changes)
        self.assertEqual((backup/'server.py').read_bytes(),b'published')
        self.assertEqual(plan(self.src,self.dest),[])
        self.assertEqual((self.state/'marker').read_bytes(),b'synthetic')
        self.assertFalse((backup/'.local').exists())

    def test_live_lock_and_modified_file(self):
        with (self.state/'client.lock').open('w') as f:
            fcntl.flock(f,fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                apply(self.src,self.dest,plan(self.src,self.dest))
        (self.dest/'server.py').write_bytes(b'custom')
        with self.assertRaises(ValueError):
            plan(self.src,self.dest)
        self.assertEqual((self.dest/'server.py').read_bytes(),b'custom')

    def test_symlink_and_changed_source_rejected(self):
        (self.dest/'scripts/extra.py').symlink_to(self.state/'marker')
        with self.assertRaises(ValueError):
            plan(self.src,self.dest)
        (self.dest/'scripts/extra.py').unlink()
        (self.src/'server.py').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            plan(self.src,self.dest)
