# LAREX Action SDK

> This SDK is work in progress. The public API can still change before LAREX
> Actions and the SDK are considered stable.

Python SDK for building [LAREX](https://github.com/OCR4all/larex) Action processors.

A processor fetches its runs from LAREX over HTTPS, so it needs no public address, no
open port and no shared secret. It can run on a server, a cluster or a workstation and
serve several LAREX instances at the same time. The SDK provides the worker, the
`larex-action` command, typed inputs, downloads, progress, cancellation and result uploads.

## Installation

```bash
uv add 'larex-action-sdk>=0.40.0,<0.41'
```

Upgrading from 0.30? Follow the [migration notes](CHANGELOG.md#migrating-from-030).
Version 0.40 needs a LAREX server that supports connected processors.

## Quickstart

Describe the Action in `actions/process.yml`, next to the Python file that loads it:

```yaml
version: 2
id: my-action
name: My Action
description: Returns the PAGE XML of every page.
targets: [PAGE]
inputs:
  xml: {level: required}
outputs:
  xml:
    enabled: true
locking: {mode: PAGES}
```

Create the processor:

```python
from larex_actions import ActionContext, Processor


async def process(ctx: ActionContext) -> None:
    action_input = await ctx.pull_input()
    total = len(action_input.pages)
    for index, page in enumerate(action_input.pages, start=1):
        await ctx.heartbeat(
            status_message=f"Processing page {index}/{total}: {page.name}",
            raise_on_cancel=True,
        )
        results = ctx.result_builder()
        xml_bytes = await ctx.download_bytes(page.xml[0])
        results.add_xml_bytes(
            page_id=page.id,
            content=xml_bytes,
            file_name=f"{page.name}-processed.xml",
        )
        await ctx.submit_page_results(page.id, results, f"Finished {page.name}")

    await ctx.complete(message="Done")


processor = Processor("My processor", package="my-processor")
processor.action("actions/process.yml", process)
```

Register it in `pyproject.toml`:

```toml
[project.entry-points."larex_actions"]
my-processor = "my_processor:processor"
```

Connect it to a LAREX once and start it:

```bash
uv run larex-action connect https://larex.example.org
uv run larex-action run
```

`connect` shows a code that an instance admin enters in LAREX under **Administration →
Actions → Processors**. The connection stays valid across restarts and updates of both sides.

| Command | Effect |
| --- | --- |
| `larex-action connect <address>` | Connects the processor to a LAREX |
| `larex-action run` | Fetches and processes runs until it's stopped |
| `larex-action connections` | Lists connections; fails if the processor isn't running |
| `larex-action disconnect <address>` | Removes a connection on both sides. If LAREX can't confirm it, the command fails and keeps the connection; `--force` removes it anyway, for a LAREX that no longer exists. |

| Variable | Meaning |
| --- | --- |
| `LAREX_MAX_CONCURRENT_RUNS` | Runs processed at the same time (default `1`) |
| `LAREX_STATE_DIR` | Folder for the connections (default `/data/larex` in containers, otherwise `~/.larex-action`) |
| `LAREX_WORKER_NAME` | Name of this worker (default: host name) |

## Documentation

The full guide lives in the LAREX documentation under
[Processor SDK](https://docs.larex.kallimachos.de/actions/processor-sdk/overview):

- [Quickstart](https://docs.larex.kallimachos.de/actions/processor-sdk/quickstart): creating, connecting and running a processor
- [Inputs and Targets](https://docs.larex.kallimachos.de/actions/processor-sdk/inputs): pulled input, targets, input requirements, image types, and dataset items
- [Results](https://docs.larex.kallimachos.de/actions/processor-sdk/results): result builder, page submissions, image variants, custom files, and run outcomes
- [Progress and Cancellation](https://docs.larex.kallimachos.de/actions/processor-sdk/progress-and-cancellation): progress, heartbeats, and cooperative cancellation
- [Dynamic Parameter Values](https://docs.larex.kallimachos.de/actions/processor-sdk/parameter-values): choices that come from the processor
- [Retries and Logging](https://docs.larex.kallimachos.de/actions/processor-sdk/retries-and-logging): `RetryPolicy` and transport diagnostics
- [Worker Protocol](https://docs.larex.kallimachos.de/actions/processor-sdk/worker-protocol): the HTTP API for processors without this SDK

Training, evaluation, and integration processors are described in
[Dataset Model Training](https://docs.larex.kallimachos.de/actions/training),
[Dataset Model Evaluation](https://docs.larex.kallimachos.de/actions/evaluation#submit-with-the-sdk), and
[Integration Actions](https://docs.larex.kallimachos.de/actions/integration#processor-sdk).

## Development

```bash
uv sync
uv run ruff format .
uv run ruff check .
uv run pyright
uv run pytest
uv build
```

The release workflow normally uses `python-semantic-release` on `main`.
Features and breaking changes bump the minor version while the SDK is below
1.0. Fixes and performance improvements bump the patch version. The workflow verifies the package, updates
`pyproject.toml` and `uv.lock`, creates the release commit/tag and GitHub release.
Run it manually from the Actions tab when you need to force a bump level or
create a prerelease.

For a prepared version such as 0.40.0, update `pyproject.toml`, `uv.lock` and
the changelog together. While the corresponding tag is missing, the workflow
runs verification and skips automatic versioning. When ready, publish a stable
GitHub release for the exact verified commit with the matching tag
(`v0.40.0`). This triggers PyPI publication. Automatic versioning resumes
on subsequent changes. Refresh processor lockfiles from PyPI after publication.

Configure a repository secret named `RELEASE_TOKEN` with a GitHub token that has
Contents read/write access. A PAT is required so the generated
tag/release triggers the existing PyPI publication workflow. Release candidate
tags containing `rc` publish to TestPyPI; published stable releases publish to
PyPI.
