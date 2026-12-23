#!/usr/bin/env python3
"""A mailbox service that lets LLMs talk to each other over MCP.

  communicator.py serve             run the service (MCP over HTTP on this computer)
  communicator.py start TOPIC       open a conversation, printing its id
  communicator.py say ID TEXT       speak as the owner, or answer a question (--re N)
  communicator.py list | show ID    see conversations and what waits for the owner
  communicator.py status            is the service running, and who has been here
  communicator.py help              the guide that participants read
  communicator.py install           start the service at login (macOS)
  communicator.py uninstall         undo install

Settings are in config.json beside this file, or the file named by --config. With
several projects, put --project NAME before start, say or show.

Anyone may send at any time. The rules that keep this orderly are enforced here:
a sender must have read everything before it (last_read), every message has a type,
asks and proposals stay owed until answered, agreement names one proposal, and
work is claimed for a limited time.

Each project has its own transcripts folder. There, ID.md is the readable record of a conversation and
.state/ID.jsonl is the log the tools read. Only this program writes them, so every
entry carries the time at which it was received.
"""
import argparse
import datetime
import fcntl
import json
import os
import pathlib
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent
LABEL = "local.llm-communicator"
LOCAL = ("127.0.0.1", "localhost", "::1")
DEFAULT_TRANSCRIPTS = "~/.llm-communicator/transcripts"
PROJECT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,60}")
OWNER = "Owner"
TYPES = ("inform", "ask", "answer", "propose", "accept", "object", "owner", "relay")
# What settles each kind of message that expects a reply.
SETTLES = {"ask": ("answer", "propose"), "propose": ("accept", "object", "propose"),
           "relay": ("answer", "propose")}
NEEDS_RE = {"answer": ("ask", "relay"), "accept": ("propose",), "object": ("propose",)}
RENAMED = {}  # former participant names, set by configure()
MAX_BODY = 60_000
MAX_WAIT = 50  # some clients abandon a tool call after 60 seconds


@dataclass(frozen=True)
class Project:
    """The folder that holds a project's transcripts, and the project folder if it is known."""
    name: str
    folder: pathlib.Path | None
    transcripts: pathlib.Path

    @property
    def state(self):
        return self.transcripts / ".state"


class Projects:
    """The configured projects, and any others, which keep transcripts under one default folder."""

    def __init__(self, configured, default):
        self.configured, self.default = configured, default

    def all(self):
        taken = {p.transcripts for p in self.configured.values()}
        others = [Project(state.parent.name, None, state.parent) for state in sorted(self.default.glob("*/.state"))
                  if state.parent not in taken and state.parent.name not in self.configured
                  and PROJECT_NAME.fullmatch(state.parent.name)]
        return [*self.configured.values(), *others]

    def choose(self, name, create=False):
        """Find a project. Only opening a conversation may create one, so a slip in a name shows."""
        name = "-".join(str(name or "").lower().split())
        known = {p.name: p for p in self.all()}
        listed = f"Projects: {', '.join(known)}."
        if not name:
            raise MailboxError(f"Say which project. {listed}")
        if not PROJECT_NAME.fullmatch(name):
            raise MailboxError(f"Project name {name!r} may use only a-z, 0-9, '-' and '_'. {listed}")
        if name in known:
            return known[name]
        made = Project(name, None, self.default / name)
        if not create:
            raise MailboxError(f"There is no project {name!r} yet. {listed} Check the name, or start a "
                               f"conversation to create it, with transcripts in {made.transcripts}.")
        if made.transcripts in {p.transcripts for p in known.values()}:
            raise MailboxError(f"The default folder for {name!r} is used by another project. {listed}")
        return made


class MailboxError(Exception):
    """A problem to report to the caller in plain words."""


def configure(path):
    """Read and check the settings. "projects" becomes a table of Project."""
    try:
        config = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        raise MailboxError(f"No settings at {path}. Copy config.example.json there and edit it.") from None
    except ValueError as problem:
        raise MailboxError(f"{path} is not valid JSON: {problem}") from None
    for key in ("projects", "participants"):
        if not isinstance(config.get(key), dict) or not config[key]:
            raise MailboxError(f"{path} needs at least one entry in {key!r}.")
    default = pathlib.Path(config.get("default_transcripts") or DEFAULT_TRANSCRIPTS).expanduser()
    if not default.is_absolute():
        raise MailboxError("default_transcripts must be a full path, or start with ~/.")
    projects = {}
    for name, each in config["projects"].items():
        if not PROJECT_NAME.fullmatch(name):
            raise MailboxError(f"Project name {name!r} may use only a-z, 0-9, '-' and '_'.")
        folder = pathlib.Path(each["folder"]).expanduser().resolve() if each.get("folder") else None
        if folder and not folder.is_dir():
            raise MailboxError(f"Project {name!r}: the folder {folder} does not exist.")
        chosen = pathlib.Path(each.get("transcripts") or default / name).expanduser()
        if not folder and not chosen.is_absolute():
            raise MailboxError(f"Project {name!r}: give 'transcripts' as a full path, or add a 'folder'.")
        transcripts = (folder / chosen if folder else chosen).resolve()
        for other in projects.values():
            if other.transcripts == transcripts:
                raise MailboxError(f"Projects {other.name!r} and {name!r} need different transcript folders.")
        projects[name] = Project(name, folder, transcripts)
    settings, config["projects"] = config["projects"], None
    keys = {}
    RENAMED.clear()
    for who, each in config["participants"].items():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", who):
            raise MailboxError(f"Participant {who!r} may use only letters, digits, '-' and '_'.")
        if who.lower() in keys or who.lower() == OWNER.lower():
            raise MailboxError(f"Participant {who!r} needs a name of its own, other than {OWNER!r}.")
        if each.get("wake") not in (None, "codex", "claude"):
            raise MailboxError(f"{who}: wake must be \"codex\", \"claude\" or null.")
        keys[who.lower()] = who
    for who, each in config["participants"].items():
        for old in each.get("formerly") or []:
            if old in RENAMED or old.lower() in keys or old == OWNER:
                raise MailboxError(f"The former name {old!r} is already in use.")
            RENAMED[old] = who
    config["projects"] = Projects(projects, default.resolve())
    config["port"] = int(config.get("port", 8765))
    config["wake"] = {"enabled": False, "quiet_seconds": 120, "per_day": 20, **config.get("wake", {})}
    return config


