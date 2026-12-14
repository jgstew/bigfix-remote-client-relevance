"""Evaluate BigFix client relevance on remote endpoints and in containers.

This package deals only in **client relevance** — the dialect ``qna`` and the
BES client evaluate on an endpoint. Session relevance (the ``bes-*`` object
model queried through the root server's REST ``/api/query``) is a different
dialect and is out of scope here.

The library logs through :mod:`logging` and never writes to stdout, which is
reserved for the CLI's result payload and a stdio MCP server's JSON-RPC
stream. Applications configure handlers; this package attaches only a
``NullHandler``.

Everything an embedding application needs is re-exported here, so importing
from a submodule is never required:

* :func:`evaluate_client_relevance` and
  :func:`evaluate_client_relevance_stream` — the fan-out, batched or in
  completion order. Neither raises for a target failure; a bad host comes back
  as a :class:`ClientRelevanceResult` with ``error_kind`` set.
* :func:`evaluate_many` and :func:`evaluate_many_stream` — the same fan-out
  over several expressions at once, one transport per (target, version) pair
  rather than one per expression. A container target is kept alive for the
  length of the batch, so a dozen expressions cost one container start rather
  than a dozen.
* :func:`count_work` — the ``targets x versions x expressions`` total, i.e.
  the denominator for a progress indicator over the streaming form.
* :func:`reclaim_stray_containers` — clear containers a killed run left
  behind, without waiting for their deadlines.
* :func:`result_to_dict` / :func:`results_to_dicts` and
  :data:`RESULT_JSON_SCHEMA` — the JSON wire shape and its schema.
* :func:`format_result` / :func:`format_results` — the same human-readable text
  the CLI prints, without the CLI's dependencies.
* :func:`can_run_processes` — False on iOS, Android and WASM, where only the
  ``fastquery`` and ``online_evaluator`` transports can work, so a front end
  can offer just those.
* :func:`target_platform`, :func:`published_arches` and
  :data:`SUPPORTED_ARCHS` — a target's platform and an image's arches without
  evaluating anything, for a front end that shows them up front.
* :func:`find_or_discover_inventory` — the CLI's first-run rule (use the
  inventory the search path finds, else auto-discover into the per-user one
  once); :func:`discover_into` runs discovery again on demand. Both block.
* :class:`BigFixRelevanceError` — one base for every exception the setup path
  (inventory loading, version resolution, artifact caching) can raise.
"""

from __future__ import annotations

import logging
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _version

from bigfix_remote_client_relevance.bootstrap.targets import target_platform
from bigfix_remote_client_relevance.discovery import (
    SUPPORTED_ARCHS,
    discover_into,
    find_or_discover_inventory,
    published_arches,
)
from bigfix_remote_client_relevance.exceptions import BigFixRelevanceError
from bigfix_remote_client_relevance.inventory import InventoryError, load_inventory
from bigfix_remote_client_relevance.inventory_paths import find_inventory_path
from bigfix_remote_client_relevance.orchestrate import (
    EXIT_OK,
    EXIT_QNA,
    EXIT_RELEVANCE,
    EXIT_RESOLVE,
    EXIT_TRANSPORT,
    SessionContext,
    Target,
    count_work,
    evaluate_client_relevance,
    evaluate_client_relevance_stream,
    evaluate_many,
    evaluate_many_stream,
    fastquery_transport,
    worst_exit_code,
)
from bigfix_remote_client_relevance.platform_support import can_run_processes
from bigfix_remote_client_relevance.qna_paths import find_qna_path
from bigfix_remote_client_relevance.render import format_result, format_results
from bigfix_remote_client_relevance.results import (
    ERROR_KIND_BOOTSTRAP,
    ERROR_KIND_QNA,
    ERROR_KIND_RELEVANCE,
    ERROR_KIND_RESOLVE,
    ERROR_KIND_TRANSPORT,
    ERROR_KINDS,
    ClientRelevanceResult,
    ParsedQnaOutput,
    ResolvedQna,
    escape_qna_text,
    parse_qna_output,
    unescape_qna_text,
)
from bigfix_remote_client_relevance.serialize import (
    RESULT_JSON_SCHEMA,
    SCHEMA_VERSION,
    ResultPayload,
    result_to_dict,
    results_to_dicts,
)
from bigfix_remote_client_relevance.transports import (
    FanOutTransport,
    Transport,
    TupleFanOutTransport,
)
from bigfix_remote_client_relevance.transports.container import (
    TransportContainer,
    reclaim_stray_containers,
)
from bigfix_remote_client_relevance.transports.fastquery import TransportFastQuery
from bigfix_remote_client_relevance.transports.local import TransportLocal
from bigfix_remote_client_relevance.transports.online_evaluator import TransportOnlineEvaluator
from bigfix_remote_client_relevance.transports.ssh import TransportSSH

try:
    __version__ = _version("bigfix-remote-client-relevance")
except PackageNotFoundError:  # pragma: no cover - only when run from a source tree
    __version__ = "0.0.0+unknown"

logging.getLogger(__name__).addHandler(logging.NullHandler())

__all__ = [
    "ERROR_KINDS",
    "ERROR_KIND_BOOTSTRAP",
    "ERROR_KIND_QNA",
    "ERROR_KIND_RELEVANCE",
    "ERROR_KIND_RESOLVE",
    "ERROR_KIND_TRANSPORT",
    "EXIT_OK",
    "EXIT_QNA",
    "EXIT_RELEVANCE",
    "EXIT_RESOLVE",
    "EXIT_TRANSPORT",
    "RESULT_JSON_SCHEMA",
    "SCHEMA_VERSION",
    "SUPPORTED_ARCHS",
    "BigFixRelevanceError",
    "ClientRelevanceResult",
    "FanOutTransport",
    "InventoryError",
    "ParsedQnaOutput",
    "ResolvedQna",
    "ResultPayload",
    "SessionContext",
    "Target",
    "Transport",
    "TransportContainer",
    "TransportFastQuery",
    "TransportLocal",
    "TransportOnlineEvaluator",
    "TransportSSH",
    "TupleFanOutTransport",
    "can_run_processes",
    "count_work",
    "discover_into",
    "escape_qna_text",
    "evaluate_client_relevance",
    "evaluate_client_relevance_stream",
    "evaluate_many",
    "evaluate_many_stream",
    "fastquery_transport",
    "find_inventory_path",
    "find_or_discover_inventory",
    "find_qna_path",
    "format_result",
    "format_results",
    "load_inventory",
    "parse_qna_output",
    "published_arches",
    "reclaim_stray_containers",
    "result_to_dict",
    "results_to_dicts",
    "target_platform",
    "unescape_qna_text",
    "worst_exit_code",
]
