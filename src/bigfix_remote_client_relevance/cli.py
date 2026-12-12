"""Command line interface.

This module is the single sanctioned stdout writer in the package (see
DESIGN.md § Output convention). The split it maintains is deliberate and
load-bearing:

* **stdout** carries the result payload and nothing else — the ``--json``
  documents, or the plain-text answers. It stays machine-readable even when the
  run fails, so ``... --json | jq`` works unconditionally.
* **stderr** carries logs, diagnostics, and human-facing error summaries, at a
  level chosen by ``-v`` / ``-vv``.

That is exactly the discipline a stdio MCP server needs, which is why it is
enforced here rather than left to convention.
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
import logging
import sys
from pathlib import Path
from typing import Annotated, NoReturn
from urllib.parse import urlparse

import typer

from bigfix_remote_client_relevance.bootstrap.targets import KNOWN_TARGETS
from bigfix_remote_client_relevance.discovery import find_or_discover_inventory, run_auto_discovery
from bigfix_remote_client_relevance.inventory import (
    EmptyInventoryError,
    InventoryError,
    load_inventory,
    update_inventory_arch,
    update_inventory_platform,
)
from bigfix_remote_client_relevance.inventory_paths import find_inventory_path, user_inventory_path
from bigfix_remote_client_relevance.orchestrate import (
    DEFAULT_MAX_PARALLEL,
    DEFAULT_PULL_PARALLEL,
    EXIT_QNA,
    Target,
    count_work,
    evaluate_client_relevance,
    evaluate_client_relevance_stream,
    require_fastquery_connection,
    worst_exit_code,
)
from bigfix_remote_client_relevance.render import (
    display_answer,
    display_error,
)
from bigfix_remote_client_relevance.render import (
    format_result as _render_one_plain,
)
from bigfix_remote_client_relevance.render import (
    label as _label,
)
from bigfix_remote_client_relevance.results import ClientRelevanceResult
from bigfix_remote_client_relevance.serialize import (
    RESULT_JSON_SCHEMA,
    result_to_dict,
    results_to_dicts,
)
from bigfix_remote_client_relevance.ssh_discovery import run_ssh_discovery
from bigfix_remote_client_relevance.transports.ssh import ssh_unavailable_reason

logger = logging.getLogger(__name__)

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Evaluate BigFix client relevance on remote endpoints and in containers.",
)

# sysexits(3) EX_USAGE. Deliberately not 2, which is EXIT_QNA: a consumer
# shelling out to this CLI has to be able to tell a bad invocation from a
# qna failure on the target.
USAGE_EXIT_CODE = 64

# Implied when no target is given and find_inventory_path() locates one --
# see the `not any(modes)` branch in `evaluate`.


def _configure_logging(verbosity: int, *, quiet: bool = False) -> None:
    """Send logs to stderr, leaving stdout free for the payload.

    Adds a handler rather than replacing the package's ``NullHandler``: the
    library's own configuration is left intact, and only the level this
    application wants is applied.

    Defaults to INFO, not WARNING: every slow first-time operation -- a qna
    artifact download, a container image pull, an image getting a missing
    library or foreign architecture installed while it's prepped -- already
    logs its own start (and, for most, its finish) at INFO. Without that
    visible by default, a first run against a fresh image or a new qna
    version looks hung for however long that download or pull actually takes,
    with nothing on stderr to say otherwise. ``--quiet`` restores the old
    warnings-only silence, for scripted or automated invocations that don't
    want it.
    """
    if quiet:
        level = logging.WARNING
    else:
        level = {0: logging.INFO}.get(verbosity, logging.DEBUG)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)-7s %(name)s: %(message)s"))
    package_logger = logging.getLogger("bigfix_remote_client_relevance")
    package_logger.addHandler(handler)
    package_logger.setLevel(level)


def _print_schema(value: bool) -> None:
    """Print the result JSON Schema and exit, before any argument validation.

    Eager, so `--schema` needs no target and no relevance: it describes the
    output shape rather than producing one. A flag rather than a subcommand
    because this app has exactly one command -- adding a second would force an
    `evaluate` verb into every existing invocation.
    """
    if not value:
        return
    typer.echo(json.dumps(RESULT_JSON_SCHEMA, indent=2))
    raise typer.Exit(0)


def _fail(message: str) -> NoReturn:
    """Report a usage problem on stderr and exit."""
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(USAGE_EXIT_CODE)


def _fail_client_context_without_fastquery(use_client_context: bool) -> NoReturn:
    flag = "--use-client-context" if use_client_context else "--no-use-client-context"
    _fail(
        f"{flag} only applies to Fast Query targets: --fastquery, or a fastquery host in --inventory"
    )


def _read_client_relevance(inline: list[str], from_file: Path | None) -> str:
    if from_file is not None:
        if inline:
            _fail("give the client relevance either inline or with --client-relevance-file")
        try:
            # Files are read as UTF-8 without a BOM, matching what qna expects.
            return from_file.read_text(encoding="utf-8-sig")
        except OSError as exc:
            _fail(f"could not read {from_file}: {exc}")
    if not inline:
        _fail("no client relevance given (pass it inline or with --client-relevance-file)")
    return " ".join(inline)


def _diff_key(result: ClientRelevanceResult) -> tuple[object, ...]:
    """What makes two results the same answer.

    The answer *type* counts: an inspector returning 1 as an integer on one
    platform and a string on another is exactly the difference this tool
    exists to find. ``raw_qna_output`` deliberately does not — it carries
    timings and paths that differ between identical answers and would defeat
    the collapse. Neither does the qna version, which identifies a member
    rather than an answer.
    """
    return (
        result.error_kind,
        result.error,
        tuple(result.answers),
        tuple(result.answer_types),
    )


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _render_diff(results: list[ClientRelevanceResult]) -> str:
    """Group results by answer, so disagreement is what stands out."""
    groups: dict[tuple[object, ...], list[ClientRelevanceResult]] = {}
    for result in results:
        groups.setdefault(_diff_key(result), []).append(result)

    # Majority first, ties broken by first appearance so the output is stable.
    order = sorted(
        groups.items(),
        key=lambda item: (-len(item[1]), results.index(item[1][0])),
    )

    lines: list[str] = []
    for index, (_key, members) in enumerate(order, start=1):
        if lines:
            lines.append("")
        if len(order) == 1:
            lines.append(f"== all targets agree ({len(members)})")
        else:
            lines.append(f"== group {index} ({_plural(len(members), 'target')})")
        lines.extend(f"-- {_label(member)}" for member in members)
        first = members[0]
        lines.extend(display_answer(answer) for answer in first.answers)
        if first.error:
            lines.append(f"!! {first.error_kind}: {display_error(first.error)}")
    return "\n".join(lines)


# Long enough for a typical qna error, short enough that the recap stays a recap;
# the full text is in that target's own section above it.
_SUMMARY_ANSWER_CHARS = 120


def _summary_answer(result: ClientRelevanceResult) -> str:
    """One line standing for a group's shared answer."""
    if result.error:
        text = f"!! {result.error_kind}: {display_answer(' '.join(result.error.split()))}"
    else:
        text = " | ".join(display_answer(answer) for answer in result.answers) or "(no answers)"
    if len(text) > _SUMMARY_ANSWER_CHARS:
        text = text[: _SUMMARY_ANSWER_CHARS - 1] + "…"
    return text