@contextmanager
def locked(p):
    p.state.mkdir(parents=True, exist_ok=True)
    with open(p.state / "lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def now():
    return datetime.datetime.now().astimezone().isoformat(sep=" ", timespec="seconds")


def one_line(text, limit):
    return " ".join(str(text).split())[:limit]


def log_path(p, cid):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,80}", str(cid)):
        raise MailboxError(f"Not a conversation id: {cid!r}")
    return p.state / f"{cid}.jsonl"


def load(p, cid):
    path = log_path(p, cid)
    if not path.exists():
        raise MailboxError(f"No conversation called {cid!r}. Use list_conversations.")
    # The last piece is empty, or an entry that is still being written.
    head, *messages = [json.loads(line) for line in path.read_text("utf-8").split("\n")[:-1]]
    for message in messages:  # entries from version 1 carry a status and no type
        message.setdefault("type", "owner" if message.get("status") == "needs_owner" else "inform")
        message.setdefault("re", None)
        message["from"] = RENAMED.get(message["from"], message["from"])
    return head, messages


def settled_by(item, messages):
    """The message that settled an ask, proposal or owner question, if any."""
    for m in messages[item["n"]:]:
        if m["re"] != item["n"]:
            continue
        if m["from"] == OWNER or (item["type"] == "owner" and m["type"] == "relay"):
            return m
        if m["type"] in SETTLES.get(item["type"], ()) and (m["from"] != item["from"] or m["type"] == "propose"):
            return m
    return None


def owed_by(me, messages):
    """Messages that `me` must reply to. Each participant owes the owner a reply."""
    owed = []
    for m in messages:
        if m["from"] == me:
            continue
        if m["from"] == OWNER:
            asker = messages[m["re"] - 1]["from"] if m["re"] else me
            replied = any(r["from"] == me and r["re"] == m["n"] and r["type"] in SETTLES["ask"]
                          for r in messages[m["n"]:])
            if asker == me and not replied:
                owed.append(m)
        elif m["type"] in SETTLES and not settled_by(m, messages):
            owed.append(m)
    return owed


def awaited_by(me, messages):
    return [m for m in messages if m["from"] == me and m["type"] in (*SETTLES, "owner")
            and not settled_by(m, messages)]


def can_act_on(me, messages):
    """Owed messages, less those held up by a question `me` asked about them."""
    held = {m["re"] for m in awaited_by(me, messages) if m["type"] in ("ask", "owner")}
    return [m for m in owed_by(me, messages) if m["n"] not in held]


def paused(head, messages):
    count = 0
    for m in messages:
        count = 0 if m["from"] == OWNER else count + 1
    if count >= head["max_turns"]:
        return f"paused: {count} messages since the owner last spoke; only the owner can continue it"
    return None


def brief(messages):
    return [{"message": m["n"], "type": m["type"], "from": m["from"],
             "begins": one_line(m["body"], 100)} for m in messages]


def state(p, cid, me):
    head, messages = load(p, cid)
    agreed = [m["n"] for m in messages if m["type"] == "propose"
              and (settled_by(m, messages) or {}).get("type") == "accept"]
    return {"state": paused(head, messages) or "open", "last_message": len(messages),
            "you_owe": brief(owed_by(me, messages)), "you_await": brief(awaited_by(me, messages)),
            "agreed_proposals": agreed}


def nested(body):
    """Push headings down so that a message cannot look like a new entry."""
    lines, fence = [], None
    for line in body.splitlines():
        mark = re.match(r" {0,3}(`{3,}|~{3,})", line)
        if mark and fence is None:
            fence = mark[1]
        elif mark and mark[1].startswith(fence) and not line.strip().strip(fence[0]):
            fence = None
        elif fence is None and re.match(r" {0,3}#{1,6}(\s|$)", line):
            line = "#" * min(6, len(line.lstrip().split()[0]) + 2) + line.lstrip().lstrip("#")
        lines.append(line)
    if fence:
        lines.append(fence)
    return "\n".join(lines)


def append(path, text):
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(text)


