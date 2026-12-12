#!/usr/bin/env python3
"""tfslack: one Slack line per Terraform apply.

Terraform (and tfaction) expose the apply result nowhere else, so the line
"Apply complete! Resources: ..." is read from the log: from a file (same-job mode)
or from the finished apply job through the API.
"""
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

ANSI = re.compile(r"\x1b\[[0-9;]*m")
COMPLETE = re.compile(r"((?:Apply|Destroy) complete! Resources:.*)$")
ERROR = re.compile(r"Error: (.*)$")
COUNTS = {k: re.compile(r"(\d+) " + k) for k in ("added", "changed", "destroyed")}
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def result_lines(log):
    return [m.group(1).strip() for m in map(COMPLETE.search, log.splitlines()) if m]


def parse_counts(log):
    """Sum of every "Resources:" line (terragrunt run-all prints one per module).

    A failed apply prints none, so it reads as 0/0/0.
    """
    total = dict.fromkeys(COUNTS, 0)
    for line in result_lines(log):
        for key, rx in COUNTS.items():
            m = rx.search(line)
            if m:
                total[key] += int(m.group(1))
    return total["added"], total["changed"], total["destroyed"]


def result_line(log):
    """Terraform's own line when the log has exactly one, otherwise the summed counts in the same format."""
    lines = result_lines(log)
    if len(lines) == 1:
        return lines[0]
    a, c, d = parse_counts(log)
    return f"Apply complete! Resources: {a} added, {c} changed, {d} destroyed."


def first_error(log):
    for line in log.splitlines():
        m = ERROR.search(line)
        if m and not m.group(1).startswith("Process completed"):
            return esc(m.group(1).strip()[:200])
    return ""


def render(template, values):
    # One pass, so a value that looks like a placeholder is never expanded again.
    return PLACEHOLDER.sub(lambda m: values.get(m.group(1), m.group(0)), template)


def pr_ref(get, repo, sha, server_url):
    """Mrkdwn link to the PR that introduced sha, or to the commit when there is none (direct push)."""
    try:
        pulls = get(f"/repos/{repo}/commits/{sha}/pulls")
    except Exception:
        pulls = []
    pulls = sorted(pulls, key=lambda p: p.get("merge_commit_sha") != sha)  # the merge commit's own PR first
    if pulls:
        p = pulls[0]
        return f"<{p['html_url']}|{esc(p['title'])} #{p['number']}>"
    try:
        subject = get(f"/repos/{repo}/commits/{sha}")["commit"]["message"].split("\n")[0]
    except Exception:
        subject = ""
    return f"<{server_url}/{repo}/commit/{sha}|{sha[:7]} {esc(subject)}>".replace(" >", ">")