def _render_summary(results: list[ClientRelevanceResult]) -> str:
    """Recap a streamed run with identical answers collapsed, majority first.

    Empty when nothing collapses: every group would be a single target, and
    the recap would only repeat the sections already printed above it.
    """
    groups: dict[tuple[object, ...], list[ClientRelevanceResult]] = {}
    for result in results:
        groups.setdefault(_diff_key(result), []).append(result)
    if len(groups) == len(results):
        return ""

    order = sorted(
        groups.values(),
        key=lambda members: (-len(members), results.index(members[0])),
    )
    distinct = "answer" if len(groups) == 1 else "answers"
    lines = [f"== summary: {_plural(len(results), 'result')}, {len(groups)} distinct {distinct}"]
    for members in order:
        lines.append(f"{len(members)}× {_summary_answer(members[0])}")
        lines.append("    " + ", ".join(_label(member) for member in members))
    return "\n".join(lines)


def _summarize_failures(results: list[ClientRelevanceResult]) -> None:
    for result in results:
        if result.error_kind is not None:
            logger.error(
                "%s: %s (%s)", result.host, display_error(result.error or ""), result.error_kind
            )


def _update_inventory(
    inventory: Path,
    inventory_targets: list[Target],
    results: list[ClientRelevanceResult],
) -> None:
    """Write a probed or corrected `platform`/`arch` back for each inventory host.

    Compares each result's (possibly probed, possibly corrected) platform and
    arch against what that host's *original* Target carried before the run,
    so an already-correct entry is never rewritten and a --qna-version
    fan-out over multiple versions never writes the same host twice. The two
    fields are tracked (and written) independently -- a host can need one
    updated and not the other. Best-effort: a write failure (e.g. the file
    became read-only mid-run) is logged, not raised -- one host's config
    problem must not turn a successful evaluation into a failed command.
    """
    # Fast Query results are named after the computers that answered, not
    # after any inventory host, and carry no probed platform or arch anyway.
    results = [result for result in results if result.transport != "fastquery"]
    configured_platform = {target.name: target.platform for target in inventory_targets}
    configured_arch = {target.name: target.arch for target in inventory_targets}
    written_platform: set[str] = set()
    written_arch: set[str] = set()
    for result in results:
        host = result.host
        if host not in configured_platform:
            continue
        if (
            host not in written_platform
            and result.platform is not None
            and result.platform != configured_platform[host]
        ):
            try:
                update_inventory_platform(inventory, host, result.platform)
            except InventoryError as exc:
                logger.warning("could not update platform for %s in %s: %s", host, inventory, exc)
            else:
                written_platform.add(host)
        if (
            host not in written_arch
            and result.arch is not None
            and result.arch != configured_arch[host]
        ):
            try:
                update_inventory_arch(inventory, host, result.arch)
            except InventoryError as exc:
                logger.warning("could not update arch for %s in %s: %s", host, inventory, exc)
            else:
                written_arch.add(host)


