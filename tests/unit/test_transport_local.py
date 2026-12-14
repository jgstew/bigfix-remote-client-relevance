"""Tests for TransportLocal.

These spawn real stub executables rather than mocking subprocess: the bugs
worth catching here (stdin encoding, prefix stripping, timeout kill, exit-code
mapping) only appear when a process is actually run.
"""

from __future__ import annotations

import dataclasses
import getpass
import logging
import os
import shutil
import sys

import pytest

from bigfix_remote_client_relevance.results import (
    ERROR_KIND_BOOTSTRAP,
    ERROR_KIND_QNA,
    ERROR_KIND_RELEVANCE,
    ERROR_KIND_TRANSPORT,
    ParsedQnaOutput,
    ResolvedQna,
)
from bigfix_remote_client_relevance.transports import local as local_module
from bigfix_remote_client_relevance.transports.local import (
    QNA_STARTUP_RETRIES,
    TransportLocal,
    classify_qna_outcome,
    dmi_unavailable,
    is_qna_startup_race,
    normalize_stdin_payload,
    run_qna_with_startup_retry,
    sudo_privilege_problem,
)

pytestmark = pytest.mark.usefixtures("allow_non_root_macos")

# Windows has no sudo at all, and `fake_sudo` is a PATH shim that re-execs
# its argument -- neither has a Windows equivalent worth inventing. The
# Windows side of `become` is covered by
# test_become_is_ignored_on_windows_with_a_warning, which runs everywhere.
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="sudo/become is POSIX-only")


async def test_evaluate_success(fake_qna, qna_output):
    stub = fake_qna(stdout=qna_output("single_answer"))

    result = await TransportLocal().evaluate_client_relevance(
        "name of operating system", qna_path=stub.path
    )

    assert result.transport == "local"
    assert result.host == "local"
    assert result.client_relevance == "name of operating system"
    assert result.answers == ["Mac OS 15.5"]
    assert result.answer_types == ["singular string"]
    assert result.qna_time == "0.163 ms"
    assert result.error is None
    assert result.error_kind is None
    assert result.exit_code == 0
    assert result.qna_path == stub.path
    assert result.elapsed_ms >= 0
    assert result.raw_qna_output == qna_output("single_answer")


async def test_escaped_answers_and_errors_are_decoded_and_raw_output_kept(fake_qna):
    """qna prints `%` and control characters as %xx (#62)."""
    stub = fake_qna(stdout="Q: A: a%25b\nA: x%0ay\nI: string\nT: 5\n")

    result = await TransportLocal().evaluate_client_relevance("x", qna_path=stub.path)

    assert result.answers == ["a%b", "x\ny"]
    assert result.raw_qna_output == "Q: A: a%25b\nA: x%0ay\nI: string\nT: 5\n"

    stub = fake_qna(stdout="Q: E: User-defined error: a%25b%09c\n")
    result = await TransportLocal().evaluate_client_relevance("x", qna_path=stub.path)

    assert result.error == "User-defined error: a%b\tc"


async def test_qna_invoked_with_t_and_showtypes(fake_qna):
    stub = fake_qna(stdout="A: yes\n")

    await TransportLocal().evaluate_client_relevance("true", qna_path=stub.path)

    assert stub.argv == ["-t", "-showtypes"]


async def test_leading_q_prefix_stripped_from_stdin(fake_qna):
    """stdin mode has no `Q:` vocabulary; the prefix must be removed."""
    stub = fake_qna(stdout="A: yes\n")

    await TransportLocal().evaluate_client_relevance(
        "Q: name of operating system", qna_path=stub.path
    )

    assert stub.stdin_text == "name of operating system\n"


async def test_trailing_newline_appended(fake_qna):
    stub = fake_qna(stdout="A: yes\n")

    await TransportLocal().evaluate_client_relevance("version of client", qna_path=stub.path)

    assert stub.stdin_text.endswith("\n")
    assert stub.stdin_text == "version of client\n"


async def test_existing_trailing_newline_not_doubled(fake_qna):
    stub = fake_qna(stdout="A: yes\n")

    await TransportLocal().evaluate_client_relevance("version of client\n", qna_path=stub.path)

    assert stub.stdin_text == "version of client\n"


# --- multi-line relevance is joined onto one qna stdin line (#46) ------------
# qna's stdin mode reads one question per line, but BigFix treats newlines in
# relevance as whitespace, so a multi-line expression must arrive as one line.


@pytest.mark.parametrize(
    ("client_relevance", "expected"),
    [
        ("true\nAND false", "true AND false\n"),
        ("a\r\nb", "a b\n"),
        ("a\rb", "a b\n"),
        ("Q: true\nAND false", "true AND false\n"),
        ("true\n", "true\n"),
        ("true\r\n", "true\n"),
        # Comments are /* ... */ only, so joining cannot comment out the rest.
        ("true /* a\nb */ AND false", "true /* a b */ AND false\n"),
        # A newline inside a string literal is percent-escaped: qna decodes
        # %0a/%0d back to the same characters, so the string's value is kept.
        ('length of "a\nb"', 'length of "a%0ab"\n'),
        ('length of "a\r\nb"', 'length of "a%0d%0ab"\n'),
        ('"x"\n= "a\nb"', '"x" = "a%0ab"\n'),
        # Unterminated string: joined as-is (escaped), qna reports the error.
        ('"abc\ndef', '"abc%0adef\n'),
    ],
)
def test_normalize_stdin_payload_joins_lines(client_relevance, expected):
    assert normalize_stdin_payload(client_relevance) == expected


