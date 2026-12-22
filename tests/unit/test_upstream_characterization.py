"""Characterization tests for code due to move to a shared library (#135).

These pin what the code does *today*, including behavior that may later be
judged wrong, so that moving it upstream (jgstew/bigfix-content-common#1) or
switching another project onto it fails a test instead of silently changing
results. A change of behavior belongs in its own, test-first change -- not in
the move. Where projects disagree today (e.g. how ``%xx`` decodes), the tests
here record this repo's side.
"""

from __future__ import annotations

import pytest
from bigfix_remote_session_relevance import ClientQueryRow

from bigfix_remote_client_relevance.bootstrap import release_site, targets
from bigfix_remote_client_relevance.results import escape_qna_text, unescape_qna_text
from bigfix_remote_client_relevance.transports.fastquery import (
    TUPLE_SEPARATOR,
    split_tuple_answer,
    tuple_relevance,
)
from bigfix_remote_client_relevance.transports.local import normalize_stdin_payload


def _row(result: str, *, failure: bool = False, computer_id: int = 1) -> ClientQueryRow:
    return ClientQueryRow(computer_id, f"pc{computer_id}", failure, result)


# --- results.unescape_qna_text / escape_qna_text ---------------------------


@pytest.mark.parametrize(
    ("escaped", "decoded"),
    [
        ("", ""),
        ("plain text", "plain text"),
        ("%25", "%"),
        ("100%25 done", "100% done"),
        ("a%0d%0ab", "a\r\nb"),
        # Either case of hex digit on the way in.
        ("%0A%0a", "\n\n"),
        ("%7F", "\x7f"),
        ("%00", "\x00"),
        # One pass: %2541 is an escaped "%" followed by "41", never "A".
        ("%2541", "%41"),
        # A lone "%" does not consume the escape after it.
        ("%%41", "%A"),
        ("%FF", "\xff"),
        # A "%" without two hex digits after it cannot come from qna; left alone.
        ("%", "%"),
        ("%g1", "%g1"),
        ("%4", "%4"),
        ("50%", "50%"),
        # One code point per escape (latin-1 style), not a UTF-8 decode:
        # %c3%a9 is two characters, not "é". The runner differs (it decodes
        # UTF-8 through urllib.parse.unquote); rcr and rsr decode per byte.
        ("%c3%a9", "\xc3\xa9"),
        ("%e9", "\xe9"),
        # Characters qna never escapes pass through, non-ASCII included.
        ('a, b; "c"', 'a, b; "c"'),
        ("\xe9", "\xe9"),
    ],
)
def test_unescape_qna_text_pins_current_decoding(escaped: str, decoded: str) -> None:
    assert unescape_qna_text(escaped) == decoded


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("", ""),
        ("plain text", "plain text"),
        ("%", "%25"),
        ("\r\n", "%0d%0a"),
        ("\t", "%09"),
        ("\x00", "%00"),
        ("\x1f", "%1f"),
        ("\x7f", "%7f"),
        # Space, ",", ";" and '"' are not escaped -- qna does not escape them.
        (' ,;"', ' ,;"'),
        # Only ASCII control characters: non-ASCII and C1 controls pass through.
        ("\xe9", "\xe9"),
        ("\x80", "\x80"),
        ("\u2028", "\u2028"),
    ],
)
def test_escape_qna_text_pins_current_escaping(raw: str, escaped: str) -> None:
    assert escape_qna_text(raw) == escaped


def test_escape_qna_text_writes_lowercase_hex() -> None:
    assert escape_qna_text("\x1b") == "%1b"


@pytest.mark.parametrize("raw", ["", "50% off\r\n", "\x00\x1f\x7f%", "tab\there", "%2541"])
def test_unescape_inverts_escape(raw: str) -> None:
    assert unescape_qna_text(escape_qna_text(raw)) == raw


# --- transports.local.normalize_stdin_payload ------------------------------


@pytest.mark.parametrize(
    ("relevance", "payload"),
    [
        ("", "\n"),
        ("true", "true\n"),
        # The Q: prefix is stripped once, and only at the very start.
        ("Q: true", "true\n"),
        ("Q: Q: true", "Q: true\n"),
        (" Q: true", " Q: true\n"),
        ("q: true", "q: true\n"),
        ("Q:true", "Q:true\n"),
        ("Q: ", "\n"),
        # Trailing CR/LF are dropped before the single terminating newline.
        ("true\n", "true\n"),
        ("true\r\n\r\n", "true\n"),
        # Only CR/LF: other trailing whitespace is kept.
        ("true \t\n", "true \t\n"),
        # Trailing line breaks go even inside an unterminated string, so they
        # are dropped rather than escaped.
        ('"a\n', '"a\n'),
        # Leading newlines are not stripped: each becomes a space.
        ("\ntrue", " true\n"),
        # Outside a string each line break is one space; CRLF counts once.
        ("a\nb", "a b\n"),
        ("a\r\nb", "a b\n"),
        ("a\rb", "a b\n"),
        ("a\n\rb", "a  b\n"),
        ("a\n\nb", "a  b\n"),
        # Inside a string a line break is escaped per character.
        ('"a\nb"', '"a%0ab"\n'),
        ('"a\r\nb"', '"a%0d%0ab"\n'),
        ('"a\rb"', '"a%0db"\n'),
        # Strings toggle on every quote (no backslash escapes in relevance).
        ('"x" &\n"y\nz"', '"x" & "y%0az"\n'),
        # An unterminated string keeps escaping to the end, for qna to report.
        ('"open\nstill', '"open%0astill\n'),
        # Comments are not parsed: a quote inside one still toggles.
        ('/* " */\nx', '/* " */%0ax\n'),
        # Other control characters are left as they are.
        ("a\tb", "a\tb\n"),
        # A literal "%" in a string is not escaped, although qna decodes
        # %xx in strings (which is what makes the %0a escaping work).
        ('"100%"', '"100%"\n'),
        # Non-ASCII passes through.
        ('"\xe9"\nx', '"\xe9" x\n'),
    ],
)
def test_normalize_stdin_payload_pins_current_behavior(relevance: str, payload: str) -> None:
    assert normalize_stdin_payload(relevance) == payload


