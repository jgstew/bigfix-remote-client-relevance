"""Evaluate client relevance on a remote host over SSH.

The primary remote transport: SSH is built into macOS and Windows 10/11 and
Server 2019+, so real endpoints need no extra agent and no BigFix action
round-trip.

asyncssh is reached through the small :class:`SSHRunner` seam rather than
directly, which keeps every phase below testable without a live host.

Provisioning a pinned version runs as::

    marker check -> prereq check -> push -> extract -> marker write -> run

The prereq check comes before the push deliberately: transferring an artifact
to a host that cannot unpack it wastes the slowest step in the sequence.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import shlex
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Protocol

from bigfix_remote_client_relevance.bootstrap.provision import (
    PREREQ_PROBE_MARKER,
    BootstrapFailure,
    RunResult,
    provision_qna,
)
from bigfix_remote_client_relevance.bootstrap.targets import (
    TargetSpec,
    classify_uname,
    normalize_arch,
    spec_for,
)
from bigfix_remote_client_relevance.exceptions import BigFixRelevanceError
from bigfix_remote_client_relevance.qna_paths import default_candidates
from bigfix_remote_client_relevance.results import (
    ERROR_KIND_BOOTSTRAP,
    ERROR_KIND_QNA,
    ERROR_KIND_TRANSPORT,
    ClientRelevanceResult,
    ResolvedQna,
    parse_qna_output,
)
from bigfix_remote_client_relevance.transports.local import (
    QNA_EVAL_FLAGS,
    classify_qna_outcome,
    is_qna_startup_race,
    normalize_stdin_payload,
    run_qna_with_startup_retry,
    sudo_privilege_problem,
    sudoers_advice,
)

logger = logging.getLogger(__name__)

TRANSPORT_NAME = "ssh"


CLEANUP_TIMEOUT_S = 10.0
"""Most that stopping a hung qna, or closing a connection, may take. It is
never longer than the run's own ``timeout_s``: cleanup must not outlast the
work it cleans up after."""

WINDOWS_STDIN_MAX_BYTES = 4 * 1024
"""Most stdin one qna run on Windows is sent (#101). Win32-OpenSSH (sshd 9.5,
Windows Server 2022) stops draining a child's stdout while its write into
the child's stdin pipe is blocked: past ~8 KiB of stdin (8195 bytes hung,
8190 answered), qna fills stdout answering the first lines, blocks, and
never reads the rest. Linux and macOS sshd keep reading, so this is
Windows-only. Half the measured pipe, which is also the usual default size
of a Windows anonymous pipe, should another build size its own differently."""

_RUN_MARKER = re.compile(r"bfrcr-run-[0-9a-f]{32}")

# The tail of a PowerShell -EncodedCommand that encodes nothing but the
# marker's random hex. The tail starts on a 4-character boundary, so its 60
# base64 characters are 45 whole bytes: the last 22.5 UTF-16LE characters,
# all within the marker's 32 hex digits.
_WINDOWS_TOKEN_CHARS = 60


class SSHConnectionError(BigFixRelevanceError):
    """Connecting to or authenticating with the target failed."""


class _Unresponsive(TimeoutError):
    """The target already stopped answering earlier in this run."""


def powershell_command(source: str) -> str:
    """Wrap PowerShell so it survives whatever login shell the host uses.

    Windows OpenSSH hands commands to the shell named by the ``DefaultShell``
    registry value, which is ``cmd.exe`` unless someone changed it — and every
    Windows command this package builds is PowerShell. Rather than requiring
    that registry edit, invoke ``powershell.exe`` explicitly.

    ``-EncodedCommand`` rather than ``-Command`` because the commands embed
    single quotes and paths with spaces *and* parentheses (``C:/Program Files
    (x86)/...``); ``(`` and ``&`` are cmd metacharacters, so an unencoded
    command fails with ``'C:/Program was unexpected at this time.`` Base64
    leaves cmd nothing to misparse.

    ``$ProgressPreference`` is silenced because PowerShell otherwise writes
    CLIXML progress records to stderr, which the qna outcome classifier reads.

    The encoding inflates by roughly 2.7x against cmd's ~8191 character limit,
    so sources beyond ~3000 characters would truncate. Everything built here is
    short, and the client relevance itself travels on stdin, not the command line.
    """
    payload = f"$ProgressPreference='SilentlyContinue'; {source}"
    encoded = base64.b64encode(payload.encode("utf-16-le")).decode("ascii")
    return f"powershell -NoProfile -NonInteractive -EncodedCommand {encoded}"


class _PowerShellRunner:
    """Runs every command through powershell.exe, leaving the login shell alone.

    Wrapping at the runner rather than at each call site is what makes this
    reach provisioning too: :func:`provision_qna` is handed a runner and calls
    ``run`` itself, so a wrapper applied inside the transport would miss it.
    """

    def __init__(self, inner: SSHRunner) -> None:
        self._inner = inner

    async def run(
        self, command: str, *, input: str | None = None, timeout: float | None = None
    ) -> RunResult:
        logger.debug("windows command: %s", command)
        return await self._inner.run(powershell_command(command), input=input, timeout=timeout)

    async def put_file(self, local: Path, remote: str) -> None:
        # SFTP is shell-independent, so this needs no wrapping.
        await self._inner.put_file(local, remote)

    async def close(self) -> None:
        await self._inner.close()


class SSHRunner(Protocol):
    """The slice of an SSH connection this transport actually uses."""

    async def run(
        self, command: str, *, input: str | None = None, timeout: float | None = None
    ) -> RunResult: ...

    async def put_file(self, local: Path, remote: str) -> None: ...

    async def close(self) -> None: ...


class _AsyncsshRunner:
    """Adapter from asyncssh onto :class:`SSHRunner`."""

    def __init__(self, connection: object) -> None:
        self._connection = connection

    async def run(
        self, command: str, *, input: str | None = None, timeout: float | None = None
    ) -> RunResult:
        # Not connection.run(): its timeout covers only the wait for an exit
        # status, not opening the session (#99 saw a session request never
        # answered), and on expiry asyncssh 2.24.1 raises without closing the
        # channel, leaving it open on a connection that is reused.
        process = None
        try:
            async with asyncio.timeout(timeout):
                process = await self._connection.create_process(  # type: ignore[attr-defined]
                    command, input=input
                )
                result = await process.wait(check=False)
        except BaseException:
            # A timeout or a cancel: close the channel rather than leave it
            # waiting. This does not stop the remote process everywhere
            # (Windows OpenSSH leaves qna.exe running), which is the
            # transport's job, over a fresh connection.
            if process is not None:
                process.close()
            raise
        stdout = result.stdout if isinstance(result.stdout, str) else ""
        stderr = result.stderr if isinstance(result.stderr, str) else ""
        return stdout, stderr, int(result.exit_status or 0)

    async def put_file(self, local: Path, remote: str) -> None:
        async with self._connection.start_sftp_client() as sftp:  # type: ignore[attr-defined]
            await sftp.put(str(local), remote)

    async def close(self) -> None:
        self._connection.close()  # type: ignore[attr-defined]
        await self._connection.wait_closed()  # type: ignore[attr-defined]


def connect_kwargs(
    user: str | None,
    key: str | None,
    port: int,
    *,
    verify_host_key: bool = True,
    host: str | None = None,
) -> dict[str, object]:
    """Build asyncssh.connect options, omitting anything not set.

    Three asyncssh quirks shape this:

    * ``username=None`` is not the same as omitting it — option construction
      raises a bare ``TypeError`` before it ever tries to connect, turning a
      mistyped hostname into an opaque internal error instead of a DNS failure.
    * ``known_hosts=None`` means *accept any host key*, disabling verification
      entirely. It is only passed when the caller explicitly opts out;
      otherwise it is omitted so asyncssh verifies against ``~/.ssh/known_hosts``
      the way the ssh CLI does.
    * asyncssh matches ``host`` against known_hosts case-sensitively, while the
      ssh CLI lowercases it first, so ``Mac-mini.local`` misses an entry stored
      as ``mac-mini.local``. ``host_key_alias`` swaps in the lowercased name for
      that lookup only; DNS and ``~/.ssh/config`` still see ``host`` as given.
      It is only set when lowercasing changes the name, so already-lowercase
      hosts keep any ``HostKeyAlias`` from ``~/.ssh/config``.

    Everything unset is left out so asyncssh applies its own defaults
    (``~/.ssh/config``, the agent, the usual key names).
    """
    kwargs: dict[str, object] = {"port": port}
    if user:
        kwargs["username"] = user
    if key:
        kwargs["client_keys"] = [key]
    if not verify_host_key:
        kwargs["known_hosts"] = None
    elif host and host.lower() != host:
        kwargs["host_key_alias"] = host.lower()
    return kwargs


def ssh_unavailable_reason() -> str | None:
    """Why the ssh transport can't connect from here; ``None`` when it can.

    iOS and Android installs leave asyncssh out: its cryptography dependency
    has no wheels there (see pyproject.toml).
    """
    try:
        import asyncssh  # noqa: F401 - only checking that it imports
    except ImportError:
        return (
            f"the ssh transport needs asyncssh, which isn't installed here ({sys.platform}); "
            "use fastquery or online_evaluator instead"
        )
    return None


async def _connect(
    host: str,
    user: str | None,
    key: str | None,
    port: int,
    *,
    verify_host_key: bool = True,
) -> SSHRunner:
    # An SSHConnectionError, not the ImportError, so it reaches the caller as
    # an ordinary transport result that says what to use instead.
    unavailable = ssh_unavailable_reason()
    if unavailable is not None:
        raise SSHConnectionError(unavailable)
    import asyncssh

    if not verify_host_key:
        logger.warning(
            "host key verification is disabled for %s; the connection is not "
            "protected against interception",
            host,
        )
    try:
        connection = await asyncssh.connect(
            host,
            **connect_kwargs(user, key, port, verify_host_key=verify_host_key, host=host),
        )
    except (OSError, asyncssh.Error) as exc:
        raise SSHConnectionError(f"could not connect to {host}: {exc}") from exc
    return _AsyncsshRunner(connection)


class TransportSSH:
    """Runs qna on a remote host, provisioning a pinned version when asked."""

    def __init__(
        self,
        host: str,
        *,
        user: str | None = None,
        key: str | None = None,
        port: int = 22,
        become: bool = False,
        platform: str | None = None,
        target: str | None = None,
        arch: str | None = None,
        connection_factory: Callable[[], Awaitable[SSHRunner]] | None = None,
        state_dir: Path | None = None,
        recheck_prereqs: bool = False,
        verify_host_key: bool = True,
    ) -> None:
        """
        Args:
            verify_host_key: Check the target against ``~/.ssh/known_hosts``,
                as the ssh CLI does. Turn it off only for throwaway lab
                endpoints whose keys change; doing so removes the connection's
                protection against interception.
        """
        self.host = host
        # Only for advice text (the sudoers rule); None when ssh config or the
        # local username will decide the login, which this class never sees.
        self._user = user
        self._become = become
        # `target` and `platform` both name a bootstrap spec; `target` wins.
        self._target = target or platform
        self._arch = arch
        self._state_dir = state_dir
        self._recheck_prereqs = recheck_prereqs
        self._connection_factory = connection_factory or (
            lambda: _connect(host, user, key, port, verify_host_key=verify_host_key)
        )
        self._runner: SSHRunner | None = None
        self._guarded: _GuardedRunner | None = None
        self._spec: TargetSpec | None = None
        self._connect_lock = asyncio.Lock()
        # What last timed out since qna last answered (its stdin lines), and
        # why the target was given up on for the rest of this run (#98; see
        # _after_hang).
        self._last_timed_out: frozenset[str] | None = None
        self._unresponsive: str | None = None
        # -showtypes support is per remote qna binary; probe at most once.
        self._showtypes_supported: dict[str, bool] = {}

    # -- connection ---------------------------------------------------------

    async def _connection(self, timeout_s: float | None = None) -> SSHRunner:
        """One connection per host, multiplexed across evaluations.

        Every command goes through a :class:`_GuardedRunner`, which bounds it
        by its timeout and cleans up after one that does not answer.
        """
        if self._unresponsive is not None:
            raise _Unresponsive(self._unresponsive)
        if self._runner is None:
            # The lock is taken only to connect, so concurrent first calls
            # share one connection; a connected transport never waits on it.
            async with self._connect_lock:
                if self._runner is None:
                    try:
                        async with asyncio.timeout(timeout_s):
                            self._runner = await self._connection_factory()
                    except TimeoutError:
                        # A host that silently drops packets would otherwise
                        # cost timeout_s for every expression left.
                        self._give_up(f"no connection within {timeout_s}s")
                        raise
        guarded = self._guarded
        if guarded is None or guarded._inner is not self._runner:
            guarded = self._guarded = _GuardedRunner(self, self._runner)
        return guarded

    async def aclose(self) -> None:
        runner, self._runner = self._runner, None
        if runner is not None:
            await self._close_quietly(runner, CLEANUP_TIMEOUT_S)

    async def _close_quietly(self, runner: SSHRunner, timeout_s: float) -> None:
        try:
            async with asyncio.timeout(min(timeout_s, CLEANUP_TIMEOUT_S)):
                await runner.close()
        except Exception as exc:  # noqa: BLE001 - a connection being dropped anyway
            logger.debug("closing the connection to %s: %r", self.host, exc)

    # -- hung commands (#99) -------------------------------------------------

    def _answered(self) -> None:
        # Only a qna answer counts: a probe that answers says nothing about
        # whether the next qna will.
        self._last_timed_out = None

    async def _after_hang(
        self,
        stuck: SSHRunner,
        command: str,
        input: str | None,
        timeout_s: float,
        *,
        cancelled: bool,
    ) -> None:
        """Clean up after a command that did not answer on ``stuck``: drop
        that connection, then stop the command's qna, if it was one, over a
        fresh connection.

        The connection goes because #99's stuck one never answered another
        session request either. Closing the channel does not stop the remote
        qna everywhere (Windows OpenSSH leaves qna.exe running), so it is
        stopped by the marker its command carries. Best effort, under its own
        short timeout; a host that cannot take even that gets nothing more
        this run.

        Neither does one where two different expressions time out in a row
        with no qna answer between (#98): each further expression would cost
        another timeout_s to find that out. "Different" because one slow
        expression heading a chunk times out twice, in its batch and then
        alone, without saying anything about the rest.
        """
        if not cancelled:
            lines = frozenset((input or command).splitlines())
            if self._last_timed_out is not None and not lines <= self._last_timed_out:
                self._give_up(f"two expressions in a row did not answer within {timeout_s}s")
            self._last_timed_out = lines
        if self._runner is stuck:
            self._runner = None
        await self._close_quietly(stuck, timeout_s)
        marker = _marker_in(command)
        if marker is None or self._spec is None:
            return
        kill_timeout = min(timeout_s, CLEANUP_TIMEOUT_S)
        fresh: SSHRunner | None = None
        try:
            async with asyncio.timeout(kill_timeout):
                fresh = await self._connection_factory()
                runner = _PowerShellRunner(fresh) if self._spec.family == "windows" else fresh
                stdout, _stderr, _code = await runner.run(
                    self._kill_command(self._spec, command, marker), timeout=kill_timeout
                )
        except BaseException as exc:
            if fresh is not None:
                await self._close_quietly(fresh, kill_timeout)
            if not isinstance(exc, Exception):
                raise  # a second cancel: cleanup is best effort, the cancel is not
            logger.warning(
                "%s: could not stop a qna that did not answer within %ss; it may "
                "still be running there (%r)",
                self.host,
                timeout_s,
                exc,
            )
            if not cancelled:
                self._give_up(f"did not answer within {kill_timeout}s to stop a hung qna")
            return
        logger.debug("stopped qna on %s: %s", self.host, stdout.split() or "none left")
        if self._runner is None and self._unresponsive is None:
            # The next command reuses the connection that just answered.
            self._runner = fresh
        else:
            await self._close_quietly(fresh, kill_timeout)

    def _give_up(self, reason: str) -> None:
        if self._unresponsive is None:
            reason = f"{reason}; nothing more is sent to it this run"
            logger.warning("%s: %s", self.host, reason)
            self._unresponsive = reason

    def _kill_command(self, spec: TargetSpec, command: str, marker: str) -> str:
        if spec.family == "windows":
            # The marker is inside -EncodedCommand, so the only form of it a
            # process list shows is the tail of that encoding. Stopping that
            # powershell.exe's tree takes the qna.exe under it.
            token = command[-_WINDOWS_TOKEN_CHARS:]
            return (
                "Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
                f"Where-Object {{ $_.CommandLine -like '*{token}*' }} | "
                "ForEach-Object { taskkill /T /F /PID $_.ProcessId 2>&1 | Out-Null; "
                "Write-Output $_.ProcessId }"
            )
        # The marker is in the argv of the shell sshd started for the command
        # (see _eval_command); qna is that shell's child, or sudo's, which
        # passes TERM on. [b] keeps pgrep from matching this command's shell.
        # Under --become the plain pkill comes first: the sudoers rule this
        # package advises allows qna, not necessarily pkill.
        kill = 'pkill -TERM -P "$p"'
        if self._become:
            kill = f"{kill}; sudo -n {kill}"
        return (
            f"for p in $(pgrep -f '[b]{marker[1:]}'); do "
            f'{kill}; echo "$p"; done 2>/dev/null; true'
        )

    # -- public API ---------------------------------------------------------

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
                "host": self.host,
                "transport": TRANSPORT_NAME,
                "client_relevance": client_relevance,
                "qna_version": qna.version if qna else None,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
            base.update(overrides)
            return ClientRelevanceResult(**base)  # type: ignore[arg-type]

        try:
            runner, spec, qna_path = await self._qna_to_run(qna_path, qna, timeout_s)
            if qna_path is None:
                return _result(
                    error=(
                        f"no qna binary found on {self.host}; "
                        "pass qna_path or a qna version to provision one"
                    ),
                    error_kind=ERROR_KIND_BOOTSTRAP,
                )

            stdout, stderr, exit_code, used_types = await self._run_qna(
                runner, spec, qna_path, client_relevance, timeout_s
            )
        except BootstrapFailure as exc:
            return _result(error=str(exc), error_kind=ERROR_KIND_BOOTSTRAP, qna_path=qna_path or "")
        except (SSHConnectionError, OSError, TimeoutError) as exc:
            # A bare TimeoutError (asyncio.timeout's) has no message of its own.
            reason = str(exc) or f"no answer within {timeout_s}s"
            return _result(error=f"{self.host}: {reason}", error_kind=ERROR_KIND_TRANSPORT)
        except Exception as exc:
            logger.exception("unexpected failure evaluating on %s", self.host)
            return _result(error=f"{self.host}: {exc}", error_kind=ERROR_KIND_TRANSPORT)

        parsed = parse_qna_output(stdout)
        error, error_kind = classify_qna_outcome(parsed, exit_code, stderr)

        # Both gates are structural, matching TransportLocal: ERROR_KIND_QNA
        # means a relevance `E:` line -- proof elevation worked -- is never
        # overridden, and `self._become` means qna's own stderr can never be
        # mistaken for sudo's.
        if self._become and error_kind == ERROR_KIND_QNA:
            privilege = sudo_privilege_problem(stderr, qna_path=qna_path, user=self._user)
            if privilege is not None:
                error, error_kind = privilege, ERROR_KIND_BOOTSTRAP

        # A non-root qna on macOS aborts instead of answering (see
        # TransportLocal._macos_root_problem). Local refuses before spawning;
        # here the login's euid is unknown without another round trip, so the
        # crash keeps its kind and its text and only gains the likely fix.
        # ERROR_KIND_QNA excludes an E: line, which proves qna ran fine.
        # Nor does a lost startup race (#65), which is no root problem.
        if (
            not self._become
            and spec.name == "macos"
            and error_kind == ERROR_KIND_QNA
            and not is_qna_startup_race(parsed, stderr)
        ):
            error = (
                f"{error}; qna requires root on macOS and aborts without it, so unless "
                "this login is root, rerun with --become (needs passwordless sudo on "
                f"{self.host}; {sudoers_advice(qna_path, self._user)})"
            )

        return _result(
            answers=parsed.answers,
            answer_types=parsed.answer_types if used_types else [],
            error=error,
            error_kind=error_kind,
            raw_qna_output=stdout,
            qna_path=qna_path,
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
        """Every expression on one qna's stdin over the connection; ``None`` to go singly.

        On Windows, on as many qna runs as keep each stdin within
        :data:`WINDOWS_STDIN_MAX_BYTES`. Anything wrong with a run as a whole
        is ``None``: the single path reports it in its own words and learns
        from it (an old qna without ``-showtypes``, a sudo problem, macOS
        needing root).
        """
        from bigfix_remote_client_relevance.transports import batch

        started = time.monotonic()
        # Windows included: PowerShell's `&` hands a native qna multi-line
        # UTF-8 stdin intact (verified live, Windows Server 2022), and the
        # CRLF it answers in splits like LF. A run that never answers anyway
        # (#99) is bounded and cleaned up after by the runner.
        try:
            runner, spec, qna_path = await self._qna_to_run(None, qna, timeout_s)
            if qna_path is None:
                return None
        except Exception as exc:  # noqa: BLE001 - the single path will report it
            logger.debug("qna batch on %s could not start: %s", self.host, exc)
            return None
        runs = [list(expressions)]
        if spec.family == "windows":
            # Over WINDOWS_STDIN_MAX_BYTES, qna and sshd deadlock (#101).
            # An expression too big alone still goes alone, and is safe: qna
            # reads the whole line before it answers.
            runs = batch.chunk_expressions(
                expressions, max_count=len(expressions), max_bytes=WINDOWS_STDIN_MAX_BYTES
            )
        results: list[ClientRelevanceResult] = []
        for run in runs:
            answered = await self._batch_run(runner, spec, qna_path, run, qna, timeout_s, started)
            if answered is None:
                return None
            results.extend(answered)
            started = time.monotonic()
        return results

    async def _batch_run(
        self,
        runner: SSHRunner,
        spec: TargetSpec,
        qna_path: str,
        expressions: Sequence[str],
        qna: ResolvedQna | None,
        timeout_s: float,
        started: float,
    ) -> list[ClientRelevanceResult] | None:
        """One qna process answering ``expressions``; ``None`` to go singly."""
        from bigfix_remote_client_relevance.transports import batch

        try:
            sentinel = batch.new_sentinel()
            with_types = self._showtypes_supported.get(qna_path, True)
            stdout, _stderr, code = await runner.run(
                self._eval_command(spec, qna_path, with_types=with_types, marker=_new_marker()),
                input=batch.build_batch_payload(expressions, sentinel),
                timeout=timeout_s,
            )
            self._answered()
        except Exception as exc:  # noqa: BLE001 - the single path will report it
            # WARNING for a timeout: from outside, it looks like a hang (#99).
            # Anything else (a host refusing extra sessions) repeats every run.
            timed_out = isinstance(exc, TimeoutError)
            logger.log(
                logging.WARNING if timed_out else logging.DEBUG,
                "%s: a qna batch of %d expression(s) failed (%s); evaluating them one at a time",
                self.host,
                len(expressions),
                f"no answer within {timeout_s}s" if timed_out else repr(exc),
            )
            return None
        if code != 0:
            return None
        return batch.parse_batch_output(
            stdout,
            expressions,
            sentinel,
            host=self.host,
            transport=TRANSPORT_NAME,
            qna_path=qna_path,
            qna_version=qna.version if qna else None,
            exit_code=0,
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )

    async def _qna_to_run(
        self, qna_path: str | None, qna: ResolvedQna | None, timeout_s: float
    ) -> tuple[SSHRunner, TargetSpec, str | None]:
        """The runner, target and qna binary to evaluate with; ``None`` when none is found.

        Raises what connecting and provisioning raise; callers map it.
        """
        runner = await self._connection(timeout_s)
        spec = await self._resolve_spec(runner, timeout_s)

        if spec.family == "windows":
            # The probe above is POSIX on purpose; everything after it is
            # PowerShell, so it goes through powershell.exe explicitly.
            runner = _PowerShellRunner(runner)
            if self._become:
                logger.warning(
                    "--become has no effect on %s: elevation over SSH is a "
                    "Windows-side configuration, not a sudo call",
                    self.host,
                )

        if qna is not None:
            qna_path = await provision_qna(
                runner,
                spec,
                qna,
                host_label=self.host,
                state_dir=self._state_dir,
                recheck_prereqs=self._recheck_prereqs,
                timeout_s=timeout_s,
            )

        if qna_path is None:
            qna_path = await self._discover_qna(runner, spec, timeout_s)
        return runner, spec, qna_path

    # -- platform -----------------------------------------------------------

    async def resolve_platform(self, *, timeout_s: float = 30.0) -> str:
        """The :data:`KNOWN_TARGETS` key for this host.

        An explicit ``target``/``platform`` wins; otherwise the host is
        probed once (the same ``uname``/``os-release`` probe
        :meth:`_resolve_spec` already runs before provisioning) and the
        answer cached on this instance. Exposing it here lets
        ``orchestrate.py`` pick the right qna artifact *before* resolving
        one -- the same probe-before-resolve step it already does for
        :class:`~...transports.container.TransportContainer` -- instead of
        guessing a platform and finding out the truth only once connected.
        """
        runner = await self._connection(timeout_s)
        spec = await self._resolve_spec(runner, timeout_s)
        return spec.name

    async def _classify_platform(self, runner: SSHRunner, timeout_s: float) -> str:
        """Run the ``uname``/``os-release`` probe and classify the result.

        Shared by :meth:`_resolve_spec` (which trusts an explicit target) and
        :meth:`reprobe_platform` (which deliberately does not).
        """
        stdout, _stderr, _code = await runner.run(
            'uname -s; . /etc/os-release 2>/dev/null && echo "$ID $ID_LIKE"',
            timeout=timeout_s,
        )
        target = classify_uname(stdout)
        logger.debug("%s classified as %s", self.host, target)
        return target

    async def _resolve_spec(self, runner: SSHRunner, timeout_s: float) -> TargetSpec:
        if self._spec is not None:
            return self._spec
        if self._target is not None:
            self._spec = spec_for(self._target)
            return self._spec

        self._spec = spec_for(await self._classify_platform(runner, timeout_s))
        return self._spec

    async def reprobe_platform(self, *, timeout_s: float = 30.0) -> str:
        """Classify what this host actually is, ignoring any explicit
        ``target``/``platform``.

        For detecting and correcting a wrong ``platform`` in an inventory
        file: an explicit value is normally trusted outright (see
        :meth:`_resolve_spec`), which is exactly the problem when it's wrong
        -- the artifact resolved from it never matches the real host, and
        nothing else ever re-checks. This bypasses that trust deliberately,
        reusing the live connection rather than opening a second one.
        """
        runner = await self._connection(timeout_s)
        return await self._classify_platform(runner, timeout_s)

    # -- arch -----------------------------------------------------------------

    async def resolve_arch(self, *, timeout_s: float = 30.0) -> str:
        """This host's architecture, normalized (e.g. ``"aarch64"`` -> ``"arm64"``).

        An explicit ``arch`` wins outright, with no round trip. Otherwise the
        host is probed once with a plain ``uname -m`` -- deliberately kept
        separate from :meth:`_classify_platform`'s ``uname``/``os-release``
        probe rather than folded into it, and the answer cached on this
        instance. Exposing it lets ``orchestrate.py``'s probe-before-resolve
        step (see ``_one()``) fill in an unset arch the same way it already
        does for ``platform``.
        """
        if self._arch is not None:
            return self._arch
        runner = await self._connection(timeout_s)
        stdout, _stderr, _code = await runner.run("uname -m", timeout=timeout_s)
        self._arch = normalize_arch(stdout)
        logger.debug("%s arch classified as %s", self.host, self._arch)
        return self._arch

    # -- discovery ----------------------------------------------------------

    async def _discover_qna(
        self, runner: SSHRunner, spec: TargetSpec, timeout_s: float
    ) -> str | None:
        if spec.family == "windows":
            candidates = default_candidates("win32")
            probe = "; ".join(
                f"if (Test-Path '{c}') {{ Write-Output '{c}'; exit 0 }}" for c in candidates
            )
        else:
            platform_key = "darwin" if spec.name == "macos" else "linux"
            candidates = default_candidates(platform_key)
            tests = " ".join(
                f'if [ -x {shlex.quote(c)} ]; then printf "%s\\n" {shlex.quote(c)}; exit 0; fi;'
                for c in candidates
            )
            probe = f"{tests} command -v qna 2>/dev/null || true"

        stdout, stderr, code = await runner.run(probe, timeout=timeout_s)
        found = stdout.strip().splitlines()
        if not found and stderr.strip():
            # Without this a shell-level failure (the wrong interpreter, a
            # missing binary) surfaces only as "no qna binary found".
            logger.debug(
                "qna discovery on %s produced no candidates (exit %d): %s",
                self.host,
                code,
                stderr.strip(),
            )
        return found[0].strip() if found and found[0].strip() else None

    # -- evaluation ---------------------------------------------------------

    async def _run_qna(
        self,
        runner: SSHRunner,
        spec: TargetSpec,
        qna_path: str,
        client_relevance: str,
        timeout_s: float,
    ) -> tuple[str, str, int, bool]:
        payload = normalize_stdin_payload(client_relevance)
        supports_types = self._showtypes_supported.get(qna_path, True)

        def run(with_types: bool) -> Callable[[], Awaitable[tuple[str, str, int]]]:
            # A fresh marker per attempt: each is its own process to stop.
            return lambda: runner.run(
                self._eval_command(spec, qna_path, with_types=with_types, marker=_new_marker()),
                input=payload,
                timeout=timeout_s,
            )

        stdout, stderr, code = await run_qna_with_startup_retry(
            run(supports_types), host_label=self.host
        )
        self._answered()

        # 9.2/9.5-era qna predates -showtypes. Degrade rather than fail, and
        # remember the answer so the retry is paid once per binary.
        if supports_types and code != 0 and "showtypes" in stderr.lower():
            logger.warning(
                "qna at %s does not support -showtypes; falling back to -t "
                "(answer types will be unavailable)",
                qna_path,
            )
            self._showtypes_supported[qna_path] = False
            stdout, stderr, code = await run_qna_with_startup_retry(
                run(False), host_label=self.host
            )
            return stdout, stderr, code, False

        return stdout, stderr, code, supports_types

    def _eval_command(
        self, spec: TargetSpec, qna_path: str, *, with_types: bool, marker: str | None = None
    ) -> str:
        """The qna command line; ``marker`` makes this run findable to stop it.

        On Windows the marker is a trailing comment in the PowerShell source,
        and so the tail of its -EncodedCommand. On POSIX it is a comment after
        ``exit $?``, which keeps it in the argv of the shell sshd starts:
        a lone command would be exec'd in place of that shell, marker and all.
        """
        # API boundary: qna's CLI vocabulary uses "relevance"; internal name
        # stays `client_relevance`.
        flags: Sequence[str] = QNA_EVAL_FLAGS if with_types else ("-t",)
        if spec.family == "windows":
            command = f"& '{qna_path}' {' '.join(flags)}"
            return f"{command} # {marker}" if marker else command
        command = " ".join([shlex.quote(qna_path), *flags])
        if self._become:
            command = f"sudo -n {command}"
        return f"{command}; exit $? # {marker}" if marker else command


def _new_marker() -> str:
    # Unique, not secret: os.urandom is a quarter of uuid4's cost per command.
    return f"bfrcr-run-{os.urandom(16).hex()}"


def _marker_in(command: str) -> str | None:
    """The run marker in ``command``, looking inside a PowerShell wrapper."""
    source = command
    if " -EncodedCommand " in command:
        try:
            source = base64.b64decode(command.rsplit(" ", 1)[1]).decode("utf-16-le")
        except ValueError:
            return None
    found = _RUN_MARKER.search(source)
    return found.group() if found else None


class _GuardedRunner:
    """Bounds every command by its timeout and cleans up after a hang (#99).

    Whatever the runner underneath does with ``timeout`` -- a caller's own
    runner may ignore it -- the transport's guarantee holds here: a command
    comes back within its timeout, and one that does not is cleaned up after
    (see :meth:`TransportSSH._after_hang`).
    """

    def __init__(self, transport: TransportSSH, inner: SSHRunner) -> None:
        self._transport = transport
        self._inner = inner
        # The asyncssh adapter bounds its own commands (and closes their
        # process); a second timer per command would only cost.
        self._bounds_itself = isinstance(inner, _AsyncsshRunner)

    async def run(
        self, command: str, *, input: str | None = None, timeout: float | None = None
    ) -> RunResult:
        transport = self._transport
        if transport._unresponsive is not None:
            raise _Unresponsive(transport._unresponsive)
        try:
            if self._bounds_itself:
                result = await self._inner.run(command, input=input, timeout=timeout)
            else:
                async with asyncio.timeout(timeout):
                    result = await self._inner.run(command, input=input, timeout=timeout)
        except (TimeoutError, asyncio.CancelledError) as exc:
            if timeout is not None:
                await transport._after_hang(
                    self._inner,
                    command,
                    input,
                    timeout,
                    cancelled=isinstance(exc, asyncio.CancelledError),
                )
            raise
        return result

    async def put_file(self, local: Path, remote: str) -> None:
        await self._inner.put_file(local, remote)

    async def close(self) -> None:
        await self._inner.close()


__all__ = [
    "PREREQ_PROBE_MARKER",
    "SSHConnectionError",
    "SSHRunner",
    "TransportSSH",
    "ssh_unavailable_reason",
]
