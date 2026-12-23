"""Waking an idle participant. Small programs stand in for the real assistants."""
import json
import time
import unittest

from support import Base

COMMON = '''
import json, pathlib, subprocess, sys
prompt, here, me = sys.stdin.read(), pathlib.Path(__file__).parent, pathlib.Path(__file__).name
with open(here / "runs", "a") as runs:
    print(json.dumps({"who": me, "args": sys.argv[1:], "prompt": prompt, "cwd": str(pathlib.Path.cwd())}), file=runs)
def reply(text):
    if me == "codex":
        print(json.dumps({"type": "thread.started", "thread_id": "thread-1"}))
        pathlib.Path(sys.argv[sys.argv.index("-o") + 1]).write_text(text)
    else:
        print(json.dumps({"result": text, "session_id": "session-1"}))
'''
ANSWER = COMMON + 'reply("fine\\nTYPE: answer")'


class WakeBase(Base):
    wake = {"enabled": True, "quiet_seconds": 1, "per_day": 20}
    fakes = {"claude": ANSWER, "codex": ANSWER}

    def runs(self):
        file = self.dir / "runs"
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []

    def log_text(self):
        return (self.dir / "log").read_text()


class Waking(WakeBase):
    def test_both_kinds_are_woken_read_only_and_resumed(self):
        cid = self.cli("start", "t").stdout.strip()
        for count in (2, 4):
            self.cli("say", cid, "both of you")
            self.until(lambda: self.log_text().count(", answer") == count)
        runs = self.runs()
        for who, session in (("codex", "thread-1"), ("claude", "session-1")):
            first, second = [run for run in runs if run["who"] == who]
            self.assertNotIn(session, first["args"])
            self.assertIn(session, second["args"])
            self.assertIn("both of you", first["prompt"])
            self.assertEqual(first["cwd"], str(self.dir.resolve()))
            allowed = " ".join(second["args"])
            self.assertIn('sandbox_mode="read-only"' if who == "codex" else "--tools Read,Grep,Glob", allowed)

    def test_news_wakes_nobody(self):
        cid = self.open()
        self.a.send(cid, "inform", "news", 0)
        time.sleep(5)
        self.assertEqual(self.runs(), [])


class NotWoken(WakeBase):
    wake = {"enabled": True, "quiet_seconds": 60, "per_day": 20}

    def test_an_active_participant_is_left_alone(self):
        cid = self.open()
        self.b.tool("list_conversations")
        self.a.send(cid, "ask", "?", 0)
        time.sleep(5)
        self.assertEqual(self.runs(), [])


class Crossing(WakeBase):
    wake = {"enabled": True, "quiet_seconds": 1, "per_day": 2}
    a_wake = None
    # While it replies for the first time, the owner says something new.
    fakes = {"claude": COMMON + '''
import pty
if len((here / "runs").read_text().splitlines()) == 1:
    cid = next((here / "talk").glob("*.md")).stem
    subprocess.run([sys.executable, "SCRIPT", "--config", here / "config.json", "say", cid, "new fact"],
                   stdout=subprocess.DEVNULL, stdin=pty.openpty()[1])
reply("fine\\nTYPE: accept")
'''}

    def test_a_crossed_reply_is_revised_and_the_daily_limit_holds(self):
        cid = self.open()
        self.a.send(cid, "propose", "words", 0)
        self.until(lambda: "daily limit" in self.log_text())
        runs = self.runs()
        self.assertEqual(len(runs), 2)
        self.assertIn("NOT posted", runs[1]["prompt"])
        self.assertIn("new fact", runs[1]["prompt"])
        self.assertEqual(self.a.tool("read_history", conversation=cid)["agreed_proposals"], [1])
        self.stop()
        self.start()  # a restart must not reset the limit
        time.sleep(4)
        self.assertEqual(len(self.runs()), 2)


class NoType(WakeBase):
    fakes = {"claude": COMMON + 'reply("I accept, I think")'}

    def test_agreement_is_never_assumed(self):
        cid = self.open()
        self.a.send(cid, "propose", "words", 0)
        self.until(lambda: "message 2, inform" in self.log_text())
        time.sleep(4)
        self.assertEqual(len(self.runs()), 1)
        self.assertEqual(self.a.tool("read_history", conversation=cid)["agreed_proposals"], [])
        self.assertEqual(self.owes(self.b, cid), [1])  # left for its own chat


class Failing(WakeBase):
    fakes = {"claude": COMMON + 'sys.exit("signed out")'}

    def test_a_failing_assistant_is_tried_three_times(self):
        cid = self.open()
        self.a.send(cid, "ask", "?", 0)
        self.until(lambda: self.log_text().count("wake-up failed") == 3)
        time.sleep(4)
        self.assertEqual(len(self.runs()), 3)
        self.assertIn("signed out", self.log_text())
        self.assertEqual(self.owes(self.b, cid), [1])
        self.assertEqual(self.cli("status").returncode, 0)


if __name__ == "__main__":
    unittest.main()
