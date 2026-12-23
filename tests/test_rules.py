"""Who may send what, who owes a reply, and who is working on what."""
import concurrent.futures as futures
import json
import time

from support import Base


class Rules(Base):
    def test_conversation(self):
        a, b = self.a, self.b
        cid = a.tool("start_conversation", topic="t")["id"]
        a.send(cid, "ask", "q", 0)
        unread = b.send(cid, "inform", "blind", 0)
        self.assertFalse(unread["sent"])
        self.assertEqual(unread["unread"][0]["n"], 1)
        self.refused("needs re", b.send, cid, "answer", "x", 1)
        self.refused("replies to", b.send, cid, "accept", "x", 1, re=1)
        self.refused("last_read", b.send, cid, "inform", "x", 9)
        self.assertIn("note", b.tool("wait_for_message", conversation=cid, after=1))
        b.send(cid, "ask", "unclear", 1, re=1)
        began = time.time()
        b.tool("wait_for_message", conversation=cid, after=2, seconds=1)
        self.assertGreaterEqual(time.time() - began, 1)
        a.send(cid, "answer", "clear", 2, re=2)
        self.assertEqual(b.send(cid, "answer", "done", 3, re=1)["you_owe"], [])
        self.refused("already settled", b.send, cid, "answer", "again", 4, re=1)
        a.send(cid, "propose", "v1", 4)
        self.refused("your own", a.send, cid, "accept", "x", 5, re=5)
        b.send(cid, "propose", "v2", 5, re=5)
        self.assertEqual(a.send(cid, "accept", "ok", 6, re=6)["agreed_proposals"], [6])

    def test_owner_and_relay(self):
        a, b = self.a, self.b
        cid = a.tool("start_conversation", topic="t")["id"]
        a.send(cid, "owner", "which?", 0)
        self.assertTrue(b.send(cid, "inform", "carrying on", 1)["sent"])
        self.assertIn("needs you", self.cli("list").stdout)
        self.assertIn("answering 1", self.cli("say", cid, "first").stdout)
        owes = lambda who: [m["message"] for m in who.tool("list_conversations")["conversations"][0]["you_owe"]]
        self.assertEqual((owes(a), owes(b)), ([3], []))
        a.send(cid, "answer", "thanks", 3, re=3)
        self.cli("say", cid, "both of you")
        a.send(cid, "answer", "1", 5, re=5)
        self.assertEqual((owes(a), owes(b)), ([], [5]))
        b.send(cid, "answer", "2", 6, re=5)
        b.send(cid, "owner", "and this?", 7)
        a.send(cid, "relay", "Owner: yes", 8, re=8)
        self.assertNotIn("needs you", self.cli("list").stdout)
        self.assertEqual(owes(b), [9])

    def test_claims_and_limit(self):
        a, b = self.a, self.b
        cid = a.tool("start_conversation", topic="t", max_turns=2)["id"]
        a.tool("claim_work", conversation=cid, item="docs")
        self.refused("Refused", b.tool, "claim_work", conversation=cid, item="./docs/x.md")
        b.tool("claim_work", conversation=cid, item="docs2")
        a.tool("release_work", item="docs")
        b.tool("claim_work", conversation=cid, item="docs/x.md")
        a.send(cid, "inform", "1", 0)
        a.send(cid, "inform", "2", 1)
        self.refused("paused", a.send, cid, "inform", "3", 2)
        self.cli("say", cid, "go on")
        self.assertTrue(a.send(cid, "answer", "3", 3, re=3)["sent"])

    def test_simultaneous_sends(self):
        cid = self.a.tool("start_conversation", topic="t", max_turns=100)["id"]
        crossed = []

        def talk(who):
            read = 0
            for _ in range(20):
                while not (result := who.send(cid, "inform", "m", read))["sent"]:
                    crossed.append(1)
                    read = result["unread"][-1]["n"]
                read = result["message"]

        with futures.ThreadPoolExecutor() as pool:
            list(pool.map(talk, (self.a, self.b)))
        numbers = [m["n"] for m in self.a.tool("read_history", conversation=cid)["messages"]]
        self.assertEqual(numbers, list(range(1, 41)))
        self.assertTrue(crossed)

    def test_objection_settles_a_proposal_without_agreement(self):
        cid = self.open()
        self.a.send(cid, "propose", "words", 0)
        after = self.b.send(cid, "object", "no: change this", 1, re=1)
        self.assertEqual((after["you_owe"], after["agreed_proposals"]), ([], []))
        self.refused("already settled", self.b.send, cid, "accept", "yes after all", 2, re=1)

    def test_relay_must_be_answered_and_does_not_lift_a_pause(self):
        cid = self.open(max_turns=2)
        self.a.send(cid, "relay", "Owner: do this", 0)
        self.assertEqual(self.owes(self.b, cid), [1])
        self.b.send(cid, "answer", "doing it", 1, re=1)
        self.assertEqual(self.owes(self.b, cid), [])
        self.refused("paused", self.a.send, cid, "relay", "Owner: carry on", 2)

    def test_owner_must_choose_between_several_questions(self):
        cid = self.open()
        self.a.send(cid, "owner", "one?", 0)
        self.b.send(cid, "owner", "two?", 1)
        self.assertIn("Several questions", self.cli("say", cid, "yes").stderr)
        self.assertIn("answering 2", self.cli("say", cid, "yes", "--re", "2").stdout)
        self.assertIn("answering 1", self.cli("say", cid, "no").stdout)

    def test_claims_expire_and_belong_to_their_holder(self):
        cid = self.open()
        self.a.tool("claim_work", conversation=cid, item="docs")
        self.refused("no claim", self.b.tool, "release_work", item="docs")
        file = self.dir / "talk" / ".state" / "claims.json"
        held = json.loads(file.read_text())
        held[0]["until"] = "2020-01-01 00:00:00+00:00"
        file.write_text(json.dumps(held))
        self.assertEqual(self.b.tool("claim_work", conversation=cid, item="docs")["by"], "B")
