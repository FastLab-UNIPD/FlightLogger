"""Claude tuning assistant (local MCP server)."""


def available() -> bool:
    """True when the optional dependencies (mcp, uvicorn) are installed."""
    from importlib.util import find_spec
    try:
        return find_spec("mcp") is not None and find_spec("uvicorn") is not None
    except (ImportError, ValueError):
        return False
