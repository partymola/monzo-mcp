"""The server names its own version when a client connects."""

from importlib.metadata import version

from monzo_mcp.mcp_instance import mcp


def test_the_server_reports_the_package_version():
    assert mcp.version == version("monzo-mcp")