# --- transports.fastquery.tuple_relevance / split_tuple_answer --------------


def test_tuple_separator_is_comma_space() -> None:
    assert TUPLE_SEPARATOR == ", "


@pytest.mark.parametrize(
    ("expressions", "relevance"),
    [
        ([], "()"),
        (["a"], "((a))"),
        (["a", "b"], "((a), (b))"),
        (["1, 2", "x or y"], "((1, 2), (x or y))"),
        # Expressions are wrapped verbatim: no trimming or validation here.
        ([" a ", ""], "(( a ), ())"),
    ],
)
def test_tuple_relevance_pins_current_wrapping(expressions: list[str], relevance: str) -> None:
    assert tuple_relevance(expressions) == relevance


@pytest.mark.parametrize(
    ("rows", "count", "expected"),
    [
        ([_row("a, b")], 2, ["a", "b"]),
        ([_row("only")], 1, ["only"]),
        # An empty answer splits into one empty part.
        ([_row("")], 1, [""]),
        ([_row("")], 2, None),
        # Empty parts between separators are kept.
        ([_row("a, , b")], 3, ["a", "", "b"]),
        # Parts keep surrounding spaces beyond the separator.
        ([_row("a,  b")], 2, ["a", " b"]),
        # Wrong number of parts.
        ([_row("a, b, c")], 2, None),
        ([_row("a")], 2, None),
        ([_row("(a, b), c")], 2, None),
        # The right number of parts, but one holds ",", "(" or ")": each
        # marker alone makes the answer untrusted.
        ([_row("a,b, c")], 2, None),
        ([_row("a, (b")], 2, None),
        ([_row("a), b")], 2, None),
        # Anything but exactly one non-failure row is untrusted.
        ([], 1, None),
        ([_row("a", failure=True)], 1, None),
        ([_row("a"), _row("b", computer_id=2)], 1, None),
    ],
)
def test_split_tuple_answer_pins_current_trust_rules(
    rows: list[ClientQueryRow], count: int, expected: list[str] | None
) -> None:
    assert split_tuple_answer(rows, count) == expected


# --- the two arch maps (to become one; pinned apart as they are today) ------


def test_targets_arch_aliases_are_pinned() -> None:
    assert targets._ARCH_ALIASES == {
        "arm64": "arm64",
        "aarch64": "arm64",
        "arm64e": "arm64",
        "x86_64": "x86_64",
        "amd64": "x86_64",
        "x64": "x86_64",
    }


@pytest.mark.parametrize(
    ("machine", "canonical"),
    [
        ("aarch64", "arm64"),
        (" AARCH64\n", "arm64"),
        ("ARM64E", "arm64"),
        ("X64", "x86_64"),
        ("amd64", "x86_64"),
        # Unknown names pass through, trimmed and lowercased, never defaulted.
        (" PPC64LE ", "ppc64le"),
        ("i686", "i686"),
        ("armv7l", "armv7l"),
        ("", ""),
    ],
)
def test_normalize_arch_pins_current_behavior(machine: str, canonical: str) -> None:
    assert targets.normalize_arch(machine) == canonical


def test_release_site_deb_arch_map_is_pinned() -> None:
    assert release_site._ARCH_DEB == {
        "x86_64": "amd64",
        "amd64": "amd64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }


def test_release_site_rpm_arch_map_is_pinned() -> None:
    assert release_site._ARCH_RPM == {
        "x86_64": "x86_64",
        "amd64": "x86_64",
        "arm64": "aarch64",
        "aarch64": "aarch64",
    }


def test_release_site_maps_accept_every_canonical_name_normalize_arch_returns() -> None:
    """Every canonical name normalize_arch returns is a key in both
    release-site maps, which is what makes the current split work; merging
    the maps must keep that. Today they also disagree on keys: targets knows
    ``arm64e`` and ``x64``, which the release-site maps lack (an unknown
    arch there falls back as pinned in test_release_site.py)."""
    canonical = set(targets._ARCH_ALIASES.values())
    assert canonical <= release_site._ARCH_DEB.keys()
    assert canonical <= release_site._ARCH_RPM.keys()
    assert set(targets._ARCH_ALIASES) - release_site._ARCH_DEB.keys() == {"arm64e", "x64"}
