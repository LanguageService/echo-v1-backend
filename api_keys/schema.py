"""Teach drf-spectacular about the developer API keys, so Swagger's "Authorize" accepts them."""
from drf_spectacular.extensions import OpenApiAuthenticationExtension


class DeveloperTokenAuthenticationScheme(OpenApiAuthenticationExtension):
    target_class = "api_keys.authentication.DeveloperTokenAuthentication"
    # Two headers that must be sent together (an AND of two apiKey schemes).
    name = ["clientId", "clientSecret"]
    priority = 1

    def get_security_definition(self, auto_schema):
        return [
            {"type": "apiKey", "in": "header", "name": "X-Client-Id",
             "description": "Your API key's client ID (starts with echo_)."},
            {"type": "apiKey", "in": "header", "name": "X-Client-Secret",
             "description": "Your API key's client secret (starts with sk_echo_). Keep it server-side."},
        ]