def thread_for(history, stack):
    """Root ts of the thread to reply in: the latest message of this stack is a failure.

    Found through message metadata, so the text can be any template. History is newest first.
    """
    for m in history.get("messages", []):
        md = m.get("metadata") or {}
        payload = md.get("event_payload") or {}
        if md.get("event_type") == "tfslack" and payload.get("stack") == stack:
            return (m.get("thread_ts") or m["ts"]) if payload.get("status") == "failure" else ""
    return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class GitHub:
    def __init__(self, api_url, token):
        self.api_url = api_url
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}

    def get(self, path):
        req = urllib.request.Request(self.api_url + path, headers=self.headers)
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    def jobs(self, repo, run_id, attempt):
        jobs, page = [], 1
        while True:
            data = self.get(f"/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100&page={page}")
            jobs += data["jobs"]
            if len(data["jobs"]) < 100:
                return jobs
            page += 1

    def log(self, repo, job_id):
        # The log endpoint redirects to a signed URL. Follow it by hand so the token is not sent there.
        req = urllib.request.Request(f"{self.api_url}/repos/{repo}/actions/jobs/{job_id}/logs", headers=self.headers)
        try:
            with urllib.request.build_opener(_NoRedirect).open(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            location = e.headers.get("Location")
            if e.code not in (301, 302, 303, 307, 308) or not location:
                raise
        with urllib.request.urlopen(location, timeout=60) as r:
            return r.read().decode("utf-8", "replace")


class Slack:
    def __init__(self, token):
        self.token = token

    def _call(self, req):
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        if not data.get("ok"):
            raise RuntimeError(data.get("error", "unknown"))
        return data

    def history(self, channel):
        query = urllib.parse.urlencode({"channel": channel, "limit": 200, "include_all_metadata": "true"})
        req = urllib.request.Request(
            f"https://slack.com/api/conversations.history?{query}", headers={"Authorization": f"Bearer {self.token}"}
        )
        return self._call(req)

    def post(self, channel, text, stack, status, thread_ts):
        payload = {
            "channel": channel,
            "text": text,
            "unfurl_links": False,
            "metadata": {"event_type": "tfslack", "event_payload": {"stack": stack, "status": status}},
        }
        if thread_ts:
            payload.update(thread_ts=thread_ts, reply_broadcast=True)
        req = urllib.request.Request(
            "https://slack.com/api/chat.postMessage",
            data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json; charset=utf-8"},
        )
        self._call(req)


def warn(msg):
    print(f"::warning::tfslack: {msg}")


def notify_target(env, gh, slack, history, pr, stack):
    repo, run_id = env["REPO"], env["RUN_ID"]
    if env.get("LOG_FILE"):
        # Same-job mode: the caller captured the output itself, so no job lookup.
        conclusion = env["STATUS"]
        try:
            with open(env["LOG_FILE"], encoding="utf-8", errors="replace") as f:
                log = f.read()
        except OSError:
            log = ""
        run_url = f"{env['SERVER_URL']}/{repo}/actions/runs/{run_id}"
    else:
        name = env["JOB_NAME"].replace("{target}", stack)
        job = next((j for j in gh.jobs(repo, run_id, env["RUN_ATTEMPT"]) if j["name"].endswith(name)), None)
        if job is None:
            warn(f"no job named '{name}' in this run")
            return
        conclusion = job["conclusion"]
        try:
            log = gh.log(repo, job["id"])
        except Exception:
            log = ""
        run_url = f"{env['SERVER_URL']}/{repo}/actions/runs/{run_id}/job/{job['id']}"
    log = ANSI.sub("", log)

    thread_ts = thread_for(history, stack)
    error = result = ""
    counts = (0, 0, 0)
    if conclusion == "success":
        status, template = "success", env["SUCCESS_TEMPLATE"]
        counts = parse_counts(log)
        # A no-op apply is only worth a line when it follows an unresolved failure.
        if counts == (0, 0, 0) and not thread_ts:
            return
        result = result_line(log)
    elif conclusion == "failure":
        status, template = "failure", env["FAILURE_TEMPLATE"]
        error = first_error(log)
    else:  # cancelled / skipped
        return

    text = render(template, {
        "stack": stack, "result": result, "add": str(counts[0]), "change": str(counts[1]),
        "destroy": str(counts[2]), "error": error, "pr": pr, "run_url": run_url,
        "sha": env["SHA"][:7], "repository": repo, "actor": env["ACTOR"],
    })
    slack.post(env["CHANNEL"], text, stack, status, thread_ts)


def main():
    env = os.environ
    cfg = {k: env.get(k, "") for k in (
        "SLACK_BOT_TOKEN", "CHANNEL", "JOB_NAME", "SUCCESS_TEMPLATE", "FAILURE_TEMPLATE", "LOG_FILE", "STATUS",
        "SHA", "REPO", "SERVER_URL", "RUN_ID", "RUN_ATTEMPT", "ACTOR")}
    targets = json.loads(env["TARGETS"])
    if cfg["LOG_FILE"] and len(targets) != 1:
        print("::error::tfslack: log_file mode takes exactly one stack in targets")
        return 1

    gh = GitHub(env.get("GITHUB_API_URL", "https://api.github.com"), env["GH_TOKEN"])
    slack = Slack(cfg["SLACK_BOT_TOKEN"])
    pr = pr_ref(gh.get, cfg["REPO"], cfg["SHA"], cfg["SERVER_URL"])
    # Only the latest 200 messages are searched. Without a history scope every post is a new message.
    try:
        history = slack.history(cfg["CHANNEL"])
    except Exception as e:
        warn(f"conversations.history failed ({e}); posting without threads")
        history = {"messages": []}
    for stack in targets:
        try:
            notify_target(cfg, gh, slack, history, pr, stack)
        except Exception as e:
            warn(f"notification for '{stack}' failed: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
