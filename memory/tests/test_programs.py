"""The command line and the server as separate programs sharing one file."""
import asyncio
import importlib.util
import re
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOME = Path(__file__).resolve().parents[1]


class Programs(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = str(Path(folder.name) / "m.db")

    def owner(self, *words, ok=True):
        done = subprocess.run([sys.executable, "-m", "agent_memory", self.file, *map(str, words)],
                              cwd=HOME, capture_output=True, text=True)
        self.assertEqual(done.returncode == 0, ok, done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        return done.stdout + done.stderr

    def number(self, reply):
        return int(re.search(r"#(\d+)", reply)[1])

    def test_owner_commands(self):
        self.assertIn("Start one with init", self.owner("held", ok=False))
        self.assertFalse(Path(self.file).exists())
        self.owner("init")
        self.assertEqual(Path(self.file).stat().st_mode & 0o77, 0)
        self.owner("allow", "agent", "supplier")
        a = self.number(self.owner("add", "The fee is 4 dollars per order", "--label", "supplier",
                                   "--dated", "2026-12-01"))
        b = self.number(self.owner("add", "The fee is 5", "--replaces", a))
        self.assertIn(f"replaced (by #{b})", self.owner("open", a))
        self.assertIn("limited to: supplier", self.owner("open", a))
        self.assertIn("Nothing is on hold", self.owner("held"))
        self.assertIn(f"#{b}", self.owner("erase", a, ok=False))
        self.assertIn("Erased", self.owner("erase", a, "--keep", b))
        self.owner("withdraw", b, "wrong")
        self.owner("open", 12, ok=False)

    def test_many_programs_writing_at_once_lose_nothing(self):
        self.owner("init")
        with ThreadPoolExecutor(8) as pool:
            replies = list(pool.map(lambda i: self.owner("add", f"Entry number {i}"), range(24)))
        numbers = {self.number(r) for r in replies}
        self.assertEqual(len(numbers), 24)
        for n in numbers:
            self.owner("open", n)

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "the mcp package is not installed")
    def test_two_assistants_over_mcp(self):
        from mcp import Client, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self.owner("init")
        self.owner("allow", "agent", "supplier")
        self.owner("allow", "scheduler")
        fee = self.number(self.owner("add", "The fee is 4 dollars per order", "--label", "supplier"))

        def client(who):
            return Client(stdio_client(StdioServerParameters(
                command=sys.executable, args=["-m", "agent_memory", self.file, "serve", who],
                cwd=str(HOME))))

        async def talk():
            async def call(c, name, **arguments):
                return (await c.call_tool(name, arguments)).content[0].text

            async with client("agent") as agent, client("scheduler") as scheduler:
                tools = (await agent.list_tools()).tools
                self.assertEqual([t.name for t in tools], ["find", "open", "add", "withdraw"])
                self.assertIn("Nothing in it is ever edited", agent.instructions)
                self.assertIn(f"#{fee}", await call(agent, "find", words="fee"))
                self.assertIn("4 dollars per order", await call(agent, "open", number=fee))
                draft = self.number(await call(agent, "add", text="Quote at 4 dollars"))
                self.assertIn("Nothing found", await call(scheduler, "find", words="fee quote"))
                self.assertIn("There is no entry", await call(scheduler, "open", number=draft))
                self.owner("add", "The fee is 4 per shipment", "--replaces", fee)
                self.assertIn("on hold", await call(agent, "open", number=draft))

        asyncio.run(talk())


if __name__ == "__main__":
    unittest.main()
