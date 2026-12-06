from importlib.metadata import version

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("monzo-server", version=version("monzo-mcp"))
