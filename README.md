# bigfix-remote-client-relevance

Evaluate BigFix **client relevance** on remote endpoints and inside containers
via `qna`, without a full BES install — over SSH, in Docker, or locally — or
on managed endpoints with their own BES agent, through BigFix
[Fast Query](#fast-query).

The point is a fast edit → evaluate loop while authoring content, instead of
the minutes-long action-deployment round trip. A future MCP server can import
this package so AI agents can write and test client relevance the same way.

> **Client relevance, not session relevance.** This deals only with the dialect
> `qna` and the BES client evaluate on an endpoint. Session relevance — the
> `bes-*` object model queried through the root server's REST `/api/query` —
> is a different dialect and out of scope. (Fast Query's `--computer-query`
> is the one exception: session relevance that only picks which computers to
> ask.)

See [DESIGN.md](DESIGN.md) for the full design and rationale.

## Install

```bash
uv tool install bigfix-remote-client-relevance
```

Or run it without installing:

```bash
uvx bigfix-remote-client-relevance --container ubuntu:22.04 --qna-version 11.0 "name of operating system"
```

**iOS and Android** (Python 3.13+, e.g. an app embedding Python): the package
installs there too, with no extra steps, but only the `fastquery` and
`online_evaluator` transports work. `ssh`, `container` and `local` don't:
`asyncssh` (whose `cryptography` has no iOS/Android wheels) is left out of
those installs, and neither platform can run qna. Those targets come back as
`transport` errors naming the platform rather than failing the run, and
auto-discovery only tries the online evaluator. `can_run_processes()` tells a
front end which case it is in.

## Use

Evaluate on a container, provisioning a pinned qna version on the fly — no
BigFix install, no SSH credentials, nothing to clean up:

```bash
bigfix-remote-client-relevance --container ubuntu:22.04 --qna-version 11.0 "name of operating system"
```

Compare the same expression across two qna versions on one target:

```bash
bigfix-remote-client-relevance --container ubuntu:22.04 --qna-version 11.0 --qna-version 10.0 "version of client"
```

Evaluate against the BigFix client on this machine:

```bash
bigfix-remote-client-relevance --local "name of operating system"
```

On macOS `qna` needs root, so `--local` implies `--become` there automatically —
just the qna invocation runs under `sudo -n`, not the whole CLI. Pass
`--no-become` to get the plain "needs root" refusal instead.

Evaluate on a real endpoint over SSH (a `~/.ssh/config` alias works):

```bash
bigfix-remote-client-relevance mac-test --become "name of operating system"
```

Fan out across an inventory and emit JSON:

```bash
bigfix-remote-client-relevance --inventory remote_clients.toml -f probe.rel --json
```

`--json` writes one document per (target × version) to stdout; logs go to
stderr, so piping into `jq` always works.

Client relevance may span several lines (as `<Relevance>` bodies in real
content often do); it is evaluated as one expression, with line breaks
treated as whitespace. A line break inside a string literal is kept as part
of the string (sent to qna as `%0a`/`%0d`, which qna decodes back).

From qna (local, SSH and container targets), answers and errors are the
values the relevance evaluates to. qna prints
`%` and control characters as `%xx` (`a%25b`, `x%0ay`); those escapes are
decoded, so `"a%25b"` answers `a%b` and `--json` carries a newline as a
newline. Plain-text output shows control characters (tab aside) in qna's
`%xx` form again, so every answer stays on its own line and none can drive
the terminal. `raw_qna_output` is always qna's output as printed, and
`escape_qna_text` / `unescape_qna_text` convert between the two forms.

On macOS, a qna that starts at the same moment as another can abort before
evaluating anything (`CannotCreateSpecialFolder`); that start is retried a
few times with a short, jittered backoff. Relevance errors are never retried.

If no target is given at all — no `--local`, `--container`, `--inventory`,
or `HOST` — a `remote_clients.toml` is searched for automatically, current
directory first, then `~/.bigfix/`, then the platform's all-users config
directory (see § Inventory below), so the above also works as:

```bash
bigfix-remote-client-relevance -f probe.rel --json
```

### Streaming

Results are emitted as each target answers, in completion order rather than
inventory order — a slow SSH endpoint no longer holds up the containers that
already finished. This applies to plain text and to `--jsonl`, which writes
one compact JSON object per line:

```bash
bigfix-remote-client-relevance --inventory remote_clients.toml --jsonl "version of client" | jq -c '{host, elapsed_ms}'
```

```
{"host":"local","elapsed_ms":928}
{"host":"container:debian:12@x86_64","elapsed_ms":653}
{"host":"ssh:192.168.4.115","elapsed_ms":2603}
```

`--jsonl` carries exactly the same fields as `--json`; the only difference is
the framing, so pick `--jsonl` for a line-oriented reader and `--json` when
you want one document to parse in full. They are mutually exclusive.

`--json` and `--diff` are whole-set views — one array, and a grouping that
only exists once every answer is in — so those two still print once at the
end. Exit codes are always decided after the full fan-out, streaming or not.

Plain text ends with a summary that collapses identical answers, most common
first, so a wide sweep closes with how many distinct answers came back and
who gave each:

```
== summary: 4 results, 3 distinct answers
2× Linux Amazon 2023
    container:amazonlinux:2023@arm64 (qna 11.0.7.61), container:amazonlinux:2023@x86_64 (qna 11.0.7.61)
1× Linux Debian GNU/Linux 11.11
    container:debian:11@arm64 (qna 11.0.6.137, fell back from 11.0.7.61)
1× Linux Debian 11.11
    container:debian:11@x86_64 (qna 11.0.7.61)
```

Results are grouped the way `--diff` groups them (answers, answer types and
error; not timing, path or qna version), and identical errors collapse too.
The summary is printed only when it actually collapses something — with a
single result, or every answer distinct, it would only repeat the sections
above it — and never with `--json`, `--jsonl` or `--diff`.

### Exit codes

Actionable for CI gating; the worst across the fan-out wins.

| Code | Meaning |
|---|---|
| 0 | every target evaluated without error |
| 1 | a client-relevance error (qna emitted an `E:` line) |
| 2 | qna failed, or provisioning it did |
| 3 | a transport failure — connect, auth, or timeout |
| 4 | a qna version spec could not be resolved |
| 64 | usage error — bad flags or a missing argument |

64 is sysexits `EX_USAGE`, deliberately outside the fan-out's range so a caller
that shells out can tell a bad invocation from a failed evaluation. (It was 2
through 0.1.2, which collided with "qna failed".)

### Inventory

With no target given at all, `remote_clients.toml` is searched for in three
places, current directory first, and the first one found wins:

1. `./remote_clients.toml`
2. `~/.bigfix/remote_clients.toml` — per-user, a literal dotfolder in the
   home directory on every OS (same idea as `~/.ssh`, `~/.aws`, `~/.docker`).
   `.bigfix` is a shared, cross-project folder name, not specific to this
   tool.
   Run as root through `sudo` on Linux or macOS, the invoking user's
   (`$SUDO_USER`'s) `~/.bigfix/remote_clients.toml` is also searched, right
   after root's own.
3. The platform's all-users config directory — `/etc/xdg/bigfix` on Linux,
   `/Library/Application Support/bigfix` on macOS, `C:\ProgramData\bigfix`
   on Windows.

If none of those exist and `~/.bigfix/remote_clients.toml` doesn't either,
the first run **auto-discovers** one, trying:

- `local` (this machine's installed qna, like `--local`) and
  `local-downloaded` (the same machine with qna 11.0 downloaded), so the two
  can be compared;
- the developer.bigfix.com online evaluator (`web-eval-rhel`);
- if a docker or podman engine is running, at least one debian-family and
  one rhel-family container **per architecture** the image publishes
  (x86_64, arm64; qna 11.0.7+ has native arm64 builds). Images you've
  already pulled are preferred, one host per distro (e.g. both `ubuntu` and
  `debian`), newest tag first. Only if none of a family's local images works
  is a default downloaded: `ubuntu:26.04` then `ubuntu:24.04`, or UBI 10
  then UBI 9. Hosts are named like `ubuntu-26-04-arm64`.
  A stopped engine is never started just to look; if docker or podman is
  installed but not running, a warning says so, and `--auto-discovery`
  adds the containers once it's up.

Only hosts that actually evaluate cleanly get written. After that it never
runs again on its own; `--auto-discovery` re-runs it and adds anything new
without touching existing hosts. "New" is judged by what an entry is, not
its name: your hand-written `debian-12` (no `arch`, so x86_64) already covers
Debian on x86_64, and a `local` host with `qna_version = []` covers `local`.

Discovery first checks that `~/.bigfix/remote_clients.toml` can be written,
and stops with an error if it can't, rather than rediscovering on every run.
If nothing works, it writes a comment-only file explaining what to do. Runs
with no target then fail with a message pointing at `--auto-discovery`, so
you can re-run it once the cause is fixed (BigFix client installed, docker
or podman running, network access).

```toml
# remote_clients.toml
[defaults]
qna_version = "11.0"        # version spec; overridable per host
                            # (not applied to fastquery / online_evaluator hosts)

[hosts.mac-test]            # table name is the ~/.ssh/config alias
transport = "ssh"
become = true               # sudo for root-only inspectors

[hosts.this-controller]
transport = "local"          # no `become` line needed: implied on a macOS controller

[hosts.ubuntu-22]
transport = "container"
image = "ubuntu:22.04"
```

### Fast Query

Fast Query sends client relevance to real managed endpoints through a BigFix
server; each endpoint answers with its own installed agent, usually within
seconds. It needs a connection to an on-prem root server's REST API or to
BigFix SaaS, which this tool shares with
[bigfix-remote-session-relevance](https://github.com/jgstew/bigfix-remote-session-relevance)
(one config file, one set of credentials, one certificate pin store). Set one up once:

```bash
bigfix-remote-client-relevance --setup-fastquery
```

That runs session-relevance's setup wizard, limited to REST and SaaS, and saves the
connection to `$BFRSR_CONFIG` or `~/.bigfix/.remote_session_connections.toml`.
(`uvx` only puts this package's own commands on PATH, which is why the flag
is here.)

Then name the connection and the computers to ask, by BigFix computer ID
(`--computer-id`, repeatable) and/or by session relevance
(`--computer-query`, resolved on the server with `ids of (...)`):

```bash
bigfix-remote-client-relevance --fastquery lab --computer-id 1234567 --computer-id 7654321 "name of operating system"
bigfix-remote-client-relevance --fastquery lab --computer-query 'bes computers whose (name of it starts with "web")' "name of operating system"
```

Each computer that answers gets its own result, labelled with its name. The
tool polls (after 2 s, then ×1.5 up to every 15 s, with the last check
landing on `--timeout`) and stops as soon as every computer has answered. A
computer that hasn't by then is reported as a transport error ("no answer
within N s"). An inventory host can do the same:

```toml
[hosts.lab-web]
transport = "fastquery"
connection = "lab"           # a REST or SaaS connection in the session-relevance config
computer_ids = [1234567]     # and/or computer_query = "<session relevance>"
```

#### Client context

By default an endpoint evaluates a Fast Query the way qna does, with no
fixlet context: `number of relevant fixlets of sites` answers, but reading
a fixlet's properties, such as `headers of relevant fixlets of sites`, fails
with `InspectorFixletContextError`. `--use-client-context` asks each agent
to evaluate in its client context instead, where those fixlet inspectors
work:

```bash
bigfix-remote-client-relevance --fastquery lab --computer-id 1234567 --use-client-context 'values of headers "X-Fixlet-Source-Release-Date" of relevant fixlets of sites'
```

An inventory fastquery host can set `use_client_context = true` (or
`false`), on the host or in `[defaults]`, where it applies only to fastquery
hosts. With `--inventory`, the flag fills in the fastquery hosts that don't
set their own. The server needs a ClientQuery API that supports
`UseClientContext` (it is in the BESAPI 11.0.7.61 schema); left unset, the
request is exactly what it was before the option existed, so older servers
keep working. Each Fast Query result records the requested setting in
`use_client_context` (`null` when none was requested), failures included,
since the same expression can answer differently in the two contexts.

Requirements and limits:

- Clients and relays must be **9.5 Patch 2 or later**, and reachable by UDP
  notification or a persistent connection; otherwise they never answer.
- Non-master operators need the **"Can Submit Queries"** permission. A
  computer outside the operator's scope is accepted by the server but never
  answers, so it shows up as "no answer".
- Each client stops evaluating a query after its own limit, independent of
  `--timeout`: `_BESClient_Query_NMOMaxQueryTime` (default 10 s) for
  non-master operators and `_BESClient_Query_MOMaxQueryTime` (default 60 s)
  for master operators, per HCL's
  [How BigFix manages BigFix Query requests](https://help.hcl-software.com/bigfix/11.0/platform/Platform/Config/c_question_answer_flow.html).
  A slow inspector can fail on the endpoint however long this tool waits.
- Only the operator who submitted a query can read its results.
- **No version pinning:** endpoints evaluate with whatever agent they have,
  so `--fastquery` can't be combined with `--qna-version` (or `--local`,
  `--container`, `--online-evaluator`). It composes with `--inventory`.
- Answers come back as text without types, so `answer_types` is empty.
  An empty plural answer can't be told apart from an empty string: both
  come back as `answers` `[""]`, not `[]`.
- **On BigFix SaaS, one query per computer.** A SaaS fast query targets a
  single computer, so the tool sends each computer its own query, at most 4
  server calls at a time, all within the one `--timeout` (calls already
  due by then get at most 5 s more). Each one is a
  separate entry in the operator's console query history, so a large
  `--computer-query` leaves as many entries as it matches. A computer whose
  submit fails gets that error as its result and is not retried: SaaS
  answers most failures, including a computer id it does not know, with a
  bare HTTP 500 that doesn't say why, possibly after the query went out.
- **SaaS accounts that require MFA (a TOTP code) don't work from the CLI
  yet.** It can't ask for the code, so every run fails to sign in with "this
  account requires a TOTP code (MFA)", even though `--setup-fastquery` can
  save the account. Use a SaaS account without MFA, or an on-prem REST
  connection. As a library, a `SessionContext(prompt=...)` can answer it
  (see [Fast Query from an app](#fast-query-from-an-app-sessioncontext)).

## As a library

```python
from bigfix_remote_client_relevance import Target, evaluate_client_relevance

results = await evaluate_client_relevance(
    "name of operating system",
    [Target(kind="container", name="ubuntu:22.04", image="ubuntu:22.04")],
    qna_version="11.0",
)
```

For results as they arrive rather than all at once — live progress, or an MCP
tool streaming partial output — iterate the streaming variant instead:

```python
from bigfix_remote_client_relevance import evaluate_client_relevance_stream

async for result in evaluate_client_relevance_stream("name of operating system", targets):
    print(result.host, result.answers)
```

It yields in completion order; `evaluate_client_relevance` waits for the whole
fan-out and returns target-then-version order.

### Several expressions at once

`evaluate_many` takes an array of relevance statements and an inventory of
hosts, and evaluates the whole grid — `targets × versions × expressions`:

```python
from bigfix_remote_client_relevance import Target, evaluate_many, load_inventory

results = await evaluate_many(
    [
        "name of operating system",
        "version of client",
        "number of processes",
    ],
    load_inventory("remote_clients.toml"),
    qna_version="11.0",
)

for result in results:
    print(result.host, result.client_relevance, result.answers)
```

Each (target, version) pair builds **one** transport and runs every expression
through it: for a container that is one image pull, one prepared-image lookup
and one `docker run` instead of N, and for SSH one connection instead of N.
Container targets carrying more than one expression are kept alive for the
batch automatically. Every result carries the expression that produced it in
`client_relevance`, so nothing has to be matched up by position.

Measured on `ubuntu:22.04` at `qna 11.0`, x86_64 under emulation on Apple
Silicon (medians of three runs, `scripts/bench_batch.py`):

| expressions | one call each | `evaluate_many` | saving |
| ---: | ---: | ---: | ---: |
| 1 | 5.6s | 6.1s | 0.9× |
| 3 | 18.9s | 7.9s | 2.4× |
| 10 | 74.4s | 18.2s | 4.1× |

One expression is a wash — there is nothing to amortize, and the batch pays a
little extra to keep a container it only uses once. From three up, the saving
is the shared setup: one transport, one version resolution, one image
preparation instead of N. Reusing the container on top of that measured as
roughly neutral, since `docker run` on an already-prepared image is cheap; it is
kept for the batch because starting one per expression would undo the batching,
not because the reuse itself is where the time goes.

**One qna process per chunk.** On top of that, after the first expression
(which runs alone, because it is what detects a qna build too new for the
target) the rest share a qna *process*. They go one per line on its stdin,
up to `batch_size` (default 100) at a time, on local, SSH and container
targets. Measured with `batch=False` against the default, same answers
both ways:

| target | expressions | one qna each | batched |
| --- | ---: | ---: | ---: |
| container `ubuntu:26.04`, arm64 native | 50 | 7.2s | 1.5s |
| Windows Server 2022 over SSH | 40 | 27.7s | 4.9s |
| macOS over SSH (`become`) | 40 | 11.6s | 5.1s |

If anything goes wrong with a chunk as a whole, it is evaluated again one
expression at a time, and so is the rest of that target's work. Each failure
is reported as a single run reports it. That covers a timeout (`timeout_s` bounds the whole chunk), a crash,
and output that doesn't line up. Over SSH a timed-out command's qna is
stopped on the endpoint, and a host that stops answering (two different
expressions timing out in a row, or one that cannot even take that stop)
gets nothing more for the rest of the run, so a stuck target costs a few
`timeout_s`, not one per expression. So batching changes how fast results
arrive, not what they say. Batched results carry `qna_batch_size`, and
their `elapsed_ms` is the whole qna run's (`qna_time` is still their own).

A Fast Query target batches by running up to five expressions at once,
each still its own query. BigFix SaaS, which takes one query per computer,
runs them one at a time. Online evaluator targets also run one at a time.
`batch=False` turns all of this off:

```python
results = await evaluate_many(expressions, targets, batch=False)
```

A Fast Query target can also send several expressions as **one** query,
the tuple `((e1), (e2), ...)`, which saves a submit and a round of polling
per expression. Only you can say which expressions are safe to share one:
any item that errors, comes back empty or with several values fails the
whole tuple. So it is opt-in, per expression, with `tuple_batchable`, one
`bool` per expression (a front end with
[bigfix-relevance-analyzer](https://github.com/jgstew/bigfix-relevance-analyzer)
can work these out; this package does not depend on it):

```python
results = await evaluate_many(
    ["version of client", 'exists file "/etc/hosts"', "names of local users"],
    targets,
    tuple_batchable=[True, True, False],
)
```

Hinted expressions go ten to a tuple. A tuple is only trusted when every
computer that answers gives exactly one answer that splits back into one
clean part per expression, none holding `,`, `(` or `)` (an item holding one
is shown wrapped, as `( a, b )`). Anything else sends that tuple's
expressions again one at a time, and no more tuples go to that target (any
already sent still finish), so results are the same with hints and without. Tupled results carry
`qna_batch_size`.

`evaluate_many_stream` is the completion-order form, the same way
`evaluate_client_relevance_stream` is for the single-expression call.

### Fast Query from an app: `SessionContext`

By default a `fastquery` target finds its connection in
session-relevance's config file and pins a server's certificate the first
time it sees it, as the CLI does. A front end that holds its own
connections (no config file, a password from the Keychain, a "Trust this
certificate?" dialog) passes a `SessionContext` instead. `Target` is
unchanged: `connection` names a connection in the context's `Config`.

```python
from bigfix_remote_session_relevance import (
    Config,
    ConnectionConfig,
    KnownCerts,
    SaasSessionPool,
    TrustStore,
)
from bigfix_remote_client_relevance import (
    SessionContext,
    Target,
    evaluate_client_relevance_stream,
)

root = ConnectionConfig(
    name="lab",
    backend="rest",
    server="bigfix.example.com",
    username=operator,
    password=keychain.get("lab:" + operator),
)
cloud = ConnectionConfig(
    name="saas",
    backend="saas",
    server="login.bigfix.com",
    username=email,
    password=keychain.get("saas:" + email),
)
session = SessionContext(
    config=Config(connections=(root, cloud)),
    # The root server's certificate: pinned on first use once the user agrees.
    trust=TrustStore(KnownCerts(app_dir / "known_certs.toml"), callback=ask_user),
    saas_sessions=SaasSessionPool(),  # one sign-in per account for the app's lifetime
)
async for result in evaluate_client_relevance_stream(
    "name of operating system",
    [
        Target(kind="fastquery", name="lab", connection="lab", computer_ids=(1234567,)),
        Target(kind="fastquery", name="saas", connection="saas", computer_ids=(7654321,)),
    ],
    session=session,
):
    ...
```

Every field is optional, and an empty `SessionContext()` is the default:

| Field | What it does | When `None` |
|---|---|---|
| `config` | where `Target.connection` is looked up | `load_config()`: the config file, else `BES_*` / `~/.besapi.conf` |
| `trust` | certificate trust (a `TrustPolicy`) for REST; SaaS uses CA verification | `TrustStore(trust_on_first_use="auto")`: pin on first use, as before |
| `prompt` | asks for a missing password (once per target), or a SaaS TOTP code; called synchronously | never prompt |
| `saas_sessions` | shares SaaS sign-ins across runs | one pool per run |
| `http_transport` | the httpx transport per connection (tests, proxies) | session-relevance's own |

- **Deferred trust**, for an app that should not block a run on a dialog:
  pass `TrustStore(KnownCerts(...), trust_on_first_use=False)`. An unpinned
  certificate then fails that target with a `transport` error naming
  host:port and the SHA-256 fingerprint, and sends no credentials; the
  certificate is in `store.pending`. Check `store.pending` after the run
  (not the error text) to know what needs accepting, show it, call
  `store.accept(host_port)`, and run again.
- A SaaS session belongs to the event loop it signed in on, so share a
  `saas_sessions` pool only between runs on one loop.
- An `http_transport` bypasses certificate pinning: session-relevance
  applies trust only to its own TLS connections.
- `session` works with the default transport factory. With your own
  `transport_factory` and a `fastquery` target, passing `session` too is a
  `ValueError` (it would never reach your factory); build Fast Query
  transports in it with `fastquery_transport(target, session=session)`.

### Before evaluating: platforms, arches, the inventory

A front end can show what each target is, and offer the right choices,
without connecting to anything:

```python
from bigfix_remote_client_relevance import Target, published_arches, target_platform
from bigfix_remote_client_relevance.discovery import default_image_source

images = default_image_source()  # docker or podman if one answers, else None
target_platform(Target(kind="container", name="almalinux:9"))  # "rhel"
target_platform(Target(kind="ssh", name="box"))  # None: probed when evaluated
published_arches("debian:12", images)  # ["x86_64", "arm64"], from the registry manifest
```

- `target_platform(target)` is the bootstrap key (`ubuntu`, `rhel`, `macos`,
  ...) a target will run as, when that is knowable up front: an explicit or
  inventory-recorded `platform`, a container's image name, or this machine
  for `local` on macOS and Windows. Otherwise `None`.
- `published_arches(image, images)` lists the arches the image's manifest
  publishes, in `SUPPORTED_ARCHS` order (`("x86_64", "arm64")`). With no
  engine (`images=None`) or no answer from the registry, it is this
  machine's arch. `images` is a `discovery.ImageSource`, such as
  `discovery.default_image_source()`. It may ask a registry, so it blocks.
- `find_or_discover_inventory()` is the CLI's first run: the inventory the
  search path finds, or else auto-discovery into `~/.bigfix/remote_clients.toml`
  once, if that file doesn't exist yet. It returns the file, or `None` if
  discovery wrote nothing. When no candidate worked, the file is a
  comment-only placeholder, and `load_inventory` raises `EmptyInventoryError`
  on it. A path that can't be written raises `InventoryError`. `discover_into(path=None)` runs discovery again
  even when the file exists, adding only hosts it lacks. Both block, since
  discovery evaluates every candidate, so call them from a worker thread
  (`asyncio.to_thread`) inside an event loop.

### Container lifetime

A container target evaluating more than one expression is kept alive for the
length of that batch — one `docker run` for the whole grid rather than one per
expression — and stopped as soon as the batch is done. A single expression is
left one-shot, which is the more hermetic default and has nothing to amortize
anyway. Containers are never shared between processes: two runs of this tool
each get their own.

Every container also carries a deadline of its own and removes itself once it
has been idle for two minutes (`DEFAULT_IDLE_TTL_S`). That is a backstop, not
the normal path — a run that finishes stops its own containers. It exists
because a `finally` covers an exception but not a `SIGKILL`, a dead daemon
connection, or a removal call that is simply lost, and any of those used to
strand a `sleep infinity` container for the life of the machine. The window
always covers the evaluation about to run, so a slow `timeout_s` can never
expire a container under itself.

```python
from bigfix_remote_client_relevance import reclaim_stray_containers

await reclaim_stray_containers()  # clear what a killed run left behind
```

One `ClientRelevanceResult` comes back per (target × version × expression), carrying
`answers`, `answer_types`, `error` / `error_kind`, the resolved `qna_version`
(plus `qna_fallback_from` when that version is an older release stepped back
to — see § When a build is too new for the target), and the full
`raw_qna_output` for debugging. Failures are reported inside
results rather than raised, so one unreachable host never breaks a fan-out.

The library logs through `logging` and never writes to stdout — that channel
belongs to the CLI's payload, and to a stdio MCP server's JSON-RPC.

The package ships `py.typed`, so `mypy` and `pyright` see real types across the
import boundary.

## Building an MCP server on this

The whole surface an MCP tool needs is here, in stdlib-only helpers — nothing
below adds a dependency to your server.

### From Python

```python
from bigfix_remote_client_relevance import (
    BigFixRelevanceError,
    Target,
    count_work,
    evaluate_client_relevance_stream,
    format_results,
    result_to_dict,
)

targets = [Target(kind="container", name="ubuntu:22.04", image="ubuntu:22.04")]

total = count_work(targets, "11.0")  # the progress denominator
results = []
async for result in evaluate_client_relevance_stream(expr, targets, qna_version="11.0"):
    results.append(result)
    await report_progress(len(results), total)

return {
    "content": [{"type": "text", "text": format_results(results)}],
    # max_raw_output caps qna's transcript, which is unbounded by default.
    "structuredContent": {"results": [result_to_dict(r, max_raw_output=4000) for r in results]},
    "isError": any(not r.ok for r in results),
}
```

| Need | Use |
|---|---|
| the tool body | `evaluate_client_relevance` (batched) or `evaluate_client_relevance_stream` (completion order) |
| progress notifications | `count_work(targets, qna_version)` for the total (a minimum when a Fast Query target answers per computer) |
| `structuredContent` | `result_to_dict` / `results_to_dicts`, typed as `ResultPayload` |
| `outputSchema` | `RESULT_JSON_SCHEMA` (JSON Schema 2020-12), versioned by `SCHEMA_VERSION` |
| the text `content` block | `format_result` / `format_results` — the CLI's own rendering, without typer |
| classifying a failure | `result.error_kind`, one of `ERROR_KINDS`; `error_kind == "relevance"` plus `raw_qna_output` is what lets an agent fix its own expression and retry |
| errors from the setup path | one `except BigFixRelevanceError` around `load_inventory`, version resolution, and artifact caching |

The fan-out functions never raise for a target failure — an unreachable host
comes back as a result with `error_kind` set — so only the setup path needs the
`try`. Cancelling the fan-out (an MCP request cancellation) propagates
`CancelledError` normally rather than being turned into a result.

Result payloads only ever gain fields within a major version; `SCHEMA_VERSION`
bumps when they do, and `RESULT_JSON_SCHEMA` does not set
`additionalProperties: false` so an older validator keeps working.

### From a non-Python server

Shell out to the CLI, which is the same code paths:

```bash
bigfix-remote-client-relevance --schema
```

prints the JSON Schema for a single result and exits 0 — no target needed.
The schema is versioned (`x-schema-version`, currently `1.5`) and only ever
grows within a major version; 1.2 added `qna_fallback_from`, 1.3
`use_client_context` and 1.4 `qna_batch_size`; 1.5 decodes qna's `%xx`
escapes in `answers` and `error`. Then
`--jsonl` emits exactly one of those objects per line, flushed as each target
answers, so a Node or Go server can stream progress off the pipe. `--json`
emits the whole array once. stdout carries only the payload; logs and error
summaries go to stderr, at a level set by `-v`/`-vv`.

If several server processes share a machine, they also share the qna artifact
cache — safely and efficiently. Downloads stage to a temp name, verify their
published sha256, and land by atomic rename, so a race can never serve a
partial or corrupt artifact; a `filelock`-backed cross-process lock means two
processes starting at once share one download rather than each fetching it.
A stuck download only ever blocks a *live* wait — the lock is released by the
OS the instant a holder crashes, no stale-lock cleanup needed — bounded by
`ensure_artifact`'s `lock_timeout_s` (10 minutes by default).

## How qna gets to the target

The machine running the CLI (the *controller*) owns downloading agent
artifacts from `support.bigfix.com` and pushes them out; targets never fetch
from the internet. Ten hosts on the same version cost **one** download, which
also means it works against lab endpoints with no outbound access.

A version spec resolves at run time — `11.0` picks the newest patch in that
stream, `11.0.6.137` pins exactly — and the resolved full version is what
gets recorded in every result. Artifacts are checksum-verified against the
release site's published `SHA256SUMS` and cached forever, since they are
immutable per version. On a target, an extracted version is left in place, so
it crosses the wire once ever rather than once per run.

Only Windows has a standalone QnA download; every other platform extracts qna
out of the agent package without installing it. A deb-family target (Ubuntu,
Debian, Raspbian) is only ever given a `.deb`, and an rpm-family one (RHEL,
SUSE, Amazon Linux) only an `.rpm` — never the other, fallbacks included.

### When a build is too new for the target

A newer release can need a newer C runtime than an older target has. 11.0.7's
only arm64 debs are built for `debian13` and `ubuntu24`, so on `debian:11`
arm64 qna 11.0.7.61 cannot start at all:

```
qna: /lib/aarch64-linux-gnu/libc.so.6: version `GLIBC_2.38' not found
```

Rather than fail, the run steps back to the newest older release whose build
does start there, and reports both versions in the label:

```
== container:debian:11@arm64 (qna 11.0.6.137, fell back from 11.0.7.61)
Linux Debian GNU/Linux 11.11
```

and in the result, as `qna_version` (what actually ran) and
`qna_fallback_from` (what was asked for; `null` when no fallback happened).
This applies to a stream spec (`11.0`) and an exact pin (`11.0.7.61`) alike,
over containers, SSH and local. The trigger is that specific linker error —
missing symbol versions such as `GLIBC_*`, `GLIBCXX_*` or `CXXABI_*` — not a
list of distros, so any target with too old a runtime is covered; other
failures, like a missing shared library, never trigger a fallback.

- **Bounded.** At most 3 older releases are tried; a release with no artifact
  for the target's platform/arch is skipped. If none starts, the original
  error is reported, naming the version that was asked for.
- **Known splits are crossed in one step.** For Debian/Ubuntu arm64 the 11.0.7
  change is known, so a request for 11.0.7 or anything later goes straight to
  the newest release before 11.0.7 — an 11.0.9 request never tries 11.0.8 or
  11.0.7 first. On Debian/Ubuntu that pre-11.0.7 build is the raspbian armhf
  one (see § Containers).
- **Remembered.** The outcome is recorded per target (kind, image or host,
  platform, arch), so later runs requesting that version or newer go straight
  to the one that worked, and only the first run pays for the failed attempt.
  Entries expire after 30 days, so an upgraded image is eventually re-checked;
  if the remembered version itself stops starting, the entry is dropped and
  the fallback runs again. The record lives in the platform state directory
  (`compat_memory.json`, e.g.
  `~/Library/Application Support/bigfix_remote_client_relevance/` on macOS),
  apart from the artifact cache, and is safe to delete at any time.

The first fallback for a target logs one INFO line; a remembered one is only
shown with `-v`.

### Comparing across targets

Across several targets the useful answer is usually not one block per target,
it is where they disagree. `--diff` collapses identical answers:

```bash
bigfix-remote-client-relevance \
  --container ubuntu:22.04 --container debian:12 \
  --container almalinux:9 --container rockylinux:9 \
  --qna-version 11.0 --diff "number of properties"
```

```
== group 1 (2 targets)
-- container:ubuntu:22.04@x86_64 (qna 11.0.6.137)
-- container:debian:12@x86_64 (qna 11.0.6.137)
2134

== group 2 (2 targets)
-- container:almalinux:9@x86_64 (qna 11.0.6.137)
-- container:rockylinux:9@x86_64 (qna 11.0.6.137)
2151
```

When everything agrees it says so once, which is the quickest way to check
that a set of platforms answers identically. Answer *types* count as part of
the answer; the qna version does not, so `--qna-version 11.0 --qna-version
10.0 --diff` tells you whether the two versions agree. `--diff` is a text
summary — for machine consumption use `--json` on its own.

### Containers

With `--container`, an unspecified platform is **probed**, not assumed — the
image is asked what it is (the same check SSH runs, including over
`--inventory`, and for the same reason: a wrong guess silently hands the box
a `.deb` or an `.rpm` it can't extract), and an unrecognized answer fails
loudly rather than silently running the wrong agent. Pass `--platform` to
skip the probe or override it for a fleet.

The qna artifact is extracted once on the controller and bind-mounted in, so
an image needs no package manager of its own — `rpm2cpio`/`cpio` or
`dpkg-deb`/`ar`/`tar` are never required inside a container. The first run
against a given (image, qna version, arch) also builds a small derived image
with the tree baked in and reuses it on every later run against the same
combination — no mount, no extraction, sub-second start. Pass
`--rebuild-image` to force a fresh one.

While building that image, qna is checked to see that it actually starts.
Minimal images often lack a shared library it needs — `rockylinux:9` and
`amazonlinux:2023` have no `libdbus-1.so.3` — so the missing package is
installed and baked in, paid once rather than per run. `--no-auto-setup`
turns that off for air-gapped hosts; the run then fails naming the library
rather than installing anything. A failed or skipped install is never
committed, so nothing broken is cached.

These derived images are tagged `bfrcr/prepared:*` and are safe to remove at
any time:

```bash
docker rmi $(docker images 'bfrcr/prepared:*' -q)
```

`--arch` defaults to `x86_64` — the common case for BigFix clients,
regardless of this host's own architecture, so a bare
`--container ubuntu:24.04` targets `x86_64` even on Apple Silicon (emulated
via Rosetta/QEMU; that is the norm there, so the notice saying so only shows
with `-v`). It is also repeatable, to evaluate more than one
architecture in a single run:

```bash
bigfix-remote-client-relevance \
  --container ubuntu:24.04 --arch amd64 --arch arm64 "name of operating system"
```

From BigFix 11.0.7, Ubuntu, Debian and RHEL have official native arm64
clients (`ubuntu24.arm64.deb`, `debian13.arm64.deb`, `rhe9.aarch64.rpm`), and
the `arm64` run above uses them. The raspbian fallback below is never used
for 11.0.7 or later. Those debs need a recent glibc, though, so an older
Debian/Ubuntu arm64 image (`debian:11`, say) steps back to the newest pre-11.0.7
release automatically — see § When a build is too new for the target.

Before 11.0.7, Ubuntu and Debian had no native arm64 BigFix client, so an
`arm64` run against an older `--qna` version uses the raspbian armhf (32-bit
ARM) build under the host's arm64 kernel's 32-bit compat. It works on Debian
in general, and mostly on Ubuntu with some rough edges. Older RHEL arm64
clients ship under an Amazon Linux-named filename (officially supported only
there, but it's a plain rpm that runs on any rhel-family arm64 host), which
this tool resolves transparently for any rhel-family image.

Running that pre-11.0.7 armhf build at all — even on a native arm64 host, since armhf
(32-bit ARM) is a different architecture from arm64 (64-bit) — needs
QEMU/binfmt_misc support for it registered with the container engine.
`--auto-setup` installs the missing 32-bit C library *inside* the image, but
the engine itself still needs to know how to execute a 32-bit ARM binary at
all. Check what's registered, and install the rest, with:

```bash
docker run --privileged --rm tonistiigi/binfmt          # lists registered platforms
docker run --privileged --rm tonistiigi/binfmt --install all
```

Without this, exec calls into the container can fail with a raw Docker API
error (e.g. a 500) rather than a qna-level message this tool can parse.

Hardware inspectors that read SMBIOS/DMI — `number of processors` among them —
cannot answer in a container whose *host* kernel exposes no DMI tables. A
container shares the host's `/sys`, so this has nothing to do with running as
root and nothing to do with the emulated architecture: an Apple Silicon
container VM boots from a device tree and has no SMBIOS at all, and neither
`--privileged` nor an x86_64 image conjures one. Evaluate that relevance on an
x86_64 Linux host, or over SSH against real hardware.

`--engine` picks the container engine: `auto` (default, prefers Docker and
falls back to podman only if Docker is unreachable), `docker`, or `podman`.

## Requirements

- Python 3.11.5+
- Docker or podman for `--container`; SSH access for remote hosts
- A BigFix REST or SaaS connection for `--fastquery` (see § Fast Query)
- On macOS, `qna` needs root — `--local` implies `--become` there automatically
  (pass `--no-become` to opt out); over SSH it stays opt-in, since the remote
  platform isn't known up front. `--become` uses `sudo -n`, so it needs
  passwordless sudo or a cached credential; it never prompts.

SSH host keys are verified against `~/.ssh/known_hosts` like the `ssh` CLI,
so a brand-new endpoint needs its key trusted first. As with `ssh`, the lookup
ignores the case of the hostname. For throwaway lab hosts,
`--insecure-skip-host-key-check` skips that at the cost of the connection's
protection against interception.

Windows endpoints need OpenSSH server and nothing else — commands are invoked
through `powershell.exe` explicitly, so the stock `cmd.exe` default shell works
and no registry change is required.

## Development

```bash
uv sync
uv run pytest
```

The unit suite runs offline on a bare machine. Tests needing a real qna
binary, Docker, sshd, or the network are marked and auto-skip — see
[DESIGN.md § Testing](DESIGN.md#testing).

## Prior art

- [`jgstew/EvaluateRelevance`](https://github.com/jgstew/EvaluateRelevance) —
  the local qna wrapper and output parser this ports.
- [`jgstew/tools`](https://github.com/jgstew/tools) — the canonical
  `bash/bigfix_run_qna_*.sh` and `CMD/bigfix_run_qna_win.bat` bootstrap
  scripts, ported here into `bootstrap/` with the pinned version turned into a
  parameter and the download moved to the controller.
- [`jgstew/remote_relevance`](https://github.com/jgstew/remote_relevance) —
  an earlier action-deployment approach, superseded by the SSH and container
  transports.

## Demo

![Demo](docs/demos/demo_1.svg)

## License

MIT — see [LICENSE](LICENSE).
