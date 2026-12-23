"""The owner's commands, the settings file and the system service."""
import json
import plistlib
import subprocess
import sys
import unittest

from support import SCRIPT, Base


class Commands(Base):
    def test_owner_commands(self):
        cid = self.cli("start", "From the owner").stdout.strip()
        self.assertEqual(self.cli("say", cid, "Hello").stdout.strip(), "Sent as message 1")
        self.assertEqual((self.owes(self.a, cid), self.owes(self.b, cid)), ([1], [1]))
        self.assertIn("Hello", self.cli("show", cid).stdout)
        self.assertIn("1 messages, open", self.cli("list").stdout)
        self.assertIn("How to use", self.cli("help").stdout)
        self.assertIn("A: last seen", self.cli("status").stdout)
        for command in (("say", "missing", "x"), ("show", "missing")):
            result = self.cli(*command)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Traceback", result.stderr)

    def test_only_a_terminal_can_speak_as_the_owner(self):
        cid = self.open()
        for command in (("say", cid, "I approve"), ("start", "Mine")):
            result = subprocess.run([sys.executable, SCRIPT, "--config", self.config, *command],
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("only in a terminal", result.stderr)
        self.assertEqual(self.a.tool("read_history", conversation=cid)["messages"], [])

    def test_status_reports_a_stopped_service(self):
        self.stop()
        result = self.cli("status")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not running", result.stdout)
        self.start()

    def test_bad_settings_are_explained(self):
        good = json.loads(self.config.read_text())
        same = {"A": {}, "a": {}}
        self.config = self.dir / "bad.json"
        for change, why in (({"projects": {"x": {"folder": "/no/such/folder"}}}, "does not exist"),
                            ({"projects": {"x": {"transcripts": "talk"}}}, "as a full path"),
                            ({"default_transcripts": "talk"}, "must be a full path"),
                            ({"projects": {}}, "at least one entry"),
                            ({"projects": {"a/b": {"folder": "/"}}}, "may use only"),
                            ({"projects": {"x": {"transcripts": "/tmp/t"}, "y": {"transcripts": "/tmp/t"}}}, "different transcript"),
                            ({"participants": same}, "a name of its own"),
                            ({"participants": {"owner": {}}}, "other than"),
                            ({"participants": {"A b": {}}}, "may use only"),
                            ({"participants": {"A": {"wake": "rm"}}}, "wake must be"),
                            ({"participants": {"A": {}, "B": {"formerly": ["A"]}}}, "already in use")):
            with self.subTest(why):
                self.config.write_text(json.dumps({**good, **change}))
                self.assertIn(why, self.cli("list").stderr)
        self.config.write_text("{")
        self.assertIn("not valid JSON", self.cli("list").stderr)
        self.config.unlink()
        self.assertIn("Copy config.example.json", self.cli("list").stderr)

    def test_example_settings_are_valid(self):
        example = json.loads((SCRIPT.parent / "config.example.json").read_text())
        for project in example["projects"].values():
            project["folder"] = str(self.dir)
        self.config = self.dir / "example.json"
        self.config.write_text(json.dumps(example))
        self.assertEqual(self.cli("list").returncode, 0)


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class Install(Base):
    """Uses a stand-in for launchctl and a temporary home, so the real system is untouched."""
    fakes = {"launchctl": '''
import pathlib, sys
here = pathlib.Path(__file__).parent
with open(here / "calls", "a") as calls:
    print(*sys.argv[1:], file=calls)
if sys.argv[1] == "bootstrap" and not (here / "tried").exists():
    (here / "tried").touch()  # an earlier copy is still unloading
    sys.exit("busy")
'''}

    def test_install_and_uninstall(self):
        self.env["HOME"] = str(self.dir)
        self.assertIn("Installed", self.cli("install").stdout)
        file = self.dir / "Library" / "LaunchAgents" / "local.llm-communicator.plist"
        made = plistlib.loads(file.read_bytes())
        self.assertTrue(made["RunAtLoad"])
        self.assertIn(str(self.dir), made["EnvironmentVariables"]["PATH"] + str(made["ProgramArguments"]))
        # The recorded command must work as written, from anywhere, without our PATH.
        command = [*made["ProgramArguments"][:-1], "status"]
        self.assertEqual(made["ProgramArguments"][-1], "serve")
        done = subprocess.run(command, env=made["EnvironmentVariables"], cwd="/", capture_output=True, text=True)
        self.assertIn("running on port", done.stdout, done.stderr)
        self.cli("uninstall")
        self.assertFalse(file.exists())
        calls = (self.dir / "calls").read_text().splitlines()
        self.assertEqual([call.split()[0] for call in calls],
                         ["bootout", "bootstrap", "bootstrap", "bootout"])
