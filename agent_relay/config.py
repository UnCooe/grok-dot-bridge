"""Trusted, local policy. Only configured endpoints may receive work."""
from __future__ import annotations

import hmac
import json
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit


class RelayError(Exception):
    """Only short, public error codes cross the tool boundary."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _nonfinite(_):
    raise ValueError("Invalid JSON number")


def parse_json(body: bytes):
    return json.loads(body.decode("utf-8-sig"), object_pairs_hook=_unique, parse_constant=_nonfinite)


def _valid_id(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", value))


def _valid_token(token) -> bool:
    return isinstance(token, str) and bool(re.fullmatch(r"[a-zA-Z0-9._~+/-]{32,512}=*", token))


def _check_url(value) -> None:
    if (not isinstance(value, str) or not value.isascii() or
            any(ord(c) <= 32 or ord(c) == 127 or c in "\\@#?" for c in value)):
        raise ValueError("Invalid A2A endpoint")
    url = urlsplit(value)
    if (not url.hostname or url.port == 0 or
            not (url.scheme == "https" or (url.scheme == "http" and
                                           url.hostname in ("127.0.0.1", "::1", "localhost")))):
        raise ValueError("A2A requires HTTPS or a local loopback URL")


@dataclass(frozen=True)
class Agent:
    token: str | None = field(repr=False)
    allow: frozenset[str]
    a2a_url: str | None = None
    a2a_token: str | None = field(default=None, repr=False)
    adapter: str | None = None

    @property
    def auto(self):
        return bool(self.a2a_url or self.adapter)


class Policy:
    def __init__(self, config: dict, adapters):
        if not isinstance(config, dict) or set(config) != {"agents"}:
            raise ValueError("Expected an agents object")
        raw = config["agents"]
        if not isinstance(raw, dict) or not raw:
            raise ValueError("No agents configured")
        self.agents = {}
        tokens = set()
        for name, opts in raw.items():
            if (not _valid_id(name) or not isinstance(opts, dict) or
                    set(opts) - {"token", "allow", "a2a_url", "a2a_token", "adapter"}):
                raise ValueError("Invalid agent configuration")
            token, allow = opts.get("token"), opts.get("allow", [])
            if (not isinstance(allow, list) or any(not _valid_id(i) or i not in raw
                                                   or i == name for i in allow)):
                raise ValueError("Invalid contact list")
            if token is not None:
                if not _valid_token(token) or token in tokens:
                    raise ValueError("Agents need distinct, strong bearer tokens")
                tokens.add(token)
            elif allow:
                raise ValueError("Sending agents need a token")
            adapter, url = opts.get("adapter"), opts.get("a2a_url")
            if adapter is not None and (not _valid_id(adapter) or adapter not in adapters or url is not None):
                raise ValueError("Unknown or ambiguous adapter")
            if url is not None:
                _check_url(url)
            if not (token or url or adapter):
                raise ValueError("Agent has no transport")
            outbound = opts.get("a2a_token")
            if outbound is not None and (not _valid_token(outbound) or not url):
                raise ValueError("Invalid outbound credential")
            self.agents[name] = Agent(token, frozenset(allow), url, outbound, adapter)
        if not tokens or any(a.a2a_token in tokens for a in self.agents.values()):
            raise ValueError("Keep inbound and outbound credentials separate")

    def identify(self, token: str) -> str:
        if _valid_token(token):
            for name, agent in self.agents.items():
                if agent.token and hmac.compare_digest(agent.token, token):
                    return name
        raise RelayError("unauthorized")

    def permits(self, sender: str, recipient: str) -> bool:
        agent = self.agents.get(sender)
        return bool(agent and recipient in agent.allow)