def test_normalize_stdin_payload_handles_indented_continuations():
    payload = normalize_stdin_payload('exists file "x"\n\n    whose (size of it > 0)\n\n')

    assert payload.count("\n") == 1
    assert payload.endswith("\n")
    assert payload.startswith('exists file "x"')
    assert "whose (size of it > 0)" in payload


def test_normalize_stdin_payload_is_always_exactly_one_line():
    import random

    rng = random.Random(46)
    alphabet = ['"', "\n", "\r", " ", "a", "/", "*", "%", "Q", ":"]
    for _ in range(2000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 20)))
        payload = normalize_stdin_payload(text)
        assert payload.count("\n") == 1, repr(text)
        assert payload.endswith("\n"), repr(text)
        assert "\r" not in payload, repr(text)


async def test_multiline_relevance_reaches_qna_as_one_line(fake_qna):
    stub = fake_qna(stdout="A: False\n")

    await TransportLocal().evaluate_client_relevance("true\nAND false", qna_path=stub.path)

    assert stub.stdin_text == "true AND false\n"


async def test_stdin_is_utf8_encoded(fake_qna):
    stub = fake_qna(stdout="A: ok\n")

    await TransportLocal().evaluate_client_relevance('"Zürich"', qna_path=stub.path)

    assert stub.stdin_bytes == '"Zürich"\n'.encode()


async def test_relevance_error_maps_to_relevance_kind(fake_qna, qna_output):
    stub = fake_qna(stdout=qna_output("relevance_error"))

    result = await TransportLocal().evaluate_client_relevance("namez of it", qna_path=stub.path)

    assert result.error_kind == ERROR_KIND_RELEVANCE
    assert result.error == 'The operator "namez" is not defined.'
    assert result.answers == []


async def test_nonzero_exit_maps_to_qna_kind(fake_qna):
    stub = fake_qna(stdout="", stderr="qna: fatal internal error\n", exit_code=2)

    result = await TransportLocal().evaluate_client_relevance("true", qna_path=stub.path)

    assert result.error_kind == ERROR_KIND_QNA
    assert result.exit_code == 2
    assert "fatal internal error" in (result.error or "")


async def test_unparsable_output_maps_to_qna_kind(fake_qna):
    """Exit 0 but nothing recognizable on any channel is a qna failure."""
    stub = fake_qna(stdout="totally unexpected output\n")

    result = await TransportLocal().evaluate_client_relevance("true", qna_path=stub.path)

    assert result.error_kind == ERROR_KIND_QNA


async def test_empty_but_valid_result_is_success(fake_qna, qna_output):
    """Zero answers with a valid T:/I: transcript is not an error."""
    stub = fake_qna(stdout=qna_output("empty_result"))

    result = await TransportLocal().evaluate_client_relevance("nothing", qna_path=stub.path)

    assert result.error_kind is None
    assert result.answers == []


async def test_timeout_maps_to_transport_and_kills_process(fake_qna):
    stub = fake_qna(stdout="A: too late\n", sleep=5.0)

    result = await TransportLocal().evaluate_client_relevance(
        "true", qna_path=stub.path, timeout_s=0.3
    )

    assert result.error_kind == ERROR_KIND_TRANSPORT
    assert "timed out" in (result.error or "").lower()
    if sys.platform != "win32":
        # Only asserted off Windows: there the stub runs behind a cmd.exe shim,
        # and killing the shim leaves its child sleeping -- an artifact of the
        # stub, not of the transport, which spawns a real qna.exe directly.
        assert not stub.ran_to_completion, "process outlived the timeout"


async def test_missing_binary_maps_to_bootstrap(monkeypatch):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: None)

    result = await TransportLocal(candidates=[]).evaluate_client_relevance("true")

    assert result.error_kind == ERROR_KIND_BOOTSTRAP
    assert "qna" in (result.error or "").lower()


async def test_invalid_utf8_output_is_replaced_not_raised(fake_qna):
    stub = fake_qna(stdout_bytes=b"A: calf\xff\xfe\nI: singular string\nT: 0.1 ms\n")

    result = await TransportLocal().evaluate_client_relevance("true", qna_path=stub.path)

    assert result.error_kind is None
    assert result.answers and result.answers[0].startswith("calf")


async def test_constructor_qna_path_used_as_default(fake_qna):
    stub = fake_qna(stdout="A: yes\nT: 0.1 ms\n")

    result = await TransportLocal(qna_path=stub.path).evaluate_client_relevance("true")

    assert result.qna_path == stub.path
    assert result.answers == ["yes"]


async def test_explicit_qna_path_overrides_constructor(fake_qna):
    default_stub = fake_qna(stdout="A: default\nT: 0.1 ms\n")
    override_stub = fake_qna(stdout="A: override\nT: 0.1 ms\n")

    result = await TransportLocal(qna_path=default_stub.path).evaluate_client_relevance(
        "true", qna_path=override_stub.path
    )

    assert result.answers == ["override"]


