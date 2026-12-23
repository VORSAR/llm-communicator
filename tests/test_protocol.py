"""The MCP connection: requests, refusals, stopping and restarting."""
import concurrent.futures as futures
import time

from support import Base


class Protocol(Base):
    def test_mcp_and_access(self):
        self.assertIn("help", self.a.rpc("initialize", protocolVersion="2025-06-18")["instructions"])
        self.assertEqual(len(self.a.rpc("tools/list")["tools"]), 8)
        self.assertIn("relay", self.a.tool("help"))
        self.assertEqual(self.a.http('{"jsonrpc":"2.0","method":"notifications/initialized"}'), (202, None))
        self.assertEqual(self.a.http(None, "GET")[0], 405)
        self.assertEqual(self.a.http("{", )[0], 400)
        self.assertEqual(self.a.http("[]")[0], 400)
        self.assertEqual(self.a.http("{}", path="/mcp/nobody")[0], 404)
        self.assertEqual(self.a.http("{}", Origin="https://example.com")[0], 403)
        self.assertEqual(self.a.http("{}", Host="example.com")[0], 403)
        self.refused("Not a conversation", self.a.tool, "read_history", conversation="../../x")
        self.assertIn("already running", self.cli("serve").stderr)

    def test_records_survive_restart(self):
        cid = self.a.tool("start_conversation", topic="T")["id"]
        self.a.send(cid, "ask", "q\u2028x", 0)
        self.stop()
        self.start()
        self.assertEqual(self.b.tool("list_conversations")["conversations"][0]["you_owe"][0]["message"], 1)
        self.assertEqual(self.a.tool("start_conversation", topic=" t ")["id"], cid)
        self.assertIn("message 1 · ask", (self.dir / "talk" / f"{cid}.md").read_text())

    def test_stop_while_waiting(self):
        cid = self.a.tool("start_conversation", topic="t")["id"]
        with futures.ThreadPoolExecutor() as pool:
            waiting = pool.submit(self.a.tool, "wait_for_message", conversation=cid, after=0)
            time.sleep(0.5)
            began = time.time()
            self.stop()
            self.assertLess(time.time() - began, 5)
            waiting.exception()
        self.start()

    def test_every_tool_has_a_usable_schema(self):
        for tool in self.a.rpc("tools/list")["tools"]:
            with self.subTest(tool["name"]):
                self.assertTrue(tool["description"])
                self.assertLessEqual(set(tool["inputSchema"]["required"]), set(tool["inputSchema"]["properties"]))

    def test_mistakes_are_reported_and_survived(self):
        self.refused("Unknown tool", self.a.tool, "nonsense")
        self.refused("conversation", self.a.tool, "read_history")
        self.refused("No conversation called", self.a.tool, "read_history", conversation="missing")
        self.refused("needs a topic", self.a.tool, "start_conversation", topic="  ")
        cid = self.open()
        self.refused("empty", self.a.send, cid, "inform", "  ", 0)
        self.refused("type must be", self.a.send, cid, "shout", "x", 0)
        self.refused("over 60000", self.a.send, cid, "inform", "x" * 60_001, 0)
        self.assertEqual(self.a.http("x" * 1_000_001)[0], 413)
        self.assertEqual(self.a.tool("read_history", conversation=cid)["messages"], [])

    def test_a_waiting_client_gets_the_message_promptly(self):
        cid = self.open()
        with futures.ThreadPoolExecutor() as pool:
            waiting = pool.submit(self.b.tool, "wait_for_message", conversation=cid, after=0, seconds=20)
            time.sleep(1)
            self.a.send(cid, "inform", "here", 0)
            sent = time.time()
            self.assertEqual(waiting.result()["messages"][0]["body"], "here")
            self.assertLess(time.time() - sent, 2)
