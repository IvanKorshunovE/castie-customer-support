"""MCP client for the AgentCore Gateway that fronts the support business tools.

The gateway's `authorizerType` is CUSTOM_JWT, so every MCP request carries a Cognito
bearer token. Nothing here mints, caches or refreshes one: the token the caller presented
to the runtime is forwarded verbatim. That is the point -- the identity the gateway and
its Cedar policy engine authorize against is the end user's, not the runtime's execution
role, so a policy can be written about a user and the refund limit is evaluated against
whoever actually asked.

Neither the URL nor the auth type is configured here. On deploy the AgentCoreMcp construct
injects AGENTCORE_GATEWAY_<NAME>_URL and AGENTCORE_GATEWAY_<NAME>_AUTH_TYPE into every
runtime in the project, where <NAME> is the gateway name upper-cased with '-' replaced
by '_'. The auth type is read only to refuse a gateway that is not CUSTOM_JWT -- a bearer
token sent to an AWS_IAM authorizer is not a degraded mode, it is a 401 on every tool call,
so it fails loudly here instead.

One client is bound to one Authorization header for its whole life. `streamablehttp_client`
sends the headers it was constructed with on every request in the session, and Strands runs
that session in a background thread under a `contextvars.copy_context()` snapshot taken at
`MCPClient.start()`, so the header cannot be swapped per request from the entrypoint.
Callers must therefore build a new client when the caller's token changes -- see the
per-(session, token) cache in main.py.
"""

import logging
import os

from mcp.client.streamable_http import streamablehttp_client
from strands.tools.mcp.mcp_client import MCPClient

logger = logging.getLogger(__name__)

GATEWAY_ENV_PREFIX = "AGENTCORE_GATEWAY_CASTIESUPPORTGW"
GATEWAY_URL_ENV = f"{GATEWAY_ENV_PREFIX}_URL"
GATEWAY_AUTH_TYPE_ENV = f"{GATEWAY_ENV_PREFIX}_AUTH_TYPE"

# The only authorizer this module speaks. Must match `agentCoreGateways[0].authorizerType`
# in agentcore/agentcore.json.
REQUIRED_AUTH_TYPE = "CUSTOM_JWT"


def get_support_gateway_mcp_client(auth_header: str) -> MCPClient | None:
    """MCP client for the support gateway, authenticated as the caller.

    `auth_header` is the runtime's inbound Authorization header passed through
    unchanged, including the "Bearer " prefix the gateway expects.

    Returns None when the gateway isn't deployed yet, rather than raising, so the agent
    still starts and can answer non-tool questions. The URL is absent until
    `agentcore deploy` has created the gateway, because the CLI reads it out of deployed
    state.
    """
    url = os.environ.get(GATEWAY_URL_ENV)
    if not url:
        logger.warning("%s not set -- gateway tools unavailable", GATEWAY_URL_ENV)
        return None

    # Default to the authorizer this module implements, so a missing env var in a local
    # shell behaves like the deployed configuration rather than guessing.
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

    # No `prefix=`: tool names then reach the model exactly as declared in
    # agentcore.json's toolDefinitions, which keeps tool-selection traces readable.
    # A prefix becomes necessary only if a second MCP source is added alongside this one.
    return MCPClient(
        lambda: streamablehttp_client(url, headers={"Authorization": auth_header})
    )


def get_all_gateway_mcp_clients(auth_header: str) -> list[MCPClient]:
    """Every gateway MCP client available to the agent, authenticated as the caller.

    One gateway today.
    """
    client = get_support_gateway_mcp_client(auth_header)
    return [client] if client else []
