"""Tests for the command line interface.

The CLI is the one sanctioned stdout writer, so these pin the stdout/stderr
split as hard as they pin behavior: the payload goes to stdout and nothing
else does, which is what makes a stdio MCP server possible later.

The orchestrator is stubbed throughout; no transport is ever constructed here.
"""

from __future__ import annotations

import json
import logging

import pytest
from typer.testing import CliRunner

from bigfix_remote_client_relevance import cli as cli_module
from bigfix_remote_client_relevance.cli import USAGE_EXIT_CODE
from bigfix_remote_client_relevance.orchestrate import EXIT_QNA
from bigfix_remote_client_relevance.results import (
    ERROR_KIND_RELEVANCE,
    ERROR_KIND_RESOLVE,
    ERROR_KIND_TRANSPORT,
    ClientRelevanceResult,
)
from bigfix_remote_client_relevance.serialize import RESULT_JSON_SCHEMA

runner = CliRunner()


@pytest.fixture
def captured(monkeypatch):
    """Replace the orchestrator, recording what the CLI asked it to do."""
    record: dict = {}

    async def fake_evaluate(client_relevance, targets, **kwargs):
        record["client_relevance"] = client_relevance
        record["targets"] = list(targets)
        record.update(kwargs)
        return record.get(
            "results",
            [
                ClientRelevanceResult(
                    host="h",
                    transport="fake",
                    client_relevance=client_relevance,
                    answers=["Mac OS 15.5"],
                    answer_types=["string"],
                )
            ],
        )

    _patch_orchestrator(monkeypatch, fake_evaluate)
    return record


@pytest.fixture(autouse=True)
def _no_real_auto_discovery(monkeypatch, tmp_path):
    """Never probe real hosts or write the real ~/.bigfix from a unit test."""
    monkeypatch.setattr(
        cli_module, "user_inventory_path", lambda: tmp_path / "unused-home" / "remote_clients.toml"
    )
    monkeypatch.setattr(cli_module, "run_auto_discovery", lambda path, **kwargs: [])


def _patch_orchestrator(monkeypatch, fake_evaluate):
    """Stand in for both orchestrator entry points with one fake.

    The CLI streams for plain output and batches for --json/--diff, so a
    double that covers only one of them silently misses half the paths.
    """

    async def fake_stream(client_relevance, targets, **kwargs):
        for result in await fake_evaluate(client_relevance, targets, **kwargs):
            yield result

    monkeypatch.setattr(cli_module, "evaluate_client_relevance", fake_evaluate)
    monkeypatch.setattr(cli_module, "evaluate_client_relevance_stream", fake_stream)


def invoke(*args):
    return runner.invoke(cli_module.app, list(args))


# --- default logging: progress visible without -v ---------------------------
#
# Every slow first-time operation (a qna download, an image pull, an image
# being prepped) already logs its own start/finish at INFO -- with no flags,
# a first run used to look hung for however long that took, with nothing on
# stderr to say otherwise.


def _package_logger_level() -> int:
    return logging.getLogger("bigfix_remote_client_relevance").level


def test_default_verbosity_shows_progress_by_default(captured):
    result = invoke("--local", "true")

    assert result.exit_code == 0, result.output
    assert _package_logger_level() == logging.INFO


def test_quiet_flag_restores_the_old_warnings_only_silence(captured):
    result = invoke("--quiet", "--local", "true")

    assert result.exit_code == 0, result.output
    assert _package_logger_level() == logging.WARNING


def test_verbose_flag_still_reaches_debug(captured):
    result = invoke("-v", "--local", "true")

    assert result.exit_code == 0, result.output
    assert _package_logger_level() == logging.DEBUG


def test_quiet_overrides_verbose_when_both_are_given(captured):
    result = invoke("--quiet", "-v", "--local", "true")

    assert result.exit_code == 0, result.output
    assert _package_logger_level() == logging.WARNING


# --- target selection ------------------------------------------------------


def test_positional_host_selects_ssh(captured):
    result = invoke("mac-test", "name of operating system")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].kind == "ssh"
    assert captured["targets"][0].name == "mac-test"
    assert captured["client_relevance"] == "name of operating system"


def test_local_flag_selects_local(captured):
    result = invoke("--local", "version of client")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].kind == "local"
    assert captured["client_relevance"] == "version of client"


def test_local_become_reaches_the_target(captured):
    """--become was silently ignored on the local branch."""
    result = invoke("--local", "--become", "version of client")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].become is True


