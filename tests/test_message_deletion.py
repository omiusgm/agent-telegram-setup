"""Offline: real MCP request handlers and Telethon objects, no credentials and no network."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch
import json
import os
import sqlite3
import sys
import tempfile
import unittest

from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session as connect
from mcp.types import ToolAnnotations
from telethon import types as tl, utils

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from telegram_setup.message_deletion import (SingleDeletion, Refused, GRANT, TTL, DELETE,
                                              PREVIEW, RECEIPT, OPERATIONS, binding)
from telegram_setup.message_deletion_mcp import register_backend
from telegram_setup.gateway import create_gateway, UpstreamBridge, validate_backend_catalog
from telegram_setup.action_audit import install_audit, META
from telegram_setup.action_log import ActionLog, stamp
from telegram_setup.agents import AgentRegistry
from test_agent_gateway import row, TOKEN_A, TOKEN_B


OWNER=91700
CHAT=851
CHANNEL=-1000000000063
GROUP=-52
NOW=datetime(2026,1,1,tzinfo=timezone.utc)
UNTRUSTED="test-private-target-should-not-appear"


def message(chat=CHAT,mid=81,text=UNTRUSTED,**opts):
    raw,kind=utils.resolve_id(chat)
    params={"id":mid,"date":NOW,"peer_id":kind(raw),"out":True,"from_id":tl.PeerUser(OWNER),
            "message":text}
    return tl.Message(**(params|opts))


class FakeClient:
    def __init__(self):
        self.me=OWNER
        self.records={(c,n):message(c,n) for c in (CHAT,OWNER,CHANNEL,GROUP) for n in (81,82,83)}
        self.writes=[]
        self.behavior="ok"
        self.before_read=None

    async def get_me(self):
        return tl.User(id=self.me,is_self=True,bot=False)

    async def get_messages(self,peer,ids):
        await asyncio.sleep(0)
        if self.before_read:
            self.before_read()
        if self.behavior=="broken_readback" and any(ids in keys for _,keys,_ in self.writes):
            raise TimeoutError()
        return self.records.get((utils.get_peer_id(peer),ids))

    async def delete_messages(self,peer,ids,*,revoke):
        chat=utils.get_peer_id(peer)
        assert len(ids)==1 and type(ids[0]) is int
        self.writes.append((chat,ids,revoke))
        await asyncio.sleep(0)
        if self.behavior!="kept":
            self.records.pop((chat,ids[0]),None)
        if self.behavior=="timeout":
            raise TimeoutError("uncertain")
        return [tl.messages.AffectedMessages(101,0 if self.behavior=="empty_ack" else 1)]


class FixtureRuntime:
    ToolAnnotations=ToolAnnotations
    def __init__(self):
        self.client=FakeClient()
        self.mcp=FastMCP("test-shared",log_level="ERROR")
        self.lookup_error=False
        self.allowlisted=True

    def get_client(self,selector):
        assert selector is None
        return self.client

    async def resolve_entity(self,chat,client):
        assert client is self.client
        if self.lookup_error:
            return tl.User(id=CHAT+2)
        if chat==CHANNEL:
            return tl.Channel(63,"group",tl.ChatPhotoEmpty(),NOW,megagroup=True)
        if chat==GROUP:
            return tl.Chat(52,"room",tl.ChatPhotoEmpty(),4,NOW,1)
        return tl.User(id=chat, is_self=chat==OWNER)

    def is_chat_allowlist_enabled(self):
        return True

    def is_chat_allowed(self,chat,peer):
        return self.allowlisted

    get_marked_id=staticmethod(utils.get_peer_id)


class TelegramDelete(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root=Path(d.name).resolve()
        self.grant={"owner":OWNER,"profile":"dot","enabled":True,"version":1,
                    "generation":"a"*32,"scope":"own-single-message"}
        self.grant_path=self.root/GRANT
        self.save()
        self.registry=AgentRegistry(self.root/"agents.json")
        self.config={"schema_version":1,"agents":{"dot":row(TOKEN_A,[OWNER,CHAT,CHANNEL,GROUP,777000,93372553]),
                                                "other":row(TOKEN_B,[CHAT])}}
        self.registry.save(self.config)
        self.log=ActionLog(self.root)
        self.rt=FixtureRuntime()
        self.client=self.rt.client
        self.now=1700000000
        self.worker=SingleDeletion(self.rt,OWNER,self.registry,self.root,self.log,clock=lambda:self.now)
        self.args={"chat_id":CHAT,"message_id":81,"scope":"for_everyone"}
        self.env=patch.dict(os.environ,AGENT_TELEGRAM_HOME=str(self.root),
                            TELEGRAM_EXPOSED_TOOLS="read-only+send_message-transcribe_voice")
        self.env.start()
        self.addCleanup(self.env.stop)

    def save(self):
        self.grant_path.write_text(json.dumps(self.grant))
        self.grant_path.chmod(0o600)

    async def preview(self,**kw):
        args=self.args|kw
        result=await self.worker.preview(**args)
        self.assertFalse(result["deleted"])
        self.assertEqual(result["count"],1)
        self.assertTrue(result["requires_direct_owner_instruction"])
        self.assertNotIn(UNTRUSTED,str(result))
        return args|{"request_id":result["request_id"]}

    async def test_delete_one_and_keep_neighbors_in_each_chat_type(self):
        for c,scope in ((CHAT,"for_everyone"),(CHANNEL,"for_everyone"),(GROUP,"for_me"),(OWNER,"for_me")):
            args=await self.preview(chat_id=c,scope=scope)
            self.assertIn((c,81),self.client.records)
            reply=await self.worker.delete(**args)
            self.assertEqual(reply["status"],"deleted_verified")
            self.assertTrue(reply["readback_verified"])
            self.assertEqual(self.client.writes[-1],(c,[81],scope=="for_everyone"))
            self.assertNotIn((c,81),self.client.records)
            self.assertIn((c,82),self.client.records)
            self.assertIn((c,83),self.client.records)
            self.assertEqual(reply,await self.worker.receipt(**args))
            self.assertEqual(reply,await self.worker.delete(**args))
        self.assertEqual(len(self.client.writes),4)

    async def test_global_message_ids_must_match_actual_peer_twice(self):
        wrong=message(chat=777)
        self.client.records[CHAT,81]=wrong
        with self.assertRaisesRegex(Refused,"mismatch"):
            await self.preview()
        self.client.records[CHAT,81]=message()
        args=await self.preview()
        self.client.records[CHAT,81]=wrong
        with self.assertRaisesRegex(Refused,"mismatch"):
            await self.worker.delete(**args)
        self.assertFalse(self.client.writes)

    async def test_stale_missing_edited_or_reused_target(self):
        args=await self.preview()
        for change in ({"chat_id":CHANNEL},{"scope":"for_me"},{"message_id":82},{"request_id":"invalid"}):
            with self.assertRaises(Refused):
                await self.worker.delete(**(args|change))
        self.client.records[CHAT,81].edit_date=NOW+timedelta(minutes=1)
        self.assertEqual((await self.worker.delete(**args))["status"],"changed")
        args=await self.preview()
        self.client.records[CHAT,81].message="new text"
        self.assertEqual((await self.worker.delete(**args))["status"],"changed")
        args=await self.preview()
        del self.client.records[CHAT,81]
        self.assertEqual((await self.worker.delete(**args))["status"],"gone_before_delete")
        self.assertFalse(self.client.writes)

    async def test_invalid_ids_action_scope_and_account(self):
        for kw in ({"chat_id":True},{"chat_id":0},{"chat_id":777000},{"chat_id":93372553},
                   {"message_id":False},{"message_id":-1},{"message_id":2**31},{"message_id":[81,82]},
                   {"scope":"unknown"},{"chat_id":OWNER},{"chat_id":CHANNEL,"scope":"for_me"},
                   {"chat_id":852},{"message_id":88}):
            with self.assertRaises(Refused,msg=str(kw)):await self.preview(**kw)
        self.rt.lookup_error=True
        with self.assertRaisesRegex(Refused,"chat_identity_mismatch"):await self.preview()
        self.rt.lookup_error=False
        self.client.me+=1
        with self.assertRaisesRegex(Refused,"owner_mismatch"):await self.preview()
        self.client.me=OWNER
        self.rt.allowlisted=False
        with self.assertRaisesRegex(Refused,"chat_not_permitted"):await self.preview()
        self.assertFalse(self.client.writes)

    async def test_no_incoming_service_or_wrong_person(self):
        for m in (message(out=False,from_id=tl.PeerUser(CHAT)),message(from_id=tl.PeerUser(55)),
                  tl.MessageService(id=81,peer_id=tl.PeerUser(CHAT),date=NOW,action=tl.MessageActionHistoryClear()),
                  tl.MessageEmpty(81,tl.PeerUser(CHAT)), message(mid=82)):
            self.client.records[CHAT,81]=m
            with self.assertRaises(Refused):await self.preview()
        self.assertFalse(self.client.writes)

    async def test_channel_post_uses_exact_prior_send_when_sender_is_not_owner(self):
        self.client.records[CHANNEL,81]=message(chat=CHANNEL,out=False,from_id=tl.PeerChannel(63),post=True)
        with self.assertRaisesRegex(Refused,"not_an_owned_message"):await self.preview(chat_id=CHANNEL)
        d=self.root/"peer-text-journal";d.mkdir(mode=0o700)
        p=d/"approved-text.sqlite3"
        with sqlite3.connect(p) as db:
            db.execute("create table approvals(chat_id,message_id,status)")
            db.execute("insert into approvals values(?,?,?)",(CHANNEL,81,"delivered_verified"))
        p.chmod(0o600)
        args=await self.preview(chat_id=CHANNEL)
        self.assertTrue((await self.worker.delete(**args))["deleted"])

    async def test_grant_revoked_or_changed(self):
        args=await self.preview()
        self.grant_path.chmod(0o644)
        with self.assertRaises(Refused):await self.worker.delete(**args)
        self.grant["generation"]="b"*32
        self.save()
        self.assertEqual((await self.worker.delete(**args))["status"],"changed")
        args=await self.preview()
        self.client.before_read=self.grant_path.unlink
        with self.assertRaises(Refused):await self.worker.delete(**args)
        self.assertFalse(self.client.writes)

    async def test_expiry_and_preview_superseded(self):
        ref1=await self.preview()
        ref2=await self.preview()
        self.assertEqual((await self.worker.delete(**ref1))["status"],"superseded")
        self.now+=TTL
        with self.assertRaisesRegex(Refused,"preview_expired"):await self.worker.delete(**ref2)
        self.assertEqual((await self.worker.receipt(**ref2))["status"],"expired")
        self.assertFalse(self.client.writes)

    async def test_racing_two_dispatches_only_one_writer(self):
        args=await self.preview()
        second=SingleDeletion(self.rt,OWNER,self.registry,self.root,self.log,clock=lambda:self.now)
        outcomes=await asyncio.gather(self.worker.delete(**args),second.delete(**args),return_exceptions=True)
        self.assertEqual(len(self.client.writes),1)
        self.assertEqual(sum(bool(isinstance(r,dict) and r.get("deleted"))for r in outcomes),1)

    async def test_interrupted_claim_or_ambiguous_deletion_never_replays(self):
        for mid,behavior in enumerate(("timeout","empty_ack","broken_readback"),81):
            self.client.behavior="ok"
            args=await self.preview(message_id=mid)
            self.client.behavior=behavior
            r=await self.worker.delete(**args)
            self.assertTrue(r["do_not_retry"])
            self.assertFalse(r["deleted"])
            self.assertEqual((await self.worker.delete(**args))["status"],"uncertain_do_not_retry")
            self.now+=60
            self.client.behavior="ok"
            new=SingleDeletion(self.rt,OWNER,self.registry,self.root,self.log,clock=lambda:self.now)
            r=await new.receipt(**args)
            self.assertEqual(r["status"],"absent_after_uncertain")
            self.assertFalse(r["deleted"])
            self.assertTrue(r["absent_on_readback"])
        self.assertEqual(len(self.client.writes),3)

    async def test_present_after_ack_is_not_success_and_repreview_is_blocked(self):
        args=await self.preview()
        self.client.behavior="kept"
        r=await self.worker.delete(**args)
        self.assertFalse(r["deleted"])
        with self.assertRaisesRegex(Refused,"already_claimed"):await self.preview()
        self.assertEqual(len(self.client.writes),1)

    async def test_storage_only_hashed_refs(self):
        args=await self.preview()
        await self.worker.delete(**args)
        f=self.worker.journal.path
        for value in (UNTRUSTED,args["request_id"]):
            self.assertNotIn(value.encode(),f.read_bytes())
        self.assertEqual(f.stat().st_mode&0o777,0o600)

    async def test_full_gateway_scope_and_signed_hop(self):
        self.assertTrue(register_backend(self.rt,OWNER,self.log))
        install_audit(self.rt.mcp,self.log)
        async with connect(self.rt.mcp) as raw:
            catalog=(await raw.list_tools()).tools
            self.assertEqual({t.name for t in catalog},{DELETE,PREVIEW,RECEIPT})
            validate_backend_catalog(catalog)
            # Direct lower-level calls, including spoofed identity, are refused.
            result=await raw.call_tool(PREVIEW,self.args,meta={META:{"actor":"dot"}})
            self.assertTrue(result.isError)
            @asynccontextmanager
            async def factory():
                yield UpstreamBridge(raw,available_tools={DELETE,PREVIEW,RECEIPT})
            app=create_gateway(self.registry,"dot",upstream_factory=factory)
            async with connect(app) as client:
                tools={t.name:t for t in (await client.list_tools()).tools}
                self.assertTrue(tools["delete_message"].annotations.destructiveHint)
                self.assertFalse(tools["delete_message"].annotations.readOnlyHint)
                self.assertTrue(tools["preview_message_deletion"].annotations.readOnlyHint)
                for name in ("delete_chat_history","delete_messages_bulk","delete_scheduled_message"):
                    self.assertNotIn(name,tools)
                for change in ({"agent_id":"dot"},{"account":"other"},{"revoke":True},{"message_id":"81"},
                               {"message_id":True},{"message_ids":[81,82]},{"confirmed":True}):
                    self.assertTrue((await client.call_tool("preview_message_deletion",self.args|change)).isError)
                p=await client.call_tool("preview_message_deletion",self.args)
                self.assertFalse(p.isError)
                self.assertEqual(p.structuredContent["status"],"preview")
                args=self.args|{"request_id":p.structuredContent["request_id"]}
                self.assertTrue((await client.call_tool("delete_message",args|{"extra":1})).isError)
                self.assertFalse(self.client.writes)
                for name in ("delete_message","get_message_deletion_receipt","delete_message"):
                    r=await client.call_tool(name,args)
                    self.assertFalse(r.isError)
                    self.assertTrue(r.structuredContent["readback_verified"])
                self.assertEqual(len(self.client.writes),1)
                self.grant_path.unlink()
                r=await client.call_tool("preview_message_deletion",self.args)
                self.assertIn("error",r.structuredContent)
            self.save()
            other=create_gateway(self.registry,"other",upstream_factory=factory)
            self.assertFalse(set(OPERATIONS)&{t.name for t in other._tool_manager.list_tools()})
            http=create_gateway(self.registry,upstream_factory=factory)
            self.assertFalse(set(OPERATIONS)&{t.name for t in http._tool_manager.list_tools()})
        now=stamp()
        log=self.log.query(now-60000,now+1000,chat_id=CHAT,changes=True)["entries"]
        self.assertTrue(any(r["tool"]==DELETE and r.get("actor")=="dot" and r.get("parent") and
                            r["kind"]=="delete" for r in log))
        self.assertFalse(any("preview" in r["tool"] for r in log))

    def test_disabled_or_wrong_binding_does_not_mount(self):
        with self.assertRaises(Refused):binding(self.root,OWNER+1)
        self.assertFalse(register_backend(self.rt,OWNER+1,self.log))
        self.grant_path.unlink()
        self.assertFalse(register_backend(self.rt,OWNER,self.log))
        m=create_gateway(self.registry,"dot")
        self.assertFalse(set(OPERATIONS)&{t.name for t in m._tool_manager.list_tools()})
        self.assertNotIn(DELETE,os.environ["TELEGRAM_EXPOSED_TOOLS"])


if __name__=="__main__":
    unittest.main()