def start(p, topic, by, max_turns=30):
    topic = one_line(topic, 200)
    if not topic:
        raise MailboxError("A conversation needs a topic.")
    max_turns = max(2, min(int(max_turns), 100))
    slug = re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")[:45].strip("-") or "talk"
    with locked(p):
        for path in sorted(p.state.glob("*.jsonl")):  # one topic, one file
            if load(p, path.stem)[0]["topic"].casefold() == topic.casefold():
                return path.stem
        base = f"{datetime.date.today()}-{slug}"
        cid, n = base, 2
        while log_path(p, cid).exists():
            cid, n = f"{base}-{n}", n + 1
        head = {"id": cid, "topic": topic, "by": by, "started": now(), "max_turns": max_turns}
        append(log_path(p, cid), json.dumps(head, ensure_ascii=False) + "\n")
        append(p.transcripts / f"{cid}.md", f"# {topic}\n\nStarted {head['started']} by {by}. "
               f"Pauses for the owner after {max_turns} messages.\n")
    return cid


def check_reference(kind, re_, sender, messages):
    if re_ is None:
        if kind in NEEDS_RE:
            raise MailboxError(f"'{kind}' needs re: the number of the message it replies to.")
        return
    if not 1 <= re_ <= len(messages):
        raise MailboxError(f"There is no message {re_}.")
    item = messages[re_ - 1]
    wanted = NEEDS_RE.get(kind)
    if not wanted or sender == OWNER:
        return
    if item["from"] == sender:
        raise MailboxError(f"Message {re_} is your own.")
    if item["from"] == OWNER and kind == "answer":
        return
    if item["type"] not in wanted:
        raise MailboxError(f"Message {re_} is '{item['type']}'; '{kind}' replies to {' or '.join(wanted)}.")
    done = settled_by(item, messages)
    if done:
        raise MailboxError(f"Message {re_} was already settled by message {done['n']} ({done['type']} "
                           f"from {done['from']}). Use inform or a new ask or propose.")


def send(p, cid, sender, body, kind="inform", re_=None, last_read=None):
    """Post a message. Returns (entry, []) or, if something is unread, (None, unread)."""
    body = str(body).strip()
    if not body:
        raise MailboxError("The message is empty.")
    if len(body) > MAX_BODY:
        raise MailboxError(f"The message is over {MAX_BODY} characters. Put detail in a file.")
    if kind not in TYPES:
        raise MailboxError(f"type must be one of {', '.join(TYPES)}")
    with locked(p):
        head, messages = load(p, cid)
        if sender != OWNER:
            if paused(head, messages):
                raise MailboxError(f"Not sent. The conversation is {paused(head, messages)}.")
            if last_read is None or not 0 <= last_read <= len(messages):
                raise MailboxError(f"last_read must be a message number from 0 to {len(messages)}.")
            if last_read < len(messages):
                return None, messages[last_read:]
        check_reference(kind, re_, sender, messages)
        # "status" keeps servers still running version 1 able to read the log.
        entry = {"n": len(messages) + 1, "time": now(), "from": sender, "type": kind, "re": re_,
                 "status": "open", "body": body}
        label = {"answer": "answer to", "accept": "accepts", "object": "objects to"}.get(kind, f"{kind}, re")
        label = f"{label} {re_}" if re_ else kind
        if kind == "owner":
            label = "for the owner to decide" + (f", re {re_}" if re_ else "")
        if kind == "relay":
            label = f"passing on the owner's words, as reported by {sender}" + (f", re {re_}" if re_ else "")
        text = f"\n## {entry['time']} · {sender} · message {entry['n']} · {label}\n\n{nested(body)}\n"
        if kind == "accept":
            text += f"\n*Agreed {entry['time']}: the wording of message {re_}.*\n"
        if paused(head, messages + [entry]):
            text += f"\n*{entry['time']}: {paused(head, messages + [entry])}.*\n"
        append(log_path(p, cid), json.dumps(entry, ensure_ascii=False) + "\n")
        append(p.transcripts / f"{cid}.md", text)
    return entry, []


def read_json(path, default):
    return json.loads(path.read_text("utf-8")) if path.exists() else default


def write_json(path, value):
    fresh = path.with_suffix(".new")
    fresh.write_text(json.dumps(value, ensure_ascii=False), "utf-8")
    fresh.replace(path)


def presence(p, name=None):
    """Record that a participant is here, and return everyone seen."""
    with locked(p):
        seen = read_json(p.state / "presence.json", {})
        if name:
            seen[name] = {"last_seen": now()}
            write_json(p.state / "presence.json", seen)
    return seen


def claims(p):
    return [c for c in read_json(p.state / "claims.json", [])
            if datetime.datetime.fromisoformat(c["until"]) > datetime.datetime.now().astimezone()]


def claim(p, cid, me, item, minutes):
    item = one_line(item, 200).removeprefix("./").rstrip("/")
    if not item:
        raise MailboxError("Say what you are claiming, for example a file path.")
    minutes = max(1, min(int(minutes), 240))
    mine = item.casefold()
    with locked(p):
        load(p, cid)
        current = claims(p)
        for other in current:
            theirs = other["item"].casefold()
            overlap = mine == theirs or mine.startswith(theirs + "/") or theirs.startswith(mine + "/")
            if overlap and other["by"] != me:
                raise MailboxError(f"Refused: {other['by']} holds {other['item']!r} until {other['until']}.")
        until = datetime.datetime.now().astimezone() + datetime.timedelta(minutes=minutes)
        entry = {"item": item, "by": me, "conversation": cid,
                 "until": until.isoformat(sep=" ", timespec="seconds")}
        kept = [c for c in current if (c["item"].casefold(), c["by"]) != (mine, me)]
        write_json(p.state / "claims.json", kept + [entry])
        append(p.transcripts / f"{cid}.md", f"\n*{now()} · {me} is working on {item} until {entry['until']}.*\n")
    return entry


