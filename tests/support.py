"""A real service on a free port with its own folder, and clients that speak MCP to it."""
import http.client
import json
import os
import pathlib
import pty
import socket
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "communicator.py"


class Client:
    def __init__(self, port, slug):
        self.port, self.path = port, f"/mcp/{slug}"

    def http(self, body, method="POST", path=None, **headers):
        link = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        link.request(method, path or self.path, body, headers)
        answer = link.getresponse()
        text = answer.read()
        link.close()
        return answer.status, json.loads(text) if text else None

    def rpc(self, method, **params):
        return self.http(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))[1]["result"]

    def tool(self, name, **args):
        args.setdefault("project", "main")
        result = self.rpc("tools/call", name=name, arguments=args)
        text = result["content"][0]["text"]
        if result["isError"]:
            raise RuntimeError(text)
        return text if name == "help" else json.loads(text)

    def send(self, cid, kind, body, last_read, **more):
        return self.tool("send_message", conversation=cid, type=kind, body=body, last_read=last_read, **more)


class Base(unittest.TestCase):
    wake = {"enabled": False}
    a_wake = "codex"
    fakes = {}  # program name: source; each stands in for a real assistant

    def setUp(self):
        self.other_end, self.terminal = pty.openpty()  # the owner types in a terminal
        self.addCleanup(os.close, self.other_end)
        self.addCleanup(os.close, self.terminal)
        self.dir = pathlib.Path(tempfile.mkdtemp())
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.config = self.dir / "config.json"
        self.config.write_text(json.dumps({
            "port": self.port, "projects": self.projects(), "default_transcripts": str(self.dir / "default"), "wake": self.wake,
            "participants": {"A": {"wake": self.a_wake}, "B": {"wake": "claude"}}}))
        self.env = {**os.environ, "PATH": f"{self.dir}:{os.environ['PATH']}"}
        for name, source in self.fakes.items():
            (self.dir / name).write_text(f"#!{sys.executable}\n" + source.replace("SCRIPT", str(SCRIPT)))
            (self.dir / name).chmod(0o755)
        self.start()
        self.a, self.b = Client(self.port, "a"), Client(self.port, "b")

    def projects(self):
        return {"main": {"folder": str(self.dir), "transcripts": "talk"}}

    def start(self):
        self.log = open(self.dir / "log", "a")
        self.service = subprocess.Popen([sys.executable, SCRIPT, "--config", self.config, "serve"],
                                        stdout=self.log, stderr=self.log, env=self.env, cwd="/")
        for _ in range(100):
            if self.service.poll() is not None:
                break
            if self.cli("status").returncode == 0:
                return
        self.fail((self.dir / "log").read_text())

    def stop(self):
        self.service.terminate()
        self.assertEqual(self.service.wait(10), 0)
        self.log.close()

    def tearDown(self):
        self.stop()

    def cli(self, *args):
        return subprocess.run([sys.executable, SCRIPT, "--config", self.config, *args],
                              capture_output=True, text=True, env=self.env, stdin=self.terminal)

    def refused(self, why, call, *args, **more):
        with self.assertRaisesRegex(RuntimeError, why):
            call(*args, **more)

    def open(self, topic="t", **more):
        return self.a.tool("start_conversation", topic=topic, **more)["id"]

    def transcript(self, cid):
        return (self.dir / "talk" / f"{cid}.md").read_text()

    def owes(self, who, cid):
        found = [c for c in who.tool("list_conversations")["conversations"] if c["id"] == cid]
        return [m["message"] for m in found[0]["you_owe"]]

    def until(self, check, seconds=20):
        deadline = time.time() + seconds
        while not check():
            if time.time() > deadline:
                self.fail("Timed out. Log:\n" + (self.dir / "log").read_text())
            time.sleep(0.2)
