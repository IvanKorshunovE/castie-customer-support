"""MCP client for the AgentCore Gateway that fronts the support business tools.

Gateway auth is CUSTOM_JWT: the caller's bearer token is forwarded verbatim, never
minted/cached/refreshed here, so Cedar authorizes against the end user, not the
runtime's execution role. URL and auth type come from env vars the AgentCoreMcp construct
injects on deploy; auth type is checked only to refuse a non-CUSTOM_JWT gateway loudly.

One client is bound to one Authorization header for its whole life (the header can't be
swapped per request once `MCPClient.start()` snapshots it) -- see the per-(session,
token) cache in main.py.
"""

import logging
import os

from mcp.client.streamable_http import streamablehttp_client
from strands.tools.mcp.mcp_client import MCPClient

logger = logging.getLogger(__name__)

GATEWAY_ENV_PREFIX = "AGENTCORE_GATEWAY_CASTIESUPPORTGW"
GATEWAY_URL_ENV = f"{GATEWAY_ENV_PREFIX}_URL"
GATEWAY_AUTH_TYPE_ENV = f"{GATEWAY_ENV_PREFIX}_AUTH_TYPE"

# Must match `agentCoreGateways[0].authorizerType` in agentcore/agentcore.json.
REQUIRED_AUTH_TYPE = "CUSTOM_JWT"


def get_support_gateway_mcp_client(auth_header: str) -> MCPClient | None:
    """MCP client for the support gateway, authenticated as the caller.

    Returns None (rather than raising) when the gateway isn't deployed yet, so the agent
    still starts and can answer non-tool questions.
    """
    url = os.environ.get(GATEWAY_URL_ENV)
    if not url:
        logger.warning("%s not set -- gateway tools unavailable", GATEWAY_URL_ENV)
        return None

    auth_type = os.environ.get(GATEWAY_AUTH_TYPE_ENV, REQUIRED_AUTH_TYPE)
    if auth_type != REQUIRED_AUTH_TYPE:
        raise RuntimeError(
            f"{GATEWAY_AUTH_TYPE_ENV}={auth_type!r}, but this client only speaks "
            f"{REQUIRED_AUTH_TYPE}. The gateway's authorizerType in agentcore.json was "
            f"changed without updating this module."
        )

    if not auth_header:
        raise RuntimeError(
            f"No Authorization header to forward to the {REQUIRED_AUTH_TYPE} gateway. "
            "An unauthenticated MCP session would be rejected on every tool call."
        )

    logger.info("Connecting to support gateway with %s auth", auth_type)

    # No `prefix=`: tool names reach the model exactly as declared in agentcore.json.
    return MCPClient(
        lambda: streamablehttp_client(url, headers={"Authorization": auth_header})
    )


def get_all_gateway_mcp_clients(auth_header: str) -> list[MCPClient]:
    """Every gateway MCP client available to the agent, authenticated as the caller."""
    client = get_support_gateway_mcp_client(auth_header)
    return [client] if client else []
