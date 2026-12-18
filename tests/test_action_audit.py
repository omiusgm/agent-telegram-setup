"""Synthetic, offline MCP and Telethon events. No account or Telegram connection."""
import asyncio
import contextlib
import os
from datetime import datetime, timezone
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session as connect
from telethon import types as tl

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from telegram_setup.action_log import ActionLog, stamp
from telegram_setup.action_audit import (META, audited_upstream, install_audit, observe_update,
                                         owner_reader, peer_scope, watch_deletions)
from telegram_setup.gateway import create_gateway
from test_agent_gateway import RegistryFixture

SECRET="private-text-should-never-appear"
PEER=1801039574241


class AuditTests(unittest.IsolatedAsyncioTestCase,RegistryFixture):
    def setUp(self):
        self.setup_registry()
        self.base=Path(self.temporary.name)
        self.log=ActionLog(self.base)
        self.start=stamp()-1000

    def tearDown(self):
        self.teardown_registry()

    def entries(self,**kw):
        return self.log.query(self.start,stamp()+3000,**kw)["entries"]

    def enable_reader(self,agent="a"):
        reader=self.log.root/"reader"
        reader.write_text(agent)
        reader.chmod(0o600)
        return reader

    def test_log_persists_only_metadata(self):
        event=self.log.start(layer="backend",route="local",tool="delete_chat_history",
            args={"chat_id":PEER,"message_id":921876543,"text":SECRET,"request_id":SECRET,"api_id":SECRET})
        self.assertEqual(self.entries(chat_id=PEER)[0]["outcome"],"started")
        self.log.finish(event,"refused")
        with self.assertRaises(RuntimeError):self.log.finish(event,"returned")
        self.assertEqual(self.entries(chat_id=PEER,changes=True)[0]["outcome"],"refused")
        self.assertFalse(self.entries(chat_id=PEER+1))
        self.assertEqual(stat.S_IMODE(self.log.root.stat().st_mode),0o700)
        for p in self.log.root.iterdir():
            self.assertEqual(stat.S_IMODE(p.stat().st_mode),0o600)
            for value in (str(PEER),SECRET,"921876543"):
                self.assertNotIn(value.encode(),p.read_bytes())
        self.assertEqual(ActionLog(self.base).ref("peer",str(PEER)),self.log.ref("peer",str(PEER)))
        self.assertTrue(self.log.query(self.start,stamp()+10)["starts_before_recording"])

    def test_bad_modes_and_link(self):
        reader=self.enable_reader()
        self.assertTrue(owner_reader(self.log,"a"))
        self.assertFalse(owner_reader(self.log,"b"))
        reader.chmod(0o644)
        self.assertFalse(owner_reader(self.log,"a"))
        other=self.base/"other"
        other.mkdir()
        (other/"action-audit").symlink_to(self.log.root)
        with self.assertRaises(PermissionError):ActionLog(other)
        self.log.path.chmod(0o644)
        with self.assertRaises(PermissionError):self.entries()

    def test_updates_are_passive_deduplicated_and_never_claim_an_actor(self):
        dt=datetime.now(timezone.utc)
        m=tl.MessageService(id=210,peer_id=tl.PeerUser(PEER),out=True,date=dt,
                            action=tl.MessageActionHistoryClear())
        for _ in range(2):observe_update(self.log,tl.UpdateNewMessage(m,11,1))
        observe_update(self.log,tl.UpdateNewMessage(tl.Message(id=211,peer_id=tl.PeerUser(PEER),
                                                              message=SECRET,date=dt),12,1))
        observe_update(self.log,tl.UpdateDeleteMessages([200,201,202],14,3))
        observe_update(self.log,tl.UpdateDeleteChannelMessages(101,[201],20,1))
        self.assertEqual(len(self.entries()),3)
        hit,=self.entries(chat_id=PEER)
        self.assertTrue(hit["outgoing"])
        self.assertEqual((hit["tool"],hit["outcome"]),("history_clear","observed"))
        for event in self.entries():
            self.assertNotIn("actor",event)
            if event["tool"]=="delete_messages_update":
                self.assertNotIn("chat_ref",event)
                self.assertEqual(event["amount"],3)
        self.assertNotIn(SECRET.encode(),self.log.path.read_bytes())

    async def test_observer_subscription(self):
        class Source:
            def add_event_handler(self,handler,events):
                self.callback=handler
        s=Source()
        watch_deletions(s,self.log)
        await s.callback(tl.UpdateDeleteMessages([1,2],3,1))
        self.assertEqual(self.entries()[0]["kind"],"observation")

    async def test_signed_concurrent_hops_cannot_be_spoofed_by_arguments(self):
        backend=FastMCP("test-backend")
        seen=[]
        @backend.tool()
        async def synthetic(chat_id:int, text:str)->dict:
            seen.append(chat_id)
            return {"ok":True}
        install_audit(backend,self.log)
        async with connect(backend) as core:
            def front(agent):
                m=FastMCP("test-gateway")
                @m.tool()
                async def route(chat_id:int, text:str)->dict:
                    reply=await audited_upstream(core,"synthetic",{"chat_id":chat_id,"text":text})
                    return {"ok":not reply.isError}
                install_audit(m,self.log,registry=self.registry,fixed_agent=agent)
                return m
            async with connect(front("a")) as a,connect(front("b")) as b:
                results=await asyncio.gather(a.call_tool("route",{"chat_id":11,"text":SECRET}),
                                             b.call_tool("route",{"chat_id":22,"text":SECRET}))
                self.assertTrue(all(not r.isError for r in results))
                self.assertCountEqual(seen,[11,22])
            bad={META:{"actor":"a","route":"fixed","issued":stamp(),"proof":"0"*64,
                       "nonce":"1"*32,"event":"2"*32}}
            await core.call_tool("synthetic",{"chat_id":33,"text":SECRET},meta=bad)
            await core.call_tool("delete_chat_history",{"chat_id":33,"actor":"a"})
            await core.call_tool(SECRET,{"chat_id":33})
        for chat,actor in ((11,"a"),(22,"b")):
            downstream,opening=self.entries(chat_id=chat)
            self.assertEqual(downstream["parent"],opening["event"])
            self.assertEqual([x["actor"]for x in (opening,downstream)],[actor,actor])
        last=self.entries(chat_id=33)
        self.assertTrue(all("actor" not in x for x in last))
        self.assertEqual(last[1]["outcome"],"not_exposed")
        self.assertEqual(last[1]["kind"],"delete")
        self.assertNotIn(SECRET.encode(),self.log.path.read_bytes())

    async def test_optional_client_hints_are_redacted_untrusted_and_linkable(self):
        gateway=FastMCP("fixture")
        @gateway.tool()
        async def get_status()->dict:
            return {"ready":True}
        install_audit(gateway,self.log,registry=self.registry,fixed_agent="a")
        async with connect(gateway) as s:
            for source in [SECRET,SECRET,SECRET+"2"]:
                r=await s.call_tool("get_status",{},meta={"openai/session":source,
                 "openai/userAgent":"Codex Macintosh "+SECRET,"openai/userLocation":{"city":SECRET},
                 "openai/subject":"b","agent":"b"})
                self.assertFalse(r.isError)
        third,second,first=self.entries()
        self.assertEqual(first["client_hint"],"codex-mac")
        self.assertEqual(second["conversation_ref"],first["conversation_ref"])
        self.assertNotEqual(third["conversation_ref"],first["conversation_ref"])
        self.assertEqual([v["actor"]for v in (first,second,third)],["a","a","a"])
        self.assertNotIn(SECRET.encode(),self.log.path.read_bytes())

    async def test_faults_do_not_run_or_replay_changes(self):
        m=FastMCP("test")
        called=[]
        @m.tool()
        async def change()->dict:
            called.append(True)
            return {"ok":True}
        install_audit(m,self.log)
        install_audit(m,self.log)
        async with connect(m) as session:
            with patch.object(self.log,"start",side_effect=OSError(SECRET)):
                self.assertTrue((await session.call_tool("change",{})).isError)
                self.assertFalse(called)
            with patch.object(self.log,"finish",side_effect=OSError(SECRET)):
                self.assertFalse((await session.call_tool("change",{})).isError)
                self.assertEqual(called,[True])
        self.assertEqual(self.entries()[0]["outcome"],"started")

    async def test_gateway_scoped_query_can_be_revoked(self):
        path=self.enable_reader()
        @contextlib.asynccontextmanager
        async def upstream():
            yield self.upstream
        with patch.dict(os.environ,AGENT_TELEGRAM_HOME=str(self.base)):
            m=create_gateway(self.registry,"a",upstream_factory=upstream)
            async with connect(m) as s:
                result=await s.call_tool("read_history_page",{"chat_id":11})
                self.assertFalse(result.isError)
                params={"chat_id":11,"start_utc":datetime.fromtimestamp(self.start/1000,timezone.utc)
                        .strftime("%Y-%m-%dT%H:%M:%SZ"),"end_utc":datetime.fromtimestamp(stamp()/1000+5,timezone.utc)
                        .strftime("%Y-%m-%dT%H:%M:%SZ"),"changes_only":False}
                hit=await s.call_tool("telegram_audit_history",params)
                self.assertFalse(hit.isError)
                self.assertIn("read_history_page",str(hit))
                self.assertNotIn("untrusted fixture",str(hit))
                self.assertTrue((await s.call_tool("telegram_audit_history",{**params,"chat_id":22})).isError)
                path.unlink()
                self.assertTrue((await s.call_tool("telegram_audit_history",params)).isError)
            async with connect(create_gateway(self.registry,"b",upstream_factory=upstream)) as other:
                self.assertNotIn("telegram_audit_history",{t.name for t in (await other.list_tools()).tools})

    def test_page_bounds(self):
        for i in range(3):
            event=self.log.start(layer="gateway",route="fixed",tool="read_history_page",args={"chat_id":11})
            self.log.finish(event,"returned")
        self.assertFalse(self.entries(changes=True))
        page=self.log.query(self.start,stamp()+500,limit=2)
        self.assertEqual(len(page["entries"]),2)
        self.assertEqual(len(self.entries(before=page["next_before"])),1)
        with self.assertRaises(ValueError):self.entries(limit=201)
        with self.assertRaises(ValueError):self.log.query(1,86400000*8)


if __name__=="__main__":
    unittest.main()
