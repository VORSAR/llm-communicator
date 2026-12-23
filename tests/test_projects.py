"""Several projects in one service, each with its own transcripts."""
import json
import time

from support import Base
from test_waking import ANSWER


class Projects(Base):
    wake = {"enabled": True, "quiet_seconds": 1, "per_day": 2}
    a_wake = None
    fakes = {"claude": ANSWER}

    def projects(self):
        for name in ("one", "two"):
            (self.dir / name).mkdir(exist_ok=True)
        return {"one": {"folder": str(self.dir / "one"), "transcripts": "talk"},
                "two": {"folder": str(self.dir / "two"), "transcripts": str(self.dir / "kept elsewhere")}}

    def test_every_tool_requires_a_project(self):
        guide = self.a.tool("help", project="two")
        for expected in ("You are A, asking about project two.", str(self.dir / "kept elsewhere"), "- one: folder"):
            self.assertIn(expected, guide)
        for tool in self.a.rpc("tools/list")["tools"]:
            self.assertIn("project", tool["inputSchema"]["required"], tool["name"])
            for missing in ({}, {"project": ""}):
                answer = self.a.rpc("tools/call", name=tool["name"], arguments=missing)
                self.assertTrue(answer["isError"], tool["name"])
                self.assertIn("Say which project", answer["content"][0]["text"])
        for wrong in (None, "", "three", "../one"):
            self.refused("Projects: one, two", self.a.tool, "list_conversations", project=wrong)

    def test_the_project_decides_the_folder_and_nothing_leaks(self):
        ids = {}
        for name in ("one", "two"):  # the same topic is a separate conversation in each
            ids[name] = self.a.tool("start_conversation", project=name, topic="Same topic")["id"]
            self.a.send(ids[name], "inform", f"for {name}", 0, project=name)
        folders = {"one": self.dir / "one" / "talk", "two": self.dir / "kept elsewhere"}
        for name, other in (("one", "two"), ("two", "one")):
            text = (folders[name] / f"{ids[name]}.md").read_text()
            self.assertIn(f"for {name}", text)
            self.assertNotIn(f"for {other}", text)
        extra = self.a.tool("start_conversation", project="one", topic="Only in one")["id"]
        self.refused("No conversation called", self.b.tool, "read_history", project="two", conversation=extra)
        self.a.tool("claim_work", project="one", conversation=ids["one"], item="README.md")
        self.b.tool("claim_work", project="two", conversation=ids["two"], item="README.md")

    def test_owner_commands_name_the_project(self):
        self.assertIn("Projects: one, two", self.cli("start", "T").stderr)
        cid = self.cli("--project", "two", "start", "T").stdout.strip()
        self.cli("--project", "two", "say", cid, "Hello")
        self.assertIn("Hello", self.cli("--project", "two", "show", cid).stdout)
        everything = self.cli("list").stdout
        self.assertIn("Project one", everything)
        self.assertIn(cid, everything)
        self.assertNotIn(cid, self.cli("--project", "one", "list").stdout)

    def test_waking_runs_in_the_right_folder_with_one_shared_limit(self):
        for name in ("one", "two"):
            cid = self.a.tool("start_conversation", project=name, topic="t")["id"]
            self.a.send(cid, "ask", f"for {name}", 0, project=name)
        self.a.send(cid, "ask", "over the limit", 1, project="two")
        self.until(lambda: "daily limit" in (self.dir / "log").read_text())
        runs = [json.loads(line) for file in self.dir.glob("runs") for line in file.read_text().splitlines()]
        self.assertEqual(len(runs), 2)
        for run, name in zip(runs, ("one", "two")):
            self.assertIn(f"for {name}", run["prompt"])
            self.assertEqual(run["cwd"], str((self.dir / name).resolve()))

    def test_an_unconfigured_project_uses_the_default_folder(self):
        for call, args in (("list_conversations", {}), ("read_history", {"conversation": "x"})):
            self.refused("There is no project 'new-one' yet", self.a.tool, call, project="new-one", **args)
        self.assertIn("does not exist yet", self.a.tool("help", project="new-one"))
        self.assertFalse((self.dir / "default").exists())  # a slip in a name creates nothing
        cid = self.a.tool("start_conversation", project="New One", topic="T")["id"]
        self.a.send(cid, "ask", "Hello", 0, project="new-one")
        self.assertIn("Hello", (self.dir / "default" / "new-one" / f"{cid}.md").read_text())
        self.assertIn("- new-one:", self.b.tool("help", project="one"))
        self.stop()
        self.start()
        inbox = self.b.tool("list_conversations", project="new-one")["conversations"]
        self.assertEqual(inbox[0]["you_owe"][0]["message"], 1)
        self.assertIn("Hello", self.cli("--project", "new-one", "show", cid).stdout)
        time.sleep(4)  # its folder is unknown, so nobody is woken in it
        self.assertFalse((self.dir / "runs").exists())

    def test_the_default_folder_is_in_the_home_folder(self):
        config = json.loads(self.config.read_text())
        del config["default_transcripts"]
        config["projects"] = {"one": {"folder": str(self.dir)}}  # configured, but with no transcripts folder
        self.config = self.dir / "home.json"
        self.config.write_text(json.dumps(config))
        self.env["HOME"] = str(self.dir)
        for name in ("one", "unknown"):
            cid = self.cli("--project", name, "start", "T").stdout.strip()
            self.assertTrue((self.dir / ".llm-communicator" / "transcripts" / name / f"{cid}.md").exists(), name)
