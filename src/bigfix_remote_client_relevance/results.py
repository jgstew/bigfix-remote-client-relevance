"""Client-relevance result types and the qna output parser.

qna reports on four line-oriented channels:

===========  ==========================================================
``A:``       an answer
``E:``       an error in the client relevance itself
``I:``       the result type, emitted when ``-showtypes`` is passed
``T:``       time taken, emitted when ``-t`` is passed
===========  ==========================================================

qna percent-escapes ``%`` and the control characters 0x00-0x1F and 0x7F on
its ``A:`` and ``E:`` lines, as lowercase ``%xx``; that is also what keeps a
multi-line answer on one line. :func:`parse_qna_output` decodes them, so
answers and errors hold the value the relevance evaluates to.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

# error_kind values. None means success; these classify every failure mode so
# callers (and the CLI's exit codes) can react without string matching.
ERROR_KIND_RELEVANCE = "relevance"
"""The client relevance was evaluated and qna reported an ``E:`` error."""

ERROR_KIND_QNA = "qna"
"""qna itself failed: nonzero exit, or output with no recognizable channels."""

ERROR_KIND_BOOTSTRAP = "bootstrap"
"""Provisioning failed: no qna binary, push/extract failure, missing prereq."""

ERROR_KIND_TRANSPORT = "transport"
"""Reaching the target failed: connect, auth, or timeout."""

ERROR_KIND_RESOLVE = "resolve"
"""A qna version spec could not be resolved to a full version."""

ERROR_KINDS: tuple[str, ...] = (
    ERROR_KIND_RELEVANCE,
    ERROR_KIND_QNA,
    ERROR_KIND_BOOTSTRAP,
    ERROR_KIND_TRANSPORT,
    ERROR_KIND_RESOLVE,
)
"""Every non-``None`` ``error_kind``, for callers that need to enumerate them."""

# A resolved version is four dot-separated numbers, e.g. 11.0.6.137 — never a
# spec like "11.0".
_FULL_VERSION = re.compile(r"^\d+\.\d+\.\d+\.\d+$")

_LINE_SPLIT = re.compile(r"\r\n|\r|\n")

_ANSWER_PREFIX = "A: "
_ERROR_PREFIX = "E: "
_TYPE_PREFIX = "I: "
_TIME_PREFIX = "T: "
_ECHO_PREFIX = "Q: "

# Either case on the way in: qna prints lowercase, but a caller decoding text
# from elsewhere should not have to care.
_ESCAPE_RE = re.compile(r"%([0-9A-Fa-f]{2})")
# What qna escapes, and nothing more: space, `,`, `;` and `"` pass through.
_NEEDS_ESCAPE_RE = re.compile(r"[%\x00-\x1f\x7f]")


def unescape_qna_text(text: str) -> str:
    """Decode the ``%xx`` escapes qna puts in ``A:`` and ``E:`` text.

    One pass, so ``%2541`` becomes ``%41``, never ``A``. qna always escapes a
    literal ``%``, so this is lossless; a ``%`` not followed by two hex digits
    cannot come from qna and is left as it is.
    """
    return _ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)


def escape_qna_text(text: str) -> str:
    """Escape ``text`` as qna prints it: ``%`` and control characters as ``%xx``.

    The inverse of :func:`unescape_qna_text`, for showing a decoded answer
    with its non-printable characters visible.
    """
    return _NEEDS_ESCAPE_RE.sub(lambda m: f"%{ord(m.group()):02x}", text)


@dataclass(frozen=True)
class ParsedQnaOutput:
    """The four qna channels, separated. Pure data — no I/O, no interpretation."""

    answers: list[str] = field(default_factory=list)
    answer_types: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    qna_time: str | None = None

    @property
    def has_recognizable_output(self) -> bool:
        """True when qna spoke on any known channel.

        Distinguishes a relevance that legitimately answered nothing (valid
        transcript, zero answers) from qna emitting something unparsable.
        """
        return bool(self.answers or self.answer_types or self.errors or self.qna_time)


@dataclass
class ClientRelevanceResult:
    """One evaluation of one client-relevance expression on one target.

    Produced per (target x qna version). This is the shape the CLI's ``--json``
    emits and the future MCP tool returns, so field names are a public contract.
    """

    host: str
    """``"local"``, an SSH host, or ``"container:<image>@<arch>"``."""

    transport: str
    """``"local"`` | ``"ssh"`` | ``"container"`` | ``"fastquery"`` |
    ``"online_evaluator"``."""

    client_relevance: str
    """The expression as given by the caller, before any stdin normalization."""

    answers: list[str] = field(default_factory=list)
    answer_types: list[str] = field(default_factory=list)
    error: str | None = None
    error_kind: str | None = None
    raw_qna_output: str = ""
    """Full qna stdout, kept for debugging and for agents to self-correct on.

    A result field only — the library never relays it to its own stdout.
    """

    qna_path: str = ""
    qna_version: str | None = None
    qna_fallback_from: str | None = None
    """The version originally resolved, when its build was too new for the
    target and ``qna_version`` is an older release stepped back to instead.
    ``None`` when no fallback happened."""

    qna_time: str | None = None
    """qna's own ``T:`` timing, distinct from caller-measured ``elapsed_ms``."""

    elapsed_ms: int = 0
    exit_code: int = 0

    platform: str | None = None
    """The :data:`KNOWN_TARGETS` key this run actually used, when known --
    from an explicit ``Target.platform``, from a fresh probe, or (after a
    bootstrap failure with an explicit platform set) from a corrective
    re-probe that ignored it. ``None`` when no platform concept applies
    (fastquery) or none was ever resolved. This is what the CLI's
    ``--update-inventory`` writes back to ``remote_clients.toml``."""

    arch: str | None = None
    """The architecture this run actually used, when known -- an explicit
    ``Target.arch`` (always the case for a container, since its arch is a
    per-run choice never inferred), a fresh probe on an ssh/local target, or a
    fixed, decorative ``"x86_64"`` label from online_evaluator (which cannot
    choose or verify the remote environment's architecture; not a runtime
    setting). ``None`` for fastquery, or when never resolved. This is what the
    CLI's ``--update-inventory`` writes back to ``remote_clients.toml``,
    alongside ``platform``."""

    use_client_context: bool | None = None
    """``fastquery`` only: the ``UseClientContext`` requested for this target.
    ``True`` asks endpoints to evaluate in the agent's client context (fixlet
    inspectors available), ``False`` explicitly not; ``None`` means none was
    requested, so the element is left out and the server's default,
    qna-like context applies. Set on every result for the target, including
    a failure before anything was submitted. Kept on the result because the
    same client relevance can answer differently in the two contexts.
    Always ``None`` for every other transport."""

    qna_batch_size: int | None = None
    """How many expressions shared the one qna process -- or, for Fast Query,
    the one tuple query (``tuple_batchable``) -- that answered this one, when
    :func:`~..orchestrate.evaluate_many` batched them; ``None`` when it ran
    alone. A batched result's ``elapsed_ms`` is that whole run's
    wall time, so this is what makes it readable; ``qna_time`` stays the
    expression's own."""

    @property
    def ok(self) -> bool:
        return self.error_kind is None


