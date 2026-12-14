"""Human-readable rendering, available without importing the CLI.

An MCP server wants the same text the CLI prints for its ``content`` block.
Keeping it here rather than in ``cli.py`` means getting it does not drag in
``typer``.
"""

from __future__ import annotations

import ast
import inspect

from bigfix_remote_client_relevance import render
from bigfix_remote_client_relevance.render import format_result, format_results
from bigfix_remote_client_relevance.results import ClientRelevanceResult


def make_result(**overrides) -> ClientRelevanceResult:
    defaults = {"host": "local", "transport": "local", "client_relevance": "now", "answers": ["42"]}
    defaults.update(overrides)
    return ClientRelevanceResult(**defaults)


def test_render_module_does_not_depend_on_the_cli_stack():
    """The whole point of the move: no typer, no click, no cli import.

    Checked against the parsed imports rather than the raw text, so the module
    docstring stays free to explain *why* typer is absent.
    """
    tree = ast.parse(inspect.getsource(render))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)

    assert not any(name.split(".")[0] in {"typer", "click"} for name in imported)
    assert "bigfix_remote_client_relevance.cli" not in imported


# --- single results ---------------------------------------------------------


def test_unlabelled_result_is_just_its_answers():
    assert format_result(make_result(answers=["a", "b"])) == "a\nb"


def test_labelled_result_gets_a_header():
    assert format_result(make_result(), labelled=True) == "== local\n42"


def test_error_is_rendered_after_the_answers():
    text = format_result(make_result(answers=[], error="no such property", error_kind="relevance"))

    assert text == "!! relevance: no such property"


def test_ssh_host_is_qualified_by_its_transport():
    text = format_result(make_result(host="192.168.4.115", transport="ssh"), labelled=True)

    assert text.startswith("== ssh:192.168.4.115")


def test_ssh_label_carries_the_platform_and_version():
    text = format_result(
        make_result(host="win11", transport="ssh", platform="windows", qna_version="11.0.6.137"),
        labelled=True,
    )

    assert text.startswith("== ssh:windows:win11 (qna 11.0.6.137)")


def test_local_label_carries_the_platform():
    """A qna_version fan-out can turn one local target into several results;
    without the platform they'd all print the same bare '== local'."""
    text = format_result(make_result(platform="macos"), labelled=True)

    assert text.startswith("== local:macos\n")


def test_local_label_omits_the_platform_when_unknown():
    text = format_result(make_result(), labelled=True)

    assert text.startswith("== local\n")


def test_local_label_puts_platform_between_transport_and_host_name():
    """transport:platform:host -- not ssh's transport:host:platform, since an
    inventory's local entry name carries no hint it's `local` on its own."""
    text = format_result(
        make_result(host="this-mac-qna", platform="macos", qna_version="10.0.16.61"),
        labelled=True,
    )

    assert text.startswith("== local:macos:this-mac-qna (qna 10.0.16.61)\n")


def test_local_label_still_leads_with_the_transport_when_platform_is_unknown():
    text = format_result(make_result(host="this-mac-builtin"), labelled=True)

    assert text.startswith("== local:this-mac-builtin\n")


def test_container_label_keeps_its_own_host_shape():
    text = format_result(
        make_result(host="container:ubuntu:22.04@x86_64", transport="container", platform="ubuntu"),
        labelled=True,
    )

    assert text.startswith("== container:ubuntu:22.04@x86_64\n")


def test_an_already_qualified_ssh_host_is_not_double_prefixed():
    text = format_result(make_result(host="ssh:box", transport="ssh"), labelled=True)

    assert text.startswith("== ssh:box\n")


# --- arch suffix: local, ssh, and online_evaluator only ---------------------


def test_local_label_appends_arch_when_known():
    text = format_result(
        make_result(host="this-mac", platform="macos", arch="arm64"), labelled=True
    )

    assert text.startswith("== local:macos:this-mac@arm64\n")


def test_local_label_omits_arch_when_unknown():
    text = format_result(make_result(host="this-mac", platform="macos"), labelled=True)

    assert text.startswith("== local:macos:this-mac\n")
    assert "@" not in text.splitlines()[0]


def test_ssh_label_appends_arch_when_known():
    text = format_result(
        make_result(host="0.0.0.0", transport="ssh", platform="windows", arch="x86_64"),
        labelled=True,
    )

    assert text.startswith("== ssh:windows:0.0.0.0@x86_64\n")


def test_online_evaluator_label_appends_arch_when_known():
    text = format_result(
        make_result(host="web-eval-rhel", transport="online_evaluator", arch="x86_64"),
        labelled=True,
    )

    assert text.startswith("== web-eval-rhel@x86_64\n")