async def test_resolved_qna_provisions_into_a_versioned_directory(tmp_path, monkeypatch):
    """A pinned version is extracted locally under its own version directory."""
    from bigfix_remote_client_relevance.bootstrap import provision, targets

    monkeypatch.setattr(provision, "APP_NAME", "bfrcr-test")
    # Keep the extracted tree inside tmp_path rather than the real /tmp.
    spec = targets.spec_for("macos")
    monkeypatch.setitem(
        targets.KNOWN_TARGETS,
        "macos",
        dataclasses.replace(spec, cache_root=str(tmp_path / "bigfix_qna")),
    )

    artifact = tmp_path / "BESAgent-11.0.6.137-BigFix_MacOS11.0.pkg"
    artifact.write_bytes(b"not a real pkg")

    result = await TransportLocal(
        target="macos", state_dir=tmp_path / "state"
    ).evaluate_client_relevance(
        "true", qna=ResolvedQna(version="11.0.6.137", artifact_path=artifact)
    )

    # The stub artifact cannot actually be unpacked, so this must surface as a
    # bootstrap failure naming the extraction step rather than crashing.
    assert result.error_kind == ERROR_KIND_BOOTSTRAP
    assert "extract" in (result.error or "").lower()
    assert result.qna_version == "11.0.6.137"


@pytest.mark.skipif(
    sys.platform == "win32", reason="lays down a Linux target tree and execs it locally"
)
async def test_resolved_qna_reuses_an_already_provisioned_tree(tmp_path, monkeypatch, fake_qna):
    """A version already extracted locally is reused without re-extracting."""
    from bigfix_remote_client_relevance.bootstrap import targets
    from bigfix_remote_client_relevance.bootstrap.targets import MARKER_FILENAME

    root = tmp_path / "bigfix_qna"
    spec = targets.spec_for("ubuntu")
    monkeypatch.setitem(
        targets.KNOWN_TARGETS, "ubuntu", dataclasses.replace(spec, cache_root=str(root))
    )

    # Lay down a complete-looking tree with a working stub qna in it.
    version_dir = root / "11.0.6.137"
    qna_dir = version_dir / "opt" / "BESClient" / "bin"
    qna_dir.mkdir(parents=True)
    stub = fake_qna(stdout="A: Ubuntu\nI: singular string\nT: 0.1 ms\n")
    # The stub reads its canned output from its own directory, so move the
    # whole thing rather than just the executable.
    shutil.copytree(stub.directory, qna_dir, dirs_exist_ok=True)
    (qna_dir / "qna").chmod(0o755)
    (version_dir / MARKER_FILENAME).write_text("11.0.6.137")

    artifact = tmp_path / "BESAgent-11.0.6.137-ubuntu18.amd64.deb"
    artifact.write_bytes(b"unused")

    result = await TransportLocal(target="ubuntu").evaluate_client_relevance(
        "true", qna=ResolvedQna(version="11.0.6.137", artifact_path=artifact)
    )

    assert result.error_kind is None
    assert result.answers == ["Ubuntu"]
    assert result.qna_version == "11.0.6.137"


@pytest.mark.skipif(sys.platform == "win32", reason="geteuid is POSIX-only")
async def test_macos_non_root_fails_fast_with_bootstrap_error(fake_qna, monkeypatch):
    """Refuse before spawning: non-root qna on macOS aborts with a C++ crash.

    Observed against BESAgent 11.x on macOS 15 — even `TRUE` dies with an
    uncaught FileIOError rather than answering or reporting an E: line, so a
    clear pre-flight error beats surfacing that crash dump to the user.
    """
    stub = fake_qna(stdout="A: unreachable\n")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)

    result = await TransportLocal().evaluate_client_relevance("true", qna_path=stub.path)

    assert result.error_kind == ERROR_KIND_BOOTSTRAP
    assert "root" in (result.error or "").lower()
    assert "sudo" in (result.error or "").lower()
    assert not stub.was_invoked, "qna should not be spawned when it cannot work"


@pytest.mark.skipif(sys.platform == "win32", reason="geteuid is POSIX-only")
async def test_macos_root_check_can_be_waived(fake_qna, monkeypatch, caplog):
    """Escape hatch for setups where non-root qna does work."""
    stub = fake_qna(stdout="A: yes\nT: 0.1 ms\n")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)

    with caplog.at_level(logging.WARNING):
        result = await TransportLocal(require_root_on_macos=False).evaluate_client_relevance(
            "true", qna_path=stub.path
        )

    assert result.error_kind is None
    assert result.answers == ["yes"]
    assert any("root" in record.message.lower() for record in caplog.records)


@pytest.mark.skipif(sys.platform == "win32", reason="geteuid is POSIX-only")
async def test_macos_as_root_proceeds_without_warning(fake_qna, monkeypatch, caplog):
    stub = fake_qna(stdout="A: yes\nT: 0.1 ms\n")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)

    with caplog.at_level(logging.WARNING):
        result = await TransportLocal().evaluate_client_relevance("true", qna_path=stub.path)

    assert result.error_kind is None
    assert not [r for r in caplog.records if "root" in r.message.lower()]


@pytest.mark.skipif(sys.platform == "win32", reason="geteuid is POSIX-only")
async def test_root_check_does_not_apply_off_macos(fake_qna, monkeypatch):
    stub = fake_qna(stdout="A: yes\nT: 0.1 ms\n")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)

    result = await TransportLocal().evaluate_client_relevance("true", qna_path=stub.path)

    assert result.error_kind is None