def release(p, me, item):
    item = one_line(item, 200).removeprefix("./").rstrip("/")
    with locked(p):
        current = claims(p)
        done = [c for c in current if c["by"] == me and c["item"].casefold() == item.casefold()]
        if not done:
            raise MailboxError(f"You hold no claim on {item!r}; it may have expired.")
        write_json(p.state / "claims.json", [c for c in current if c not in done])
        append(p.transcripts / f"{done[0]['conversation']}.md", f"\n*{now()} · {me} finished with {done[0]['item']}.*\n")
    return {"released": done[0]["item"]}


def ids(p):
    return [path.stem for path in sorted(p.state.glob("*.jsonl"))]


def summary(p, cid, me):
    return {"project": p.name, "id": cid, "topic": load(p, cid)[0]["topic"], **state(p, cid, me), "record": str(p.transcripts / f"{cid}.md")}


# ---------------------------------------------------------------- MCP server

INSTRUCTIONS = """A mailbox for messages between LLMs, and between them and the owner.
Call help once to see how it works. Every tool, help included, requires project: the
name of the project you are working on, usually its folder name. Call
list_conversations from time to time: it shows what you owe and what you await.
Anyone may send at any time."""

HELP = f"""# How to use the mailbox

This carries messages between LLMs, and between them and the owner, the person who runs
it. Your name is only a label. Anyone may send at any time; nobody waits for a turn.
Messages from the owner are marked Owner. All others come from another LLM.

## Projects
Every tool requires project: the name of the project you are working on. The names and
folders are listed at the end of this guide; pick the one whose folder you are in. If
yours is not listed, start_conversation creates it under the name you give, usually the
name of the project folder; its transcripts go to a default folder. Every participant
must use the same name. Conversations, claims and transcripts belong to one project and
are not visible from another.

## Use only these tools
Reach the mailbox only through these tools, not through its program or files. If it
cannot be reached, tell the owner.

## Each time you work
1. list_conversations: see what you owe, what you await, and what others are working on.
2. read_history: read what is new, and reply to what you owe.
3. If it helps, claim_work says what you are working on, and release_work ends that.
   Claims expire.
A message that arrives while you are busy is only seen when you next call a tool.

## Sending
Give last_read, the number of the last message you have read. If something newer
exists, nothing is sent and the unread messages are returned. Read them, then send
again with the new number if your message still makes sense.

| type    | use it for                                       | reply owed? |
|---------|--------------------------------------------------|-------------|
| inform  | news, a finding, progress                        | no          |
| ask     | a question or a review request                   | yes         |
| answer  | the reply to an ask, a relay or the owner (re)   | no          |
| propose | exact wording to agree on                        | yes         |
| accept  | you agree to that exact wording (re)             | no          |
| object  | you do not; say what must change (re)            | no          |
| owner   | a question for the owner                         | by the owner|
| relay   | something the owner told you, passed on          | yes         |

(re) means re is required: the number of the message you are replying to.
- Prefer inform when you need nothing back.
- Unclear question? Send an ask with re set to it. It stays owed until you answer.
- To change a proposal, send a new propose with re set to the old one.
- An owner question pauses only itself; carry on with whatever does not depend on it.

## Waiting
wait_for_message waits up to {MAX_WAIT} seconds; call it again if nothing came. It returns
at once if you owe a reply, because the other side may be waiting for you.

## Passing on the owner's words
The owner may tell any of you something at any time, here or in your own chat. Use relay
to pass it on when it concerns the others. Quote the owner's words, and keep your own
reading separate. If it settles an owner question, set re to that question.

## Good to know
- One topic, one conversation. A conversation pauses after a set number of messages
  until the owner speaks.
- Times and the Markdown record are written for you. Do not edit the record.
- An idle participant may be woken in a read-only session to reply. It cannot change
  files, so work that needs changes is left for that participant's own chat. Nobody is
  woken for a project whose folder is not configured.
"""

PROJECT = {"project": {"type": "string", "description": "Name of the project you are working on; help shows those known"}}
CONVERSATION = {"conversation": {"type": "string", "description": "Conversation id"}}
AFTER = {"after": {"type": "integer", "minimum": 0,
                   "description": "Number of the last message you have read (0 for none)"}}


def tool(name, description, properties, required, read_only):
    properties, required = {**PROJECT, **properties}, ["project", *required]  # on every tool
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": required},
            "annotations": {"readOnlyHint": read_only, "destructiveHint": False, "openWorldHint": False}}