def test_online_evaluator_label_omits_arch_when_unknown():
    text = format_result(
        make_result(host="web-eval-rhel", transport="online_evaluator"), labelled=True
    )

    assert text.startswith("== web-eval-rhel\n")
    assert "@" not in text.splitlines()[0]


def test_arch_suffix_precedes_the_qna_version():
    text = format_result(
        make_result(
            host="this-mac",
            platform="macos",
            arch="arm64",
            qna_version="11.0.6.137",
        ),
        labelled=True,
    )

    assert text.startswith("== local:macos:this-mac@arm64 (qna 11.0.6.137)\n")


def test_fastquery_does_not_get_an_arch_suffix():
    """Only local, ssh, and online_evaluator were asked for the @arch suffix."""
    text = format_result(
        make_result(host="deployment", transport="fastquery", arch="x86_64"), labelled=True
    )

    assert text.startswith("== fastquery:deployment\n")
    assert "@" not in text.splitlines()[0]


def test_container_arch_is_not_doubled():
    """Container already bakes its arch into the host string; must not double it."""
    text = format_result(
        make_result(host="container:ubuntu:22.04@x86_64", transport="container", arch="x86_64"),
        labelled=True,
    )

    assert text.startswith("== container:ubuntu:22.04@x86_64\n")
    assert text.count("@") == 1


# --- fan-outs ---------------------------------------------------------------


def test_a_single_result_is_not_labelled():
    assert format_results([make_result()]) == "42"


def test_a_fanout_labels_every_section():
    text = format_results(
        [make_result(host="a", transport="ssh"), make_result(host="b", transport="ssh")]
    )

    assert text == "== ssh:a\n42\n== ssh:b\n42"


def test_no_results_renders_empty():
    assert format_results([]) == ""


# --- labelling a batch, where one host answers several expressions ----------


def test_a_label_can_name_the_expression_that_produced_it():
    """A batch puts several results under one host and version; without the
    expression the sections are indistinguishable."""
    from bigfix_remote_client_relevance.render import label

    result = ClientRelevanceResult(
        host="host0",
        transport="ssh",
        client_relevance="name of operating system",
        platform="ubuntu",
    )

    assert "name of operating system" in label(result, with_expression=True)
    assert "name of operating system" not in label(result)


def test_a_long_expression_is_shortened_in_the_label():
    from bigfix_remote_client_relevance.render import label

    result = ClientRelevanceResult(host="host0", transport="ssh", client_relevance="x" * 200)

    text = label(result, with_expression=True)
    assert len(text) < 120
    assert text.endswith("…")


def test_a_batch_names_the_expression_in_each_section():
    """Three results under one host and version print three identical headers
    otherwise -- the reader cannot tell which answer is which."""
    results = [
        ClientRelevanceResult(
            host="host0", transport="ssh", client_relevance=expression, answers=["x"]
        )
        for expression in ("name of operating system", "version of client")
    ]

    text = format_results(results)

    assert "name of operating system" in text
    assert "version of client" in text


def test_a_single_expression_fan_out_keeps_its_plain_headers():
    """A fan-out over hosts already distinguishes its sections by host, and
    repeating the one expression the caller just typed is noise."""
    results = [
        ClientRelevanceResult(
            host=host, transport="ssh", client_relevance="name of operating system", answers=["x"]
        )
        for host in ("host0", "host1")
    ]

    assert "name of operating system" not in format_results(results)


def test_label_names_the_version_a_fallback_stepped_back_from():
    text = format_result(
        make_result(
            host="container:debian:11",
            transport="container",
            arch="arm64",
            qna_version="11.0.6.137",
            qna_fallback_from="11.0.7.61",
        ),
        labelled=True,
    )

    assert "(qna 11.0.6.137, fell back from 11.0.7.61)" in text


# --- decoded answers stay one line each (#62) ------------------------------


def test_a_decoded_answer_prints_as_the_value_it_is():
    assert format_result(make_result(answers=["a%b", "a\tb", "a%41"])) == "a%b\na\tb\na%41"


def test_control_characters_in_an_answer_print_escaped():
    """One answer per line, and no raw escape sequences reach the terminal."""
    text = format_result(make_result(answers=["x\ny", "\x1b[31mred\r", "z"]))

    assert text == "x%0ay\n%1b[31mred%0d\nz"


def test_control_characters_in_an_error_print_escaped_but_newlines_survive():
    text = format_result(
        make_result(answers=[], error="line1\nline2 \x1b[2J\tz", error_kind="relevance")
    )

    assert text == "!! relevance: line1\nline2 %1b[2J\tz"


def test_a_crlf_error_from_windows_keeps_plain_line_breaks():
    text = format_result(make_result(answers=[], error="line1\r\nline2\rx", error_kind="qna"))

    assert text == "!! qna: line1\nline2%0dx"
