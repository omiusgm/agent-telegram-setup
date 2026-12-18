"""A single outgoing Telegram message. No bulk, dialog, unpin or history operations."""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time
from datetime import timezone
from typing import Literal

from .action_log import check_private
from .agents import check_action

PROFILE = "dot"
GRANT = "one-message-delete.json"
TTL = 600
SCOPE = Literal["for_everyone", "for_me"]
PREVIEW = "agent_preview_message_deletion"
DELETE = "agent_delete_one_message"
RECEIPT = "agent_get_message_deletion_receipt"
INTERNAL = {PREVIEW, DELETE, RECEIPT}
OPERATIONS = {
    "preview_message_deletion": PREVIEW, "delete_message": DELETE,
    "get_message_deletion_receipt": RECEIPT,
}
SYSTEM_PEERS = {777000, 93372553}
UNKNOWN = "uncertain_do_not_retry"
BLOCKING = ("dispatching", UNKNOWN, "deleted_verified", "absent_after_uncertain")


class Refused(ValueError):
    pass


def want(valid, code="invalid_target"):
    if not valid:
        raise Refused(code)


def binding(root, owner_id=None):
    """The local operator provisions this file. No tool can create it or pick an identity."""
    path = Path(root) / GRANT
    try:
        check_private(path.parent, folder=True)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            st = os.fstat(f.fileno())
            want(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == 1 and
                 stat.S_IMODE(st.st_mode) == 0o600 and 0 < st.st_size < 1024, "unsafe_delete_grant")
            policy = json.loads(f.read(1024))
        want(type(policy) is dict and set(policy)=={"version","profile","owner","enabled","scope","generation"}
             and policy["version"] == 1 and policy["enabled"] is True and policy["profile"] == PROFILE
             and policy["scope"] == "own-single-message" and type(policy["owner"]) is int
             and policy["owner"] > 0 and owner_id in (None, policy["owner"])
             and isinstance(policy["generation"],str) and re.fullmatch("[a-f0-9]{32}",policy["generation"]),
             "single_delete_disabled")
    except (OSError,ValueError,TypeError,KeyError):
        raise Refused("single_delete_disabled") from None
    return policy


def active(root):
    try:
        binding(root)
    except Refused:
        return False
    return True


def authorize(registry, chat_id):
    try:
        check_action(registry.profile(PROFILE), "history", chat_id)
    except (PermissionError, ValueError, KeyError, OSError):
        raise Refused("chat_not_permitted") from None


def inputs(chat_id, message_id, scope, request_id=None):
    want(type(chat_id) is int and 0 < abs(chat_id) < 2**52 and chat_id not in SYSTEM_PEERS,
         "invalid_or_protected_chat")
    want(type(message_id) is int and 0 < message_id < 2**31, "invalid_message_id")
    want(type(scope) is str and scope in ("for_everyone","for_me"), "explicit_scope_required")
    if request_id is not None:
        want(type(request_id) is str and re.fullmatch(r"del_[a-f0-9]{40}",request_id),
             "invalid_preview_reference")


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",",":")).encode("ascii")