@dataclass(frozen=True)
class ResolvedQna:
    """A fully-resolved qna version plus its cached artifact.

    Produced by the orchestration layer and consumed by transports. Version
    specs (``"11.0"``) are resolved upstream and never reach a transport, which
    keeps every transport offline-testable.
    """

    version: str
    artifact_path: Path | None

    def __post_init__(self) -> None:
        if not _FULL_VERSION.match(self.version):
            raise ValueError(
                f"ResolvedQna needs a full four-part version, got {self.version!r}. "
                "Version specs must be resolved before reaching a transport."
            )


def parse_qna_output(raw: str, *, unescape: bool = True) -> ParsedQnaOutput:
    """Split raw qna output into its channels.

    Prefixes are anchored at the start of a line, so an ``A:`` appearing inside
    an answer is content rather than a new channel. Only the first prefix is
    stripped, preserving any later occurrence in the answer text.

    ``A:`` and ``E:`` text is decoded with :func:`unescape_qna_text` after the
    line split, so a decoded ``%0a`` stays inside its answer; ``unescape=False``
    keeps it as qna printed it. ``I:`` and ``T:`` are never escaped.
    """
    decode = unescape_qna_text if unescape else str
    answers: list[str] = []
    answer_types: list[str] = []
    errors: list[str] = []
    qna_time: str | None = None

    for raw_line in _LINE_SPLIT.split(raw):
        line = raw_line
        # Interactive mode echoes the prompt, so an answer can arrive as
        # "Q: A: <answer>". Strip one echo prefix before matching channels; a
        # plain question echo simply matches nothing afterwards.
        line = line.removeprefix(_ECHO_PREFIX)

        if line.startswith(_ANSWER_PREFIX):
            answers.append(decode(line[len(_ANSWER_PREFIX) :]))
        elif line.startswith(_ERROR_PREFIX):
            errors.append(decode(line[len(_ERROR_PREFIX) :]))
        elif line.startswith(_TYPE_PREFIX):
            answer_types.append(line[len(_TYPE_PREFIX) :])
        elif line.startswith(_TIME_PREFIX) and qna_time is None:
            qna_time = line[len(_TIME_PREFIX) :]

    return ParsedQnaOutput(
        answers=answers,
        answer_types=answer_types,
        errors=errors,
        qna_time=qna_time,
    )


__all__ = [
    "ERROR_KINDS",
    "ERROR_KIND_BOOTSTRAP",
    "ERROR_KIND_QNA",
    "ERROR_KIND_RELEVANCE",
    "ERROR_KIND_RESOLVE",
    "ERROR_KIND_TRANSPORT",
    "ClientRelevanceResult",
    "ParsedQnaOutput",
    "ResolvedQna",
    "escape_qna_text",
    "parse_qna_output",
    "unescape_qna_text",
]
