import asyncio
import contextlib
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from telegram_setup.agents import AgentRegistry, AccessDenied, READ_ACTIONS
from telegram_setup.config import ROOT
from telegram_setup.gateway import apply_grants, validate_backend_catalog
from telegram_setup.permissions import load_settings, save_settings
from telegram_setup.personal import run, selection


class ClientUpgradeTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home=Path(temp.name)
        env=patch.dict(os.environ, AGENT_TELEGRAM_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.settings=save_settings(dict(schema_version=1, enabled=['read','transcribe'], transcription_engine='whisper'))
        self.registry=AgentRegistry(self.home/'agents.json')
        self.row=dict(actions=sorted(READ_ACTIONS), enabled=True, token_sha256='a'*64, chat_ids=[101],
                      contact_ids=[], expires_at=int(time.time())+900)
        self.registry.save(dict(schema_version=1,agents={'dot':self.row,'other':dict(self.row)}))
        self.options=NS(profile='personal', agent='dot', peer_sends=False, apply=False)

    def test_preview_preserves_every_file_and_approval_preserves_scopes(self):
        snapshot={p.name:p.read_bytes() for p in self.home.iterdir()}
        self.assertFalse(run(self.options)['applied'])
        self.assertEqual(snapshot, {p.name:p.read_bytes() for p in self.home.iterdir()})
        self.options.apply=True
        report=run(self.options)
        self.assertTrue(report['applied'])
        self.assertEqual(load_settings()['transcription_engine'],'whisper')
        self.assertNotIn('delete',load_settings()['enabled'])
        self.assertNotIn('send-peer-file',self.registry.profile('dot')['actions'])
        self.assertEqual(self.registry.load()['agents']['other'],self.row)
        for key in ('chat_ids','token_sha256','expires_at','contact_ids'):
            self.assertEqual(self.registry.profile('dot')[key],self.row[key])
        self.assertFalse(run(self.options)['applied'])
        for name, old in snapshot.items():
            self.assertEqual((self.home/report['backup']/name).read_bytes(),old)

    def test_files_only_and_revoked_profile(self):
        self.options.apply=True
        self.options.profile='files'
        report=run(self.options)
        self.assertEqual(report['agent_add'],['read-attachments'])
        self.assertFalse(set(report['local_add']) & {'send-text','send-files','saved-files'})
        data=self.registry.load()
        data['agents']['dot']['enabled']=False
        self.registry.save(data)
        with self.assertRaises(AccessDenied):
            run(self.options)

    def test_trusted_sends_are_separate_and_only_for_dot(self):
        self.options.peer_sends=True
        self.options.apply=True
        self.options.agent='other'
        with self.assertRaises(ValueError):
            run(self.options)
        self.options.agent='dot'
        run(self.options)
        d=load_settings()
        self.assertEqual(d['peer_file_authorization'],'owner-delegated')
        args=NS(agent='dot')
        apply_grants(args,self.registry.profile('dot'),d)
        self.assertTrue(args.enable_peer_files and args.enable_peer_text and args.enable_attachments)
        self.assertFalse(getattr(args,'enable_newbot', False))

    def test_coexistence_has_no_catchall(self):
        def tool(name):
            return NS(name=name,annotations=NS(readOnlyHint=False))
        enabled,_=selection(self.settings,'personal')
        validate_backend_catalog([tool('send_file'), tool('download_media')],enabled)
        for name in ('delete_chat_history','unregistered_write'):
            with self.assertRaises(RuntimeError):
                validate_backend_catalog([tool(name)],enabled)


class MixedGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_joint_profile_against_pinned_offline_backend(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, AGENT_TELEGRAM_HOME=''):
            os.environ['AGENT_TELEGRAM_HOME']=tmp
            selected,_=selection(dict(schema_version=1,enabled=['read'],transcription_engine=None),
                'personal',dict(actions=sorted(READ_ACTIONS)),peer_sends=True)
            save_settings(selected)
            params=StdioServerParameters(command=sys.executable,args=[str(ROOT/'tests/offline_server.py')],
                                         cwd=ROOT,env={'AGENT_TELEGRAM_HOME':tmp})
            with open(os.devnull,'w') as err:
                async with stdio_client(params,errlog=err) as (r,w),ClientSession(r,w) as client:
                    await client.initialize()
                    tools=(await client.list_tools()).tools
                    names={t.name for t in tools}
                    self.assertTrue({'send_file','send_saved_video','download_media','download_agent_attachment',
                        'agent_send_peer_text','agent_send_peer_file','send_story','act_bot_button'} <= names)
                    self.assertNotIn('delete_chat_history',names)
                    validate_backend_catalog(tools,selected)