def _auto_discover(path: Path | None = None) -> list[str]:
    """Run discovery against ``path`` (~/.bigfix/remote_clients.toml); return hosts added."""
    path = path if path is not None else user_inventory_path()
    try:
        added = run_auto_discovery(path)
    except InventoryError as exc:
        _fail(str(exc))
    if added:
        logger.warning("auto-discovery added %s to %s", ", ".join(added), path)
    else:
        logger.warning("auto-discovery found nothing new to add to %s", path)
    return added


def _first_run_discover(path: Path) -> list[str]:
    logger.info("no remote_clients.toml found; running first-run auto-discovery")
    return _auto_discover(path)


def _setup_fastquery() -> int:
    """bigfix-remote-session-relevance's setup wizard, limited to the Fast Query backends.

    Here because `uvx bigfix-remote-client-relevance` puts only this
    package's own commands on PATH, so its `--setup` is out of reach.
    """
    import bigfix_remote_session_relevance

    return bigfix_remote_session_relevance.run_setup(backends=("rest", "saas"))


def _interactive() -> bool:
    """stdin and stderr are both a terminal, so a person can answer a prompt."""
    return sys.stdin.isatty() and sys.stderr.isatty()


def _ask(prompt: str) -> str:
    try:
        return str(typer.prompt(prompt, default="", show_default=False, prompt_suffix="", err=True))
    except typer.Abort as exc:  # Ctrl-D / Ctrl-C at the prompt
        raise EOFError from exc


def _tell(line: str) -> None:
    typer.echo(line, err=True)


def _auto_discover_ssh() -> list[str]:
    """Interactive SSH discovery into ~/.bigfix/remote_clients.toml; return hosts added."""
    if not _interactive():
        _fail(
            "--auto-discovery-ssh asks which hosts to try, so it needs a terminal "
            "on stdin and stderr"
        )
    path = user_inventory_path()
    try:
        added = run_ssh_discovery(path, ask=_ask, tell=_tell)
    except InventoryError as exc:
        _fail(str(exc))
    if added:
        logger.warning("auto-discovery added %s to %s", ", ".join(added), path)
    elif ssh_unavailable_reason() is None:
        # Otherwise run_ssh_discovery has said why it skipped; "added nothing"
        # would read as though it had looked.
        logger.warning("SSH auto-discovery added nothing to %s", path)
    return added