# --- privilege escalation --------------------------------------------------


@posix_only
def test_become_prefixes_the_argv_with_sudo_n(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)

    argv = TransportLocal(become=True)._eval_argv("/opt/qna")

    assert argv == ["sudo", "-n", "/opt/qna", "-t", "-showtypes"]


def test_without_become_the_argv_has_no_sudo():
    assert TransportLocal()._eval_argv("/opt/qna") == ["/opt/qna", "-t", "-showtypes"]


@posix_only
def test_eval_argv_skips_sudo_when_already_root():
    """Already root: sudo would be a redundant extra exec."""
    assert TransportLocal(become=True)._eval_argv("/opt/qna") == ["/opt/qna", "-t", "-showtypes"]


def test_become_is_ignored_on_windows_with_a_warning(monkeypatch, caplog):
    """Windows has no sudo, and its 24H2 shim opens a UAC prompt that would hang."""
    monkeypatch.setattr(sys, "platform", "win32")

    with caplog.at_level(logging.WARNING):
        argv = TransportLocal(become=True)._eval_argv(r"C:\qna.exe")

    assert argv == [r"C:\qna.exe", "-t", "-showtypes"]
    assert any("become" in r.message.lower() for r in caplog.records)


def test_become_applies_on_linux_not_just_macos(monkeypatch):
    """Root-only inspectors are not a macOS peculiarity."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)

    assert TransportLocal(become=True)._eval_argv("/opt/qna")[:2] == ["sudo", "-n"]


async def test_resolve_platform_reports_sys_platform_with_no_round_trip(monkeypatch):
    """Unlike ssh/container, this is the same process -- no probe to run,
    just report what ``_local_target()`` already resolved to."""
    monkeypatch.setattr(sys, "platform", "darwin")

    assert await TransportLocal().resolve_platform() == "macos"


async def test_resolve_platform_honors_an_explicit_target(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")

    assert await TransportLocal(target="windows").resolve_platform() == "windows"


async def test_resolve_arch_reports_host_arch_with_no_round_trip(monkeypatch):
    """Same reasoning as resolve_platform: this is the controller itself."""
    monkeypatch.setattr(
        "bigfix_remote_client_relevance.transports.local.host_arch", lambda: "arm64"
    )

    assert await TransportLocal().resolve_arch() == "arm64"


async def test_resolve_arch_honors_an_explicit_arch(monkeypatch):
    monkeypatch.setattr(
        "bigfix_remote_client_relevance.transports.local.host_arch",
        lambda: (_ for _ in ()).throw(AssertionError("host_arch() must not be called")),
    )

    assert await TransportLocal(arch="x86_64").resolve_arch() == "x86_64"


async def test_result_host_defaults_to_the_bare_transport_name(fake_qna, qna_output):
    """No inventory name given (e.g. the CLI's ad hoc --local flag) -- fall
    back to "local", not some other guess."""
    stub = fake_qna(stdout=qna_output("single_answer"))

    result = await TransportLocal().evaluate_client_relevance("true", qna_path=stub.path)

    assert result.host == "local"


async def test_result_host_echoes_an_inventory_name(fake_qna, qna_output):
    """cli._update_inventory matches write-back by host verbatim
    against the inventory table name -- and a qna_version fan-out needs
    distinct names to tell multiple local entries apart (see render.label).
    Both need the real name echoed back, not a hardcoded "local"."""
    stub = fake_qna(stdout=qna_output("single_answer"))

    result = await TransportLocal(host="this-computer").evaluate_client_relevance(
        "true", qna_path=stub.path
    )

    assert result.host == "this-computer"
    assert result.transport == "local"


@posix_only
async def test_become_runs_qna_through_sudo(fake_qna, fake_sudo, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout="A: yes\nT: 0.1 ms\n")
    sudo = fake_sudo()

    result = await TransportLocal(become=True).evaluate_client_relevance("true", qna_path=stub.path)

    assert sudo.argv == ["-n", stub.path, "-t", "-showtypes"]
    assert stub.argv == ["-t", "-showtypes"]
    assert result.answers == ["yes"]
    assert result.error_kind is None


@posix_only
async def test_become_still_pipes_the_relevance_to_stdin(fake_qna, fake_sudo, monkeypatch):
    """`sudo -n` never reads stdin, so the expression survives the extra exec."""
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout="A: yes\n")
    fake_sudo()

    await TransportLocal(become=True).evaluate_client_relevance("true", qna_path=stub.path)

    assert stub.stdin_text == "true\n"


@posix_only
async def test_become_strips_the_q_prefix_through_sudo(fake_qna, fake_sudo, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout="A: yes\n")
    fake_sudo()

    await TransportLocal(become=True).evaluate_client_relevance(
        "Q: version of client", qna_path=stub.path
    )

    assert stub.stdin_text == "version of client\n"


@pytest.mark.skipif(sys.platform == "win32", reason="geteuid is POSIX-only")
async def test_become_skips_the_macos_root_refusal(fake_qna, fake_sudo, monkeypatch):
    """sudo makes qna root, so this process's euid is not what the check thinks."""
    stub = fake_qna(stdout="A: yes\n")
    fake_sudo()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)

    result = await TransportLocal(become=True).evaluate_client_relevance("true", qna_path=stub.path)

    assert result.error_kind is None
    assert stub.was_invoked


