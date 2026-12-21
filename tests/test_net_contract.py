"""The values `rvs net` repeats from the server, pinned to the server's documented values.

`rvs` cannot import the server's own definitions: the reference grammar of the
public API's references (``nw_``, ``nd_`` and ``nk_`` take 8 to 12 characters
of the unique-ID alphabet, the account and namespace references 8) and Private
Networks' address ranges (every pool inside 100.64.0.0/10, new networks from
100.112.0.0/12). When the server changes one of them, change it
here and in the code that repeats it, in one commit.
"""

import ipaddress
import re

import pytest
from rvs.net import client_program, context, dns, errors, network
from rvs.net.errors import UsageError


ALPHABET = "23456789abcdefghijkmnpqrstuvwxyz"
REFERENCES = {
    "nw": (context.NETWORK_REF_RE, 8, 12),
    "nd": (context.DEVICE_REF_RE, 8, 12),
    "nk": (context.KEY_REF_RE, 8, 12),
    "in": (context.NAMESPACE_REF_RE, 8, 8),
}
NET_IPV4_RANGE = ipaddress.ip_network("100.64.0.0/10")
DEFAULT_IPV4_POOL = ipaddress.ip_network("100.112.0.0/12")


@pytest.mark.parametrize("prefix", sorted(REFERENCES))
def test_reference_patterns_follow_the_server_grammar(prefix) -> None:
    pattern, shortest, longest = REFERENCES[prefix]
    for length in range(shortest, longest + 1):
        assert pattern.match(f"{prefix}_{(ALPHABET * 2)[:length]}")
    assert not pattern.match(f"{prefix}_{ALPHABET[: shortest - 1]}")
    assert not pattern.match(f"{prefix}_{(ALPHABET * 2)[: longest + 1]}")
    assert not pattern.match(f"{prefix}_{ALPHABET[:shortest]}".upper())
    for character in map(chr, range(0x21, 0x7F)):
        candidate = f"{prefix}_{character * shortest}"
        assert bool(pattern.match(candidate)) == (character in ALPHABET), character


def test_the_alphabet_leaves_out_look_alike_characters() -> None:
    assert len(ALPHABET) == 32
    assert not set("01lo") & set(ALPHABET)


def test_the_ipv4_range_rvs_names_is_the_servers() -> None:
    assert DEFAULT_IPV4_POOL.subnet_of(NET_IPV4_RANGE)
    assert str(NET_IPV4_RANGE) in errors._REASON_HINTS["ipv4_pool"]
    assert str(NET_IPV4_RANGE) in network._ipv4_pool_option().help


def test_address_examples_sit_in_the_default_pool() -> None:
    with pytest.raises(UsageError) as caught:
        dns.parse_record("db")

    examples = re.findall(r"=([0-9.]+)\b", caught.value.hint or "")
    assert examples
    for example in examples:
        assert ipaddress.ip_address(example) in DEFAULT_IPV4_POOL


def test_the_control_server_is_an_origin_as_the_server_configures_it() -> None:
    # The server accepts `^https?://[^/?#]+$` for its control URL; rvs takes
    # the narrower host[:port] form of it.
    assert client_program.control_url({"control_url": "https://net.example:8443"})
    for value in ("https://net.example/", "ftp://net.example", "https://a b"):
        with pytest.raises(ValueError, match="invalid control server"):
            client_program.control_url({"control_url": value})
