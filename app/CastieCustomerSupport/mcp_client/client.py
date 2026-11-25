"""MCP client for the AgentCore Gateway that fronts the support business tools.

The transport has to match the gateway's `authorizerType` -- they are not
interchangeable, and the wrong one means every call is rejected:

    AWS_IAM      -> aws_iam_streamablehttp_client   (SigV4-signs each request)
    CUSTOM_JWT   -> streamablehttp_client(headers={"Authorization": ...})
    NONE         -> streamablehttp_client(url)

Neither the URL nor the auth type is configured here. On deploy the AgentCoreMcp
construct injects AGENTCORE_GATEWAY_<NAME>_URL and AGENTCORE_GATEWAY_<NAME>_AUTH_TYPE
into every runtime in the project, where <NAME> is the gateway name upper-cased with
'-' replaced by '_'. Reading both from the environment means changing
`authorizerType` in agentcore.json is a redeploy, not a code change.

Today the gateway is AWS_IAM, which needs no secret: deployed, the runtime signs with
its own execution role, and the CDK grants it exactly one action --
`bedrock-agentcore:InvokeGateway` on this gateway's ARN.
"""

import logging
import os

from mcp.client.streamable_http import streamablehttp_client
from mcp_proxy_for_aws.client import aws_iam_streamablehttp_client
from strands.tools.mcp.mcp_client import MCPClient

logger = logging.getLogger(__name__)

GATEWAY_ENV_PREFIX = "AGENTCORE_GATEWAY_CASTIESUPPORTGW"
GATEWAY_URL_ENV = f"{GATEWAY_ENV_PREFIX}_URL"
GATEWAY_AUTH_TYPE_ENV = f"{GATEWAY_ENV_PREFIX}_AUTH_TYPE"

# The service the SigV4 signature is scoped to -- the gateway is an AgentCore resource.
AWS_SERVICE = "bedrock-agentcore"


def _build_transport(url: str, auth_type: str):
    """Pick the MCP transport the gateway's authorizer requires."""
    if auth_type == "AWS_IAM":
        region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        return lambda: aws_iam_streamablehttp_client(
            url, aws_service=AWS_SERVICE, aws_region=region
        )

    if auth_type == "NONE":
        return lambda: streamablehttp_client(url)

    if auth_type == "CUSTOM_JWT":
        # Switching the gateway to CUSTOM_JWT needs three things that do not exist yet:
        #   1. an OIDC provider, and `authorizerConfiguration.customJwtAuthorizer
        #      .discoveryUrl` on the gateway in agentcore.json
        #   2. an OAuthCredentialProvider in `credentials[]` for the agent's own token
        #   3. a `_bearer()` here decorated with
        #      `@requires_access_token(provider_name=..., auth_flow="M2M")`, passed as
        #      `streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"})`
        # Stubbing it would fail obscurely at call time against a missing credential
        # provider, so fail loudly and name the work instead.
        raise RuntimeError(
            f"{GATEWAY_AUTH_TYPE_ENV}=CUSTOM_JWT, but no bearer-token source is "
            "configured. Add an OIDC discoveryUrl to the gateway, an "
            "OAuthCredentialProvider credential, and a @requires_access_token helper "
            "in this module."
        )

    raise RuntimeError(
        f"{GATEWAY_AUTH_TYPE_ENV}={auth_type!r} is not a transport this client knows. "
        "Expected AWS_IAM, CUSTOM_JWT or NONE."
    )


def get_support_gateway_mcp_client() -> MCPClient | None:
    """MCP client for the support gateway, or None when the gateway isn't deployed yet.

    Returns None rather than raising so the agent still starts and can answer non-tool
    questions. The URL is absent until `agentcore deploy` has created the gateway,
    because the CLI reads it out of deployed state.
    """
    url = os.environ.get(GATEWAY_URL_ENV)
    if not url:
        logger.warning("%s not set -- gateway tools unavailable", GATEWAY_URL_ENV)
        return None

    # Default matches the gateway's current authorizerType, so a missing env var in a
    # local shell behaves like the deployed configuration rather than silently
    # downgrading to an unsigned transport.
    auth_type = os.environ.get(GATEWAY_AUTH_TYPE_ENV, "AWS_IAM")
    logger.info("Connecting to support gateway with %s auth", auth_type)

    # No `prefix=`: tool names then reach the model exactly as declared in
    # agentcore.json's toolDefinitions, which keeps tool-selection traces readable.
    # A prefix becomes necessary only if a second MCP source is added alongside this one.
    return MCPClient(_build_transport(url, auth_type))


def get_all_gateway_mcp_clients() -> list[MCPClient]:
    """Every gateway MCP client available to the agent. One gateway today."""
    client = get_support_gateway_mcp_client()
    return [client] if client else []