class Journal:
    """Commit a claim before contacting Telegram. Never persist text, message IDs, chat IDs or access hashes."""
    def __init__(self, root, log):
        self.log=log
        self.dir=Path(root)/"one-message-deletion"
        self.dir.mkdir(mode=0o700,exist_ok=True)
        check_private(self.dir,folder=True)
        self.path=self.dir/"receipts.sqlite3"
        fd=os.open(self.path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
        os.close(fd)
        with self.open() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS changes(
                ref TEXT PRIMARY KEY, target TEXT NOT NULL, requested TEXT NOT NULL,
                revision TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
                status TEXT NOT NULL, changed INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS target_lookup ON changes(target,status);
            CREATE UNIQUE INDEX IF NOT EXISTS one_dispatch ON changes(target)
              WHERE status IN ('dispatching','uncertain_do_not_retry','deleted_verified','absent_after_uncertain');
            """)

    @contextlib.contextmanager
    def open(self, *, atomic=False):
        check_private(self.dir,folder=True)
        check_private(self.path)
        with contextlib.closing(sqlite3.connect(self.path.as_uri()+"?mode=rw",uri=True,timeout=3)) as db:
            db.row_factory=sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                if atomic:
                    db.execute("BEGIN IMMEDIATE")
                yield db

    def issue(self,target,scope,revision,now):
        ref="del_"+secrets.token_hex(20)
        with self.open(atomic=True) as db:
            row=db.execute("SELECT status FROM changes WHERE target=? AND status IN (?,?,?,?)",
                           (target,*BLOCKING)).fetchone()
            want(row is None,"already_claimed_do_not_retry")
            db.execute("UPDATE changes SET status='superseded',changed=? WHERE target=? AND status='preview'",
                       (now,target))
            db.execute("INSERT INTO changes VALUES(?,?,?,?,?,?,?,?)",
                       (self.log.ref("delete-ticket",ref),target,scope,revision,now,now+TTL,"preview",now))
        return ref

    def get(self,ref,target,scope):
        with self.open() as db:
            row=db.execute("SELECT * FROM changes WHERE ref=? AND target=? AND requested=?",
                           (self.log.ref("delete-ticket",ref),target,scope)).fetchone()
        want(row,"preview_not_found_or_target_mismatch")
        return dict(row)

    def move(self,row,status,now):
        with self.open(atomic=True) as db:
            if status=="dispatching":
                want(row["status"]=="preview" and row["created"]<=now<row["expires"],"preview_expired")
            try:
                n=db.execute("""UPDATE changes SET status=?,changed=? WHERE ref=? AND target=?
                              AND requested=? AND status=? AND revision=?""",
                             (status,now,row["ref"],row["target"],row["requested"],row["status"],row["revision"])).rowcount
            except sqlite3.IntegrityError:
                raise Refused("already_claimed_do_not_retry") from None
            want(n==1,"state_changed_check_receipt")
        row.update(status=status,changed=now)


def delivery_proof(root,peer,mid):
    """For a channel identity, an exact prior send receipt can prove our authorship."""
    path=Path(root)/"peer-text-journal"/"approved-text.sqlite3"
    try:
        check_private(path.parent,folder=True)
        check_private(path)
        with contextlib.closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            return db.execute("""SELECT 1 FROM approvals WHERE chat_id=? AND message_id=?
                              AND status='delivered_verified' LIMIT 1""",(peer,mid)).fetchone() is not None
    except (OSError, sqlite3.Error, ValueError):
        return False


def unix_date(dt):
    want(dt is not None and dt.tzinfo is not None,"missing_date")
    return int(dt.timestamp())


def revision(message,log):
    """Ignore changing counters, views, reactions and expiring file references."""
    media=getattr(message,"media",None)
    asset=next((x for x in (getattr(media,"photo",None),getattr(media,"document",None),
                            getattr(media,"poll",None),getattr(media,"webpage",None)) if x is not None),None)
    entities=[bytes(x).hex() for x in (getattr(message,"entities",None) or [])]
    payload=[message.id,message.chat_id,message.sender_id,message.out,unix_date(message.date),
             unix_date(message.edit_date) if message.edit_date else None,message.message or "",
             entities,message.grouped_id,type(media).__name__,getattr(asset,"id",None),
             getattr(asset,"url",None),message.reply_to_msg_id,
             bytes(message.reply_markup).hex() if message.reply_markup else None]
    return log.sign(["one-message-revision",payload])


class SingleDeletion:
    def __init__(self,runtime,owner,registry,root,log,*,clock=time.time):
        self.runtime,self.owner,self.registry=runtime,owner,registry
        self.root,self.clock,self.log=Path(root),clock,log
        self.journal=Journal(root,log)

    def now(self):
        return int(self.clock())

    def allow(self,chat_id):
        cfg=binding(self.root,self.owner)
        authorize(self.registry,chat_id)
        return cfg["generation"]

    def target(self,chat_id,mid):
        return self.log.sign(["telegram-single-delete",PROFILE,self.owner,chat_id,mid])

    async def resolve(self,chat_id,scope):
        from telethon import types as tl, utils
        client=self.runtime.get_client(None)
        me=await client.get_me()
        want(getattr(me,"id",None)==self.owner and not getattr(me,"bot",True),"owner_mismatch")
        peer=await self.runtime.resolve_entity(chat_id,client)
        want(isinstance(peer,(tl.User,tl.Chat,tl.Channel))
             and self.runtime.get_marked_id(peer)==chat_id and utils.get_peer_id(peer)==chat_id,
             "chat_identity_mismatch")
        want(not self.runtime.is_chat_allowlist_enabled() or self.runtime.is_chat_allowed(chat_id,peer),
             "chat_not_permitted")
        want(not getattr(peer,"migrated_to",None) and not getattr(peer,"deactivated",False)
             and not getattr(peer,"deleted",False) and not getattr(peer,"left",False),
             "chat_unavailable")
        if isinstance(peer,tl.Channel):
            want(scope=="for_everyone","channel_requires_for_everyone")
        if chat_id==self.owner:
            want(scope=="for_me","saved_messages_requires_for_me")
        return client,peer

    async def read(self,client,peer,chat_id,mid):
        from telethon import types as tl, utils
        # In ordinary chats message IDs are account-wide, not scoped by
        # messages.deleteMessages. Never trust a caller-supplied dialog alone.
        message=await client.get_messages(peer,ids=mid)
        if message is None:
            return None
        want(isinstance(message,tl.Message) and not isinstance(message,(tl.MessageService,tl.MessageEmpty))
             and not getattr(message,"action",None) and message.id==mid and message.chat_id==chat_id
             and utils.get_peer_id(message.peer_id)==chat_id,
             "message_or_chat_mismatch")
        return message

    def check_message(self,message,chat_id):
        want(message is not None,"message_not_in_chat")
        owner=message.out is True and (message.sender_id in (None,self.owner) or
                                       chat_id < -10**12 and message.sender_id==chat_id)
        saved=chat_id==self.owner and message.sender_id in (None,self.owner)
        if not (owner or saved):
            want(chat_id < -10**12 and delivery_proof(self.root,chat_id,message.id),
                 "not_an_owned_message")

    def fingerprint(self,message,generation):
        return self.log.sign(["snapshot-v1",generation,revision(message,self.log)])

    async def preview(self,chat_id,message_id,scope):
        from telethon import types as tl
        inputs(chat_id,message_id,scope)
        gen=self.allow(chat_id)
        client,peer=await self.resolve(chat_id,scope)
        msg=await self.read(client,peer,chat_id,message_id)
        self.check_message(msg,chat_id)
        want(self.allow(chat_id)==gen,"permission_changed")
        now=self.now()
        ticket=self.journal.issue(self.target(chat_id,message_id),scope,self.fingerprint(msg,gen),now)
        return dict(status="preview",request_id=ticket,chat_id=chat_id,message_id=message_id,
                    scope=scope,expires_unix=now+TTL,posted_utc=msg.date.astimezone(timezone.utc).isoformat(),
                    is_album_item=bool(msg.grouped_id),has_media=msg.media is not None,
                    peer_type="saved" if chat_id==self.owner else "channel_or_supergroup"
                    if isinstance(peer,tl.Channel) else "group" if isinstance(peer,tl.Chat) else "private",
                    count=1,deleted=False,requires_direct_owner_instruction=True)

    def result(self,row,ref,chat,mid,scope):
        status=row["status"]
        if status=="preview" and not row["created"]<=self.now()<row["expires"]:
            status="expired"
        verified=status=="deleted_verified"
        return dict(status=status,request_id=ref,chat_id=chat,message_id=mid,scope=scope,
                    deleted=verified,readback_verified=verified,absent_on_readback=verified or status=="absent_after_uncertain",
                    do_not_retry=status in ("dispatching",UNKNOWN,"absent_after_uncertain"))

    async def receipt(self,chat_id,message_id,scope,request_id):
        inputs(chat_id,message_id,scope,request_id)
        self.allow(chat_id)
        row=self.journal.get(request_id,self.target(chat_id,message_id),scope)
        if row["status"] in (UNKNOWN,"dispatching") and self.now()-row["changed"]>=45:
            try:
                client,peer=await self.resolve(chat_id,scope)
                observed=await self.read(client,peer,chat_id,message_id)
                self.allow(chat_id)
                if observed is None:
                    self.journal.move(row,"absent_after_uncertain",self.now())
            except Exception:
                pass
        return self.result(row,request_id,chat_id,message_id,scope)

    async def delete(self,chat_id,message_id,scope,request_id):
        from telethon import types as tl
        inputs(chat_id,message_id,scope,request_id)
        gen=self.allow(chat_id)
        target=self.target(chat_id,message_id)
        row=self.journal.get(request_id,target,scope)
        if row["status"]!="preview":
            return self.result(row,request_id,chat_id,message_id,scope)
        want(row["created"]<=self.now()<row["expires"],"preview_expired")
        client,peer=await self.resolve(chat_id,scope)
        msg=await self.read(client,peer,chat_id,message_id)
        if msg is None:
            self.journal.move(row,"gone_before_delete",self.now())
            return self.result(row,request_id,chat_id,message_id,scope)
        self.check_message(msg,chat_id)
        if not hmac.compare_digest(row["revision"],self.fingerprint(msg,gen)):
            self.journal.move(row,"changed",self.now())
            return self.result(row,request_id,chat_id,message_id,scope)
        want(self.allow(chat_id)==gen,"permission_changed")
        self.journal.move(row,"dispatching",self.now())
        try:
            # Only this singleton ID can be sent. No fallback scope, history or loop.
            ack=await asyncio.wait_for(client.delete_messages(peer,[message_id],revoke=scope=="for_everyone"),
                                       timeout=20)
            trusted=(isinstance(ack,(list,tuple)) and len(ack)==1 and
                     isinstance(ack[0],tl.messages.AffectedMessages) and ack[0].pts_count>0)
            observed=await asyncio.wait_for(self.read(client,peer,chat_id,message_id),timeout=12)
            status="deleted_verified" if trusted and observed is None else UNKNOWN
        except Exception:
            status=UNKNOWN
        self.journal.move(row,status,self.now())
        return self.result(row,request_id,chat_id,message_id,scope)
