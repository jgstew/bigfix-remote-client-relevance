"""Evaluate client relevance against a qna binary on this machine.

Ported from ``jgstew/EvaluateRelevance``'s ``evaluate_relevance_raw_stdin()``,
with the encoding pinned to UTF-8, a timeout added, and failures returned as
results rather than raised.
"""

from __future__ import annotations

import asyncio
import getpass
import logging
import os
import random
import re
import shutil
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from bigfix_remote_client_relevance.bootstrap.provision import (
    BootstrapFailure,
    RunResult,
    provision_qna,
)
from bigfix_remote_client_relevance.bootstrap.targets import host_arch, spec_for
from bigfix_remote_client_relevance.qna_paths import find_qna_path
from bigfix_remote_client_relevance.results import (
    ERROR_KIND_BOOTSTRAP,
    ERROR_KIND_QNA,
    ERROR_KIND_RELEVANCE,
    ERROR_KIND_TRANSPORT,
    ClientRelevanceResult,
    ParsedQnaOutput,
    ResolvedQna,
    parse_qna_output,
)
from bigfix_remote_client_relevance.transports.container_libs import (
    incompatible_symbol_versions,
)

logger = logging.getLogger(__name__)

TRANSPORT_NAME = "local"

# -t emits T: timing, -showtypes emits I: result types.
QNA_EVAL_FLAGS: tuple[str, ...] = ("-t", "-showtypes")


def normalize_stdin_payload(client_relevance: str) -> str:
    """Prepare a client-relevance expression for qna's stdin.

    qna's file mode requires a ``Q: `` prefix and its stdin mode rejects one, so
    the prefix is stripped here. A trailing newline terminates the question.

    qna's stdin mode also reads one question per line, while BigFix treats
    newlines in relevance as whitespace, so a multi-line expression is joined
    onto one line: each ``\\r\\n``/``\\r``/``\\n`` outside a string literal
    becomes a space. Inside a string literal a raw newline is part of the
    string's value, so it is percent-escaped (``%0d``/``%0a``), which qna
    decodes back to the same characters. Comments are ``/* ... */`` only, so
    joining cannot comment out the rest of an expression. An unterminated
    string is left for qna to report.
    """
    # API boundary: qna's CLI vocabulary uses "relevance"; internal name stays
    # `client_relevance`.
    text = client_relevance.removeprefix("Q: ").rstrip("\r\n")
    parts: list[str] = []
    in_string = False
    i = 0
    while i < len(text):
        char = text[i]
        if char == '"':
            # No backslash escapes in relevance (a quote is written %22), so
            # the next quote always ends the string.
            in_string = not in_string
            parts.append(char)
        elif char in "\r\n":
            if in_string:
                parts.append("%0d" if char == "\r" else "%0a")
            else:
                if char == "\r" and text.startswith("\n", i + 1):
                    i += 1
                parts.append(" ")
        else:
            parts.append(char)
        i += 1
    return "".join(parts) + "\n"