def test_local_become_defaults_to_unspecified(captured):
    """CLI doesn't resolve the macOS default itself -- default_transport_factory
    does, so inventory-loaded local hosts get the same behavior without this
    logic being duplicated here. See test_orchestrate.py for the resolution."""
    result = invoke("--local", "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].become is None


def test_no_become_forces_become_false(captured):
    """The escape hatch must produce an explicit False, not just fall through."""
    result = invoke("--local", "--no-become", "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].become is False


def test_ssh_become_also_defaults_to_unspecified(captured):
    result = invoke("mac-test", "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].become is None


def test_container_flag_selects_container(captured):
    result = invoke("--container", "ubuntu:22.04", "true")

    assert result.exit_code == 0, result.output
    target = captured["targets"][0]
    assert target.kind == "container"
    assert target.image == "ubuntu:22.04"


def test_online_evaluator_flag_selects_online_evaluator(captured):
    result = invoke("--online-evaluator", "https://developer.bigfix.com", "true")

    assert result.exit_code == 0, result.output
    target = captured["targets"][0]
    assert target.kind == "online_evaluator"
    assert target.base_url == "https://developer.bigfix.com"
    assert target.name == "developer.bigfix.com"


def test_ad_hoc_online_evaluator_is_not_inventory_backed(captured):
    """No --inventory, nowhere to persist a probed arch -- orchestrate.py's
    arch-probe block relies on this to skip online_evaluator's/fastquery's
    network round trip for an ad hoc target."""
    result = invoke("--online-evaluator", "https://developer.bigfix.com", "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].inventory_backed is False


def test_inventory_host_is_marked_inventory_backed_by_default(captured, tmp_path):
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text(
        '[hosts.a]\ntransport = "online_evaluator"\nbase_url = "https://example.invalid"\n',
        encoding="utf-8",
    )

    result = invoke("--inventory", str(inventory), "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].inventory_backed is True


def test_inventory_host_is_not_inventory_backed_with_no_update_inventory(captured, tmp_path):
    """--no-update-inventory means a probed value would just be thrown away,
    so it must not be probed for either -- same treatment as an ad hoc target."""
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text(
        '[hosts.a]\ntransport = "online_evaluator"\nbase_url = "https://example.invalid"\n',
        encoding="utf-8",
    )

    result = invoke("--inventory", str(inventory), "--no-update-inventory", "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].inventory_backed is False


def test_online_evaluator_composes_with_inventory(captured, tmp_path):
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text('[hosts.a]\ntransport = "ssh"\n', encoding="utf-8")

    result = invoke(
        "--inventory", str(inventory), "--online-evaluator", "https://developer.bigfix.com", "true"
    )

    assert result.exit_code == 0, result.output
    assert {t.name for t in captured["targets"]} == {"a", "developer.bigfix.com"}


def test_online_evaluator_rejects_qna_version(captured):
    result = invoke(
        "--online-evaluator", "https://developer.bigfix.com", "--qna-version", "11.0", "true"
    )

    assert result.exit_code != 0
    assert "qna-version" in result.output.lower()


def test_local_excludes_online_evaluator(captured):
    result = invoke("--local", "--online-evaluator", "https://developer.bigfix.com", "true")

    assert result.exit_code != 0


def test_no_target_is_a_usage_error(captured, tmp_path, monkeypatch):
    # Force the search to find nothing anywhere, regardless of whatever this
    # machine's real ~/.bigfix or all-users config directory happens to hold
    # -- see test_no_target_defaults_to_remote_clients_toml_when_present and
    # test_no_target_falls_back_to_user_folder_when_cwd_has_none for the
    # cases where the search does find something.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module, "find_inventory_path", lambda: None)

    result = invoke("name of operating system")

    assert result.exit_code != 0
    assert "target" in result.output.lower() or "host" in result.output.lower()


def test_no_target_defaults_to_remote_clients_toml_when_present(captured, tmp_path, monkeypatch):
    """The plain current-directory case: unchanged behavior from before the search path."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "remote_clients.toml").write_text(
        '[hosts.a]\ntransport = "ssh"\n', encoding="utf-8"
    )

    result = invoke("name of operating system")

    assert result.exit_code == 0, result.output
    assert {t.name for t in captured["targets"]} == {"a"}
    assert captured["client_relevance"] == "name of operating system"


def test_no_target_falls_back_to_user_folder_when_cwd_has_none(captured, tmp_path, monkeypatch):
    """cli.py must call find_inventory_path() rather than re-implement the search itself."""
    monkeypatch.chdir(tmp_path)
    user_inventory = tmp_path / "user-config" / "remote_clients.toml"
    user_inventory.parent.mkdir()
    user_inventory.write_text('[hosts.b]\ntransport = "ssh"\n', encoding="utf-8")
    monkeypatch.setattr(cli_module, "find_inventory_path", lambda: user_inventory)

    result = invoke("name of operating system")

    assert result.exit_code == 0, result.output
    assert {t.name for t in captured["targets"]} == {"b"}


def test_two_target_modes_is_a_usage_error(captured):
    result = invoke("--local", "--container", "ubuntu:22.04", "true")

    assert result.exit_code != 0


def test_inventory_supplies_targets(captured, tmp_path):
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text(
        '[hosts.a]\ntransport = "ssh"\n[hosts.b]\ntransport = "container"\nimage = "ubuntu:22.04"\n',
        encoding="utf-8",
    )

    result = invoke("--inventory", str(inventory), "true")

    assert result.exit_code == 0, result.output
    assert {t.name for t in captured["targets"]} == {"a", "b"}


# --- fan-out and explicit platforms -----------------------------------------
#
# Issue #1: four images used to require writing a remote_clients.toml, and forcing a
# platform for a one-shot query was impossible from the CLI at all.


def test_container_flag_is_repeatable(captured):
    result = invoke("--container", "almalinux:9", "--container", "ubuntu:22.04", "true")

    assert result.exit_code == 0, result.output
    assert [t.image for t in captured["targets"]] == ["almalinux:9", "ubuntu:22.04"]


def test_platform_flag_reaches_every_flag_target(captured):
    result = invoke(
        "--container", "almalinux:9", "--container", "rockylinux:9", "--platform", "rhel", "true"
    )

    assert result.exit_code == 0, result.output
    assert [t.platform for t in captured["targets"]] == ["rhel", "rhel"]


def test_platform_applies_to_the_positional_ssh_host(captured):
    result = invoke("mac-test", "true", "--platform", "macos")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].platform == "macos"


def test_unknown_platform_is_a_usage_error(captured):
    result = invoke("--container", "ubuntu:22.04", "--platform", "beos", "true")

    assert result.exit_code != 0
    assert "rhel" in result.output, "the error should name the platforms that do work"


def test_container_composes_with_inventory(captured, tmp_path):
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text('[hosts.a]\ntransport = "ssh"\n', encoding="utf-8")

    result = invoke("--inventory", str(inventory), "--container", "almalinux:9", "true")

    assert result.exit_code == 0, result.output
    assert {t.name for t in captured["targets"]} == {"a", "almalinux:9"}


def test_platform_does_not_override_inventory_targets(captured, tmp_path):
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text(
        '[hosts.a]\ntransport = "container"\nimage = "almalinux:9"\nplatform = "rhel"\n',
        encoding="utf-8",
    )

    result = invoke(
        "--inventory", str(inventory), "--container", "ubuntu:22.04", "--platform", "ubuntu", "true"
    )

    assert result.exit_code == 0, result.output
    by_name = {t.name: t.platform for t in captured["targets"]}
    assert by_name["a"] == "rhel", "the inventory file wins for its own hosts"
    assert by_name["ubuntu:22.04"] == "ubuntu"


# --- writing a probed/corrected platform back to remote_clients.toml ---------------
#
# update_inventory_platform itself is tested at the inventory-module level;
# here only the CLI's decision of *when* to call it -- which host, which
# file, and the opt-out -- since the orchestrator (and so result.platform)
# is stubbed throughout this module.


def _spy_on_update_inventory_platform(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(
        cli_module,
        "update_inventory_platform",
        lambda path, host, platform: calls.append((path, host, platform)),
    )
    return calls


def test_update_inventory_writes_the_probed_platform(captured, tmp_path, monkeypatch):
    calls = _spy_on_update_inventory_platform(monkeypatch)
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text('[hosts.win-box]\ntransport = "ssh"\n', encoding="utf-8")
    captured["results"] = [
        ClientRelevanceResult(
            host="win-box", transport="ssh", client_relevance="true", platform="windows"
        )
    ]

    result = invoke("--inventory", str(inventory), "true")

    assert result.exit_code == 0, result.output
    assert calls == [(inventory, "win-box", "windows")]


def test_no_update_inventory_flag_skips_the_write(captured, tmp_path, monkeypatch):
    calls = _spy_on_update_inventory_platform(monkeypatch)
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text('[hosts.win-box]\ntransport = "ssh"\n', encoding="utf-8")
    captured["results"] = [
        ClientRelevanceResult(
            host="win-box", transport="ssh", client_relevance="true", platform="windows"
        )
    ]

    result = invoke("--inventory", str(inventory), "--no-update-inventory", "true")

    assert result.exit_code == 0, result.output
    assert calls == []


def test_update_inventory_skips_a_host_whose_platform_already_matches(
    captured, tmp_path, monkeypatch
):
    calls = _spy_on_update_inventory_platform(monkeypatch)
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text(
        '[hosts.deb-box]\ntransport = "ssh"\nplatform = "ubuntu"\n', encoding="utf-8"
    )
    captured["results"] = [
        ClientRelevanceResult(
            host="deb-box", transport="ssh", client_relevance="true", platform="ubuntu"
        )
    ]

    result = invoke("--inventory", str(inventory), "true")

    assert result.exit_code == 0, result.output
    assert calls == []


def test_update_inventory_is_never_attempted_without_inventory(captured, monkeypatch):
    """No file means nothing to update -- must not even try, e.g. for --local."""
    calls = _spy_on_update_inventory_platform(monkeypatch)

    result = invoke("--local", "true")

    assert result.exit_code == 0, result.output
    assert calls == []


# --- writing a probed arch back to remote_clients.toml (same contract as platform) --


def _spy_on_update_inventory_arch(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(
        cli_module,
        "update_inventory_arch",
        lambda path, host, arch: calls.append((path, host, arch)),
    )
    return calls


def test_update_inventory_writes_the_probed_arch(captured, tmp_path, monkeypatch):
    calls = _spy_on_update_inventory_arch(monkeypatch)
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text('[hosts.arm-box]\ntransport = "ssh"\n', encoding="utf-8")
    captured["results"] = [
        ClientRelevanceResult(
            host="arm-box", transport="ssh", client_relevance="true", arch="arm64"
        )
    ]

    result = invoke("--inventory", str(inventory), "true")

    assert result.exit_code == 0, result.output
    assert calls == [(inventory, "arm-box", "arm64")]


def test_no_update_inventory_flag_skips_the_arch_write(captured, tmp_path, monkeypatch):
    calls = _spy_on_update_inventory_arch(monkeypatch)
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text('[hosts.arm-box]\ntransport = "ssh"\n', encoding="utf-8")
    captured["results"] = [
        ClientRelevanceResult(
            host="arm-box", transport="ssh", client_relevance="true", arch="arm64"
        )
    ]

    result = invoke("--inventory", str(inventory), "--no-update-inventory", "true")

    assert result.exit_code == 0, result.output
    assert calls == []


def test_update_inventory_skips_a_host_whose_arch_already_matches(captured, tmp_path, monkeypatch):
    calls = _spy_on_update_inventory_arch(monkeypatch)
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text('[hosts.x86-box]\ntransport = "ssh"\narch = "x86_64"\n', encoding="utf-8")
    captured["results"] = [
        ClientRelevanceResult(
            host="x86-box", transport="ssh", client_relevance="true", arch="x86_64"
        )
    ]

    result = invoke("--inventory", str(inventory), "true")

    assert result.exit_code == 0, result.output
    assert calls == []


def test_update_inventory_never_rewrites_a_container_hosts_arch(captured, tmp_path, monkeypatch):
    """Container arch is always an explicit, per-run choice, never probed."""
    calls = _spy_on_update_inventory_arch(monkeypatch)
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text(
        '[hosts.c]\ntransport = "container"\nimage = "ubuntu:22.04"\narch = "amd64"\n',
        encoding="utf-8",
    )
    captured["results"] = [
        ClientRelevanceResult(
            host="c", transport="container", client_relevance="true", arch="amd64"
        )
    ]

    result = invoke("--inventory", str(inventory), "true")

    assert result.exit_code == 0, result.output
    assert calls == []


def test_local_still_excludes_container_and_inventory(captured, tmp_path):
    assert invoke("--local", "--container", "ubuntu:22.04", "true").exit_code != 0

    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text('[hosts.a]\ntransport = "ssh"\n', encoding="utf-8")
    assert invoke("--local", "--inventory", str(inventory), "true").exit_code != 0


def test_rebuild_image_flag_reaches_the_container_target(captured):
    result = invoke("--container", "ubuntu:22.04", "--rebuild-image", "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].rebuild_image is True


def test_rebuild_image_requires_a_container_target(captured):
    result = invoke("mac-test", "true", "--rebuild-image")

    assert result.exit_code != 0
    assert "container" in result.output.lower()


def test_pull_parallel_is_passed_through(captured):
    result = invoke("--container", "ubuntu:22.04", "--pull-parallel", "3", "true")

    assert result.exit_code == 0, result.output
    assert captured["pull_parallel"] == 3


def test_pulls_default_to_a_lower_limit_than_evaluations(captured):
    """Eight simultaneous multi-hundred-MB pulls would saturate a laptop."""
    result = invoke("--container", "ubuntu:22.04", "true")

    assert result.exit_code == 0, result.output
    assert captured["pull_parallel"] < captured["max_parallel"]


def test_container_without_platform_leaves_it_unset(captured):
    """No --platform means the image gets probed, never assumed."""
    result = invoke("--container", "almalinux:9", "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].platform is None


# --- arch: defaults to x86_64, repeatable for multi-arch fan-out -----------


def test_arch_defaults_to_x86_64(captured):
    """Not this host's own architecture -- x86_64 is the common case for
    BigFix clients, Apple Silicon controllers included."""
    result = invoke("--container", "ubuntu:22.04", "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].arch == "x86_64"


def test_explicit_arch_overrides_the_default(captured):
    result = invoke("--container", "ubuntu:22.04", "--arch", "arm64", "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].arch == "arm64"


def test_arch_is_repeatable_and_expands_the_container_matrix(captured):
    """Apple Silicon can run amd64 (emulated) and arm64 (native) at once."""
    result = invoke("--container", "ubuntu:22.04", "--arch", "amd64", "--arch", "arm64", "true")

    assert result.exit_code == 0, result.output
    archs = {t.arch for t in captured["targets"]}
    assert archs == {"amd64", "arm64"}
    names = {t.name for t in captured["targets"]}
    assert names == {"ubuntu:22.04@amd64", "ubuntu:22.04@arm64"}


def test_single_arch_keeps_the_plain_image_name(captured):
    """No behavior change for the common case: only >1 --arch adds a suffix."""
    result = invoke("--container", "ubuntu:22.04", "--arch", "arm64", "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].name == "ubuntu:22.04"


def test_repeated_arch_requires_a_container_target(captured):
    result = invoke("mac-test", "true", "--arch", "amd64", "--arch", "arm64")

    assert result.exit_code != 0
    assert "container" in result.output.lower()


# --- engine: docker/podman/auto ---------------------------------------------


def test_engine_defaults_to_auto(captured):
    result = invoke("--container", "ubuntu:22.04", "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].engine == "auto"


def test_engine_flag_reaches_the_target(captured):
    result = invoke("--container", "ubuntu:22.04", "--engine", "podman", "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].engine == "podman"


def test_unknown_engine_is_rejected(captured):
    result = invoke("--container", "ubuntu:22.04", "--engine", "bogus", "true")

    assert result.exit_code != 0


# --- client relevance input ------------------------------------------------


def test_relevance_from_file(captured, tmp_path):
    probe = tmp_path / "probe.rel"
    probe.write_text("name of operating system\n", encoding="utf-8")

    result = invoke("--local", "-f", str(probe))

    assert result.exit_code == 0, result.output
    assert captured["client_relevance"].strip() == "name of operating system"


def test_missing_relevance_is_a_usage_error(captured):
    result = invoke("--local")

    assert result.exit_code != 0


def test_file_and_inline_together_is_a_usage_error(captured, tmp_path):
    probe = tmp_path / "probe.rel"
    probe.write_text("true\n", encoding="utf-8")

    result = invoke("--local", "-f", str(probe), "true")

    assert result.exit_code != 0


# --- versions --------------------------------------------------------------


def test_qna_version_is_repeatable(captured):
    result = invoke("--local", "--qna-version", "11.0", "--qna-version", "9.5", "true")

    assert result.exit_code == 0, result.output
    assert captured["qna_version"] == ["11.0", "9.5"]


def test_max_parallel_is_passed_through(captured):
    invoke("--local", "--max-parallel", "3", "true")

    assert captured["max_parallel"] == 3


# --- output ----------------------------------------------------------------


def test_plain_output_lists_answers(captured):
    result = invoke("--local", "true")

    assert "Mac OS 15.5" in result.stdout


def result_for(
    host,
    answers,
    *,
    version="11.0.6.137",
    types=None,
    error=None,
    kind=None,
    transport="container",
    platform=None,
):
    return ClientRelevanceResult(
        host=host,
        transport=transport,
        client_relevance="number of properties",
        answers=answers,
        answer_types=types or [],
        qna_version=version,
        error=error,
        error_kind=kind,
        platform=platform,
    )


def test_plain_output_labels_each_result_in_a_fanout(captured):
    captured["results"] = [result_for("h0", ["2134"]), result_for("h1", ["2151"])]

    result = invoke("--container", "a", "--container", "b", "true")

    assert "== h0" in result.stdout
    assert "== h1" in result.stdout
    assert "2134" in result.stdout and "2151" in result.stdout


def test_plain_output_labels_carry_the_qna_version(captured):
    captured["results"] = [
        result_for("h", ["2134"], version="11.0.6.137"),
        result_for("h", ["2089"], version="10.0.16.61"),
    ]

    # Two version specs, matching the two results above: the CLI decides
    # whether to label from the pair count it can predict before the run,
    # so a one-pair invocation would (correctly) print no headers at all.
    result = invoke("--container", "a", "--qna-version", "11.0", "--qna-version", "10.0", "true")

    assert "== h (qna 11.0.6.137)" in result.stdout
    assert "== h (qna 10.0.16.61)" in result.stdout


def test_a_single_result_has_no_header(captured):
    result = invoke("--local", "true")

    assert "==" not in result.stdout


def test_ssh_headers_are_prefixed_with_the_transport(captured):
    """A bare '192.168.4.115' doesn't say how it's reached; 'ssh:' does."""
    captured["results"] = [
        result_for("192.168.4.115", ["yes"], transport="ssh"),
        result_for("h1", ["2151"]),  # transport="container", already self-labelled
    ]

    result = invoke("--container", "a", "--container", "b", "true")

    assert "== ssh:192.168.4.115" in result.stdout
    assert "== h1" in result.stdout, "container's own label must not get a redundant prefix"


def test_ssh_headers_show_the_platform_when_known(captured):
    """The point: 'ssh:10.0.0.5' alone doesn't say Windows from Linux from
    macOS -- the platform qna actually resolved does."""
    captured["results"] = [
        result_for("10.0.0.5", ["yes"], transport="ssh", platform="windows"),
        result_for("10.0.0.6", ["yes"], transport="ssh", platform=None),
        result_for("h1", ["2151"], platform="ubuntu"),  # container: already self-labelled
    ]

    result = invoke("--container", "a", "--container", "b", "--container", "c", "true")

    assert "== ssh:windows:10.0.0.5 (qna 11.0.6.137)" in result.stdout
    assert "== ssh:10.0.0.6 (qna 11.0.6.137)" in result.stdout, (
        "unknown platform: omit, don't guess"
    )
    assert "== h1 (qna 11.0.6.137)" in result.stdout, "container's own label already names its OS"


def test_local_headers_are_not_prefixed(captured):
    captured["results"] = [
        result_for("local", ["yes"], transport="local"),
        result_for("h1", ["2151"]),
    ]

    result = invoke("--container", "a", "--container", "b", "true")

    assert "== local (qna" in result.stdout
    assert "== local:local" not in result.stdout


def test_diff_headers_are_also_prefixed_for_ssh(captured):
    captured["results"] = [
        result_for("192.168.4.115", ["yes"], transport="ssh"),
        result_for("other", ["no"], transport="ssh"),
    ]

    result = invoke("--container", "a", "--container", "b", "--diff", "true")

    assert "-- ssh:192.168.4.115" in result.stdout
    assert "-- ssh:other" in result.stdout


def test_diff_headers_also_show_the_platform(captured):
    captured["results"] = [
        result_for("10.0.0.5", ["yes"], transport="ssh", platform="windows"),
        result_for("10.0.0.6", ["no"], transport="ssh", platform="ubuntu"),
    ]

    result = invoke("--container", "a", "--container", "b", "--diff", "true")

    assert "-- ssh:windows:10.0.0.5" in result.stdout
    assert "-- ssh:ubuntu:10.0.0.6" in result.stdout


def test_json_host_field_is_unaffected_by_the_display_prefix(captured):
    """--json's `host` stays exactly result.host -- the prefix is display-only,
    since _update_inventory matches it against inventory table names
    verbatim."""
    captured["results"] = [result_for("192.168.4.115", ["yes"], transport="ssh")]

    result = invoke("--container", "a", "--json", "true")

    payload = json.loads(result.stdout)
    assert payload[0]["host"] == "192.168.4.115"


def test_json_output_matches_the_result_contract(captured):
    result = invoke("--local", "--json", "true")

    payload = json.loads(result.stdout)
    assert isinstance(payload, list)
    assert payload[0]["answers"] == ["Mac OS 15.5"]
    # The field names are the future MCP tool's contract.
    for field in ("host", "transport", "client_relevance", "error_kind", "qna_version"):
        assert field in payload[0]


def test_stdout_carries_only_the_payload(captured):
    """The MCP-readiness test: logs must not contaminate stdout."""
    result = runner.invoke(cli_module.app, ["--local", "-vv", "--json", "true"])

    assert result.exit_code == 0, result.output
    json.loads(result.stdout)  # must parse: nothing else may be on stdout


def test_json_is_pretty_printed_but_still_parses(captured):
    result = invoke("--local", "--json", "true")

    json.loads(result.stdout)


# --- --jsonl ---------------------------------------------------------------


def test_jsonl_emits_one_parseable_record_per_line(captured):
    captured["results"] = [result_for("h0", ["2134"]), result_for("h1", ["2151"])]

    result = invoke("--container", "a", "--container", "b", "--jsonl", "true")

    lines = result.stdout.splitlines()
    assert len(lines) == 2, "one line per result, no array wrapper and no blank lines"
    assert [json.loads(line)["host"] for line in lines] == ["h0", "h1"]


def test_jsonl_records_carry_the_same_fields_as_json(captured):
    """Two framings of one schema -- the fields must not diverge."""
    as_array = json.loads(invoke("--local", "--json", "true").stdout)
    as_lines = [
        json.loads(line) for line in invoke("--local", "--jsonl", "true").stdout.splitlines()
    ]

    assert as_lines == as_array


def test_jsonl_never_wraps_a_record_across_lines(captured):
    """A record containing a newline must not break the line framing."""
    captured["results"] = [result_for("h0", ["line one\nline two"])]

    result = invoke("--container", "a", "--jsonl", "true")

    assert len(result.stdout.splitlines()) == 1
    assert json.loads(result.stdout)["answers"] == ["line one\nline two"]


def test_jsonl_stdout_carries_only_the_payload(captured):
    """The MCP-readiness test again: -vv logs must not land between records."""
    result = runner.invoke(cli_module.app, ["--local", "-vv", "--jsonl", "true"])

    assert result.exit_code == 0, result.output
    for line in result.stdout.splitlines():
        json.loads(line)


def test_jsonl_reports_errors_as_records_and_still_exits_nonzero(captured):
    captured["results"] = [
        result_for("h0", [], error="boom", kind=ERROR_KIND_RELEVANCE),
        result_for("h1", ["2151"]),
    ]

    result = invoke("--container", "a", "--container", "b", "--jsonl", "true")

    assert result.exit_code == 1
    records = {json.loads(line)["host"]: json.loads(line) for line in result.stdout.splitlines()}
    assert records["h0"]["error_kind"] == ERROR_KIND_RELEVANCE
    assert records["h1"]["error_kind"] is None


def test_json_and_jsonl_together_is_a_usage_error(captured):
    result = invoke("--local", "--json", "--jsonl", "true")

    assert result.exit_code != 0
    assert "--json" in result.output and "--jsonl" in result.output


def test_diff_and_jsonl_together_is_a_usage_error(captured):
    result = invoke("--container", "a", "--diff", "--jsonl", "true")

    assert result.exit_code != 0
    assert "--diff" in result.output


# --- exit codes ------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "expected"),
    [(None, 0), (ERROR_KIND_RELEVANCE, 1), (ERROR_KIND_TRANSPORT, 3), (ERROR_KIND_RESOLVE, 4)],
)
def test_exit_code_reflects_worst_result(captured, monkeypatch, kind, expected):
    async def fake_evaluate(client_relevance, targets, **kwargs):
        return [
            ClientRelevanceResult(
                host="h",
                transport="fake",
                client_relevance=client_relevance,
                answers=[] if kind else ["yes"],
                error="boom" if kind else None,
                error_kind=kind,
            )
        ]

    _patch_orchestrator(monkeypatch, fake_evaluate)

    result = invoke("--local", "true")

    assert result.exit_code == expected


# --- the packaged console script ------------------------------------------


def test_console_script_entry_point_parses_arguments():
    """`[project.scripts]` must reach Typer, not the bare command function.

    Pointing the entry point straight at the decorated command bypasses
    argument parsing entirely, so `--help` raises instead of printing usage.
    CliRunner invokes `app`, so only this exercises the packaged path.
    """
    import shutil
    import subprocess

    script = shutil.which("bigfix-remote-client-relevance")
    if script is None:  # pragma: no cover - depends on install layout
        pytest.skip("console script is not on PATH")

    completed = subprocess.run(
        [script, "--help"], capture_output=True, text=True, timeout=60, check=False
    )

    assert completed.returncode == 0, completed.stderr
    assert "Usage" in completed.stdout
    assert "Traceback" not in completed.stderr


def test_console_script_reports_usage_errors_without_a_traceback():
    import shutil
    import subprocess

    script = shutil.which("bigfix-remote-client-relevance")
    if script is None:  # pragma: no cover
        pytest.skip("console script is not on PATH")

    completed = subprocess.run(
        [script, "--local"], capture_output=True, text=True, timeout=60, check=False
    )

    assert completed.returncode != 0
    assert "Traceback" not in completed.stderr


def test_errors_are_reported_on_stderr_not_stdout(monkeypatch):
    async def fake_evaluate(client_relevance, targets, **kwargs):
        return [
            ClientRelevanceResult(
                host="h",
                transport="fake",
                client_relevance=client_relevance,
                error='The operator "namez" is not defined.',
                error_kind=ERROR_KIND_RELEVANCE,
            )
        ]

    monkeypatch.setattr(cli_module, "evaluate_client_relevance", fake_evaluate)

    result = runner.invoke(cli_module.app, ["--local", "--json", "namez of it"])

    assert result.exit_code == 1
    json.loads(result.stdout)  # stdout stays machine-readable even on failure


# --- --diff: where the targets disagree ---------------------------------------
#
# Across N targets the useful answer is not N result blobs, it is where they
# differ. The issue that prompted this was verifying byte-identity across ten
# images by hand with a pile of md5 calls.


def test_diff_collapses_identical_answers(captured):
    captured["results"] = [result_for(f"h{i}", ["2134"]) for i in range(3)]

    result = invoke("--container", "a", "--container", "b", "--container", "c", "--diff", "true")

    assert result.exit_code == 0, result.output
    assert "all targets agree (3)" in result.stdout
    assert result.stdout.count("2134") == 1, "the shared answer is printed once"
    for host in ("h0", "h1", "h2"):
        assert host in result.stdout, "every target is still named"


def test_diff_separates_disagreeing_answers(captured):
    captured["results"] = [
        result_for("h0", ["2134"]),
        result_for("h1", ["2134"]),
        result_for("h2", ["2151"]),
    ]

    result = invoke("--container", "a", "--diff", "true")

    assert result.exit_code == 0, result.output
    assert "group 1 (2 targets)" in result.stdout
    assert "group 2 (1 target)" in result.stdout
    assert result.stdout.index("2134") < result.stdout.index("2151"), "majority first"


def test_diff_treats_the_answer_type_as_part_of_the_answer(captured):
    """An inspector answering 1 as integer here and string there is a real difference."""
    captured["results"] = [
        result_for("h0", ["1"], types=["integer"]),
        result_for("h1", ["1"], types=["string"]),
    ]

    result = invoke("--container", "a", "--diff", "true")

    assert "group 1" in result.stdout and "group 2" in result.stdout


def test_diff_gives_errors_their_own_group(captured):
    captured["results"] = [
        result_for("h0", ["2134"]),
        result_for("h1", ["2134"]),
        result_for("h2", [], error="cannot connect", kind=ERROR_KIND_TRANSPORT),
    ]

    result = invoke("--container", "a", "--diff", "true")

    assert "cannot connect" in result.stdout
    assert result.exit_code == 3, "an error still sets the exit code"


def test_diff_collapses_identical_errors(captured):
    captured["results"] = [
        result_for(f"h{i}", [], error="cannot connect", kind=ERROR_KIND_TRANSPORT) for i in range(2)
    ]

    result = invoke("--container", "a", "--diff", "true")

    assert "all targets agree (2)" in result.stdout
    assert result.stdout.count("cannot connect") == 1


def test_diff_ignores_the_qna_version_when_grouping(captured):
    """Comparing across versions is the point; agreeing across them is the payoff."""
    captured["results"] = [
        result_for("h", ["2134"], version="11.0.6.137"),
        result_for("h", ["2134"], version="10.0.16.61"),
    ]

    result = invoke("--container", "a", "--qna-version", "11.0", "--diff", "true")

    assert "all targets agree (2)" in result.stdout
    assert "11.0.6.137" in result.stdout and "10.0.16.61" in result.stdout


def test_diff_with_a_single_result_still_renders_a_group(captured):
    result = invoke("--container", "a", "--diff", "true")

    assert result.exit_code == 0, result.output
    assert "all targets agree (1)" in result.stdout
    assert "Mac OS 15.5" in result.stdout


def test_diff_and_json_together_is_a_usage_error(captured):
    result = invoke("--container", "a", "--diff", "--json", "true")

    assert result.exit_code == USAGE_EXIT_CODE
    assert "--diff" in result.output and "--json" in result.output
    assert "text summary" in result.output


@pytest.mark.parametrize(
    ("kind", "expected"),
    [(None, 0), (ERROR_KIND_RELEVANCE, 1), (ERROR_KIND_TRANSPORT, 3)],
)
def test_diff_does_not_change_the_exit_code(captured, kind, expected):
    captured["results"] = [result_for("h", ["2134"], error="boom" if kind else None, kind=kind)]

    assert invoke("--container", "a", "--diff", "true").exit_code == expected


def test_diff_with_no_results_prints_nothing(captured):
    captured["results"] = []

    result = invoke("--container", "a", "--diff", "true")

    assert "No such option" not in result.output, "the flag must be recognized"
    assert result.stdout.strip() == ""


# --- the machine-readable contract -----------------------------------------
#
# A non-Python MCP server shells out to this CLI, so --json/--jsonl are a wire
# format and the exit codes are its error channel. Both are pinned here.


def test_schema_flag_prints_the_result_schema():
    result = invoke("--schema")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == RESULT_JSON_SCHEMA


def test_schema_flag_needs_no_target_or_relevance():
    """It describes the output shape; it does not evaluate anything."""
    assert invoke("--schema").exit_code == 0


def test_usage_errors_are_distinguishable_from_qna_failures():
    """A shelling-out consumer must tell bad flags from a failed evaluation.

    Both were exit 2 before; usage now uses sysexits EX_USAGE.
    """
    assert USAGE_EXIT_CODE == 64
    assert USAGE_EXIT_CODE != EXIT_QNA
    assert invoke("--local").exit_code == USAGE_EXIT_CODE


def test_json_payload_carries_the_derived_ok_field(captured):
    result = invoke("--local", "--json", "true")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload[0]["ok"] is True


def test_jsonl_payload_carries_the_derived_ok_field(captured):
    result = invoke("--local", "--jsonl", "true")

    assert result.exit_code == 0, result.output
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert [json.loads(line)["ok"] for line in lines] == [True]


def test_json_payload_matches_the_schema_properties(captured):
    result = invoke("--local", "--json", "true")

    assert set(json.loads(result.stdout)[0]) == set(RESULT_JSON_SCHEMA["properties"])


# --- end-of-run summary: identical answers collapsed --------------------------
#
# Plain output streams one section per target as each answers. Across a wide
# sweep the useful recap is how many distinct answers came back and who gave
# each, so the run ends with one, majority first.


def _summary(stdout: str) -> str:
    assert "== summary" in stdout, stdout
    return stdout[stdout.index("== summary") :]


def test_a_multi_target_run_ends_with_a_collapsed_summary(captured):
    captured["results"] = [
        result_for("h0", ["Win2022"]),
        result_for("h1", ["Linux Debian 12.15"]),
        result_for("h2", ["Win2022"]),
        result_for("h3", ["Win2022"]),
    ]

    result = invoke("--container", "a", "--container", "b", "true")

    assert result.exit_code == 0, result.output
    summary = _summary(result.stdout)
    assert "4 results, 2 distinct" in summary
    assert summary.count("Win2022") == 1, "a shared answer is printed once"
    assert "3× Win2022" in summary
    assert summary.index("Win2022") < summary.index("Debian"), "majority first"
    for host in ("h0", "h1", "h2", "h3"):
        assert host in summary, "every target is still named"


def test_the_summary_collapses_identical_errors(captured):
    captured["results"] = [
        result_for("h0", ["2134"]),
        result_for("h1", [], error="cannot connect", kind=ERROR_KIND_TRANSPORT),
        result_for("h2", [], error="cannot connect", kind=ERROR_KIND_TRANSPORT),
    ]

    result = invoke("--container", "a", "--container", "b", "true")

    summary = _summary(result.stdout)
    assert summary.count("cannot connect") == 1
    assert "2× !! transport: cannot connect" in summary


def test_no_summary_when_nothing_collapses(captured):
    """All-distinct answers would just repeat the sections above it."""
    captured["results"] = [result_for("h0", ["a"]), result_for("h1", ["b"])]

    result = invoke("--container", "a", "--container", "b", "true")

    assert "== summary" not in result.stdout


def test_no_summary_for_a_single_target(captured):
    captured["results"] = [result_for("h0", ["a"])]

    assert "== summary" not in invoke("--container", "a", "true").stdout


@pytest.mark.parametrize("flag", ["--json", "--jsonl", "--diff"])
def test_no_summary_outside_plain_text(captured, flag):
    captured["results"] = [result_for(f"h{i}", ["same"]) for i in range(3)]

    result = invoke("--container", "a", "--container", "b", flag, "true")

    assert "== summary" not in result.stdout


# --- first-run auto-discovery ------------------------------------------------


def _fake_discovery(monkeypatch, found: dict, calls: list):
    """Stand in for discovery.run_auto_discovery: write `found` to the path given."""
    from bigfix_remote_client_relevance.discovery import write_discovered

    def fake(path, **kwargs):
        calls.append(path)
        return write_discovered(path, found)

    monkeypatch.setattr(cli_module, "run_auto_discovery", fake)


def test_first_run_without_any_inventory_auto_discovers(captured, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module, "find_inventory_path", lambda: None)
    user_inventory = tmp_path / "home" / ".bigfix" / "remote_clients.toml"
    monkeypatch.setattr(cli_module, "user_inventory_path", lambda: user_inventory)
    calls: list = []
    _fake_discovery(monkeypatch, {"local": {"transport": "local", "qna_version": []}}, calls)

    result = invoke("name of operating system")

    assert result.exit_code == 0, result.output
    assert calls == [user_inventory]
    assert user_inventory.is_file()
    assert {t.name for t in captured["targets"]} == {"local"}


def test_first_run_goes_through_the_library_helper(captured, tmp_path, monkeypatch):
    """The CLI's implicit first run is discovery.find_or_discover_inventory, the
    same function other front ends call, so the two rules can't drift (#54)."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module, "find_inventory_path", lambda: None)
    user_inventory = tmp_path / "home" / ".bigfix" / "remote_clients.toml"
    monkeypatch.setattr(cli_module, "user_inventory_path", lambda: user_inventory)
    discovered: list = []
    _fake_discovery(monkeypatch, {"local": {"transport": "local", "qna_version": []}}, discovered)
    helper_calls: list = []
    real_helper = cli_module.find_or_discover_inventory

    def spy(**kwargs):
        helper_calls.append(kwargs)
        return real_helper(**kwargs)

    monkeypatch.setattr(cli_module, "find_or_discover_inventory", spy)

    result = invoke("name of operating system")

    assert result.exit_code == 0, result.output
    (call,) = helper_calls
    assert call["user_path"] == user_inventory
    # The CLI's own discovery wrapper (logging, InventoryError -> usage error)
    # is what the helper runs.
    assert discovered == [user_inventory]


@pytest.mark.parametrize("flag", ["--auto-discovery", "--auto-discovery-ssh"])
def test_auto_discovery_flag_skips_the_first_run_helper(captured, tmp_path, monkeypatch, flag):
    # Either flag runs discovery explicitly; the implicit first run must not
    # run it a second time.
    user_inventory = tmp_path / "remote_clients.toml"
    # The search path finds the file once the flag's discovery has written it.
    monkeypatch.setattr(
        cli_module,
        "find_inventory_path",
        lambda: user_inventory if user_inventory.exists() else None,
    )
    monkeypatch.setattr(cli_module, "user_inventory_path", lambda: user_inventory)
    monkeypatch.setattr(cli_module, "_interactive", lambda: True)
    found = {"local": {"transport": "local", "qna_version": []}}
    calls: list = []
    _fake_discovery(monkeypatch, found, calls)

    def fake_ssh(path, *, ask, tell):
        from bigfix_remote_client_relevance.discovery import write_discovered

        calls.append(path)
        return write_discovered(path, found)

    monkeypatch.setattr(cli_module, "run_ssh_discovery", fake_ssh)
    monkeypatch.setattr(
        cli_module,
        "find_or_discover_inventory",
        lambda **kwargs: pytest.fail(f"first-run helper ran alongside {flag}"),
    )

    result = invoke(flag, "name of operating system")

    assert result.exit_code == 0, result.output
    assert calls == [user_inventory]


def test_first_run_discovering_nothing_is_still_a_usage_error(captured, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module, "find_inventory_path", lambda: None)
    user_inventory = tmp_path / "home" / ".bigfix" / "remote_clients.toml"
    monkeypatch.setattr(cli_module, "user_inventory_path", lambda: user_inventory)
    _fake_discovery(monkeypatch, {}, [])

    result = invoke("name of operating system")

    assert result.exit_code == USAGE_EXIT_CODE
    assert not user_inventory.exists()


def test_existing_user_inventory_skips_auto_discovery(captured, tmp_path, monkeypatch):
    user_inventory = tmp_path / "remote_clients.toml"
    user_inventory.write_text('[hosts.b]\ntransport = "ssh"\n', encoding="utf-8")
    monkeypatch.setattr(cli_module, "find_inventory_path", lambda: user_inventory)
    monkeypatch.setattr(cli_module, "user_inventory_path", lambda: user_inventory)
    calls: list = []
    _fake_discovery(monkeypatch, {"local": {"transport": "local"}}, calls)

    result = invoke("name of operating system")

    assert result.exit_code == 0, result.output
    assert calls == []


def test_auto_discovery_flag_alone_discovers_and_exits(captured, tmp_path, monkeypatch):
    user_inventory = tmp_path / "remote_clients.toml"
    user_inventory.write_text('[hosts.b]\ntransport = "ssh"\n', encoding="utf-8")
    monkeypatch.setattr(cli_module, "user_inventory_path", lambda: user_inventory)
    calls: list = []
    _fake_discovery(monkeypatch, {"local": {"transport": "local"}}, calls)

    result = invoke("--auto-discovery")

    assert result.exit_code == 0, result.output
    assert calls == [user_inventory]
    assert "targets" not in captured
    assert "[hosts.local]" in user_inventory.read_text(encoding="utf-8")


def test_auto_discovery_flag_then_evaluates(captured, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    user_inventory = tmp_path / "home" / ".bigfix" / "remote_clients.toml"
    monkeypatch.setattr(cli_module, "user_inventory_path", lambda: user_inventory)
    monkeypatch.setattr(cli_module, "find_inventory_path", lambda: user_inventory)
    _fake_discovery(monkeypatch, {"local": {"transport": "local"}}, [])

    result = invoke("--auto-discovery", "name of operating system")

    assert result.exit_code == 0, result.output
    assert {t.name for t in captured["targets"]} == {"local"}


def test_first_run_with_unwritable_user_inventory_is_a_clear_usage_error(
    captured, tmp_path, monkeypatch
):
    from bigfix_remote_client_relevance.inventory import InventoryError

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module, "find_inventory_path", lambda: None)

    def unwritable(path, **kwargs):
        raise InventoryError(f"cannot write {path}: Permission denied")

    monkeypatch.setattr(cli_module, "run_auto_discovery", unwritable)

    result = invoke("name of operating system")

    assert result.exit_code == USAGE_EXIT_CODE
    assert "cannot write" in result.output
    assert "targets" not in captured


def _placeholder(path):
    from bigfix_remote_client_relevance.discovery import write_placeholder

    write_placeholder(path)
    return path


def test_later_run_with_placeholder_suggests_auto_discovery(captured, tmp_path, monkeypatch):
    user_inventory = _placeholder(tmp_path / "home" / ".bigfix" / "remote_clients.toml")
    monkeypatch.setattr(cli_module, "find_inventory_path", lambda: user_inventory)
    monkeypatch.setattr(cli_module, "user_inventory_path", lambda: user_inventory)

    result = invoke("name of operating system")

    assert result.exit_code == USAGE_EXIT_CODE
    assert "no [hosts.*] entries" in result.output
    assert "--auto-discovery" in result.output
    assert "targets" not in captured


def test_first_run_finding_nothing_writes_placeholder_and_suggests_auto_discovery(
    captured, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module, "find_inventory_path", lambda: None)
    user_inventory = tmp_path / "home" / ".bigfix" / "remote_clients.toml"
    monkeypatch.setattr(cli_module, "user_inventory_path", lambda: user_inventory)
    monkeypatch.setattr(
        cli_module, "run_auto_discovery", lambda path, **kwargs: (_placeholder(path), [])[1]
    )

    result = invoke("name of operating system")

    assert result.exit_code == USAGE_EXIT_CODE
    assert user_inventory.is_file()
    assert "--auto-discovery" in result.output


def test_empty_inventory_elsewhere_does_not_suggest_auto_discovery(captured, tmp_path, monkeypatch):
    """--auto-discovery only ever writes ~/.bigfix, so it can't fix ./remote_clients.toml."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "remote_clients.toml").write_text("# empty\n", encoding="utf-8")

    result = invoke("name of operating system")

    assert result.exit_code == USAGE_EXIT_CODE
    assert "no [hosts.*] entries" in result.output
    assert "--auto-discovery" not in result.output


# --- --auto-discovery-ssh ----------------------------------------------------


def test_auto_discovery_ssh_refuses_without_a_terminal(captured, monkeypatch):
    calls: list = []
    monkeypatch.setattr(cli_module, "run_ssh_discovery", lambda *a, **k: calls.append(a) or [])

    result = invoke("--auto-discovery-ssh")

    assert result.exit_code == USAGE_EXIT_CODE
    assert "terminal" in result.output
    assert calls == []


def test_auto_discovery_ssh_alone_discovers_and_exits(captured, tmp_path, monkeypatch):
    user_inventory = tmp_path / "remote_clients.toml"
    monkeypatch.setattr(cli_module, "user_inventory_path", lambda: user_inventory)
    monkeypatch.setattr(cli_module, "_interactive", lambda: True)
    calls: list = []

    def fake(path, *, ask, tell):
        calls.append(path)
        tell("the list")
        return ["mini.local"]

    monkeypatch.setattr(cli_module, "run_ssh_discovery", fake)

    result = invoke("--auto-discovery-ssh")

    assert result.exit_code == 0, result.output
    assert calls == [user_inventory]
    assert "the list" in result.output
    assert "targets" not in captured


def test_auto_discovery_ssh_list_goes_to_stderr_not_stdout(captured, tmp_path, monkeypatch):
    monkeypatch.setattr(cli_module, "user_inventory_path", lambda: tmp_path / "remote_clients.toml")
    monkeypatch.setattr(cli_module, "_interactive", lambda: True)

    def fake(path, *, ask, tell):
        tell("the list")
        return []

    monkeypatch.setattr(cli_module, "run_ssh_discovery", fake)

    result = runner.invoke(cli_module.app, ["--auto-discovery-ssh"])

    assert result.exit_code == 0, result.output
    assert "the list" not in result.stdout
    assert "the list" in result.stderr


def test_auto_discovery_ssh_skipped_for_no_asyncssh_does_not_claim_it_ran(
    captured, tmp_path, monkeypatch, caplog
):
    """run_ssh_discovery already said why it skipped; "added nothing" would imply it looked."""
    monkeypatch.setattr(cli_module, "user_inventory_path", lambda: tmp_path / "remote_clients.toml")
    monkeypatch.setattr(cli_module, "_interactive", lambda: True)
    monkeypatch.setattr(cli_module, "ssh_unavailable_reason", lambda: "no asyncssh here")
    monkeypatch.setattr(cli_module, "run_ssh_discovery", lambda path, *, ask, tell: [])

    result = invoke("--auto-discovery-ssh")

    assert result.exit_code == 0, result.output
    assert "added nothing" not in caplog.text
    assert "added nothing" not in result.output


# --- Fast Query --------------------------------------------------------------

SETUP_ADVICE = "run --setup-fastquery to add a REST or SaaS connection"


def _connections(*entries: tuple[str, str]) -> None:
    """Write session-relevance connections into the isolated $BFRSR_CONFIG."""
    import os
    from pathlib import Path

    # SaaS only accepts a real login host; anything else fails to parse.
    servers = {"saas": "https://login.bigfix.com"}
    text = "".join(
        f'[[connections]]\nname = "{name}"\nbackend = "{backend}"\n'
        f'server = "{servers.get(backend, "bigfix.example")}"\n'
        'username = "op"\npassword = "<PASSWORD>"\n'
        for name, backend in entries
    )
    Path(os.environ["BFRSR_CONFIG"]).write_text(text, encoding="utf-8")


@pytest.fixture
def lab_connection():
    _connections(("lab", "rest"))


def test_fastquery_builds_target(captured, lab_connection):
    result = invoke(
        "--fastquery", "lab", "--computer-id", "11", "--computer-id", "12", "name of it"
    )

    assert result.exit_code == 0, result.output
    [target] = captured["targets"]
    assert target.kind == "fastquery"
    assert target.name == "lab"
    assert target.connection == "lab"
    assert target.computer_ids == (11, 12)
    assert target.computer_query is None
    assert captured["client_relevance"] == "name of it"


def test_fastquery_computer_query_reaches_the_target(captured, lab_connection):
    result = invoke("--fastquery", "lab", "--computer-query", "bes computers", "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].computer_query == "bes computers"
    assert captured["targets"][0].computer_ids == ()


def test_fastquery_composes_with_inventory(captured, lab_connection, tmp_path):
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text('[hosts.a]\ntransport = "ssh"\n', encoding="utf-8")

    result = invoke(
        "--inventory", str(inventory), "--fastquery", "lab", "--computer-id", "1", "true"
    )

    assert result.exit_code == 0, result.output
    assert {t.kind for t in captured["targets"]} == {"ssh", "fastquery"}


@pytest.mark.parametrize(
    "extra",
    [
        ["--local"],
        ["--container", "debian:12"],
        ["--online-evaluator", "https://developer.bigfix.com"],
        ["--qna-version", "11.0"],
    ],
)
def test_fastquery_conflicts(captured, lab_connection, extra):
    result = invoke("--fastquery", "lab", "--computer-id", "1", *extra, "true")

    assert result.exit_code == USAGE_EXIT_CODE
    assert "--fastquery" in result.stderr
    assert "targets" not in captured


@pytest.mark.parametrize("flag", [["--computer-id", "1"], ["--computer-query", "bes computers"]])
def test_computer_flags_require_fastquery(captured, flag):
    result = invoke("--local", *flag, "true")

    assert result.exit_code == USAGE_EXIT_CODE
    assert "--fastquery" in result.stderr


def test_fastquery_requires_a_target(captured, lab_connection):
    result = invoke("--fastquery", "lab", "true")

    assert result.exit_code == USAGE_EXIT_CODE
    assert "--computer-id" in result.stderr and "--computer-query" in result.stderr


@pytest.mark.parametrize(
    ("configured", "reason"),
    [
        ([], "no connection named 'lab'"),  # nothing configured at all
        ([("other", "rest")], "no connection named 'lab'"),  # the name is unknown
        ([("lab", "webreports")], "'lab' is a webreports connection"),  # not REST
    ],
)
def test_no_usable_connection_suggests_setup_fastquery(captured, configured, reason):
    _connections(*configured)

    result = invoke("--fastquery", "lab", "--computer-id", "1", "true")

    assert result.exit_code == USAGE_EXIT_CODE
    message = result.stderr.strip()
    assert reason in message and message.endswith(SETUP_ADVICE)
    assert "targets" not in captured


def test_inventory_fastquery_host_without_a_usable_connection_does_not_halt(captured, tmp_path):
    """One unusable inventory entry must not stop the rest of the run; the
    orchestrator reports it as that host's failure instead."""
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text(
        '[hosts.fleet]\ntransport = "fastquery"\nconnection = "lab"\ncomputer_ids = [1]\n\n'
        '[hosts.box]\ntransport = "ssh"\n',
        encoding="utf-8",
    )

    result = invoke("--inventory", str(inventory), "true")

    assert result.exit_code == 0, result.output
    assert [t.name for t in captured["targets"]] == ["fleet", "box"]


def test_disabled_connection_says_so(captured):
    import os
    from pathlib import Path

    _connections(("lab", "rest"))
    path = Path(os.environ["BFRSR_CONFIG"])
    path.write_text(path.read_text(encoding="utf-8") + "enabled = false\n", encoding="utf-8")

    result = invoke("--fastquery", "lab", "--computer-id", "1", "true")

    assert result.exit_code == USAGE_EXIT_CODE
    assert "connection 'lab' is disabled" in result.stderr
    assert "targets" not in captured


def test_fastquery_accepts_a_saas_connection(captured):
    _connections(("james-saas", "saas"))

    result = invoke("--fastquery", "james-saas", "--computer-id", "1", "--computer-id", "2", "true")

    assert result.exit_code == 0, result.output
    [target] = captured["targets"]
    assert target.connection == "james-saas"
    assert target.computer_ids == (1, 2)


def test_setup_fastquery_offers_rest_and_saas(captured, monkeypatch):
    import bigfix_remote_session_relevance

    calls: list[dict] = []

    def fake_run_setup(path=None, **kwargs):
        calls.append({"path": path, **kwargs})
        return 0

    monkeypatch.setattr(bigfix_remote_session_relevance, "run_setup", fake_run_setup)

    result = invoke("--setup-fastquery")

    assert result.exit_code == 0, result.output
    assert calls == [{"path": None, "backends": ("rest", "saas")}]
    assert "targets" not in captured


def test_setup_fastquery_failure_is_its_exit_code(captured, monkeypatch):
    import bigfix_remote_session_relevance

    monkeypatch.setattr(bigfix_remote_session_relevance, "run_setup", lambda **kwargs: 64)

    result = invoke("--setup-fastquery")

    assert result.exit_code == 64


def test_fastquery_output_is_labelled(captured, lab_connection):
    """Even one answering computer gets a header: the reader needs to know which."""
    captured["results"] = [result_for("web-01", ["Linux"], transport="fastquery")]

    result = invoke("--fastquery", "lab", "--computer-id", "11", "name of operating system")

    assert result.exit_code == 0, result.output
    assert "== fastquery:web-01" in result.stdout


def test_update_inventory_skips_fastquery_results(captured, tmp_path, monkeypatch):
    """A computer's name is not an inventory host, even when the two match."""
    _connections(("lab", "rest"))
    platform_calls = _spy_on_update_inventory_platform(monkeypatch)
    arch_calls = _spy_on_update_inventory_arch(monkeypatch)
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text(
        '[hosts.web-01]\ntransport = "ssh"\n\n'
        '[hosts.fleet]\ntransport = "fastquery"\nconnection = "lab"\ncomputer_ids = [1]\n',
        encoding="utf-8",
    )
    captured["results"] = [
        ClientRelevanceResult(
            host="web-01",
            transport="fastquery",
            client_relevance="true",
            platform="windows",
            arch="x86_64",
        )
    ]

    result = invoke("--inventory", str(inventory), "true")

    assert result.exit_code == 0, result.output
    assert platform_calls == [] and arch_calls == []


def test_malformed_connection_config_names_its_cause(captured):
    """Same advice, plus why: a broken file is not fixed by guessing."""
    import os
    from pathlib import Path

    Path(os.environ["BFRSR_CONFIG"]).write_text("[[connections]\nname = ", encoding="utf-8")

    result = invoke("--fastquery", "lab", "--computer-id", "1", "true")

    assert result.exit_code == USAGE_EXIT_CODE
    message = result.stderr.strip()
    assert "cannot parse" in message
    # Setup cannot repair a file it would have to parse first.
    assert "--setup-fastquery" not in message
    assert "targets" not in captured


# --- Fast Query client context ------------------------------------------------


@pytest.mark.parametrize(
    ("flags", "expected"),
    [([], None), (["--use-client-context"], True), (["--no-use-client-context"], False)],
)
def test_fastquery_client_context_reaches_the_target(captured, lab_connection, flags, expected):
    result = invoke("--fastquery", "lab", "--computer-id", "1", *flags, "true")

    assert result.exit_code == 0, result.output
    assert captured["targets"][0].use_client_context is expected


@pytest.mark.parametrize("flag", ["--use-client-context", "--no-use-client-context"])
def test_client_context_flag_needs_a_fastquery_target(captured, flag):
    result = invoke("--local", flag, "true")

    assert result.exit_code == USAGE_EXIT_CODE
    assert flag in result.stderr
    assert "--fastquery" in result.stderr
    assert "targets" not in captured


def test_client_context_flag_needs_a_fastquery_host_in_the_inventory(captured, tmp_path):
    """Nothing in the run could use it, so it is a mistake, not a no-op."""
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text('[hosts.box]\ntransport = "ssh"\n', encoding="utf-8")

    result = invoke("--inventory", str(inventory), "--use-client-context", "true")

    assert result.exit_code == USAGE_EXIT_CODE
    assert "--use-client-context" in result.stderr
    assert "targets" not in captured


def test_client_context_flag_fills_in_inventory_fastquery_hosts(captured, tmp_path):
    """The flag sets fastquery hosts that say nothing; a host's own value wins."""
    inventory = tmp_path / "remote_clients.toml"
    inventory.write_text(
        '[hosts.fleet]\ntransport = "fastquery"\nconnection = "lab"\ncomputer_ids = [1]\n\n'
        '[hosts.own]\ntransport = "fastquery"\nconnection = "lab"\ncomputer_ids = [2]\n'
        "use_client_context = false\n\n"
        '[hosts.box]\ntransport = "ssh"\n',
        encoding="utf-8",
    )

    result = invoke("--inventory", str(inventory), "--use-client-context", "true")

    assert result.exit_code == 0, result.output
    by_name = {t.name: t.use_client_context for t in captured["targets"]}
    assert by_name == {"fleet": True, "own": False, "box": None}


def test_client_context_flag_alone_fails_before_first_run_discovery(
    captured, tmp_path, monkeypatch
):
    """With no inventory anywhere nothing could supply a Fast Query target, so
    the flag is refused before first-run discovery probes and writes anything."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module, "find_inventory_path", lambda: None)
    user_inventory = tmp_path / "home" / ".bigfix" / "remote_clients.toml"
    monkeypatch.setattr(cli_module, "user_inventory_path", lambda: user_inventory)
    calls: list = []
    _fake_discovery(monkeypatch, {"local": {"transport": "local", "qna_version": []}}, calls)

    result = invoke("--use-client-context", "true")

    assert result.exit_code == USAGE_EXIT_CODE
    assert "--use-client-context" in result.stderr
    assert calls == []
    assert not user_inventory.exists()


# --- decoded answers on the terminal (#62) ----------------------------------


def test_plain_output_keeps_each_decoded_answer_on_one_line(captured):
    captured["results"] = [result_for("h0", ["a%b", "x\ny"])]

    result = invoke("--local", "true")

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == ["a%b", "x%0ay"]


def test_json_output_carries_the_decoded_answer(captured):
    captured["results"] = [result_for("h0", ["x\ny"])]

    result = invoke("--local", "--json", "true")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[0]["answers"] == ["x\ny"]


def test_diff_escapes_control_characters(captured):
    captured["results"] = [result_for(f"h{i}", ["x\ny"]) for i in range(2)]

    diff = invoke("--container", "a", "--container", "b", "--diff", "true")

    assert diff.exit_code == 0, diff.output
    assert "x%0ay" in diff.stdout
    assert "x\ny" not in diff.stdout
