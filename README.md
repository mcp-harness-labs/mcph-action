# mcph-action

GitHub Action for [mcph](https://github.com/mcp-harness-labs/mcph). On a pull request it reports, against
`main`, what changed in your MCP server: tool contracts, Doctor findings, recorded traces and eval results.

`mcph` runs on your runner. Only redacted telemetry (opaque IDs and statistics) is sent to
`https://api.mcph.cloud`, which stores the baseline and writes the report.

## Setup

1. Add an [`mcph.yaml`](https://mcp-harness-labs.github.io/mcph/latest/) for your server.
2. Create a project key and save it as the repository secret `MCPH_REDACTION_KEY`:

   ```bash
   openssl rand -hex 32 | gh secret set MCPH_REDACTION_KEY
   ```

   The key never leaves the runner. A new key starts a new baseline.
3. Add the workflow:

```yaml
name: mcph

on:
  pull_request:
    branches: [main]
  push:
    branches: [main] # records the baseline

permissions:
  contents: read
  id-token: write # authenticates to api.mcph.cloud; there is no API key
  pull-requests: write # the report comment
  checks: write # the check run

jobs:
  mcph:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
      - uses: actions/setup-python@v6
        with:
          python-version: "3.12"
      - run: pip install -e . # whatever your server needs to start
      - uses: mcp-harness-labs/mcph-action@v1
        with:
          config: mcph.yaml
          resolve-names: "true"
        env:
          MCPH_REDACTION_KEY: ${{ secrets.MCPH_REDACTION_KEY }}
```

The first pull request has nothing to compare with until a push to `main` has run.

## Evals

With eval suites in `mcph.yaml`, the action can run them too. GitHub's runners have no coding agent, so for the
`claude` preset, install Claude Code before the action and pass it a credential:

```yaml
      - run: npm install -g @anthropic-ai/claude-code
      - uses: mcp-harness-labs/mcph-action@v1
        with:
          config: mcph.yaml
          resolve-names: "true"
          run-evals: "true"
        env:
          MCPH_REDACTION_KEY: ${{ secrets.MCPH_REDACTION_KEY }}
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }} # or CLAUDE_CODE_OAUTH_TOKEN
```

Every run calls a model, on each pull request and each push to `main`. Pull requests from forks get no secrets,
so their evals cannot sign in.

[Running Evals in GitHub](https://mcp-harness-labs.github.io/mcph/latest/integrations/github/evals/) covers
writing the tasks, saving the credential and capping the cost. For a working setup, see
[`demo-server`](https://github.com/mcp-harness-labs/demo-server) and its
[eval regression sample](https://github.com/mcp-harness-labs/demo-server/pull/9).

## Inputs

| Input | Default | Meaning |
| :--- | :--- | :--- |
| `config` | `mcph.yaml` | Path from the repository root. Each path has its own baseline and comment. |
| `upload` | `true` | `false` runs the checks locally and sends nothing. |
| `doctor-strict` | `false` | Runs Doctor with `--strict` and fails the step when it fails. |
| `trace-glob` | | Recorded traces to check, such as `.mcph/traces/*.jsonl`. |
| `run-evals` | `false` | Runs the eval suites. This may call models, with your credentials in `env`. |
| `eval-suites` | all | Space-separated suite names. |
| `eval-args` | | Extra options for `mcph eval run`, such as `--require-scores`. |
| `resolve-names` | `false` | Shows names instead of opaque IDs in the comment and check run. |
| `fail-on-breaking` | `true` | Fails the step when the report's status is `fail`: a breaking change, a new Doctor error, a failed trace or an eval regression. |
| `link-members` | | On the paying org: up to 5 orgs that share its Scale plan, or `none`. See [below](#one-scale-subscription-for-several-orgs). |
| `member-of` | | On a linked org: the org that pays, or `none`. |
| `api-url` | `https://api.mcph.cloud/v1/analyze` | Analyze endpoint. |

## One Scale subscription for several orgs

A Scale subscription covers up to 5 more organizations or users: they get the Scale plan and share its
private PR quota and top-ups. Each side declares the link once, with a workflow in its **`.github`
repository**, on the default branch (`main` or `master`). Anyone who can write to that repository can change
the link, so restrict it.

```yaml
# <paying-org>/.github/.github/workflows/mcph-link.yml
name: mcph link

on: workflow_dispatch

permissions:
  id-token: write

jobs:
  link:
    runs-on: ubuntu-latest
    steps:
      - uses: mcp-harness-labs/mcph-action@v1
        with:
          link-members: |
            acme-labs
            acme-tools
```

Each linked org adds the same workflow to its own `.github` repository, with this step instead:

```yaml
      - uses: mcp-harness-labs/mcph-action@v1
        with:
          member-of: acme
```

Run both from the Actions tab. The run prints whether each org is linked or what is still missing. The
workflows for your pull requests do not change.

- `link-members` replaces the previous list. To add or remove an org, edit it and run again.
- `none` removes the link, on either side.
- With either input set, the action only links: it runs no checks and needs no checkout or project key.
- A linked org must be on the Free plan itself. Its public PRs still use its own 100 a month.

## Outputs

| Output | Value |
| :--- | :--- |
| `status` | `pass`, `warn`, `fail`, `quota_exhausted`, `diff_unavailable`, `skipped_fork` or `skipped_upload`. |
| `breaking-changes` | Number of breaking changes; `0` when nothing was compared. |

## When the step fails

| Situation | Step |
| :--- | :--- |
| Status `fail` with `fail-on-breaking` | fails |
| `doctor-strict` and Doctor fails | fails, after the upload |
| Invalid config, missing key or permission, request refused by the API | fails |
| PR credits used up (`quota_exhausted`) | passes |
| API unreachable or in error (`diff_unavailable`) | passes |
| Pull request from a fork (`skipped_fork`) or `upload: false` | passes |

GitHub gives fork pull requests neither secrets nor an OIDC token, so for them the checks only run locally.
Dependabot pull requests need `MCPH_REDACTION_KEY` among the Dependabot secrets.

## Privacy

- Uploaded: opaque IDs (HMAC with your key), counts, fingerprints, token estimates, eval results and costs,
  the config path, and the commit and pull request numbers. No names, schemas, descriptions or traces.
- Names used by `resolve-names` stay in a private directory under `$RUNNER_TEMP`, removed at the end of the
  step. They appear only in the comment and the check run, which anyone who can read the repository can see.
  The job summary keeps the opaque IDs.
- Trace failures show the tool name and a fixed reason, never the diagnostic message, which can quote
  argument values.
- When nothing is uploaded (fork or `upload: false`), `mcph` prints its usual report, names included, to the
  job log.

## Requirements

- A Linux or macOS runner.
- The action uses the `mcph` on `PATH` if it is 1.2.2 or newer. Otherwise it installs one into its own
  environment, so your server's dependencies stay as they are. Custom rule packs written in Python need your
  own `mcph`, installed next to them.
- With several servers in `mcph.yaml`, their tools are compared together, as one gateway.

## Contributing

```bash
uv run --python 3.12 --with pytest --with pyyaml pytest
actionlint
```

## License

[Apache-2.0](LICENSE)
