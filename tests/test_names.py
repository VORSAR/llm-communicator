"""A participant's name is only a label, and can change."""
import json

from support import Base, Client


class Names(Base):
    def test_the_address_gives_the_name(self):
        for slug in ("a", "A"):
            self.assertIn("You are A,", Client(self.port, slug).tool("help"))

    def test_a_renamed_participant_keeps_its_place(self):
        cid = self.open()
        self.a.send(cid, "owner", "which?", 0)
        self.b.send(cid, "ask", "and this?", 1)
        self.cli("say", cid, "The first")
        self.stop()
        config = json.loads(self.config.read_text())
        config["participants"] = {"LLM1": {"formerly": ["A"]}, "B": {}}
        self.config.write_text(json.dumps(config))
        self.start()
        renamed = Client(self.port, "llm1")
        self.assertEqual(self.owes(renamed, cid), [2, 3])
        self.assertEqual(renamed.tool("read_history", conversation=cid)["messages"][0]["from"], "LLM1")
        self.assertTrue(renamed.send(cid, "answer", "ok", 3, re=3)["sent"])