@pytest.mark.skipif(sys.platform == "win32", reason="geteuid is POSIX-only")
async def test_become_suppresses_the_non_root_warning(fake_qna, fake_sudo, monkeypatch, caplog):
    """The waiver's warning is about running unelevated; become is the opposite."""
    stub = fake_qna(stdout="A: yes\n")
    fake_sudo()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)

    with caplog.at_level(logging.WARNING):
        result = await TransportLocal(
            become=True, require_root_on_macos=False
        ).evaluate_client_relevance("true", qna_path=stub.path)

    assert result.error_kind is None
    assert not [r for r in caplog.records if "root" in r.message.lower()]


@pytest.mark.skipif(sys.platform == "win32", reason="geteuid is POSIX-only")
async def test_become_skips_sudo_entirely_when_already_root(fake_qna, fake_sudo, monkeypatch):
    """No point wrapping an already-root process in sudo."""
    stub = fake_qna(stdout="A: yes\n")
    sudo = fake_sudo()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)

    await TransportLocal(become=True).evaluate_client_relevance("true", qna_path=stub.path)

    assert not sudo.was_invoked
    assert stub.was_invoked


@pytest.mark.skipif(sys.platform == "win32", reason="geteuid is POSIX-only")
async def test_macos_root_refusal_survives_without_become(fake_qna, monkeypatch):
    """Regression guard: the become early-return must not swallow the default path."""
    stub = fake_qna(stdout="A: unreachable\n")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)

    result = await TransportLocal(become=False).evaluate_client_relevance(
        "true", qna_path=stub.path
    )

    assert result.error_kind == ERROR_KIND_BOOTSTRAP
    assert not stub.was_invoked


@pytest.mark.skipif(sys.platform == "win32", reason="geteuid is POSIX-only")
async def test_macos_root_refusal_points_at_become_and_passwordless_sudo(fake_qna, monkeypatch):
    """The refusal reaches CLI users, so it names CLI-actionable fixes: the
    library-only `require_root_on_macos` waiver is no use to them."""
    stub = fake_qna(stdout="A: unreachable\n")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)

    result = await TransportLocal(become=False).evaluate_client_relevance(
        "true", qna_path=stub.path
    )

    error = result.error or ""
    assert "--become" in error
    assert "NOPASSWD" in error
    assert "require_root_on_macos" not in error


@posix_only
async def test_sudo_password_refusal_is_a_bootstrap_error(fake_qna, fake_sudo, monkeypatch):
    """A privilege problem is not the relevance engine failing."""
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout="A: unreachable\n")
    fake_sudo(deny="sudo: a password is required\n")

    result = await TransportLocal(become=True).evaluate_client_relevance("true", qna_path=stub.path)

    assert result.error_kind == ERROR_KIND_BOOTSTRAP
    assert "sudo" in (result.error or "").lower()
    assert "nopasswd" in (result.error or "").lower()
    assert not stub.was_invoked


@posix_only
async def test_sudo_refusal_names_the_qna_path_in_a_ready_sudoers_rule(
    fake_qna, fake_sudo, monkeypatch
):
    """The provisioned qna lives under a versioned cache directory the user
    cannot guess, so the hint carries the exact path and a line to paste."""
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout="A: unreachable\n")
    fake_sudo(deny="sudo: a password is required\n")

    result = await TransportLocal(become=True).evaluate_client_relevance("true", qna_path=stub.path)

    assert f"{getpass.getuser()} ALL=(root) NOPASSWD: {stub.path}" in (result.error or "")


@posix_only
async def test_sudo_refusal_keeps_the_original_sudo_line(fake_qna, fake_sudo, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout="")
    fake_sudo(deny="sudo: someone is not in the sudoers file.\n")

    result = await TransportLocal(become=True).evaluate_client_relevance("true", qna_path=stub.path)

    assert "not in the sudoers file" in (result.error or "")


@posix_only
async def test_qna_failure_under_become_is_still_a_qna_error(fake_qna, fake_sudo, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout="", stderr="qna: bad expression\n", exit_code=3)
    fake_sudo()

    result = await TransportLocal(become=True).evaluate_client_relevance("true", qna_path=stub.path)

    assert result.error_kind == ERROR_KIND_QNA


@posix_only
async def test_relevance_error_under_become_stays_a_relevance_error(
    fake_qna, fake_sudo, qna_output, monkeypatch
):
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout=qna_output("relevance_error"))
    fake_sudo()

    result = await TransportLocal(become=True).evaluate_client_relevance(
        "namez of it", qna_path=stub.path
    )

    assert result.error_kind == ERROR_KIND_RELEVANCE


@posix_only
async def test_missing_sudo_binary_is_a_bootstrap_error(fake_qna, monkeypatch, tmp_path):
    """Blaming the qna path for a failed `sudo` exec sends the user the wrong way."""
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout="A: yes\n")
    empty = tmp_path / "empty_path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))

    result = await TransportLocal(become=True).evaluate_client_relevance("true", qna_path=stub.path)

    assert result.error_kind == ERROR_KIND_BOOTSTRAP
    assert "sudo" in (result.error or "").lower()
    assert stub.path not in (result.error or "")


# --- caching a known-broken elevation ---------------------------------------