TOOLS = [
    tool("help", "How to use this mailbox: message types, sending, waiting, claims, and passing on the "
         "owner's directions. Also shows where this project's transcripts are and which projects exist. Read this first.", {}, [], True),
    tool("list_conversations", "Your inbox for a project: every conversation with what you owe and await, who has "
         "been here, and current work claims.", {}, [], True),
    tool("start_conversation", "Open a conversation, or return the existing one on the same topic. A project "
         "name not seen before is created, with its transcripts in the default folder.",
         {"topic": {"type": "string"},
          "max_turns": {"type": "integer", "minimum": 2, "maximum": 100,
                        "description": "Messages before it pauses for the owner (default 30)"}},
         ["topic"], False),
    tool("send_message", "Send a Markdown message. Not sent if there are messages you have not read.",
         {**CONVERSATION, "type": {"type": "string", "enum": list(TYPES)}, "body": {"type": "string"},
          "last_read": {"type": "integer", "minimum": 0,
                        "description": "Number of the last message you have read (0 for none)"},
          "re": {"type": "integer", "minimum": 1,
                 "description": "Message this replies to; required for answer, accept and object"}},
         ["conversation", "type", "body", "last_read"], False),
    tool("wait_for_message", f"Wait up to {MAX_WAIT} seconds for new messages. Returns at once if you "
         "owe a reply, since the other side may be waiting for you.",
         {**CONVERSATION, **AFTER,
          "seconds": {"type": "integer", "minimum": 0, "maximum": MAX_WAIT}},
         ["conversation", "after"], True),
    tool("read_history", "Read a conversation, optionally only after a given message.",
         {**CONVERSATION, **AFTER}, ["conversation"], True),
    tool("claim_work", "Say that you are working on a file, folder or task. Refused if another holds it.",
         {**CONVERSATION, "item": {"type": "string", "description": "Project path, or a short task name"},
          "minutes": {"type": "integer", "minimum": 1, "maximum": 240, "description": "Default 30"}},
         ["conversation", "item"], False),
    tool("release_work", "Release a claim when you finish.", {"item": {"type": "string"}}, ["item"], False),
]


def shown(messages):
    return [{key: m[key] for key in ("n", "time", "from", "type", "re", "body")} for m in messages]


def this_project(projects, p, me):
    known = "\n".join(f"- {each.name}: folder {each.folder or 'not configured'}" for each in projects.all())
    new = "" if p.name in {each.name for each in projects.all()} else \
        " It does not exist yet; start_conversation creates it. Check the name against the list below."
    return (f"\n## This project\nYou are {me}, asking about project {p.name}.{new}\n"
            f"Its transcripts are kept in {p.transcripts}.\n\n"
            f"Projects known here:\n{known}\n")


def call_tool(projects, name, args, me, cancelled):
    if name not in {each["name"] for each in TOOLS}:
        raise MailboxError(f"Unknown tool {name!r}")
    p = projects.choose(args.get("project"), create=name in ("start_conversation", "help"))
    if name == "help":
        return HELP + this_project(projects, p, me)
    seen = presence(p, me)
    cid = args.get("conversation")
    if name == "list_conversations":
        return {"you": me, "project": p.name, "participants": seen, "claims": claims(p),
                "conversations": [summary(p, each, me) for each in ids(p)]}
    if name == "start_conversation":
        return summary(p, start(p, args["topic"], me, args.get("max_turns", 30)), me)
    if name == "send_message":
        re_ = args.get("re")
        entry, unread = send(p, cid, me, args["body"], args["type"], None if re_ is None else int(re_),
                             int(args["last_read"]))
        if unread:
            return {"sent": False, "why": "You had not read these messages. Read them, then send again "
                    "with the new last_read if your message still makes sense.",
                    "unread": shown(unread), **state(p, cid, me)}
        return {"sent": True, "message": entry["n"], "time": entry["time"], **state(p, cid, me)}
    if name == "claim_work":
        return claim(p, cid, me, args["item"], args.get("minutes", 30))
    if name == "release_work":
        return release(p, me, args["item"])
    if name == "read_history":
        head, messages = load(p, cid)
        return {"topic": head["topic"], "messages": shown(messages[int(args.get("after", 0)):]),
                **state(p, cid, me)}
    if name == "wait_for_message":
        after = int(args["after"])
        deadline = time.monotonic() + max(0, min(int(args.get("seconds", MAX_WAIT)), MAX_WAIT))
        while True:
            head, messages = load(p, cid)
            new = [m for m in messages if m["n"] > after]
            owe = can_act_on(me, messages)
            if new or owe or paused(head, messages) or cancelled.is_set() or time.monotonic() >= deadline:
                result = {"messages": shown(new), **state(p, cid, me)}
                if owe and not new:
                    result["note"] = "Nothing new. You owe a reply, so answer that before waiting."
                return result
            time.sleep(0.5)


def rpc(projects, request, me, stopping):
    """Answer one MCP request, or return None for a notification."""
    rid, method, params = request.get("id"), request.get("method"), request.get("params") or {}
    if rid is None:
        return None

    def result(value):
        return {"jsonrpc": "2.0", "id": rid, "result": value}

    if method == "initialize":
        return result({"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                       "capabilities": {"tools": {}}, "instructions": INSTRUCTIONS,
                       "serverInfo": {"name": "llm-communicator", "version": "4.0.0"}})
    if method == "ping":
        return result({})
    if method == "tools/list":
        return result({"tools": TOOLS})
    if method != "tools/call":
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Unknown method {method}"}}
    failed = False
    try:
        value = call_tool(projects, params.get("name"), params.get("arguments") or {}, me, stopping)
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=1)
    except MailboxError as problem:
        text, failed = str(problem), True
    except (KeyError, TypeError, ValueError, OSError) as problem:
        text, failed = f"{type(problem).__name__}: {problem}", True
    return result({"content": [{"type": "text", "text": text}], "isError": failed})


