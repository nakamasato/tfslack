# tfslack

One Slack line per Terraform / OpenTofu apply.

```
🟢 [prod] Apply complete! Resources: 10 added, 0 changed, 2 destroyed. (Add bucket #123)
🔴 [prod] apply failed: Error acquiring the state lock (Add bucket #123, run)
```

When a stack fails and a later apply succeeds, the success is posted as a reply in the failure's thread
and also shown in the channel, so "it was fixed" is visible without scrolling.

It works with a plain `terraform apply`, OpenTofu, Terragrunt, tfaction or anything else that prints
Terraform's human-readable output. Neither Terraform nor tfaction exposes the apply result as an output
(tfaction and tfcmt have no Slack notification), so the result is read from the apply log.

## Where the apply result comes from

The line Terraform prints at the end of an apply:

```
Apply complete! Resources: 10 added, 0 changed, 2 destroyed.
```

Every such line in the log is summed (`Destroy complete!` too). No such line means 0/0/0, which is also what a failed apply
reads as; a failure is reported from the first `Error:` line instead. Output of `terraform apply -json` has no such line and is not supported.

## Two ways to give it the log

**A. Same job (plain `terraform apply`).** Keep the output in a file and add a last step with `if: always()`.

```yaml
jobs:
  apply:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: read
    defaults:
      run:
        shell: bash   # adds pipefail, so tee does not hide a failing terraform
    steps:
      - uses: actions/checkout@v7
      - run: terraform apply -auto-approve 2>&1 | tee apply.log
      - if: always()
        uses: <owner>/tfslack@<full-commit-sha>
        with:
          slack_bot_token: ${{ secrets.SLACK_BOT_TOKEN }}
          channel: C0123456789
          targets: '["prod"]'          # exactly one stack in this mode
          log_file: apply.log
          status: ${{ job.status }}
```

If a step before `terraform apply` fails (for example init), pipe it into the same file, or the failure line has no reason.

**B. Separate job (the apply is hidden inside another action such as tfaction).** A later job reads the finished apply job's log
through the API.

```yaml
jobs:
  apply:
    name: apply (${{ matrix.stack }})
    strategy:
      matrix:
        stack: [gcp-a, gcp-b]
    # ... runs terraform apply ...

  notify:
    needs: apply
    if: always() && needs.apply.result != 'skipped' && needs.apply.result != 'cancelled'
    continue-on-error: true
    runs-on: ubuntu-latest
    permissions:
      actions: read
      pull-requests: read
    steps:
      - uses: <owner>/tfslack@<full-commit-sha>
        with:
          slack_bot_token: ${{ secrets.SLACK_BOT_TOKEN }}
          channel: C0123456789
          targets: '["gcp-a","gcp-b"]'
```

The apply job of a stack must be named as `job_name` says (default `apply ({target})`). A reusable-workflow prefix
(`caller / apply (gcp-a)`) is fine.

## Requirements

- **Trigger**: any. The commit to report is `sha` (default `github.sha`). Its PR is looked up through the API, so squash, merge and rebase all work.
  Without a PR (direct push) the message links the commit.
- **GitHub token permissions**: `pull-requests: read` for the PR lookup; `actions: read` for mode B (jobs and logs).
- **Slack bot token**: `chat:write`, and the bot must be in the channel. For threading, also `channels:history` (public)
  or `groups:history` (private). Without it every message is a new message and a warning is printed.
- **Channel**: the channel ID, not the name.
- **Stack names** are unique per channel. They are stored in Slack message metadata, so editing or deleting the bot's messages breaks the
  threading for that stack. Only the latest 200 messages are searched.
- **Concurrency**: two applies of the same stack at once race on the thread decision; use `concurrency` in the caller.
- The token is passed in; this action fetches nothing from a secret store. Fetch it yourself first if you keep it elsewhere.

## Inputs

| Input | Required | Default | |
|---|---|---|---|
| `slack_bot_token` | yes | | Bot token |
| `channel` | yes | | Channel ID |
| `targets` | yes | | JSON array of stack names |
| `log_file` | | | Mode A: file with the terraform output |
| `status` | mode A | | `${{ job.status }}` |
| `job_name` | | `apply ({target})` | Mode B: apply job name; `{target}` is the stack |
| `success_template` | | see `action.yaml` | Message for success |
| `failure_template` | | see `action.yaml` | Message for failure |
| `github_token` | | `github.token` | |
| `sha` | | `github.sha` | Commit to report |

`{result}` is Terraform's own line (the single `Apply complete!` line as printed; with several lines, the summed counts in the same format).
Template placeholders: `{stack}` `{result}` `{add}` `{change}` `{destroy}` `{error}` `{pr}` `{run_url}` `{sha}` `{repository}` `{actor}`.
`{pr}` and `{run_url}` are already Slack links (`{pr}` is `<url|title #123>`), `{error}` is escaped. Unknown placeholders stay as they are.

A successful apply that changed nothing is not posted, unless it follows an unresolved failure.
Cancelled and skipped applies are never posted. A failed notification is a warning, never a failed step.

## Develop

`python3 -m unittest` checks the log parsing, template rendering, thread decision and PR lookup offline. The action needs only `python3` (preinstalled on GitHub-hosted Linux and macOS runners) and uses nothing but the standard library.