@posix_only
async def test_sudo_broken_state_is_cached_after_first_failure(fake_qna, fake_sudo, monkeypatch):
    """A second call must not spawn and fail sudo all over again."""
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout="A: unreachable\n")
    sudo = fake_sudo(deny="sudo: a password is required\n")
    transport = TransportLocal(become=True)

    first = await transport.evaluate_client_relevance("true", qna_path=stub.path)
    second = await transport.evaluate_client_relevance("true", qna_path=stub.path)

    assert sudo.call_count == 1, "the second call should use the cached verdict"
    assert first.error_kind == ERROR_KIND_BOOTSTRAP
    assert second.error_kind == ERROR_KIND_BOOTSTRAP
    assert first.error == second.error
    assert not stub.was_invoked


@posix_only
async def test_missing_sudo_binary_is_cached_too(fake_qna, monkeypatch, tmp_path):
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout="A: yes\n")
    empty = tmp_path / "empty_path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    transport = TransportLocal(become=True)

    first = await transport.evaluate_client_relevance("true", qna_path=stub.path)
    second = await transport.evaluate_client_relevance("true", qna_path=stub.path)

    assert first.error_kind == ERROR_KIND_BOOTSTRAP
    assert second.error_kind == ERROR_KIND_BOOTSTRAP
    assert first.error == second.error


@posix_only
async def test_broken_elevation_cache_is_per_instance(fake_qna, fake_sudo, monkeypatch):
    """A fresh instance must retry rather than inherit another instance's verdict."""
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout="A: yes\n")
    sudo = fake_sudo(deny="sudo: a password is required\n")

    broken = await TransportLocal(become=True).evaluate_client_relevance("true", qna_path=stub.path)
    assert broken.error_kind == ERROR_KIND_BOOTSTRAP
    assert sudo.call_count == 1

    fresh = await TransportLocal(become=True).evaluate_client_relevance("true", qna_path=stub.path)

    assert fresh.error_kind == ERROR_KIND_BOOTSTRAP
    assert sudo.call_count == 2, "a new instance must attempt sudo again, not reuse the cache"


async def test_sudo_stderr_is_ignored_without_become(fake_qna):
    """Only a become run may be reclassified; qna stderr must never trigger it."""
    stub = fake_qna(stdout="", stderr="sudo: a password is required\n", exit_code=1)

    result = await TransportLocal().evaluate_client_relevance("true", qna_path=stub.path)

    assert result.error_kind == ERROR_KIND_QNA


def test_sudo_privilege_problem_detects_a_sudo_line():
    problem = sudo_privilege_problem("sudo: a password is required\n")

    assert problem is not None
    assert "a password is required" in problem


def test_sudo_privilege_problem_escapes_sudoers_specials_in_the_path():
    """sudoers splits a command on whitespace and treats `,:=` as syntax."""
    problem = sudo_privilege_problem(
        "sudo: a password is required\n", qna_path="/opt/My Q/a,b:c=d/qna", user="alice"
    )

    assert problem is not None
    assert r"alice ALL=(root) NOPASSWD: /opt/My\ Q/a\,b\:c\=d/qna" in problem


@pytest.mark.parametrize(
    "qna_path",
    [
        "/tmp/bigfix_qna/11.0.7.61/BESAgent.app/Contents/MacOS/QnA",
        # macOS's /tmp is a symlink to /private/tmp; same directory, same risk.
        "/private/tmp/bigfix_qna/11.0.7.61/BESAgent.app/Contents/MacOS/QnA",
    ],
)
def test_sudo_privilege_problem_warns_when_the_rule_targets_tmp(qna_path):
    """A NOPASSWD rule on a binary anyone can replace is a root shell."""
    problem = sudo_privilege_problem(
        "sudo: a password is required\n", qna_path=qna_path, user="alice"
    )

    assert problem is not None
    assert "under /tmp" in problem
    assert "root" in problem.split("under /tmp", 1)[1]


def test_sudo_privilege_problem_does_not_warn_for_an_installed_client():
    problem = sudo_privilege_problem(
        "sudo: a password is required\n",
        qna_path="/Library/BESAgent/BESAgent.app/Contents/MacOS/QnA",
        user="alice",
    )

    assert problem is not None
    assert "/tmp" not in problem


def test_tmp_lookalike_paths_get_no_warning():
    """Only the directory itself, not every path that starts with the letters."""
    problem = sudo_privilege_problem(
        "sudo: a password is required\n", qna_path="/tmpfoo/qna", user="alice"
    )

    assert problem is not None
    assert "under /tmp" not in problem


def test_sudo_privilege_problem_without_a_path_stays_generic():
    problem = sudo_privilege_problem("sudo: a password is required\n")

    assert problem is not None
    assert "NOPASSWD" in problem
    assert "ALL=(root)" not in problem


def test_sudo_privilege_problem_ignores_plain_qna_stderr():
    assert sudo_privilege_problem("qna: could not open file\n") is None


# Verbatim from a `number of processors` run against ubi9 on an Apple Silicon
# host, where the container VM boots from a device tree and exposes no SMBIOS.
DMI_ENOENT_ERROR = (
    "dmi inspector error creating dmi.info "
    "([CreateDmiInfoSysF error opening /sys/firmware/dmi/tables/smbios_entry_point (2)]"
    "[CreateDmiInfoDevMem cannot open /dev/mem (2)]"
    "[CreateDmiInfoMMap cannot open /dev/mem (2)])"
)

