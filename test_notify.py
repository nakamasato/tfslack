"""Offline check of the pure parts. Run: python3 -m unittest"""
import unittest

import notify

LINE = "Apply complete! Resources: 10 added, 0 changed, 2 destroyed."


class NotifyTest(unittest.TestCase):
    def test_counts_sum_every_line(self):
        log = "Apply complete! Resources: 1 added, 2 changed, 0 destroyed.\nApply complete! Resources: 3 added, 0 changed, 1 destroyed.\n"
        self.assertEqual(notify.parse_counts(log), (4, 2, 1))

    def test_counts_destroy_and_no_changes(self):
        self.assertEqual(notify.parse_counts("Destroy complete! Resources: 4 destroyed.\n"), (0, 0, 4))
        self.assertEqual(notify.parse_counts("No changes.\n"), (0, 0, 0))

    def test_result_line_single_line_is_verbatim(self):
        log = "2026-12-08T00:00:00.1234567Z " + LINE + "\r\n"
        self.assertEqual(notify.result_line(notify.ANSI.sub("", log)), LINE)

    def test_result_line_falls_back_to_sums(self):
        two = "Apply complete! Resources: 1 added, 0 changed, 0 destroyed.\nApply complete! Resources: 2 added, 0 changed, 0 destroyed.\n"
        self.assertEqual(notify.result_line(two), "Apply complete! Resources: 3 added, 0 changed, 0 destroyed.")
        self.assertEqual(notify.result_line("No changes.\n"), "Apply complete! Resources: 0 added, 0 changed, 0 destroyed.")

    def test_first_error_skips_runner_line_and_escapes(self):
        log = "│ Error: boom <x> & y\n##[error]Process completed with exit code 1.\n"
        self.assertEqual(notify.first_error(log), "boom &lt;x&gt; &amp; y")
        self.assertEqual(notify.first_error("Error: Process completed with exit code 1.\n"), "")

    def test_render_is_single_pass(self):
        self.assertEqual(notify.render("[{stack}] {add} {missing}", {"stack": "a&b{add}", "add": "1"}), "[a&b{add}] 1 {missing}")

    def test_thread_for(self):
        def msg(ts, stack, status, thread_ts=None):
            m = {"ts": ts, "metadata": {"event_type": "tfslack", "event_payload": {"stack": stack, "status": status}}}
            if thread_ts:
                m["thread_ts"] = thread_ts
            return m

        history = {"messages": [
            msg("9", "b", "success", "1"), msg("5", "c", "failure"), msg("4", "d", "failure", "2"),
            msg("3", "a", "success"), msg("1", "b", "failure"), {"ts": "0", "text": "unrelated"}]}
        self.assertEqual(notify.thread_for(history, "a"), "")   # latest is a success
        self.assertEqual(notify.thread_for(history, "b"), "")   # failure already resolved by the broadcast reply
        self.assertEqual(notify.thread_for(history, "c"), "5")  # unresolved failure
        self.assertEqual(notify.thread_for(history, "d"), "2")  # a repeated failure keeps the root of its thread
        self.assertEqual(notify.thread_for(history, "z"), "")   # never posted

    def test_pr_ref(self):
        pulls = [{"merge_commit_sha": "zzz", "number": 1, "title": "other", "html_url": "u1"},
                 {"merge_commit_sha": "abcdef1234567", "number": 7, "title": "fix <it>", "html_url": "u7"}]
        ref = notify.pr_ref(lambda p: pulls, "o/r", "abcdef1234567", "https://github.com")
        self.assertEqual(ref, "<u7|fix &lt;it&gt; #7>")

        def no_pr(path):
            return [] if path.endswith("/pulls") else {"commit": {"message": "direct <push>\n\nbody"}}

        ref = notify.pr_ref(no_pr, "o/r", "abcdef1234567", "https://github.com")
        self.assertEqual(ref, "<https://github.com/o/r/commit/abcdef1234567|abcdef1 direct &lt;push&gt;>")


class FakeGitHub:
    def __init__(self, jobs, logs):
        self._jobs, self._logs = jobs, logs

    def jobs(self, repo, run_id, attempt):
        return self._jobs

    def log(self, repo, job_id):
        return self._logs[job_id]


class FakeSlack:
    def __init__(self):
        self.posts = []

    def post(self, channel, text, stack, status, thread_ts):
        self.posts.append((stack, status, text, thread_ts))


ENV = {
    "REPO": "o/r", "RUN_ID": "5", "RUN_ATTEMPT": "1", "SERVER_URL": "https://github.com", "SHA": "abcdef1234567",
    "ACTOR": "alice", "CHANNEL": "C123", "JOB_NAME": "apply ({target})", "LOG_FILE": "", "STATUS": "",
    "SUCCESS_TEMPLATE": "OK [{stack}] {result} ({pr})", "FAILURE_TEMPLATE": "NG [{stack}] {error} ({pr}, <{run_url}|run>)",
}
FAILED = {"messages": [{"ts": "7", "metadata": {"event_type": "tfslack", "event_payload": {"stack": "a", "status": "failure"}}}]}


class NotifyTargetTest(unittest.TestCase):
    def run_target(self, conclusion, log, history=None, **env):
        gh = FakeGitHub([{"name": "apply-stage1 / apply (a)", "id": 11, "conclusion": conclusion}], {11: log})
        slack = FakeSlack()
        notify.notify_target({**ENV, **env}, gh, slack, history or {"messages": []}, "<pr>", "a")
        return slack.posts

    def test_success_posts_terraform_line(self):
        log = "\x1b[32m" + LINE + "\x1b[0m\n"
        self.assertEqual(self.run_target("success", log), [("a", "success", "OK [a] " + LINE + " (<pr>)", "")])

    def test_success_replies_in_thread_of_unresolved_failure(self):
        self.assertEqual(self.run_target("success", LINE, FAILED)[0][3], "7")

    def test_noop_success_is_skipped_unless_a_failure_is_open(self):
        self.assertEqual(self.run_target("success", "No changes.\n"), [])
        self.assertEqual(len(self.run_target("success", "No changes.\n", FAILED)), 1)

    def test_failure_posts_error_and_job_link(self):
        posts = self.run_target("failure", "│ Error: state lock\n")
        self.assertEqual(posts, [("a", "failure", "NG [a] state lock (<pr>, <https://github.com/o/r/actions/runs/5/job/11|run>)", "")])

    def test_cancelled_is_not_posted(self):
        self.assertEqual(self.run_target("cancelled", ""), [])

    def test_log_file_mode(self):
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".log") as f:
            f.write(LINE + "\n")
            f.flush()
            posts = self.run_target("ignored", "", LOG_FILE=f.name, STATUS="success")
        self.assertEqual(posts, [("a", "success", "OK [a] " + LINE + " (<pr>)", "")])


if __name__ == "__main__":
    unittest.main()