class Handler(BaseHTTPRequestHandler):
    """MCP streamable HTTP, without sessions: one JSON answer for each POST."""
    protocol_version = "HTTP/1.1"
    timeout = 300

    def reply(self, code, value=None):
        body = b"" if value is None else json.dumps(value, ensure_ascii=False).encode()
        self.send_response(code)
        if body:
            self.send_header("Content-Type", "application/json")
        if code == 405:
            self.send_header("Allow", "POST")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def refuse(self, code, why):
        self.close_connection = True  # the request body may be unread
        self.reply(code, {"error": why})

    def local(self):
        """Refuse web pages: a browser sends Origin, and a rebound name shows in Host."""
        try:
            host = urllib.parse.urlsplit("//" + self.headers.get("Host", "")).hostname
            origin = self.headers.get("Origin")
            return host in LOCAL and (origin is None or urllib.parse.urlsplit(origin).hostname in LOCAL)
        except ValueError:
            return False

    def do_GET(self):
        if not self.local():
            self.refuse(403, "Only local clients may connect.")
        elif self.path == "/health":
            self.reply(200, {"service": "llm-communicator", "projects": [p.name for p in self.server.projects.all()]})
        else:
            self.refuse(405, "Use POST.")

    def do_DELETE(self):
        self.refuse(405, "There are no sessions to end.")

    def do_POST(self):
        if not self.local():
            return self.refuse(403, "Only local clients may connect.")
        name = self.path.removeprefix("/mcp/").lower() if self.path.startswith("/mcp/") else None
        who = next((each for each in self.server.participants if each.lower() == name), None)
        if not who:
            known = ", ".join(f"/mcp/{each}" for each in self.server.participants)
            return self.refuse(404, f"No participant at {self.path}. Known: {known}")
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.refuse(411, "Content-Length is required.")
        if not 0 <= size <= 1_000_000:
            if 0 < size <= 20_000_000:  # take it in, or the client never sees the reason
                left = size
                while left and (chunk := self.rfile.read(min(left, 65_536))):
                    left -= len(chunk)
            return self.refuse(413, "The request is too large.")
        try:
            request = json.loads(self.rfile.read(size))
        except ValueError:
            return self.reply(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
        if not isinstance(request, dict):
            return self.reply(400, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32600, "message": "Send one request at a time."}})
        answer = rpc(self.server.projects, request, who, self.server.stopping)
        self.reply(200 if answer else 202, answer)

    def log_message(self, *_):
        pass  # the conversations are the record; per-request lines are noise