DMI_EACCES_ERROR = DMI_ENOENT_ERROR.replace("smbios_entry_point (2)", "smbios_entry_point (13)")


def test_dmi_unavailable_explains_absent_tables():
    """errno 2 means the files are missing, so elevation is the wrong advice."""
    explained = dmi_unavailable(DMI_ENOENT_ERROR)

    assert explained is not None
    assert "no SMBIOS/DMI tables" in explained
    assert "neither root nor --arch" in explained
    # qna's own detail survives, for anyone diagnosing further.
    assert "CreateDmiInfoSysF" in explained


def test_dmi_unavailable_points_at_elevation_when_denied():
    """errno 13 is the opposite case: the tables exist and root can read them."""
    explained = dmi_unavailable(DMI_EACCES_ERROR)

    assert explained is not None
    assert "--become" in explained
    assert "neither root nor --arch" not in explained


def test_dmi_unavailable_ignores_unrelated_errors():
    assert dmi_unavailable("The operator 'dmi' is not defined.") is None


def test_classify_enriches_a_dmi_error_without_changing_its_kind():
    error, kind = classify_qna_outcome(
        ParsedQnaOutput(errors=[DMI_ENOENT_ERROR]), exit_code=0, stderr=""
    )

    assert kind == ERROR_KIND_RELEVANCE
    assert error is not None
    assert "no SMBIOS/DMI tables" in error


def test_classify_passes_an_ordinary_relevance_error_through_untouched():
    detail = "This expression could not be parsed."

    error, kind = classify_qna_outcome(ParsedQnaOutput(errors=[detail]), exit_code=0, stderr="")

    assert (error, kind) == (detail, ERROR_KIND_RELEVANCE)


def test_classify_reports_a_too_new_binary_as_a_bootstrap_problem():
    """No relevance or qna bug: the build needs a newer runtime than the host has."""
    stderr = "qna: /lib64/libc.so.6: version `GLIBC_2.34' not found (required by qna)"

    error, kind = classify_qna_outcome(ParsedQnaOutput(), exit_code=1, stderr=stderr)

    assert kind == ERROR_KIND_BOOTSTRAP
    assert error is not None
    assert "too new" in error
    assert "GLIBC_2.34" in error


# --- batches: many expressions, one qna process ------------------------------

BATCH_SENTINEL = "bfrcr-batch-test"
BATCH_MIXED = [
    "version of client",
    "(1;2)",
    "(1;2) whose (it > 5)",
    'size of file "/nonexistent"',
    "this",
    '"line1%0aQ: A: fake"',
]


@pytest.fixture
def fixed_sentinel(monkeypatch):
    from bigfix_remote_client_relevance.transports import batch

    monkeypatch.setattr(batch, "new_sentinel", lambda: BATCH_SENTINEL)


async def test_a_batch_is_one_qna_process(fake_qna, qna_output, fixed_sentinel):
    stub = fake_qna(stdout=qna_output("batch_mixed"))

    results = await TransportLocal(qna_path=stub.path).evaluate_client_relevance_batch(BATCH_MIXED)

    assert results is not None
    assert stub.stdin_text == "".join(f'{e}\n"{BATCH_SENTINEL}"\n' for e in BATCH_MIXED)
    assert stub.argv == ["-t", "-showtypes"]
    assert [r.client_relevance for r in results] == BATCH_MIXED
    assert results[0].answers == ["11.0.7.61"]
    assert results[4].error_kind == ERROR_KIND_RELEVANCE
    assert {(r.transport, r.qna_path, r.qna_batch_size) for r in results} == {
        ("local", stub.path, len(BATCH_MIXED))
    }


async def test_a_batch_that_exits_nonzero_is_refused(fake_qna, qna_output, fixed_sentinel):
    stub = fake_qna(stdout=qna_output("batch_mixed"), stderr="boom", exit_code=1)

    assert (
        await TransportLocal(qna_path=stub.path).evaluate_client_relevance_batch(BATCH_MIXED)
        is None
    )


async def test_a_batch_that_does_not_line_up_is_refused(fake_qna, qna_output, fixed_sentinel):
    stub = fake_qna(stdout=qna_output("batch_mixed"))

    transport = TransportLocal(qna_path=stub.path)

    assert await transport.evaluate_client_relevance_batch([*BATCH_MIXED, "one more"]) is None


async def test_a_batch_that_times_out_is_refused_and_killed(fake_qna, qna_output, fixed_sentinel):
    stub = fake_qna(stdout=qna_output("batch_mixed"), sleep=5.0)

    results = await TransportLocal(qna_path=stub.path).evaluate_client_relevance_batch(
        BATCH_MIXED, timeout_s=0.3
    )

    assert results is None
    if sys.platform != "win32":  # see test_timeout_maps_to_transport_and_kills_process
        assert not stub.ran_to_completion, "process outlived the timeout"


