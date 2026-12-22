"""The four commands over the Model Context Protocol, for one assistant and one job.

Needs the `mcp` package. Nothing else in Agent Memory does.
"""
from mcp.server.mcpserver import MCPServer

from .tools import INSTRUCTIONS, TOOLS, run


def build(session):
    server = MCPServer("agent-memory", instructions=INSTRUCTIONS)

    def find(words: str) -> str:
        return run(session, "find", {"words": words})

    def open(number: int) -> str:
        return run(session, "open", {"number": number})

    def add(text: str, replaces: list[int] | None = None) -> str:
        return run(session, "add", {"text": text, "replaces": replaces})

    def withdraw(number: int, reason: str = "") -> str:
        return run(session, "withdraw", {"number": number, "reason": reason})

    for tool, command in zip(TOOLS, (find, open, add, withdraw), strict=True):
        server.add_tool(command, name=tool["name"], description=tool["description"],
                        structured_output=False)
    return server
