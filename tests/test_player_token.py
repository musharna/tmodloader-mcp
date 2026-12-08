"""One rule, computed twice, in two languages that cannot import each other.

The table is the only thing that would catch them disagreeing. It is duplicated
verbatim in responder/tests/PlayerTokenTests.cs on purpose: a shared fixture
file would be one more thing to vendor, and the point is that both sides agree
about VALUES, not that they read one file.
"""

import pytest

from tmodloader_mcp.triggers import player_token

# Recomputed, not illustrative. `Big Bird` and `BigBird` are the pair that
# proves the hash is load-bearing: slugging alone collapses them into one token
# and lands back in the shared-file bug this whole change exists to remove.
VECTORS = [
    ("n43n", "n43n-003f"),
    ("Big Bird", "big-bird-44a3"),
    ("BigBird", "bigbird-ca4c"),
]


@pytest.mark.parametrize("name,expected", VECTORS)
def test_the_token_for_a_name_is_exactly_this(name, expected):
    assert player_token(name) == expected


def test_two_names_that_slug_alike_still_differ():
    # The positive control for the assertion above it: both produce a token at
    # all, so this cannot pass because the function returned None twice.
    a, b = player_token("Big Bird"), player_token("BigBird")
    assert a and b
    assert a != b


def test_a_name_with_no_alphanumerics_still_produces_a_usable_token():
    # "!!!" slugs to the empty string. Without care that yields a filename
    # fragment starting with `-`, or worse an empty one that collides with
    # every other unusable name.
    token = player_token("!!!")
    assert token
    assert not token.startswith("-")

    import re

    from tmodloader_mcp.triggers import PLAYER_TOKEN_GRAMMAR

    assert re.fullmatch(PLAYER_TOKEN_GRAMMAR, token)


# A name holding an UNPAIRED surrogate. A Python str can carry one, and so can
# the JSON an MCP client sends (`"\\ud800"` decodes to it); UTF-8 cannot, and the
# encode used to raise UnicodeEncodeError out of every tool that took a player
# (issue 126). The mod's Encoding.UTF8 writes each one as U+FFFD, so that is
# what these hash - the same expected tokens are asserted against the real .NET
# encoder in PlayerTokenTests.ALoneSurrogateHashesAsTheReplacementCharacter.
SURROGATE_VECTORS = [
    ("Bob\ud800", "bob-2e27"),
    # The exact input issue 126 crashed on. A lone high and a lone low
    # surrogate both become U+FFFD, so they share a token.
    ("\ud800", "player-9b75"),
    ("\udfff", "player-9b75"),
    # A high and low surrogate held as two code points: .NET sees one valid
    # pair, the emoji, so this must hash as the emoji does and not as two
    # replacement characters.
    ("Bob\ud83d\ude00", "bob-1a4d"),
]


@pytest.mark.parametrize("name,expected", SURROGATE_VECTORS)
def test_a_lone_surrogate_hashes_as_dotnet_encodes_it(name, expected):
    assert player_token(name) == expected


def test_surrogate_handling_leaves_valid_names_alone():
    # Positive control: the replacement step is a no-op on names UTF-8 can
    # already encode, the emoji spelled as one code point included.
    assert player_token("Bob\U0001f600") == "bob-1a4d"
    assert player_token("Bob\ufffd") == "bob-2e27"
    for name, expected in VECTORS:
        assert player_token(name) == expected


@pytest.mark.parametrize("empty", [None, "", "   "])
def test_no_character_yet_has_no_token(empty):
    assert player_token(empty) is None


def test_the_digest_survives_a_host_that_refuses_md5_for_security(monkeypatch):
    # On a FIPS-mode host OpenSSL refuses MD5 unless the caller says it is not
    # for security; `usedforsecurity=False` is the only thing that lets the token
    # be computed there. No FIPS host is available to CI, so this stand-in
    # refuses exactly as `_hashlib` does: any truthy `usedforsecurity`, the
    # default included (Python's own `bool` converter, so None counts as False).
    import hashlib

    real_md5 = hashlib.md5
    calls = []

    def fips_md5(data=b"", *, usedforsecurity=True):
        calls.append(usedforsecurity)
        if usedforsecurity:
            raise ValueError("[digital envelope routines] unsupported")
        return real_md5(data, usedforsecurity=False)

    monkeypatch.setattr(hashlib, "md5", fips_md5)
    # Control on the stand-in itself: it does refuse a security use, so the
    # assertions below cannot pass because it accepts everything.
    with pytest.raises(ValueError, match="unsupported"):
        fips_md5(b"n43n")
    calls.clear()
    # Valid path: the same exact tokens as on an ordinary host, and the one
    # md5 call per name was made with the flag that host accepts.
    assert player_token("n43n") == "n43n-003f"
    assert player_token("Bob\ud800") == "bob-2e27"
    assert calls == [False, False]