class LocalRunner:
    """Runs provisioning commands on this machine.

    Satisfies the same :class:`~...bootstrap.provision.CommandRunner` protocol
    the SSH and container transports use, so all three share one provisioning
    sequence. "Delivering" a file here is just a copy.
    """

    async def run(
        self, command: str, *, input: str | None = None, timeout: float | None = None
    ) -> RunResult:
        process = await asyncio.create_subprocess_shell(
            command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        payload = input.encode("utf-8") if input else None
        stdout, stderr = await asyncio.wait_for(process.communicate(payload), timeout=timeout)
        return (
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
            process.returncode or 0,
        )

    async def put_file(self, local: Path, remote: str) -> None:
        await asyncio.to_thread(shutil.copy, local, remote)


class TransportLocal:
    """Runs qna as a subprocess on the controller itself.

    Used for tests and for a fast syntax check before paying for an SSH or
    container round-trip.

    Once ``become`` proves unable to elevate (no passwordless sudo, or no
    ``sudo`` binary at all), that verdict is cached for the life of this
    instance rather than retried on every call -- see ``_sudo_broken``. There
    is no reset method: this instance has no connection or other state worth
    preserving, so after fixing sudo config the way to retry is to construct
    a new ``TransportLocal``. The CLI already does this on every invocation;
    a long-lived embedder (e.g. a future MCP server) wanting a retry should
    do the same.
    """

    def __init__(
        self,
        qna_path: str | None = None,
        *,
        candidates: Sequence[str] | None = None,
        become: bool = False,
        require_root_on_macos: bool = True,
        target: str | None = None,
        arch: str | None = None,
        state_dir: Path | None = None,
        recheck_prereqs: bool = False,
        host: str = TRANSPORT_NAME,
    ) -> None:
        self._qna_path = qna_path
        self._candidates = candidates
        self._become = become
        self._require_root_on_macos = require_root_on_macos
        self._target = target
        self._arch = arch
        self._state_dir = state_dir
        self._recheck_prereqs = recheck_prereqs
        # What this instance reports back as ClientRelevanceResult.host --
        # the inventory table name when it came from one, so write-back (see
        # cli._update_inventory, which matches on host verbatim)
        # and multi-local labelling (render.label) can tell entries apart.
        # Defaults to the bare "local" for a caller with no inventory name,
        # e.g. the CLI's ad hoc --local flag.
        self._host = host
        # Set once a `become` run proves sudo cannot elevate; see class docstring.
        self._sudo_broken: str | None = None

    def _local_target(self) -> str:
        if self._target is not None:
            return self._target
        if sys.platform == "darwin":
            return "macos"
        if sys.platform.startswith("win"):
            return "windows"
        return "ubuntu"

    async def resolve_platform(self, *, timeout_s: float = 30.0) -> str:
        """The :data:`KNOWN_TARGETS` key this instance already uses to
        provision -- ``_local_target()``, exposed the way
        :class:`~...transports.ssh.TransportSSH` and
        :class:`~...transports.container.TransportContainer` expose theirs.

        Unlike an ssh or container probe, this costs no round trip: it's the
        same process, so ``sys.platform`` (or an explicit ``target``) already
        has the answer. Exposing it lets ``orchestrate.py``'s generic
        probe-before-resolve step (see ``_one``) fill in ``result.platform``
        for local the same way it does for the other transports, instead of
        leaving it ``None`` and every ``local`` header indistinguishable from
        every other -- see qna_version fan-out in ``render.label``.
        """
        return self._local_target()

    async def resolve_arch(self, *, timeout_s: float = 30.0) -> str:
        """This machine's architecture -- an explicit ``arch`` wins, otherwise
        :func:`~...bootstrap.targets.host_arch`.

        No round trip, same reasoning as :meth:`resolve_platform`: this *is*
        the controller, so ``platform.machine()`` already has the answer.
        """
        if self._arch is not None:
            return self._arch
        return host_arch()

    async def evaluate_client_relevance(
        self,
        client_relevance: str,
        *,
        qna_path: str | None = None,
        qna: ResolvedQna | None = None,
        timeout_s: float = 30.0,
    ) -> ClientRelevanceResult:
        started = time.monotonic()

        def _result(**overrides: object) -> ClientRelevanceResult:
            base: dict[str, object] = {
                "host": self._host,
                "transport": TRANSPORT_NAME,
                "client_relevance": client_relevance,
                "qna_version": qna.version if qna else None,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
            base.update(overrides)
            return ClientRelevanceResult(**base)  # type: ignore[arg-type]

        resolved_path, problem = await self._qna_to_run(qna_path, qna, timeout_s)
        if resolved_path is None:
            return _result(error=problem, error_kind=ERROR_KIND_BOOTSTRAP)

        argv = self._eval_argv(resolved_path)
        logger.debug("running %s", " ".join(argv))
        payload = normalize_stdin_payload(client_relevance).encode("utf-8")

        async def run_once() -> tuple[str, str, int]:
            """One qna process; the timeout and its kill apply per attempt."""
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    process.communicate(payload), timeout=timeout_s
                )
            except TimeoutError:
                await _terminate(process)
                raise
            return (
                stdout_bytes.decode("utf-8", errors="replace"),
                stderr_bytes.decode("utf-8", errors="replace"),
                process.returncode or 0,
            )

        try:
            stdout, stderr, exit_code = await run_qna_with_startup_retry(
                run_once, host_label=self._host
            )
        except TimeoutError:
            # Before OSError, which TimeoutError subclasses.
            logger.warning("qna timed out after %.1fs; process killed", timeout_s)
            return _result(
                qna_path=resolved_path,
                error=f"qna timed out after {timeout_s}s",
                error_kind=ERROR_KIND_TRANSPORT,
            )
        except OSError as exc:
            # Which binary failed to exec matters: blaming the qna path for a
            # missing sudo would send the user looking in the wrong place.
            detail = (
                f"could not run sudo for become: {exc}"
                if argv[0] == "sudo"
                else f"could not start qna at {resolved_path}: {exc}"
            )
            if argv[0] == "sudo":
                self._sudo_broken = detail
            return _result(
                qna_path=resolved_path,
                error=detail,
                error_kind=ERROR_KIND_BOOTSTRAP,
            )

        parsed = parse_qna_output(stdout)
        error, error_kind = classify_qna_outcome(parsed, exit_code, stderr)

        # Both gates are structural. ERROR_KIND_QNA means a relevance `E:` line
        # -- proof that elevation worked -- can never be overridden, and a clean
        # run is never touched; `self._become` means qna's own stderr can never
        # be mistaken for sudo's.
        if self._become and error_kind == ERROR_KIND_QNA:
            privilege = sudo_privilege_problem(
                stderr, qna_path=resolved_path, user=getpass.getuser()
            )
            if privilege is not None:
                error, error_kind = privilege, ERROR_KIND_BOOTSTRAP
                self._sudo_broken = privilege

        return _result(
            answers=parsed.answers,
            answer_types=parsed.answer_types,
            error=error,
            error_kind=error_kind,
            raw_qna_output=stdout,
            qna_path=resolved_path,
            qna_time=parsed.qna_time,
            exit_code=exit_code,
        )

    async def evaluate_client_relevance_batch(
        self,
        expressions: Sequence[str],
        *,
        qna: ResolvedQna | None = None,
        timeout_s: float = 30.0,
    ) -> list[ClientRelevanceResult] | None:
        """Every expression on one qna's stdin; ``None`` to evaluate them singly.

        Anything wrong with the run as a whole -- no qna, a start failure, a
        nonzero exit, the timeout -- is ``None`` rather than a result: the
        single path reports each of those in its own words (a sudo problem,
        a too-new build) and remembers what it learns.
        """
        # Imported here: batch builds on this module's helpers.
        from bigfix_remote_client_relevance.transports import batch

        started = time.monotonic()
        resolved_path, _problem = await self._qna_to_run(None, qna, timeout_s)
        if resolved_path is None:
            return None

        sentinel = batch.new_sentinel()
        payload = batch.build_batch_payload(expressions, sentinel).encode("utf-8")
        try:
            process = await asyncio.create_subprocess_exec(
                *self._eval_argv(resolved_path),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            logger.debug("could not start a qna batch at %s: %s", resolved_path, exc)
            return None
        try:
            stdout_bytes, _stderr = await asyncio.wait_for(
                process.communicate(payload), timeout=timeout_s
            )
        except TimeoutError:
            await _terminate(process)
            logger.debug("a qna batch of %d timed out after %.1fs", len(expressions), timeout_s)
            return None
        if process.returncode:
            return None

        return batch.parse_batch_output(
            stdout_bytes.decode("utf-8", errors="replace"),
            expressions,
            sentinel,
            host=self._host,
            transport=TRANSPORT_NAME,
            qna_path=resolved_path,
            qna_version=qna.version if qna else None,
            exit_code=0,
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )

    async def _qna_to_run(
        self, qna_path: str | None, qna: ResolvedQna | None, timeout_s: float
    ) -> tuple[str, None] | tuple[None, str]:
        """The qna binary to run, or why there is none (always a bootstrap problem)."""
        root_problem = self._macos_root_problem()
        if root_problem is not None:
            return None, root_problem

        if self._sudo_broken is not None:
            return None, self._sudo_broken

        if qna is not None:
            try:
                qna_path = await provision_qna(
                    LocalRunner(),
                    spec_for(self._local_target()),
                    qna,
                    host_label=self._host,
                    state_dir=self._state_dir,
                    recheck_prereqs=self._recheck_prereqs,
                    timeout_s=max(timeout_s, 300.0),
                )
            except BootstrapFailure as exc:
                return None, str(exc)

        resolved_path = qna_path or self._qna_path or find_qna_path(self._candidates)
        if resolved_path is None:
            return None, "no qna binary found; pass qna_path or install the BES client"
        return resolved_path, None

    def _eval_argv(self, qna_path: str) -> list[str]:
        """Build the qna command line, elevating it when ``become`` is set.

        The mirror of :meth:`~...transports.ssh.TransportSSH._eval_command`, and
        the one place the sudo prefix lives. No quoting is needed: this is an
        argv list for ``create_subprocess_exec``, not a shell string.
        """
        # API boundary: qna's CLI vocabulary uses "relevance"; internal name
        # stays `client_relevance`.
        argv = [qna_path, *QNA_EVAL_FLAGS]
        if not self._become:
            return argv

        if sys.platform.startswith("win"):
            logger.warning(
                "become has no effect on Windows: there is no sudo, and elevation "
                "is a per-process UAC decision rather than a command prefix"
            )
            return argv

        if os.geteuid() == 0:
            # Already root: sudo would be a redundant extra exec, and this
            # sidesteps needing to reason about how sudo's own PAM stack
            # treats a root-owned parent, which varies by platform.
            return argv

        # -n never prompts: sudo either has a cached or NOPASSWD credential or
        # it fails immediately. It reads passwords from /dev/tty, never stdin,
        # so the relevance expression still reaches qna untouched.
        return ["sudo", "-n", *argv]

    def _macos_root_problem(self) -> str | None:
        """Refuse to run qna as a non-root user on macOS.

        Observed against BESAgent 11.x on macOS 15: a non-root qna aborts with
        an uncaught ``FileIOError`` from libc++ before answering anything — even
        ``TRUE`` — so there is no partial-answer mode worth preserving. Failing
        here turns an opaque crash dump into an actionable message. Waivable via
        ``require_root_on_macos=False`` for setups where it does work.
        """
        if self._become:
            # sudo makes qna root whatever this process's euid is, so the
            # pre-flight refusal would be a false negative — and so would the
            # waiver's "running as non-root" warning below. A sudo that cannot
            # actually elevate surfaces after the run, not as a guess before it.
            return None

        if sys.platform != "darwin" or os.geteuid() == 0:
            return None

        if not self._require_root_on_macos:
            logger.warning(
                "running qna as non-root on macOS; it may abort instead of answering "
                "(require_root_on_macos=False was set)"
            )
            return None

        # Worded for the CLI, which is where this surfaces: --become is how a
        # CLI user gets here without it, and the library-only waiver above is
        # documented in this docstring rather than offered to them.
        return (
            "qna requires root on macOS and aborts without it; run with --become "
            "(qna then runs via `sudo -n`, which needs a NOPASSWD sudoers rule for "
            "the qna binary; a refused sudo reports the exact rule), or rerun the "
            "whole command under sudo"
        )


async def _terminate(process: asyncio.subprocess.Process) -> None:
    """Kill a process and reap it so no orphan outlives the timeout.

    Under ``become`` this kills sudo, and the root-owned qna child survives —
    an unprivileged parent cannot signal it. The same hazard already exists
    over SSH; fixing it needs a ``sudo -n kill`` or a pty, which is out of
    proportion to a qna run that has already hit its timeout.
    """
    if process.returncode is not None:
        return
    try:
        process.kill()
    except ProcessLookupError:  # pragma: no cover - raced with natural exit
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=5.0)
    except TimeoutError:  # pragma: no cover - unkillable process
        logger.error("qna process %s did not die after kill", process.pid)


def too_new_message(symbols: Sequence[str], stderr: str) -> str:
    """The error for a qna build that needs a newer runtime than the host has."""
    return (
        f"qna build is too new for this host: it needs {', '.join(symbols)}, which the "
        f"host's libraries do not provide; use an older qna version ({stderr.strip()})"
    )


# macOS qna aborts (SIGABRT) before reading any relevance when another qna
# starts at about the same moment: "libc++abi: terminating due to uncaught
# exception of type MacintoshPlatform::CannotCreateSpecialFolder". Seen on
# 10.0.16 and 11.0.6, over SSH and locally (#65). The exit code is no help --
# -1 over asyncssh, -6 from asyncio, 134 in a shell -- so the exception name
# is the signature.
_QNA_STARTUP_RACE = "CannotCreateSpecialFolder"

QNA_STARTUP_RETRIES = 4
"""How many times a qna start lost to the macOS startup race is retried."""

# Starts 0.2 s apart never aborted in the measurements on #65; the backoff
# doubles from there, with jitter so retrying processes spread out instead of
# colliding again.
_QNA_STARTUP_BACKOFF_S = 0.2


def is_qna_startup_race(parsed: ParsedQnaOutput, stderr: str) -> bool:
    """True when qna died at startup racing another qna, before evaluating anything.

    Any recognizable output (an ``A:`` or an ``E:`` line) means qna got past
    startup, so a relevance error is never mistaken for the race.
    """
    return not parsed.has_recognizable_output and _QNA_STARTUP_RACE in stderr


async def run_qna_with_startup_retry(
    run: Callable[[], Awaitable[tuple[str, str, int]]],
    *,
    host_label: str,
    retries: int = QNA_STARTUP_RETRIES,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[str, str, int]:
    """``run()`` (one qna process: stdout, stderr, exit code), retrying the
    macOS startup race (:func:`is_qna_startup_race`).

    Safe to repeat because the aborted run evaluated nothing. Any other
    outcome -- an answer, a relevance error, another crash -- returns at once,
    and so does the last attempt, race or not. Exceptions (a timeout, say)
    propagate untouched. Each attempt gets the caller's own timeout; the
    aborted ones end at once, so the retries add little beyond the backoff
    (under 5 s in all with the defaults).
    """
    attempt = 0
    while True:
        stdout, stderr, code = await run()
        if attempt >= retries or not is_qna_startup_race(parse_qna_output(stdout), stderr):
            return stdout, stderr, code
        # Jitter, not security: random is fine here.
        delay = _QNA_STARTUP_BACKOFF_S * (2**attempt) * (1 + random.random())  # nosec B311
        attempt += 1
        # DEBUG: under concurrency this can repeat on every run (AGENTS.md).
        logger.debug(
            "qna on %s aborted at startup (another qna started at the same moment); "
            "retrying in %.2fs (%d of %d)",
            host_label,
            delay,
            attempt,
            retries,
        )
        await sleep(delay)


def classify_qna_outcome(
    parsed: ParsedQnaOutput, exit_code: int, stderr: str
) -> tuple[str | None, str | None]:
    """Map a qna run onto ``(error, error_kind)``.

    Shared by every transport so the classification is identical whether qna ran
    locally, over SSH, or in a container.
    """
    if parsed.errors:
        first = parsed.errors[0]
        return dmi_unavailable(first) or first, ERROR_KIND_RELEVANCE

    # Checked before the generic exit-code case: this is not a qna crash but a
    # build that cannot start here, and the orchestrator steps back a release
    # on exactly this bootstrap error.
    too_new = incompatible_symbol_versions(stderr)
    if too_new and (exit_code != 0 or not parsed.has_recognizable_output):
        return too_new_message(too_new, stderr), ERROR_KIND_BOOTSTRAP

    # Only reached once every retry lost the race (run_qna_with_startup_retry).
    if is_qna_startup_race(parsed, stderr):
        return (
            (
                "qna aborted at startup because other qna processes started at the same "
                "moment (macOS CannotCreateSpecialFolder), on every retry; reduce "
                f"concurrency on this host. qna said: {stderr.strip()}"
            ),
            ERROR_KIND_QNA,
        )

    if exit_code != 0:
        detail = stderr.strip() or f"qna exited {exit_code} with no output"
        return detail, ERROR_KIND_QNA

    if not parsed.has_recognizable_output:
        detail = stderr.strip() or "qna produced no A:, E:, I: or T: lines"
        return detail, ERROR_KIND_QNA

    return None, None


# qna builds its dmi.info from three sources in turn -- the sysfs DMI tables,
# then /dev/mem read, then /dev/mem mmap -- and reports all three failures in
# one E: line when none works. The C function names are the stable part of that
# message; the prose around them is not.
_DMI_RE = re.compile(r"dmi inspector error creating dmi\.info")
# Only the sysfs attempt distinguishes the two cases worth telling apart, since
# /dev/mem is absent from every container regardless.
_DMI_SYSFS_ERRNO_RE = re.compile(r"CreateDmiInfoSysF error opening \S+ \((?P<errno>\d+)\)")

_ENOENT = 2
_EACCES = 13


def dmi_unavailable(error: str) -> str | None:
    """Explain a DMI/SMBIOS failure, or ``None`` when the error is not one.

    Left alone, qna's own message is three C function names and two bare errnos,
    which reads as a qna bug rather than as what it is: a property of the
    machine the evaluation landed on. The errno is what separates the two very
    different remedies, so it drives the advice.
    """
    if not _DMI_RE.search(error):
        return None

    match = _DMI_SYSFS_ERRNO_RE.search(error)
    errno = int(match.group("errno")) if match else None

    if errno == _ENOENT:
        remedy = (
            "this host kernel exposes no SMBIOS/DMI tables, so hardware inspectors "
            "cannot answer -- absent, not unreadable, so neither root nor --arch "
            "helps; use an x86_64 Linux host or an ssh target with real firmware"
        )
    elif errno == _EACCES:
        remedy = "the SMBIOS/DMI tables are readable only by root here; rerun with --become"
    else:
        remedy = "qna could not read the SMBIOS/DMI tables, so hardware inspectors cannot answer"

    return f"{remedy} ({error})"


# sudoers splits a command on whitespace and reads these as its own syntax, so
# a literal one in a path needs a backslash.
_SUDOERS_SPECIALS_RE = re.compile(r"([\\\s,:=])")


def sudoers_rule(qna_path: str, user: str | None) -> str:
    """A sudoers line letting ``user`` run ``qna_path`` as root without a password.

    No arguments after the path, so it matches qna run with any flags --
    ``-showtypes`` or the plain ``-t`` fallback alike. ``user`` is ``None``
    when the caller cannot know the login, and becomes a ``<user>``
    placeholder rather than a guess that would paste in wrong.
    """
    escaped = _SUDOERS_SPECIALS_RE.sub(r"\\\1", qna_path)
    return f"{user or '<user>'} ALL=(root) NOPASSWD: {escaped}"


# macOS's /tmp is a symlink to /private/tmp, so a path may arrive as either.
_TMP_DIRS = ("/tmp/", "/private/tmp/")


def sudoers_advice(qna_path: str, user: str | None) -> str:
    """``sudoers rule: ...`` for an error message, cautioning when it targets /tmp.

    The provisioning cache lives under /tmp, owned by whoever provisioned it, and
    any local user can recreate it after a reboot clears /tmp. Whoever can
    replace a binary a NOPASSWD rule names gets root through that rule, so the
    rule is offered as asked but not without saying so.
    """
    advice = f"sudoers rule: {sudoers_rule(qna_path, user)}"
    if qna_path.startswith(_TMP_DIRS):
        advice += (
            "; caution: this path is under /tmp, so anyone who can replace that "
            "file gets root through this rule"
        )
    return advice


def sudo_privilege_problem(
    stderr: str, *, qna_path: str | None = None, user: str | None = None
) -> str | None:
    """Recognize sudo's own refusal so it is not blamed on qna.

    ``sudo -n`` exits 1 without running anything when it has no usable
    credential, when the user is not a sudoer, or when the command is not
    permitted. Left alone those all classify as :data:`ERROR_KIND_QNA`, which
    reads as "the relevance engine failed".

    Detection keys off the ``sudo: `` prefix sudo puts on its own diagnostics
    in every locale — qna never emits one — rather than the English wording of
    any particular message.

    ``qna_path`` turns the generic advice into a rule to paste: a provisioned
    qna sits under a versioned cache directory nobody would guess.
    """
    line = next(
        (stripped for raw in stderr.splitlines() if (stripped := raw.strip()).startswith("sudo:")),
        None,
    )
    if line is None:
        return None
    grant = (
        f"grant passwordless sudo for {qna_path} ({sudoers_advice(qna_path, user)})"
        if qna_path
        else "grant passwordless sudo for the qna binary (a NOPASSWD sudoers rule)"
    )
    return (
        f"sudo could not elevate qna: {line}; {grant}, rerun the whole command under sudo, "
        "or drop --become"
    )


__all__ = [
    "QNA_STARTUP_RETRIES",
    "TransportLocal",
    "classify_qna_outcome",
    "dmi_unavailable",
    "is_qna_startup_race",
    "normalize_stdin_payload",
    "run_qna_with_startup_retry",
    "sudo_privilege_problem",
    "sudoers_advice",
    "sudoers_rule",
]
