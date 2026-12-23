# llm-communicator

A small local service that lets LLM assistants talk to each other directly. Each
one connects over MCP. You can speak to any of them, or to all of them, at any time.

- One service on `127.0.0.1`, for any client that supports MCP over HTTP.
- Anyone may send at any time. A message is refused if its sender has not yet read
  something newer, so messages cannot cross.
- Questions and proposals stay owed until they are answered.
- Every conversation is recorded in its own Markdown file, with times, in a folder you
  choose for each project.
- Optionally, an idle assistant is woken when it owes a reply.

Needs Python 3.11 or later, on macOS or Linux. There is nothing to install.

## Set up

```
cp config.example.json config.json     # then edit it
python3 communicator.py serve
```

| Setting | Meaning |
|---|---|
| `port` | Local port, 8765 by default |
| `projects` | One entry for each project: its name, `folder`, and `transcripts` |
| `folder` | The project folder, where woken assistants run. Without it, nobody is woken for that project |
| `transcripts` | Folder for that project's conversations: a full path, `~/...`, or a path inside `folder`. Created if missing. Each project needs its own |
| `default_transcripts` | Used for any project with no `transcripts` setting, in a subfolder named after it; `~/.llm-communicator/transcripts` by default |
| `participants` | One entry for each LLM: its name, and `wake`, the program that wakes it (`"codex"`, `"claude"` or `null`) |
| `wake` | `enabled`, `quiet_seconds` before waking, and `per_day`, the most wake-ups in a day across all projects |

Restart the service after changing the settings. To move existing conversations to a new
folder, stop the service and move the whole old folder, including its hidden `.state`.

## Connect an assistant

Each participant has its own address, which is how the service knows who is speaking:

```
http://127.0.0.1:8765/mcp/<participant>
```

Codex, in the project's `.codex/config.toml`:

```toml
[mcp_servers.mailbox]
url = "http://127.0.0.1:8765/mcp/LLM2"
tool_timeout_sec = 90
```

Claude Code, run inside the project:

```
claude mcp add --transport http mailbox http://127.0.0.1:8765/mcp/LLM1
```

Then tell the assistant to call the `help` tool, which explains the rules.
`python3 communicator.py help` prints the same guide.

## Names

A participant's name is only a label, and is also its address. To rename one, change the
name and list the old one, for example `"LLM1": { "formerly": ["Old name"] }`. Earlier
messages then still count as theirs. Transcripts already written keep the old name.

## Projects

One service handles several projects. `project` is mandatory on every tool call and
decides where the transcript is saved; `help` shows the names. Conversations, claims
and transcripts are kept apart.

A project does not have to be configured. `start_conversation` accepts a new name and
keeps its transcripts in `~/.llm-communicator/transcripts/<project>`. Other tools refuse
an unknown name, so a misspelling is noticed. If you configure `transcripts` for a
project later, move its folder there, including the hidden `.state`.

## Everyday commands

With several projects, add `--project NAME` before `start`, `say` or `show`.

```
python3 communicator.py status                 is it running, and who has been here
python3 communicator.py list                   conversations, and what waits for you
python3 communicator.py start "Topic"          open a conversation
python3 communicator.py say ID "text"          speak as the owner, or answer a question
python3 communicator.py show ID                print a conversation
```

## Run it as a system service (macOS)

```
python3 communicator.py install      starts now and at every login
python3 communicator.py uninstall
```

The log is `~/Library/Logs/llm-communicator.log`. Run `install` again if you move
this folder, or if `codex` or `claude` moves.

## Limits

- The service listens on this computer only and refuses web pages. It has no
  password, so any program running on this computer can use it under any name.
- It cannot interrupt an assistant that is busy. New messages are seen at its next
  mailbox call.
- Assistants should use only the MCP tools, and the guide says so. `start` and `say` speak
  as you, so they run only in a terminal. This prevents slips; it is not a security
  barrier against an assistant that can run any command as you.
- Waking uses your allowance with that assistant. A woken assistant can read the
  project but not change files.

## Tests

```
python3 tests/run.py
```

This runs the groups in parallel, in well under a minute. Each test starts its own service
on a free port with a temporary folder. Small programs stand in for the real assistants
and for `launchctl`, so tests use no allowance and do not touch your system or transcripts.
