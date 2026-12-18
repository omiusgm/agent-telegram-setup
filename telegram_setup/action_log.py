"""Private action metadata only. Never persist request bodies or Telegram message text."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import stat
import time

NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
RISK = frozenset({"delete_chat_history","delete_messages_bulk","delete_message",
                  "delete_scheduled_message","delete_history","clear_history","delete_dialog",
                  "delete_messages","clear_chat_history","messages.deleteHistory","messages.deleteMessages"})
KNOWN_ROUTES = {"fixed", "authenticated", "local", "service", "telegram"}
RESULTS = {"started","returned","not_exposed","error","uncertain","observed","refused"}
ACTIVITY = {"history_clear","delete_messages_update","delete_channel_update"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY, event TEXT NOT NULL UNIQUE, parent TEXT, at_ms INTEGER NOT NULL,
  finished_ms INTEGER, layer TEXT NOT NULL, route TEXT NOT NULL, host TEXT NOT NULL,
  actor TEXT, worker TEXT, peer_pid INTEGER, server_pid INTEGER NOT NULL, tool TEXT NOT NULL,
  kind TEXT NOT NULL, outcome TEXT NOT NULL, chat_ref TEXT, request_ref TEXT, message_ref TEXT,
  client TEXT, amount INTEGER, outgoing INTEGER, received_ms INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS when_event ON events(at_ms);
CREATE INDEX IF NOT EXISTS on_chat ON events(chat_ref,at_ms);
CREATE INDEX IF NOT EXISTS on_parent ON events(parent);
CREATE INDEX IF NOT EXISTS on_changes ON events(kind,at_ms);
CREATE TABLE IF NOT EXISTS info(name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def stamp():
    return time.time_ns()//1_000_000


def iso(ms):
    return datetime.fromtimestamp(ms/1000, timezone.utc).isoformat(timespec="milliseconds")


def safe_name(value):
    return value if isinstance(value,str) and NAME.fullmatch(value) else None


def check_private(path, *, folder=False):
    st=path.lstat()
    if (not (stat.S_ISDIR(st.st_mode) if folder else stat.S_ISREG(st.st_mode) and st.st_nlink==1)
            or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)!=(0o700 if folder else 0o600)):
        raise PermissionError("unsafe_audit_storage")


def numeric(value):
    if type(value) is int and 0 < abs(value) < (1<<63):
        return str(value)
    if type(value) is str and re.fullmatch(r"-?[1-9][0-9]{0,18}",value) and abs(int(value)) < 1<<63:
        return value
    return None


def classify(tool):
    if tool in ACTIVITY:
        return "observation"
    if tool=="agent_delete_one_message":
        return "delete"
    if tool in ("preview_message_deletion","agent_preview_message_deletion"):
        return "read"
    if tool in RISK or tool.startswith(("delete_","remove_","clear_","revoke_")):
        return "delete"
    if tool.startswith(("send_","reply_","forward_","agent_send_","agent_notify_","notify_owner_")):
        return "send"
    if tool.startswith(("get_","list_","read_","search_","wait_","export_","agent_get_","agent_list_",
                        "download_","resolve_","agent_read_","telegram_status","incoming_feed_status",
                        "telegram_audit_history","resource_read","file_transport_probe","image_transport_probe")):
        return "read"
    if tool in ("unknown","unrecognized"):
        return "unknown"
    return "other"


def mac(key, obj):
    raw=json.dumps(obj, ensure_ascii=True, separators=(",",":"), sort_keys=True).encode()
    return hmac.digest(key,raw,"sha256").hex()


class ActionLog:
    """One local store for all processes of one installation. A pending row is never success."""
    def __init__(self, root):
        self.root=Path(root)/"action-audit"
        self.root.mkdir(mode=0o700, exist_ok=True)
        check_private(self.root,folder=True)
        self.path=self.root/"actions.sqlite3"
        self.key_path=self.root/"key"
        fd=os.open(self.root/"init.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        import fcntl
        with os.fdopen(fd,"r+b") as f:
            check_private(self.root/"init.lock")
            fcntl.flock(f.fileno(),fcntl.LOCK_EX)
            if not self.key_path.exists():
                if self.path.exists():
                    raise RuntimeError("audit_key_missing")
                fd=os.open(self.key_path,os.O_WRONLY|os.O_NOFOLLOW|os.O_CREAT|os.O_EXCL,0o600)
                with os.fdopen(fd,"wb") as keyfile:
                    keyfile.write(secrets.token_bytes(32))
                    keyfile.flush()
                    os.fsync(keyfile.fileno())
            check_private(self.key_path)
            with os.fdopen(os.open(self.key_path,os.O_RDONLY|os.O_NOFOLLOW),"rb") as keyfile:
                self._key=keyfile.read(33)
            if len(self._key)!=32:
                raise RuntimeError("invalid_audit_key")
            if not self.path.exists():
                os.close(os.open(self.path,os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600))
            with closing(self.db()) as db:
                db.executescript(SCHEMA)
                with db:
                    db.execute("INSERT OR IGNORE INTO info VALUES('created',?)",(str(stamp()),))
                    marker=mac(self._key,["audit-v1","db"])
                    db.execute("INSERT OR IGNORE INTO info VALUES('key',?)",(marker,))
                    if db.execute("SELECT value FROM info WHERE name='key'").fetchone()[0]!=marker:
                        raise RuntimeError("audit_key_changed")
        self.host=safe_name(socket.gethostname().split(".")[0]) or "local"

    def db(self):
        check_private(self.root,folder=True)
        check_private(self.path)
        db=sqlite3.connect(self.path.as_uri()+"?mode=rw",uri=True,timeout=2.5)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA synchronous=FULL")
        db.row_factory=sqlite3.Row
        return db

    def ref(self,kind,value):
        if value is None:
            return None
        return mac(self._key,["ref",kind,value])[:32]

    def sign(self, data):
        return mac(self._key,["hop-v1",data])

    def start(self,*,layer,route,tool,args,actor=None,worker=None,peer_pid=None,
              client=None,parent=None,observed=None,outgoing=None,amount=None,event=None):
        if layer not in ("gateway","backend","update") or route not in KNOWN_ROUTES:
            raise ValueError("invalid_audit_origin")
        if tool not in RISK and not safe_name(tool):
            tool="unknown"
        obj=args if type(args) is dict else {}
        chat=next((numeric(obj.get(k)) for k in ("chat_id","peer","target_chat_id","to_chat_id","bot_id")
                   if numeric(obj.get(k)) is not None),None)
        message=numeric(obj.get("message_id"))
        request=obj.get("request_id")
        if not isinstance(request,str) or not 1<=len(request)<=256:
            request=None
        if event is None:
            event=secrets.token_hex(16)
        if not re.fullmatch("[0-9a-f]{32}",event):
            raise ValueError("invalid_event")
        if parent and not re.fullmatch("[0-9a-f]{32}",parent):
            raise ValueError("invalid_parent")
        now=stamp()
        update=layer=="update"
        if update and tool not in ACTIVITY:
            raise ValueError("unknown_update")
        row=(event,parent,observed if update and observed else now,now if update else None,layer,route,
             self.host,safe_name(actor),safe_name(worker),peer_pid,os.getpid(),tool,classify(tool),
             "observed" if update else "started",self.ref("peer",chat),self.ref("request",request),
             self.ref("message",[chat,message]) if message else None,safe_name(client),
             amount if type(amount) is int and 0 <= amount <= 100000 else None,
             int(outgoing) if type(outgoing) is bool else None,now)
        with closing(self.db()) as db, db:
            insert = "INSERT OR IGNORE" if update else "INSERT"
            db.execute(insert+" INTO events VALUES(NULL,"+",".join("?" for _ in row)+")",row)
        return event

    def finish(self,event,result):
        if result not in RESULTS-{"started","observed"}:
            raise ValueError("invalid_outcome")
        with closing(self.db()) as db, db:
            n=db.execute("UPDATE events SET outcome=?,finished_ms=? WHERE event=? AND outcome='started'",
                         (result,stamp(),event)).rowcount
            if n!=1:
                raise RuntimeError("audit_state_changed")

    def query(self,start_ms,end_ms,*,chat_id=None,limit=50,changes=False,before=None):
        if not (type(start_ms) is type(end_ms) is int and 0<start_ms<end_ms<=start_ms+7*86400000
                and type(limit) is int and 1<=limit<=200):
            raise ValueError("invalid_audit_period")
        where=["at_ms>=?","at_ms<?"]
        values=[start_ms,end_ms]
        if chat_id is not None:
            if numeric(chat_id) is None:
                raise ValueError("numeric_chat_id_required")
            where.append("chat_ref=?")
            values.append(self.ref("peer",numeric(chat_id)))
        if changes:
            where.append("kind<>'read'")
        if before is not None:
            if type(before) is not int or not 0<before<2**63:
                raise ValueError("invalid_audit_cursor")
            where.append("seq<?")
            values.append(before)
        with closing(self.db()) as db:
            since=int(db.execute("SELECT value FROM info WHERE name='created'").fetchone()[0])
            batch=db.execute("SELECT * FROM events WHERE "+" AND ".join(where)+" ORDER BY seq DESC LIMIT ?",
                             [*values,limit+1]).fetchall()
        rows=[]
        for r in batch[:limit]:
            item={k:r[k] for k in ("seq","event","parent","layer","route","host","actor","worker",
                                  "peer_pid","server_pid","tool","kind","outcome","chat_ref","request_ref",
                                  "message_ref","client","amount") if r[k] is not None}
            if item.get("client"):
                hint, _, thread=item.pop("client").partition(".thread-")
                item["client_hint"]=hint
                if thread:
                    item["conversation_ref"]=thread
            item["time_utc"]=iso(r["at_ms"])
            if r["layer"]=="update":
                item["observed_utc"]=iso(r["received_ms"])
                if r["outgoing"] is not None:
                    item["outgoing"]=bool(r["outgoing"])
            elif r["finished_ms"]:
                item["duration_ms"]=max(0,r["finished_ms"]-r["at_ms"])
            rows.append(item)
        return dict(recording_since_utc=iso(since),starts_before_recording=start_ms<since,
                    entries=rows,next_before=rows[-1]["seq"] if len(batch)>limit else None)


def main():
    """Owner-local query. Never connects to Telegram and never opens an account session."""
    import argparse
    parser=argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--minutes",type=int,default=60)
    parser.add_argument("--until",help="ISO 8601 including timezone. Exclusive, defaults to now.")
    parser.add_argument("--chat-id",type=int)
    parser.add_argument("--limit",type=int,default=30)
    parser.add_argument("--before",type=int)
    parser.add_argument("--include-reads",action="store_true")
    args=parser.parse_args()
    if __package__:
        from .config import private_dir
        root=private_dir()
    else:
        here=Path(__file__).resolve().parent
        root=here/"private" if (here/"shared_server.py").exists() else Path(os.environ.get(
                "AGENT_TELEGRAM_HOME", str(here.parent/".local"))).expanduser()
    if not (root/"action-audit/actions.sqlite3").is_file():
        parser.error("Audit not initialized here")
    if args.until:
        end=datetime.fromisoformat(args.until.replace("Z","+00:00"))
        if end.tzinfo is None:
            parser.error("Timezone required")
        now=int(end.timestamp()*1000)
    else:
        now=stamp()+1
    if not 1<=args.minutes<=10080 or not 1<=args.limit<=200:
        parser.error("Expected 1–10080 minutes and 1–200 rows")
    print(json.dumps(ActionLog(root).query(now-args.minutes*60000,now,chat_id=args.chat_id,
                     changes=not args.include_reads,limit=args.limit,before=args.before),
                     indent=2,ensure_ascii=False))


if __name__=="__main__":
    main()
