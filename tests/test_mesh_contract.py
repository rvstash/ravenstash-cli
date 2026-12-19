"""The Mesh values `rvs mesh` repeats from the server, pinned to the server's documented values.

`rvs` cannot import the server's own definitions: the reference grammar of the
platform contracts' Mesh identifiers (``mn_``, ``mk_`` and the account and
namespace references take 8 characters of the unique-ID alphabet, ``md_``
takes 12) and Mesh's address ranges (every pool inside 100.64.0.0/10, new
networks from 100.112.0.0/12). When the server changes one of them, change it
here and in the code that repeats it, in one commit.
"""

import ipaddress
import re

import pytest
from rvs.mesh import client_program, context, dns, errors, network
from rvs.mesh.errors import UsageError


ALPHABET = "23456789abcdefghijkmnpqrstuvwxyz"
REFERENCES = {
    "mn": (context.NETWORK_REF_RE, 8),
    "md": (context.DEVICE_REF_RE, 12),
    "mk": (context.KEY_REF_RE, 8),
    "in": (context.NAMESPACE_REF_RE, 8),
}
MESH_IPV4_RANGE = ipaddress.ip_network("100.64.0.0/10")
DEFAULT_IPV4_POOL = ipaddress.ip_network("100.112.0.0/12")


@pytest.mark.parametrize("prefix", sorted(REFERENCES))
def test_reference_patterns_follow_the_server_grammar(prefix) -> None:
    pattern, length = REFERENCES[prefix]
    valid = f"{prefix}_{(ALPHABET * 2)[:length]}"

    assert pattern.match(valid)
    assert not pattern.match(valid[:-1])
    assert not pattern.match(f"{valid}a")
    assert not pattern.match(valid.upper())
    for character in map(chr, range(0x21, 0x7F)):
        candidate = f"{prefix}_{character * length}"
        assert bool(pattern.match(candidate)) == (character in ALPHABET), character


def test_the_alphabet_leaves_out_look_alike_characters() -> None:
    assert len(ALPHABET) == 32
    assert not set("01lo") & set(ALPHABET)


def test_the_ipv4_range_rvs_names_is_mesh_s() -> None:
    assert DEFAULT_IPV4_POOL.subnet_of(MESH_IPV4_RANGE)
    assert str(MESH_IPV4_RANGE) in errors._REASON_HINTS["ipv4_pool"]
    assert str(MESH_IPV4_RANGE) in network._ipv4_pool_option().help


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
    assert client_program.control_url({"control_url": "https://mesh.example:8443"})
    for value in ("https://mesh.example/", "ftp://mesh.example", "https://a b"):
        with pytest.raises(ValueError, match="invalid control server"):
            client_program.control_url({"control_url": value})