async def test_a_batch_with_no_qna_is_refused_without_running_anything(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    transport = TransportLocal(candidates=["/nonexistent/qna"])

    assert await transport.evaluate_client_relevance_batch(["true", "false"]) is None


async def test_a_batch_on_macos_without_root_is_refused(fake_qna, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout="A: yes\n")

    results = await TransportLocal(qna_path=stub.path).evaluate_client_relevance_batch(["a", "b"])

    assert results is None
    assert not stub.was_invoked


@posix_only
async def test_a_batch_runs_through_sudo_with_become(
    fake_qna, fake_sudo, qna_output, fixed_sentinel, monkeypatch
):
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    stub = fake_qna(stdout=qna_output("batch_mixed"))
    sudo = fake_sudo()

    results = await TransportLocal(become=True, qna_path=stub.path).evaluate_client_relevance_batch(
        BATCH_MIXED
    )

    assert results is not None
    assert sudo.argv == ["-n", stub.path, "-t", "-showtypes"]


# --- the macOS qna startup race (#65) ---------------------------------------
# macOS qna aborts before reading any relevance when another qna starts at the
# same moment. Nothing was evaluated, so it is retried; anything else is not.

STARTUP_RACE_STDERR = (
    "libc++abi: terminating due to uncaught exception of type "
    "MacintoshPlatform::CannotCreateSpecialFolder: File error "
    '"N17MacintoshPlatform25CannotCreateSpecialFolderE"\n'
)


@pytest.fixture
def no_startup_backoff(monkeypatch):
    monkeypatch.setattr(local_module, "_QNA_STARTUP_BACKOFF_S", 0.0)


def test_startup_race_is_recognized():
    assert is_qna_startup_race(ParsedQnaOutput(), STARTUP_RACE_STDERR)


@pytest.mark.parametrize(
    ("parsed", "stderr"),
    [
        # qna answered, so it got past startup: whatever stderr says.
        (ParsedQnaOutput(answers=["x"]), STARTUP_RACE_STDERR),
        (ParsedQnaOutput(errors=["bad"]), STARTUP_RACE_STDERR),
        # A different abort: the non-root crash, or any other.
        (
            ParsedQnaOutput(),
            "libc++abi: terminating due to uncaught exception of type FileIOError\n",
        ),
        (ParsedQnaOutput(), ""),
    ],
)
def test_other_failures_are_not_the_startup_race(parsed, stderr):
    assert not is_qna_startup_race(parsed, stderr)


def _scripted(*outcomes: tuple[str, str, int]):
    calls: list[int] = []

    async def run() -> tuple[str, str, int]:
        calls.append(1)
        return outcomes[min(len(calls), len(outcomes)) - 1]

    return run, calls


RACE = ("", STARTUP_RACE_STDERR, -1)
ANSWER = ("A: yes\nT: 1\n", "", 0)


async def test_startup_race_is_retried_until_qna_answers():
    run, calls = _scripted(RACE, RACE, ANSWER)
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)

    outcome = await run_qna_with_startup_retry(run, host_label="h", sleep=sleep)

    assert outcome == ANSWER
    assert len(calls) == 3
    assert len(delays) == 2
    # Backoff grows, with jitter that never drops a delay below its base.
    assert 0.2 <= delays[0] <= 0.4
    assert 0.4 <= delays[1] <= 0.8


async def test_startup_race_retries_are_bounded():
    run, calls = _scripted(RACE)

    async def sleep(delay: float) -> None:
        pass

    outcome = await run_qna_with_startup_retry(run, host_label="h", sleep=sleep)

    assert outcome == RACE
    assert len(calls) == QNA_STARTUP_RETRIES + 1


@pytest.mark.parametrize(
    "outcome",
    [
        ('E: The operator "namez" is not defined.\n', "", 0),
        ("", "qna: fatal internal error\n", 2),
        ("", "libc++abi: terminating due to uncaught exception of type FileIOError\n", 134),
        ANSWER,
    ],
)
async def test_nothing_else_is_retried(outcome):
    run, calls = _scripted(outcome)

    async def sleep(delay: float) -> None:
        raise AssertionError("must not back off")

    assert await run_qna_with_startup_retry(run, host_label="h", sleep=sleep) == outcome
    assert len(calls) == 1


def test_an_unrecovered_startup_race_says_what_happened():
    error, kind = classify_qna_outcome(ParsedQnaOutput(), -6, STARTUP_RACE_STDERR)

    assert kind == ERROR_KIND_QNA
    assert error is not None
    assert "other qna processes started at the same moment" in error
    assert "CannotCreateSpecialFolder" in error, "qna's own words must survive"


@pytest.mark.usefixtures("no_startup_backoff")
async def test_local_retries_the_startup_race(fake_qna):
    stub = fake_qna(stdout="A: yes\nT: 1\n", abort_first=2, abort_stderr=STARTUP_RACE_STDERR)

    result = await TransportLocal().evaluate_client_relevance("true", qna_path=stub.path)

    assert result.ok, result.error
    assert result.answers == ["yes"]
    assert stub.invocations == 3
    assert stub.stdin_text == "true\n"


@pytest.mark.usefixtures("no_startup_backoff")
async def test_local_reports_a_startup_race_that_never_clears(fake_qna):
    stub = fake_qna(
        stdout="A: yes\n", abort_first=QNA_STARTUP_RETRIES + 1, abort_stderr=STARTUP_RACE_STDERR
    )

    result = await TransportLocal().evaluate_client_relevance("true", qna_path=stub.path)

    assert result.error_kind == ERROR_KIND_QNA
    assert "other qna processes started at the same moment" in (result.error or "")
    assert stub.invocations == QNA_STARTUP_RETRIES + 1