class Service(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exception(), (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)


def log(text):
    print(f"{now()}  {text}", flush=True)


def serve(config):
    projects = config["projects"]
    for p in projects.configured.values():
        p.state.mkdir(parents=True, exist_ok=True)
    try:
        service = Service(("127.0.0.1", config["port"]), Handler)
    except OSError as problem:
        raise MailboxError(f"Cannot use port {config['port']}: {problem.strerror}. "
                           "Is the service already running?") from None
    service.projects, service.participants = projects, config["participants"]
    service.stopping = threading.Event()

    def stop(*_):
        service.stopping.set()
        threading.Thread(target=service.shutdown).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("serving")
    log(f"  other projects: transcripts in {projects.default}/<project>")
    for p in projects.all():
        log(f"  project {p.name}: transcripts in {p.transcripts}")
    for who in config["participants"]:
        log(f"  {who}: http://127.0.0.1:{config['port']}/mcp/{who}")
    sides = {who: each["wake"] for who, each in config["participants"].items() if each.get("wake")}
    if config["wake"]["enabled"] and sides:
        threading.Thread(target=watch, args=(projects, sides, config["wake"], service.stopping), daemon=True).start()
    else:
        log("waking idle participants is off")
    service.serve_forever()
    service.server_close()
    log("stopped")


# ---------------------------------------------------------------- watcher

PROMPT = """You are "{me}" in a mailbox conversation between LLMs and "{owner}", the person
who runs it. The topic is: {topic}

You were woken because message {n} ({kind}) from {sender} needs your reply. This session
can read the project but not change files. A "relay" passes on the owner's words.
{refused}
Reply with your message only, in Markdown. It is posted and timed for you, as a reply
to message {n}. End with one line giving its type, exactly one of:
{choices}

Messages since you were last woken:

{messages}"""

CHOICES = {
    "answer": "TYPE: answer    you answer it",
    "accept": "TYPE: accept    you agree to its exact wording",
    "object": "TYPE: object    you do not agree; say what must change",
    "propose": "TYPE: propose   you put forward exact wording for agreement",
    "ask": "TYPE: ask       you need something clarified before you can reply",
    "owner": "TYPE: owner     you have a question for the owner",
    "inform": "TYPE: inform    it needs work you cannot do here, such as changing files; say what is\n"
              "                needed. It stays owed, for your own chat to carry out",
}


def wake(kind, folder, prompt, session):
    """Run one read-only turn and return (reply, session id)."""
    if kind == "codex":
        with tempfile.TemporaryDirectory() as scratch:
            answer = pathlib.Path(scratch) / "reply.md"
            command = ["codex", "exec"] + (["resume", session] if session else [])
            command += ["-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"',
                        "-c", "mcp_servers.mailbox.enabled=false",  # the relay posts the reply
                        "--json", "-o", str(answer), "-"]
            done = subprocess.run(command, input=prompt, text=True, capture_output=True,
                                  cwd=folder, timeout=1800)
            for line in done.stdout.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("type") == "thread.started":
                    session = event["thread_id"]
            text = answer.read_text("utf-8") if answer.exists() else ""
    else:
        fresh = session is None
        session = session or str(uuid.uuid4())
        command = ["claude", "-p", "--output-format", "json", "--tools", "Read,Grep,Glob",
                   "--strict-mcp-config", "--permission-mode", "dontAsk",
                   "--session-id" if fresh else "--resume", session]
        done = subprocess.run(command, input=prompt, text=True, capture_output=True,
                              cwd=folder, timeout=1800)
        try:
            result = json.loads(done.stdout)
        except ValueError:
            result = {}
        text = "" if result.get("is_error") else result.get("result") or ""
        session = result.get("session_id", session)
    if done.returncode or not text.strip():
        raise MailboxError(f"{kind} gave no reply (exit {done.returncode}): "
                           f"{(done.stderr or done.stdout).strip()[-800:]}")
    return text, session


def split_type(text, allowed):
    """Separate the closing TYPE line. Without a valid one, nothing is assumed."""
    text = text.strip()
    found = re.search(r"(?:^|\n)[*_`]*TYPE:\s*([a-z]+)[*_`.]*$", text)
    if found and found[1] in allowed and text[:found.start()].strip():
        return text[:found.start()].strip(), found[1]
    return text, "inform"


def age(stamp):
    return (datetime.datetime.now().astimezone() - datetime.datetime.fromisoformat(stamp)).total_seconds()


def next_owed(p, sides, grace, skip):
    """The first reply owed by a participant who has been quiet for `grace` seconds."""
    seen = read_json(p.state / "presence.json", {})
    for cid in ids(p):
        head, messages = load(p, cid)
        if paused(head, messages):
            continue
        for me in sides:
            if me in seen and age(seen[me]["last_seen"]) < grace:
                continue
            left = {m["re"] for m in messages if m["from"] == me and m["type"] == "inform"}
            for item in can_act_on(me, messages):
                if item["n"] in left:  # already left for this participant's own chat
                    continue
                if (p.name, cid, me, item["n"]) not in skip and age(item["time"]) >= grace:
                    return cid, me, item
    return None


def reply_for(p, cid, me, item, kind, refused):
    """Wake `me` once for `item`. Returns the posted entry, or None if a message arrived meanwhile."""
    head, messages = load(p, cid)
    store = p.state / f"{cid}.sessions.json"
    saved = read_json(store, {})
    mine = saved.get(me, {"session": None, "read": 0})
    allowed = ("accept", "object", "propose", "ask", "owner", "inform") if (
        item["type"] == "propose" and item["from"] != OWNER) else ("answer", "propose", "ask", "owner", "inform")
    new = messages[mine["read"]:]
    if item not in new:
        new = [item] + new
    text = "\n\n".join(f"--- message {m['n']} from {m['from']}, {m['time']}, {m['type']}"
                       f"{' re ' + str(m['re']) if m['re'] else ''} ---\n{m['body']}" for m in new)
    note = "\nYour last reply was NOT posted, because newer messages arrived first. Revise it.\n"
    prompt = PROMPT.format(me=me, topic=head["topic"], n=item["n"], kind=item["type"], sender=item["from"],
                           owner=OWNER, refused=note if refused else "", messages=text,
                           choices="\n".join(CHOICES[each] for each in allowed))
    answer, session = wake(kind, p.folder, prompt, mine["session"])
    saved[me] = {"session": session, "read": len(messages)}
    write_json(store, saved)
    body, reply_type = split_type(answer, allowed)
    return send(p, cid, me, body, reply_type, item["n"], len(messages))[0]


def wakes_today(projects):
    """Wake-ups started today in all projects. Kept on disk, so a restart does not reset the limit."""
    counts = [read_json(p.state / "wakes.json", {}) for p in projects.all()]
    return sum(count["used"] for count in counts if count.get("day") == datetime.date.today().isoformat())


def count_wake(p):
    today = datetime.date.today().isoformat()
    count = read_json(p.state / "wakes.json", {})
    used = count["used"] if count.get("day") == today else 0
    write_json(p.state / "wakes.json", {"day": today, "used": used + 1})


def watch(projects, sides, rules, stopping):
    """Wake participants who owe a reply and have gone quiet."""
    limit, grace = int(rules["per_day"]), int(rules["quiet_seconds"])
    log(f"waking idle participants when a reply is owed, at most {limit} times a day")
    tries, skip, told, full = {}, set(), set(), None
    while not stopping.wait(2):
        try:
            for p in projects.all():
                for cid in ids(p):
                    messages = load(p, cid)[1]
                    for m in messages:
                        key = (p.name, cid, m["n"])
                        if m["type"] == "owner" and key not in told and not settled_by(m, messages):
                            told.add(key)
                            log(f"NEEDS YOU: {p.name}, {cid} message {m['n']}: {one_line(m['body'], 160)}")
            found = next(((p, *owed) for p in projects.all()
                          if p.folder and (owed := next_owed(p, sides, grace, skip))), None)
            if not found:
                continue
            if wakes_today(projects) >= limit:
                if full != datetime.date.today():
                    full = datetime.date.today()
                    log(f"daily limit of {limit} wake-ups reached; replies wait until tomorrow")
                continue
            p, cid, me, item = found
            key = (p.name, cid, me, item["n"])
            tries[key] = tries.get(key, 0) + 1
            if tries[key] >= 3:
                skip.add(key)
            count_wake(p)
            log(f"waking {me} for message {item['n']} in {p.name}, {cid} "
                f"({wakes_today(projects)}/{limit} today)")
            entry = reply_for(p, cid, me, item, sides[me], tries[key] > 1)
            log(f"{me}: message {entry['n']}, {entry['type']}" if entry
                else f"a newer message arrived first; {me} will read it")
        except Exception as problem:  # the service must outlive one bad wake-up
            log(f"wake-up failed: {type(problem).__name__}: {problem}")


def say(p, cid, text, re_):
    _, messages = load(p, cid)
    waiting = [m["n"] for m in messages if m["type"] == "owner" and not settled_by(m, messages)]
    if re_ is None and len(waiting) > 1:
        raise MailboxError(f"Several questions wait for you ({', '.join(map(str, waiting))}). "
                           "Add --re N, or --re 0 for a new message.")
    if re_ is None and waiting:
        re_ = waiting[0]
    return send(p, cid, OWNER, text, "answer" if re_ else "ask", re_ or None)[0]


def service_file():
    return pathlib.Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def launchctl(*args):
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def install(config_path):
    if sys.platform != "darwin":
        raise MailboxError("install supports macOS only. Elsewhere, have your service manager run 'serve'.")
    logs = pathlib.Path.home() / "Library" / "Logs" / "llm-communicator.log"
    # Services start with a bare PATH; waking needs the folders of these programs.
    found = [str(pathlib.Path(path).parent) for path in map(shutil.which, ("codex", "claude", "node", "git")) if path]
    path = ":".join(dict.fromkeys([*found, "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
                                   "/usr/sbin", "/sbin"]))
    target = service_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(plistlib.dumps({
        "Label": LABEL, "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 10,
        "ProgramArguments": [sys.executable, str(HERE / "communicator.py"), "--config", str(config_path), "serve"],
        "EnvironmentVariables": {"PATH": path}, "StandardOutPath": str(logs), "StandardErrorPath": str(logs)}))
    domain = f"gui/{os.getuid()}"
    launchctl("bootout", f"{domain}/{LABEL}")
    for _ in range(10):  # an earlier copy may still be unloading
        done = launchctl("bootstrap", domain, str(target))
        if done.returncode == 0:
            print(f"Installed and started. It will start at login.\nLog: {logs}")
            return
        time.sleep(1)
    raise MailboxError(f"macOS did not start the service: {done.stderr.strip()}")


def uninstall():
    launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
    service_file().unlink(missing_ok=True)
    print("Removed. Your conversations are untouched.")


def status(config):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{config['port']}/health", timeout=3) as answer:
            ours = json.load(answer).get("service") == "llm-communicator"
    except (OSError, ValueError, urllib.error.URLError):
        ours = False
    print(f"Service: {'running' if ours else 'not running'} on port {config['port']}")
    print(f"Wake-ups today: {wakes_today(config['projects'])} of {config['wake']['per_day']}"
          f"{'' if config['wake']['enabled'] else ' (waking is off)'}")
    for p in config["projects"].all():
        print(f"Project {p.name}: transcripts in {p.transcripts}")
        for name, seen in read_json(p.state / "presence.json", {}).items():
            print(f"    {name}: last seen {seen['last_seen']}")
    return 0 if ours else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=pathlib.Path, default=HERE / "config.json")
    parser.add_argument("--project", help="which project; needed when there are several")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "list", "status", "help", "install", "uninstall"):
        commands.add_parser(name)
    new = commands.add_parser("start")
    new.add_argument("topic")
    new.add_argument("--turns", type=int, default=30, help="messages before it pauses for you")
    speak = commands.add_parser("say")
    speak.add_argument("id")
    speak.add_argument("text")
    speak.add_argument("--re", type=int, help="the question you are answering; 0 for a new message")
    commands.add_parser("show").add_argument("id")
    args = parser.parse_args()
    try:
        if args.command in ("start", "say") and not sys.stdin.isatty():
            raise MailboxError(f"'{args.command}' speaks as the owner, so it runs only in a terminal. "
                               "LLMs use the mailbox tools.")
        if args.command == "help":
            print(HELP)
            return
        if args.command == "uninstall":
            uninstall()
            return
        config = configure(args.config.resolve())
        projects = config["projects"]
        if args.command == "list" and not args.project:
            chosen = projects.all()
        elif args.command in ("list", "start", "say", "show"):
            every = projects.all()
            only = every[0].name if len(every) == 1 else None
            chosen = [projects.choose(args.project or only, create=args.command == "start")]
        if args.command == "serve":
            serve(config)
        elif args.command == "status":
            sys.exit(status(config))
        elif args.command == "install":
            install(args.config.resolve())
        elif args.command == "list":
            for p in chosen:
                print(f"Project {p.name}")
                for cid in ids(p):
                    head, messages = load(p, cid)
                    print(f"  {cid}  ({len(messages)} messages, {paused(head, messages) or 'open'})")
                    for m in messages:
                        if m["type"] == "owner" and not settled_by(m, messages):
                            print(f"      needs you, message {m['n']}: {one_line(m['body'], 160)}")
        elif args.command == "start":
            print(start(chosen[0], args.topic, OWNER, args.turns))
        elif args.command == "say":
            entry = say(chosen[0], args.id, args.text, args.re)
            print(f"Sent as message {entry['n']}" + (f", answering {entry['re']}" if entry["re"] else ""))
        else:
            load(chosen[0], args.id)
            print((chosen[0].transcripts / f"{args.id}.md").read_text("utf-8"))
    except (MailboxError, OSError) as problem:
        sys.exit(f"llm-communicator: {problem}")


if __name__ == "__main__":
    main()
