"""SYS-5: client IP behind reverse proxies — exact IPs and CIDR ranges (Fly.io fdaa::/16)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from monitor_ui.auth import client_ip


def _request(peer: str | None, forwarded: str | None = None) -> Any:
    headers = {} if forwarded is None else {"x-forwarded-for": forwarded}
    client = None if peer is None else SimpleNamespace(host=peer)
    return SimpleNamespace(client=client, headers=headers)


def _settings(trusted: str) -> Any:
    return SimpleNamespace(trusted_proxies_list=[p.strip() for p in trusted.split(",") if p.strip()])


@pytest.mark.parametrize(
    ("trusted", "peer", "expected"),
    [
        ("", "10.0.0.5", "10.0.0.5"),  # nothing trusted: header ignored
        ("10.0.0.5", "10.0.0.5", "203.0.113.7"),  # exact IP still works
        ("10.0.0.0/8", "10.20.30.40", "203.0.113.7"),  # IPv4 CIDR
        ("fdaa::/16", "fdaa:0:1a2b:a7b:1::2", "203.0.113.7"),  # Fly private network
        ("fdaa::/16", "2001:db8::1", "2001:db8::1"),  # outside the range: not trusted
        ("10.0.0.0/8", "203.0.113.9", "203.0.113.9"),  # public peer cannot spoof
        ("not-a-cidr, 10.0.0.5", "10.0.0.5", "203.0.113.7"),  # bad entries skipped
    ],
)
def test_forwarded_header_honoured_only_from_trusted_peers(trusted: str, peer: str, expected: str) -> None:
    request = _request(peer, forwarded="203.0.113.7, 10.0.0.1")

    assert client_ip(request, _settings(trusted)) == expected


def test_trusted_peer_without_header_returns_peer() -> None:
    assert client_ip(_request("fdaa::3"), _settings("fdaa::/16")) == "fdaa::3"


def test_missing_client_is_unknown() -> None:
    assert client_ip(_request(None, forwarded="203.0.113.7"), _settings("fdaa::/16")) == "unknown"


def test_non_ip_peer_matches_only_exact_entry() -> None:
    assert client_ip(_request("testclient", "203.0.113.7"), _settings("testclient")) == "203.0.113.7"
    assert client_ip(_request("testclient", "203.0.113.7"), _settings("10.0.0.0/8")) == "testclient"
