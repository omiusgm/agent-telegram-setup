"""Metadata at the normalized MCP boundary and passive Telegram deletion observations.

No interception of session keys, message content or Telegram authentication. The
gateway supplies authenticated identity, never a field provided by the model.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from functools import wraps
import hmac
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys

from mcp import types

if __package__:
    from .action_log import ActionLog, RISK, numeric, safe_name, stamp
else:  # Standalone Mac installation.
    from action_log import ActionLog, RISK, numeric, safe_name, stamp


META = "private.telegram/audit-hop-v1"
_current = ContextVar("telegram_audit_trace", default=None)
# Never trust a profile in caller-supplied arguments. This is set only for a
# successfully authenticated, durably logged, fixed-identity gateway hop.
_verified_fixed_actor = ContextVar("telegram_verified_fixed_actor", default=None)
_peer = ContextVar("telegram_audit_peer", default=(None,None))
_UNITS = {"agent-telegram-reader.service":"reader-http",
          "openai-mcp-tunnel-telegram.service":"telegram-tunnel",
          "agent-telegram-backend.service":"telegram-backend"}
_CLIENTS = {"claude-desktop":"claude","codex":"codex","mcp":"mcp",
            "openai-mcp":"openai-mcp","telegram-audit-check":"owner-check",
            "claude-code":"claude","telegram-mcp-client":"local-cli"}


def warn(kind):
    try:
        print("Telegram audit: "+kind,file=sys.stderr,flush=True)
    except Exception:
        pass


def worker_for(pid):
    """Use kernel-observed provenance only. No command arguments, environment or IPs."""
    if sys.platform.startswith("linux"):
        code=(Path("/proc")/str(pid)/"cgroup").read_text()
        return next((fmt for part in code.strip().split("/") if (fmt:=_UNITS.get(part))),"local-client")
    if sys.platform=="darwin":
        for _ in range(7):
            if pid < 2:
                break
            result=subprocess.run(["/bin/ps","-p",str(pid),"-o","ppid=,comm="],capture_output=True,
                                  stdin=subprocess.DEVNULL,timeout=1)
            parts=result.stdout.decode(errors="replace").strip().split(None,1)
            if len(parts)!=2:
                break
            pid=int(parts[0])
            name=Path(parts[1]).name.lower()
            if name in ("codex","codex-app-server","codex-cli"):
                return "codex-process"
            if name in ("bb","bb-host","bb-harness"):
                return "bb-process"
            if name in ("terminal","iterm2"):
                return "terminal"
    return "local-client"


@contextmanager
def peer_scope(stream):
    from anyio.abc import SocketAttribute
    pid=worker=None
    try:
        sock=stream.extra(SocketAttribute.raw_socket)
        if sys.platform.startswith("linux"):
            pid,uid,_=struct.unpack("3i",sock.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            if uid!=os.getuid():
                pid=None
        elif sys.platform=="darwin":
            pid=sock.getsockopt(0,2)  # SOL_LOCAL, LOCAL_PEERPID
        if pid and pid>0:
            worker=worker_for(pid)
    except (OSError,LookupError,AttributeError,ValueError,subprocess.SubprocessError):
        pass
    token=_peer.set((pid,worker))
    try:
        yield
    finally:
        _peer.reset(token)


async def audited_upstream(session, name, args):
    """Bind one internal hop to the authenticated action and exact call, without logging payloads."""
    from .transfer_limits import FILE_TOOLS, TRANSFER_TIMEOUT
    from datetime import timedelta
    options = {'read_timeout_seconds': timedelta(seconds=TRANSFER_TIMEOUT + 120)} if name in FILE_TOOLS else {}
    parent=_current.get()
    if parent is None:
        return await session.call_tool(name,args,**options)
    log,event,actor,route=parent
    link={"event":event,"actor":actor,"route":route,"issued":stamp(),"nonce":secrets.token_hex(16)}
    link["proof"]=log.sign([link,name,args])
    return await session.call_tool(name,args,meta={META:link},**options)


def verify_hop(log,request):
    meta=getattr(request.params,"meta",None)
    if meta is None:
        return None
    payload=meta.model_dump().get(META) if hasattr(meta,"model_dump") else None
    if type(payload) is not dict or set(payload)!={"event","actor","route","issued","nonce","proof"}:
        return None
    link=dict(payload)
    proof=link.pop("proof")
    if (link["route"] not in ("fixed","authenticated") or not safe_name(link["actor"])
            or type(link["issued"]) is not int or abs(stamp()-link["issued"])>120000
            or not all(isinstance(v,str) and re.fullmatch("[0-9a-f]{32}",v)
                       for v in (link["event"],link["nonce"]))
            or not isinstance(proof,str) or not re.fullmatch("[0-9a-f]{64}",proof)):
        return None
    expected=log.sign([link,request.params.name,request.params.arguments or {}])
    return link if hmac.compare_digest(proof,expected) else None


def classify_result(result,registered):
    if not registered:
        return "not_exposed"
    if getattr(result,"isError",False):
        return "error"
    data=getattr(result,"structuredContent",None)
    if type(data) is dict:
        if "uncertain" in str(data.get("status","")).lower() or data.get("do_not_retry") is True:
            return "uncertain"
        if data.get("error") or data.get("ok") is False:
            return "error"
    return "returned"


def gateway_identity(server,registry,fixed):
    http=getattr(server.request_context,"request",None)
    actor=http.scope.get("telegram_agent_id") if http is not None else fixed
    if not safe_name(actor):
        return None
    try:
        registry.profile(actor)
        return actor
    except Exception:
        return None


def client_hint(server,request,log):
    """Classify optional client hints. Never use them as the principal or for permissions."""
    try:
        label=server.request_context.session.client_params.clientInfo.name
        tag=_CLIENTS.get(label.lower())
    except (AttributeError,LookupError):
        tag=None
    meta=getattr(request.params,"meta",None)
    extra=getattr(meta,"model_extra",None)
    if not isinstance(extra,dict):
        return tag
    source=extra.get("openai/userAgent")
    if isinstance(source,str) and len(source)<=1024:
        value=source.lower()
        for name in ("codex","chatgpt","claude"):
            if name in value:
                tag=name
                break
        for part,platform in (("iphone","ios"),("ipad","ipados"),("android","android"),
                              ("macintosh","mac"),("macos","mac"),("windows","windows"),("linux","linux")):
            if part in value:
                tag=(tag or "client")+"-"+platform
                break
    conversation=extra.get("openai/session")
    if isinstance(conversation,str) and 1<=len(conversation)<=512:
        tag=(tag or "client")+".thread-"+log.ref("conversation",conversation)[:16]
    return tag


def install_audit(mcp,log,*,registry=None,fixed_agent=None):
    server=mcp._mcp_server
    if getattr(server,"_action_audit",None) is not None:
        return
    handlers=server.request_handlers
    gateway=registry is not None
    def wrap(original,resource):
        @wraps(original)
        async def record(req):
            pid,worker=_peer.get()
            name="resource_read" if resource else req.params.name
            params={} if resource else req.params.arguments or {}
            known=resource or mcp._tool_manager.get_tool(name) is not None
            label=name if known or name in RISK else "unrecognized"
            parent=nonce=actor=None
            if gateway:
                route="fixed" if fixed_agent is not None else "authenticated"
                try:
                    actor=gateway_identity(server,registry,fixed_agent)
                except LookupError:
                    actor=None
                worker="gateway"
            else:
                route="service" if worker and worker!="local-client" else "local"
                if not resource and (link:=verify_hop(log,req)):
                    parent,nonce,actor,route=link["event"],link["nonce"],link["actor"],link["route"]
            try:
                event=log.start(layer="gateway" if gateway else "backend", route=route,
                    actor=actor, worker=worker, peer_pid=pid, client=client_hint(server,req,log),
                    tool=label,args=params,parent=parent,event=nonce)
            except Exception:
                # Never execute an unrecorded action, or retry after losing its receipt.
                warn("storage unavailable or repeated hop, request not dispatched")
                if resource:
                    raise RuntimeError("audit_storage_unavailable") from None
                return types.ServerResult(types.CallToolResult(isError=True,content=[
                    types.TextContent(type="text",text="audit_unavailable_not_dispatched")]))
            token=_current.set((log,event,actor,route) if gateway and actor else None)
            verified=_verified_fixed_actor.set(actor if not gateway and parent and route=="fixed" else None)
            result="uncertain"
            try:
                if not known:
                    result="not_exposed"
                    return types.ServerResult(types.CallToolResult(isError=True,content=[
                        types.TextContent(type="text",text="tool_not_exposed")]))
                answer=await original(req)
                result=classify_result(answer.root,known)
                return answer
            finally:
                _verified_fixed_actor.reset(verified)
                _current.reset(token)
                try:
                    log.finish(event,result)
                except Exception:
                    # Do not turn a successful send into a retryable error.
                    warn("completion unavailable, action remains unconfirmed")
        return record

    handlers[types.CallToolRequest]=wrap(handlers[types.CallToolRequest],False)
    if types.ReadResourceRequest in handlers:
        handlers[types.ReadResourceRequest]=wrap(handlers[types.ReadResourceRequest],True)
    server._action_audit=log


def observe_update(log, update):
    """An update records visibility, never attribution to an agent, IP or device."""
    from telethon import types as tl, utils
    if isinstance(update,(tl.UpdateNewMessage,tl.UpdateNewChannelMessage)):
        message=update.message
        if not isinstance(message,tl.MessageService) or not isinstance(message.action,tl.MessageActionHistoryClear):
            return
        peer=utils.get_peer_id(message.peer_id)
        when=int(message.date.timestamp()*1000)
        event=log.ref("telegram-clear",[peer,message.id,when])
        log.start(layer="update",route="telegram",tool="history_clear",event=event,observed=when,
                  args={"chat_id":peer,"message_id":message.id},outgoing=message.out)
    elif isinstance(update,(tl.UpdateDeleteMessages,tl.UpdateDeleteChannelMessages)):
        channel=isinstance(update,tl.UpdateDeleteChannelMessages)
        peer=utils.get_peer_id(tl.PeerChannel(update.channel_id)) if channel else None
        rid=log.ref("telegram-removed",[peer,update.pts,update.messages])
        log.start(layer="update",route="telegram",event=rid,args={"chat_id":peer},
                  tool="delete_channel_update" if channel else "delete_messages_update",
                  amount=len(update.messages))


def watch_deletions(client,log):
    from telethon import events, types as tl
    async def observe(update):
        try:
            observe_update(log,update)
        except Exception:
            warn("update could not be recorded")
    client.add_event_handler(observe, events.Raw(types=(tl.UpdateNewMessage,tl.UpdateNewChannelMessage,
                                                       tl.UpdateDeleteMessages,tl.UpdateDeleteChannelMessages)))


def owner_reader(log,agent):
    """A local operator can opt exactly one existing fixed profile into chat-scoped history."""
    if not safe_name(agent):
        return False
    try:
        fd=os.open(log.root/"reader",os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,"rb") as f:
            st=os.fstat(fd)
            return (stat.S_ISREG(st.st_mode) and st.st_uid==os.getuid() and st.st_nlink==1
                    and stat.S_IMODE(st.st_mode)==0o600 and f.read(128).strip()==agent.encode())
    except OSError:
        return False


def gateway_audit(mcp,registry,fixed_agent,root):
    # Offline fixture gateways without a real operator directory do not open production stores.
    if not Path(root).is_dir() or not hasattr(registry,"path"):
        return
    log=ActionLog(root)
    if owner_reader(log,fixed_agent):
        from .agents import check_action
        from pydantic import StrictInt,StrictBool
        from mcp.types import ToolAnnotations

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
        async def telegram_audit_history(chat_id: StrictInt, start_utc: str, end_utc: str,
                                         changes_only: StrictBool=True, limit: StrictInt=50,
                                         before: StrictInt|None=None) -> dict:
            """Owner's audit metadata for ONE allowed chat, inclusive start, exclusive end, max 7 days.
            UTC with Z. Set changes_only=false for reads. Parent links two stages of one call.
            Host is the executing computer. Telegram observations cannot identify the initiating
            person, session or device. No texts. No evidence before recording_since_utc."""
            if not owner_reader(log,fixed_agent):
                raise ValueError("audit_reader_disabled")
            profile=registry.profile(fixed_agent)
            check_action(profile,"history",chat_id)
            if not numeric(chat_id) or chat_id==93372553:
                raise ValueError("invalid_audit_peer")
            def parse(value):
                if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,3})?Z",value):
                    raise ValueError("utc_time_required")
                return int(datetime.fromisoformat(value[:-1]+"+00:00").timestamp()*1000)
            report=log.query(parse(start_utc),parse(end_utc),chat_id=chat_id,
                             changes=changes_only,limit=limit,before=before)
            for item in report["entries"]:
                for field in ("peer_pid","server_pid","chat_ref","request_ref","message_ref"):
                    item.pop(field,None)
            return report
    install_audit(mcp,log,registry=registry,fixed_agent=fixed_agent)