@app.command()
def evaluate(
    args: Annotated[
        list[str] | None,
        typer.Argument(
            metavar="[HOST] [CLIENT_RELEVANCE]",
            help=(
                "SSH host followed by the client relevance; with --local, "
                "--container or --inventory, just the client relevance."
            ),
        ),
    ] = None,
    client_relevance_file: Annotated[
        Path | None,
        typer.Option(
            "--client-relevance-file",
            "-f",
            help="Read the client relevance from a UTF-8 file.",
        ),
    ] = None,
    local: Annotated[
        bool, typer.Option("--local", help="Evaluate against a local qna binary.")
    ] = False,
    container: Annotated[
        list[str] | None,
        typer.Option(
            "--container",
            metavar="IMAGE",
            help="Evaluate inside a container image. Repeatable, and composes with --inventory.",
        ),
    ] = None,
    online_evaluator: Annotated[
        str | None,
        typer.Option(
            "--online-evaluator",
            metavar="URL",
            help=(
                "Evaluate via a hosted HTTP relevance API speaking the "
                "/api/relevance/evaluate contract (reverse-engineered from "
                "https://developer.bigfix.com/relevance/evaluate/), e.g. "
                "--online-evaluator https://developer.bigfix.com. This sends the "
                "client relevance to a third-party service over the network -- "
                "there is no default URL, so this is always an explicit choice. "
                "Composes with --inventory, like --container; cannot pin a qna "
                "version."
            ),
        ),
    ] = None,
    fastquery: Annotated[
        str | None,
        typer.Option(
            "--fastquery",
            metavar="CONNECTION",
            help=(
                "Evaluate on managed endpoints with BigFix Fast Query, through the "
                "named REST or BigFix SaaS connection in bigfix-remote-session-relevance's config "
                "($BFRSR_CONFIG or ~/.bigfix/.remote_session_connections.toml). "
                "Needs --computer-id and/or --computer-query; one result per "
                "computer (on SaaS, one query per computer, each in the console's "
                "query history). Uses each endpoint's installed agent, so it cannot "
                "pin a qna version. Composes with --inventory."
            ),
        ),
    ] = None,
    computer_id: Annotated[
        list[int] | None,
        typer.Option(
            "--computer-id",
            metavar="ID",
            help="BigFix computer ID for --fastquery. Repeatable.",
        ),
    ] = None,
    computer_query: Annotated[
        str | None,
        typer.Option(
            "--computer-query",
            metavar="SESSION_RELEVANCE",
            help=(
                "Session relevance selecting computers for --fastquery, e.g. "
                "'bes computers whose (name of it starts with \"web\")'; the server "
                "resolves it with `ids of (...)`."
            ),
        ),
    ] = None,
    use_client_context: Annotated[
        bool | None,
        typer.Option(
            "--use-client-context/--no-use-client-context",
            help=(
                "Evaluate Fast Query in the agent's client context (fixlet and "
                "site inspectors available) instead of the default qna-like "
                "context. Needs a server whose ClientQuery API supports "
                "UseClientContext (BESAPI 11.0.7.61 has it). With --inventory, "
                "sets the fastquery hosts that don't set their own."
            ),
        ),
    ] = None,
    setup_fastquery: Annotated[
        bool,
        typer.Option(
            "--setup-fastquery",
            help=(
                "Add a REST or SaaS connection for --fastquery to bigfix-remote-session-"
                "relevance's config, interactively."
            ),
        ),
    ] = False,
    inventory: Annotated[
        Path | None,
        typer.Option(
            "--inventory",
            help=(
                "Evaluate across the hosts in a remote_clients.toml file. Implied "
                "when no target is given and one is found in the current "
                "directory, ~/.bigfix/, or the all-users config directory, in "
                "that order."
            ),
        ),
    ] = None,
    auto_discovery: Annotated[
        bool,
        typer.Option(
            "--auto-discovery",
            help=(
                "Try --local (installed and downloaded qna), the developer.bigfix.com "
                "online evaluator and, with docker or podman running, debian- and "
                "rhel-family containers per architecture (already-pulled images "
                "first), and add each one that works to "
                "~/.bigfix/remote_clients.toml. Happens automatically on first "
                "run when no remote_clients.toml exists anywhere."
            ),
        ),
    ] = False,
    auto_discovery_ssh: Annotated[
        bool,
        typer.Option(
            "--auto-discovery-ssh",
            help=(
                "List SSH hosts from ~/.ssh/config and ~/.ssh/known_hosts that "
                "aren't in ~/.bigfix/remote_clients.toml yet, ask which to try, "
                "and add each picked one that works. Nothing is contacted before "
                "it's picked; picking a host with no known host key also accepts "
                "its key into ~/.ssh/known_hosts. A refused login asks which "
                "username to use. Needs a terminal."
            ),
        ),
    ] = False,
    update_inventory: Annotated[
        bool,
        typer.Option(
            "--update-inventory/--no-update-inventory",
            help=(
                "Write a probed or corrected `platform`/`arch` back into "
                "--inventory's remote_clients.toml, so future runs skip the probe "
                "and a wrong entry stops failing silently forever."
            ),
        ),
    ] = True,
    rebuild_image: Annotated[
        bool,
        typer.Option(
            "--rebuild-image",
            help="Force a fresh prepared container image instead of reusing a cached one.",
        ),
    ] = False,
    auto_setup: Annotated[
        bool,
        typer.Option(
            "--auto-setup/--no-auto-setup",
            help=(
                "Install runtime libraries a container image is missing. "
                "Turn off for air-gapped hosts."
            ),
        ),
    ] = True,
    qna_version: Annotated[
        list[str] | None,
        typer.Option(
            "--qna-version",
            help="Version spec ('11.0' or '11.0.6.137'). Repeatable to compare versions.",
        ),
    ] = None,
    user: Annotated[str | None, typer.Option("--user", help="SSH username.")] = None,
    become: Annotated[
        bool | None,
        typer.Option(
            "--become/--no-become",
            help=(
                "Run qna under sudo (root-only inspectors). Applies to SSH and "
                "--local; needs passwordless sudo, and has no effect on Windows. "
                "Defaults on for --local when this machine is macOS, since qna "
                "requires root there; pass --no-become to get the plain refusal "
                "instead."
            ),
        ),
    ] = None,
    arch: Annotated[
        list[str] | None,
        typer.Option(
            "--arch",
            help=(
                "Target architecture. Repeatable, to evaluate multiple "
                "architectures in one run (e.g. on Apple Silicon, which can "
                "run amd64 and arm64 containers simultaneously). Defaults to "
                "x86_64, the common case for BigFix clients, regardless of "
                "this host's own architecture."
            ),
        ),
    ] = None,
    engine: Annotated[
        str,
        typer.Option(
            "--engine",
            help=(
                "Container engine: auto (default, prefers docker and falls "
                "back to podman), docker, or podman."
            ),
        ),
    ] = "auto",
    platform: Annotated[
        str | None,
        typer.Option(
            "--platform",
            metavar="PLATFORM",
            help=(
                "Force the bootstrap platform instead of probing the target. "
                "Applies to targets named by flags, never to --inventory hosts."
            ),
        ),
    ] = None,
    insecure_skip_host_key_check: Annotated[
        bool,
        typer.Option(
            "--insecure-skip-host-key-check",
            help=(
                "Do not verify the SSH host key. Removes protection against "
                "interception; for throwaway lab endpoints only."
            ),
        ),
    ] = False,
    max_parallel: Annotated[
        int, typer.Option("--max-parallel", help="Cap on concurrent evaluations.")
    ] = DEFAULT_MAX_PARALLEL,
    pull_parallel: Annotated[
        int,
        typer.Option(
            "--pull-parallel",
            help=(
                "Cap on concurrent image pulls and builds. Lower than "
                "--max-parallel because pulls are far more expensive."
            ),
        ),
    ] = DEFAULT_PULL_PARALLEL,
    timeout: Annotated[
        float, typer.Option("--timeout", help="Per-evaluation timeout in seconds.")
    ] = 30.0,
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit one JSON document per (target x version).")
    ] = False,
    as_jsonl: Annotated[
        bool,
        typer.Option(
            "--jsonl",
            help=(
                "Like --json, but one compact JSON object per line, written as "
                "each target answers instead of all at once."
            ),
        ),
    ] = False,
    diff: Annotated[
        bool,
        typer.Option(
            "--diff",
            help="Collapse identical answers and show where targets disagree.",
        ),
    ] = False,
    verbose: Annotated[
        int,
        typer.Option(
            "--verbose",
            "-v",
            count=True,
            help=(
                "Progress (downloads, image pulls, image prep) is already shown "
                "by default; -v adds full debug detail."
            ),
        ),
    ] = 0,
    quiet: Annotated[
        bool,
        typer.Option(
            "--quiet",
            "-q",
            help="Suppress progress messages, back to warnings/errors only.",
        ),
    ] = False,
    schema: Annotated[
        bool,
        typer.Option(
            "--schema",
            is_eager=True,
            callback=_print_schema,
            help="Print the JSON Schema for --json/--jsonl results and exit.",
        ),
    ] = False,
) -> None:
    """Evaluate a BigFix client-relevance expression and print the answers."""
    _configure_logging(verbose, quiet=quiet)
    args = args or []
    qna_version = qna_version or []
    container = container or []
    # x86_64, not this host's own architecture: the common case for BigFix
    # clients, on Apple Silicon included -- an explicit --arch (or an
    # inventory host's own `arch`) is how anyone wanting arm64 opts in.
    arch_list = arch or ["x86_64"]

    if setup_fastquery:
        code = _setup_fastquery()
        if code or (not args and client_relevance_file is None):
            raise typer.Exit(code)

    if auto_discovery_ssh:
        _auto_discover_ssh()
    if auto_discovery:
        _auto_discover()
    if (auto_discovery or auto_discovery_ssh) and not args and client_relevance_file is None:
        # Discovery on its own is a complete invocation.
        raise typer.Exit(0)

    # --container, --online-evaluator and --inventory compose: a fleet plus an
    # ad-hoc extra target is a normal thing to want. --local is still on its own.
    if local and (container or online_evaluator or inventory):
        _fail("--local cannot be combined with --container, --online-evaluator or --inventory")
    if fastquery and (local or container or online_evaluator or qna_version):
        # Fast Query endpoints evaluate with their installed agent, so a
        # version can never be pinned; the other modes are kept apart so a
        # per-computer result set is never mixed into a version comparison.
        _fail(
            "--fastquery cannot be combined with --local, --container, "
            "--online-evaluator or --qna-version"
        )
    if (computer_id or computer_query) and not fastquery:
        _fail("--computer-id and --computer-query only apply to --fastquery")
    if fastquery and not (computer_id or computer_query):
        _fail("--fastquery needs --computer-id and/or --computer-query")
    modes = [bool(local), bool(container), bool(online_evaluator), bool(inventory), bool(fastquery)]

    if platform is not None and platform not in KNOWN_TARGETS:
        _fail(f"unknown platform {platform!r}; known: {', '.join(sorted(KNOWN_TARGETS))}")

    if rebuild_image and not container:
        _fail("--rebuild-image only applies to --container targets")

    if len(arch_list) > 1 and not container:
        _fail("--arch is only repeatable for --container targets")

    if engine not in ("auto", "docker", "podman"):
        _fail(f"unknown engine {engine!r}; known: auto, docker, podman")

    if qna_version and online_evaluator:
        # Resolving a version here would spend a round trip on a spec the
        # transport can never use -- same reasoning as fastquery, which
        # orchestrate.py already refuses the same way.
        _fail(
            "--qna-version cannot be used with --online-evaluator: it evaluates on "
            "a fixed, remotely-managed environment and cannot pin a version"
        )

    if diff and (as_json or as_jsonl):
        # --json is one schema, a flat array of results, and it is the future
        # MCP tool's contract; `jq 'group_by(.answers)'` covers this case.
        # --diff can never stream anyway: the grouping needs every answer in.
        _fail("--diff renders a text summary; use --json on its own for machine-readable results")

    if as_json and as_jsonl:
        # Same records, two framings. Emitting both would put an array and
        # bare objects on the one channel that has to stay parseable.
        _fail("--json and --jsonl are two framings of the same records; pick one")

    # The full check waits until the targets are known (below), but with no
    # inventory anywhere nothing could supply a Fast Query target; refuse
    # now, before first-run discovery probes this machine and writes a file.
    if (
        use_client_context is not None
        and not fastquery
        and inventory is None
        and find_inventory_path() is None
        and not user_inventory_path().exists()
    ):
        _fail_client_context_without_fastquery(use_client_context)

    # With an explicit target mode every positional is client relevance;
    # otherwise the first positional is the SSH host.
    host: str | None = None
    if not any(modes):
        # A bare `HOST` with no relevance and a bare relevance with no target
        # look identical here, so say what a complete invocation needs --
        # unless find_inventory_path() locates a remote_clients.toml (current
        # directory, then ~/.bigfix, then the all-users config directory),
        # in which case that's obviously what was meant and there's no need
        # to spell out --inventory.
        needed = 1 if client_relevance_file else 2
        if len(args) < needed:
            if auto_discovery or auto_discovery_ssh:
                # Discovery already ran explicitly, above.
                discovered = find_inventory_path()
            else:
                # First run: nothing configured anywhere, so find out what
                # works here rather than refusing outright. Discovery leaves
                # the file behind either way -- hosts that work, or the
                # comment-only placeholder (loading it fails with a pointer
                # back here) -- so this never repeats unless --auto-discovery
                # asks. The library's helper, so other front ends get the
                # same rule; the CLI's own wrapper keeps its logging and
                # usage errors.
                discovered = find_or_discover_inventory(
                    find=find_inventory_path,
                    user_path=user_inventory_path(),
                    discover=_first_run_discover,
                )
            if discovered is not None:
                inventory = discovered
            else:
                _fail(
                    "expected a target and a client relevance, e.g. "
                    '`HOST "name of operating system"`; or choose a target with '
                    "--local, --container IMAGE, or --inventory remote_clients.toml"
                )
        else:
            host = args[0]
            args = args[1:]

    text = _read_client_relevance(args, client_relevance_file)

    # Inventory hosts carry their own platform; a global --platform would
    # silently override it, which is the guessing this tool just stopped doing.
    # Kept separate from `targets` (which also gathers --container images) so
    # the write-back below only ever touches hosts that actually came from
    # this file, by the original, pre-run platform each one had.
    inventory_targets: list[Target] = []
    targets: list[Target] = []
    if inventory is not None:
        try:
            inventory_targets = load_inventory(inventory)
        except EmptyInventoryError as exc:
            message = str(exc)
            # Only ~/.bigfix is ever written by --auto-discovery, so only
            # there is it a fix -- typically the placeholder it leaves when
            # it finds nothing.
            if inventory.resolve() == user_inventory_path().resolve():
                message += (
                    "; add hosts by hand, or, once whatever kept auto-discovery "
                    "from finding any is fixed (e.g. the BigFix client installed, "
                    "docker or podman running, network access), run "
                    "--auto-discovery again"
                )
            _fail(message)
        except InventoryError as exc:
            _fail(str(exc))
        if use_client_context is not None:
            # Fills in, never overrides: a host that set its own value
            # (true or false) said so on purpose.
            inventory_targets = [
                dataclasses.replace(target, use_client_context=use_client_context)
                if target.kind == "fastquery" and target.use_client_context is None
                else target
                for target in inventory_targets
            ]
        if update_inventory:
            # Only an updatable inventory host is worth online_evaluator's
            # arch probe -- a real network round trip whose only
            # payoff is a value to persist (see orchestrate.py's arch-probe
            # block). --no-update-inventory means a probed value would just
            # be thrown away, so it stays False there, same as any ad hoc
            # target built below.
            inventory_targets = [
                dataclasses.replace(target, inventory_backed=True) for target in inventory_targets
            ]
        targets.extend(inventory_targets)
    targets.extend(
        Target(
            kind="container",
            name=image if len(arch_list) == 1 else f"{image}@{target_arch}",
            image=image,
            arch=target_arch,
            engine=engine,
            platform=platform,
            rebuild_image=rebuild_image,
            auto_setup=auto_setup,
        )
        for image, target_arch in itertools.product(container, arch_list)
    )
    if online_evaluator:
        targets.append(
            Target(
                kind="online_evaluator",
                name=urlparse(online_evaluator).hostname or online_evaluator,
                base_url=online_evaluator,
            )
        )
    if fastquery:
        targets.append(
            Target(
                kind="fastquery",
                name=fastquery,
                connection=fastquery,
                computer_ids=tuple(computer_id or ()),
                computer_query=computer_query,
                use_client_context=use_client_context,
            )
        )
    # Only the ad hoc --fastquery target is checked up front: it is the whole
    # run, so failing fast beats a one-line failed result. An inventory
    # entry is left to the orchestrator, which reports it as that host's
    # failure and still runs every other host.
    if fastquery:
        try:
            require_fastquery_connection(fastquery)
        except ValueError as exc:
            _fail(str(exc))
    if local:
        # `become` stays whatever the caller passed (True/False/unspecified);
        # default_transport_factory is where an unspecified value resolves,
        # since inventory-loaded local targets need the same macOS-aware
        # default and shouldn't need that logic duplicated here.
        targets = [Target(kind="local", name="local", platform=platform, become=become)]
    elif host is not None:
        targets = [
            Target(
                kind="ssh",
                name=host,
                user=user,
                become=become,
                platform=platform,
                verify_host_key=not insecure_skip_host_key_check,
            )
        ]

    # Checked once the targets are known rather than with the --computer-*
    # flags above: an implied inventory is only found by now, and one with no
    # fastquery host could not use the flag either. A no-op flag would let
    # someone believe they compared the two contexts when they did not.
    if use_client_context is not None and not any(t.kind == "fastquery" for t in targets):
        _fail_client_context_without_fastquery(use_client_context)

    # --json and --diff are the whole-set views -- one array, and a grouping
    # that only exists once every answer is in -- so they alone wait for the
    # full fan-out. Plain text and --jsonl are both per-result framings and
    # can emit as each target answers, so a slow SSH endpoint stops holding
    # up the containers that already finished.
    stream = not as_json and not diff
    # Decided before the run rather than from len(results), so the streaming
    # path labels its first section the same way the batch path would. A
    # Fast Query target is one unit of work but answers per computer, so it
    # always labels: there is no telling in advance how many will answer.
    labelled = count_work(targets, qna_version or None) > 1 or any(
        target.kind == "fastquery" for target in targets
    )

    def _render_streamed(result: ClientRelevanceResult) -> str:
        if as_jsonl:
            # Compact and newline-free: one record per line is the whole
            # contract a line-oriented reader depends on.
            return json.dumps(result_to_dict(result), separators=(",", ":"))
        return _render_one_plain(result, labelled=labelled)

    async def _run() -> list[ClientRelevanceResult]:
        if not stream:
            return await evaluate_client_relevance(
                text,
                targets,
                qna_version=qna_version or None,
                max_parallel=max_parallel,
                pull_parallel=pull_parallel,
                timeout_s=timeout,
            )
        collected: list[ClientRelevanceResult] = []
        async for result in evaluate_client_relevance_stream(
            text,
            targets,
            qna_version=qna_version or None,
            max_parallel=max_parallel,
            pull_parallel=pull_parallel,
            timeout_s=timeout,
        ):
            collected.append(result)
            line = _render_streamed(result)
            if line:
                typer.echo(line)
        return collected

    results = asyncio.run(_run())

    if stream and not as_jsonl and labelled:
        summary = _render_summary(results)
        if summary:
            typer.echo("")
            typer.echo(summary)

    _summarize_failures(results)

    if inventory is not None and update_inventory and inventory_targets:
        _update_inventory(inventory, inventory_targets, results)

    if not stream:
        payload = (
            json.dumps(results_to_dicts(results), indent=2) if as_json else _render_diff(results)
        )
        if payload:
            typer.echo(payload)

    raise typer.Exit(worst_exit_code(results) if results else EXIT_QNA)


def main() -> None:
    """Console-script entry point.

    This must go through the Typer app rather than calling the command function
    directly: pointing ``[project.scripts]`` at the decorated command skips
    argument parsing entirely, so even ``--help`` would raise.
    """
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
