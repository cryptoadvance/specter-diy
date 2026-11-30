#!/usr/bin/env python3
"""Security and behavior tests for the approval-gated paired preview dispatcher."""
from base64 import b64encode
import json
from pathlib import Path
from unittest.mock import patch
import os
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_browser_preview as app

ROOT = Path(__file__).resolve().parents[2]
BASE = "cryptoadvance/specter-diy"
SERVICE = "cryptoadvance/specter-diy-web-simulator"
HEAD = "a" * 40
BASE_SHA = "b" * 40
UPDATED = "2026-11-20T10:00:00Z"


def environ(event="workflow_run"):
    return {
        "BASE_REPOSITORY": BASE,
        "PR_NUMBER": "",
        "CI_RUN_ID": "777",
        "EVENT_NAME": event,
        "COMMENT_ID": "",
        "ACTION": "build",
        "GITHUB_ACTOR": "maintainer",
        "GITHUB_RUN_ID": "888",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_TOKEN": "ci-token",
        "WEB_SIMULATOR_DISPATCH_TOKEN": "dispatch-token",
        "WEB_SIMULATOR_REPOSITORY": SERVICE,
    }


def live_pr(state="open", sha=HEAD):
    return {
        "number": 391, "state": state, "created_at": "2026-10-01T12:00:00Z",
        "updated_at": UPDATED,
        "head": {"repo": {"full_name": "contributor/specter-diy"}, "sha": sha, "ref": "feature"},
        "base": {"repo": {"full_name": BASE}, "sha": BASE_SHA, "ref": "master"},
    }


def ci_run(status="in_progress", conclusion=None, sha=HEAD):
    return {"id": 777, "name": "CI", "event": "pull_request", "status": status,
            "conclusion": conclusion, "head_sha": sha,
            "head_repository": {"full_name": "contributor/specter-diy"},
            "repository": {"full_name": BASE},
            "path": ".github/workflows/test.yml", "pull_requests": []}


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.pr = live_pr()
        self.run = ci_run()
        self.calls = []
        self.permission = "write"
        self.comments = []
        self.events = []
        self.command_body = "/Build"
        self.deleted_auto = False

    @staticmethod
    def auto_comment(created_at="2026-11-20T09:00:00Z", updated_at=None):
        return {"id": 71, "issue_url": f"https://api.github.com/repos/{BASE}/issues/391",
                "body": "/build-auto", "user": {"login": "maintainer"},
                "created_at": created_at, "updated_at": updated_at or created_at}

    def gh(self, method, path, token, data=None):
        self.calls.append((method, path, token, data))
        if path == f"/repos/{BASE}/actions/runs/777":
            return self.run
        if path.startswith(f"/repos/{BASE}/pulls?"):
            return [self.pr]
        if path == f"/repos/{BASE}/pulls/391":
            return self.pr
        if path == f"/repos/{SERVICE}/contents/.preview-state/pr/391.json?ref=gh-pages":
            if not self.comments:
                raise RuntimeError("GitHub API GET returned HTTP 404")
            raw = json.dumps({"comment_state": {"approval": {
                "comment_id": 71, "active": True,
                "created_at": self.comments[0]["created_at"]}}}).encode()
            return {"type": "file", "path": ".preview-state/pr/391.json", "size": len(raw),
                    "encoding": "base64", "content": b64encode(raw).decode()}
        if path == "/graphql":
            reopened = [e for e in self.events if e["event"] == "reopened"]
            nodes = [{"createdAt": reopened[-1]["created_at"]}] if reopened else []
            return {"data": {"repository": {"pullRequest": {"state": "OPEN",
                "timelineItems": {"nodes": nodes}}}}}
        if path == f"/repos/{BASE}/issues/comments/71":
            if not self.comments or self.deleted_auto:
                raise RuntimeError("GitHub API GET returned HTTP 404")
            return self.comments[0]
        if path == f"/repos/{SERVICE}":
            return {"default_branch": "main"}
        if path == f"/repos/{BASE}/issues/comments/55":
            return {"issue_url": f"https://api.github.com/repos/{BASE}/issues/391",
                    "body": self.command_body, "user": {"login": "maintainer"},
                    "created_at": "2026-11-20T09:00:00Z",
                    "updated_at": "2026-11-20T09:00:00Z"}
        if path.startswith(f"/repos/{BASE}/issues/391/comments?"):
            return self.comments
        if path.startswith(f"/repos/{BASE}/issues/391/events?"):
            return self.events
        if path == f"/repos/{BASE}/collaborators/maintainer/permission":
            return {"permission": self.permission}
        if method == "POST":
            return None
        self.fail(f"Unexpected API: {method} {path}")

    def invoke(self, event="workflow_run", **changes):
        env = {**environ(event), **changes}
        with patch.dict(os.environ, env), patch.object(app, "gh", side_effect=self.gh):
            app.main()

    def posts(self):
        return [c for c in self.calls if c[0] == "POST" and c[1] != "/graphql"]

    def test_started_native_pr_ci_dispatches_full_combined_build(self):
        self.invoke()
        self.assertEqual(len(self.posts()), 1)
        method, url, token, body = self.posts()[0]
        self.assertEqual(token, "dispatch-token")
        self.assertEqual(url, f"/repos/{SERVICE}/actions/workflows/preview.yml/dispatches")
        self.assertEqual(body["inputs"]["action"], "build")
        self.assertEqual(body["inputs"]["head_sha"], HEAD)
        self.assertEqual(body["inputs"]["base_sha"], BASE_SHA)
        self.assertEqual(body["inputs"]["pr_number"], "391")
        self.assertNotIn("force_rebuild", body["inputs"])

    def test_pending_or_unrelated_ci_cannot_start_build(self):
        for run in (ci_run(status="completed", conclusion="action_required"),
                    ci_run(sha="c" * 40),
                    dict(ci_run(), path=".github/workflows/other.yml"),
                    dict(ci_run(), event="workflow_dispatch")):
            with self.subTest(run=run):
                self.run = run
                self.calls = []
                self.invoke()
                self.assertFalse(self.posts())
        self.run = ci_run()

    def test_stale_commit_cannot_be_built(self):
        self.pr = live_pr(sha="f" * 40)
        self.invoke()
        self.assertFalse(self.posts())

    def test_draft_is_not_built_but_closed_draft_is_cleaned_up(self):
        self.pr["draft"] = True
        self.invoke()
        self.assertFalse(self.posts())
        self.invoke("issue_comment", PR_NUMBER="391", COMMENT_ID="55")
        self.assertFalse(self.posts())
        self.pr["state"] = "closed"
        self.invoke("pull_request_target", PR_NUMBER="391", ACTION="delete")
        self.assertEqual(self.posts()[0][3]["inputs"]["action"], "delete")

    def test_live_pr_is_rechecked_before_dispatch(self):
        original = self.gh
        def changed(method, path, token, data=None):
            if path == f"/repos/{BASE}/pulls/391":
                return live_pr(sha="f" * 40)
            return original(method, path, token, data)
        with patch.dict(os.environ, environ()), patch.object(app, "gh", side_effect=changed):
            app.main()
        self.assertFalse(self.posts())

    def test_maintainer_build_command_bypasses_native_gate(self):
        self.invoke("issue_comment", PR_NUMBER="391", COMMENT_ID="55")
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.posts()[0][3]["inputs"]["force_rebuild"], "true")
        self.assertIn("/preview.yml/dispatches", self.posts()[0][1])

    def test_read_only_cannot_dispatch(self):
        self.permission = "read"
        self.invoke("issue_comment", PR_NUMBER="391", COMMENT_ID="55")
        self.assertFalse(self.posts())

    def test_noncommand_comment_is_rejected(self):
        c = {"issue_url": f"https://api.github.com/repos/{BASE}/issues/391",
             "body": "/build please", "user": {"login": "maintainer"}}
        with patch.object(app, "gh") as api:
            self.assertFalse(app.is_maintainer_command(BASE, 391, c, "token"))
            api.assert_not_called()

    def test_untrusted_pr_requests_only_approval_notice(self):
        self.invoke("pull_request_target", PR_NUMBER="391")
        self.assertEqual(len(self.posts()), 1)
        self.assertIn("/approval.yml/dispatches", self.posts()[0][1])
        self.assertEqual(self.posts()[0][3]["inputs"]["head_sha"], HEAD)

    def test_close_event_requests_cleanup(self):
        self.pr = live_pr(state="closed")
        self.invoke("pull_request_target", PR_NUMBER="391", ACTION="delete")
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.posts()[0][3]["inputs"]["action"], "delete")

    def test_workflow_dispatch_requires_writer(self):
        self.invoke("workflow_dispatch", PR_NUMBER="391")
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.posts()[0][3]["inputs"]["force_rebuild"], "true")
        self.calls = []
        self.permission = "read"
        self.invoke("workflow_dispatch", PR_NUMBER="391")
        self.assertFalse(self.posts())


    def test_build_auto_comment_triggers_combined_build(self):
        self.command_body = "/build-auto"
        self.invoke("issue_comment", PR_NUMBER="391", COMMENT_ID="55")
        self.assertEqual(len(self.posts()), 2)
        self.assertIn("/auto-mode.yml/dispatches", self.posts()[0][1])
        self.assertIn("/preview.yml/dispatches", self.posts()[1][1])
        self.assertEqual(self.posts()[0][3]["inputs"]["head_sha"],
                         self.posts()[1][3]["inputs"]["head_sha"])
        self.assertEqual(self.posts()[0][3]["inputs"]["base_sha"],
                         self.posts()[1][3]["inputs"]["base_sha"])
        self.assertNotIn("force_rebuild", self.posts()[1][3]["inputs"])

    def test_read_only_build_auto_comment_cannot_trigger(self):
        self.command_body = "/build-auto"
        self.permission = "read"
        self.invoke("issue_comment", PR_NUMBER="391", COMMENT_ID="55")
        self.assertFalse(self.posts())

    def test_build_auto_runs_each_new_commit_without_native_ci_approval(self):
        self.comments = [self.auto_comment()]
        self.invoke("pull_request_target", PR_NUMBER="391", GITHUB_EVENT_ACTION="synchronize")
        self.assertEqual(len(self.posts()), 1)
        self.assertIn("/preview.yml/dispatches", self.posts()[0][1])

    def test_native_ci_survives_state_lookup_failure(self):
        original = self.gh
        def unavailable(method, path, token, data=None):
            if "/contents/.preview-state/" in path:
                raise RuntimeError("GitHub API GET returned HTTP 503")
            return original(method, path, token, data)
        with patch.dict(os.environ, environ()), patch.object(app, "gh", side_effect=unavailable):
            app.main()
        self.assertEqual(len(self.posts()), 1)
        self.assertIn("/preview.yml/dispatches", self.posts()[0][1])

    def test_auto_lookup_failure_never_authorizes_unapproved_code(self):
        original = self.gh
        def unavailable(method, path, token, data=None):
            if "/contents/.preview-state/" in path:
                raise RuntimeError("GitHub API GET returned HTTP 503")
            return original(method, path, token, data)
        env = {**environ("pull_request_target"), "PR_NUMBER": "391", "GITHUB_EVENT_ACTION": "synchronize"}
        with patch.dict(os.environ, env), patch.object(app, "gh", side_effect=unavailable):
            with self.assertRaises(RuntimeError):
                app.main()
        self.assertFalse(self.posts())

    def test_state_pointer_never_scans_comments(self):
        self.comments = [self.auto_comment()]
        self.invoke("pull_request_target", PR_NUMBER="391", GITHUB_EVENT_ACTION="synchronize")
        self.assertEqual(len([c for c in self.calls if "/contents/.preview-state/" in c[1]]), 1)
        self.assertFalse(any("/issues/391/comments?" in c[1] for c in self.calls))
        self.assertFalse(any(c[1] == "/graphql" and "issueComments" in c[3]["query"] for c in self.calls))

    def test_native_ci_dispatches_independently_of_auto_approval(self):
        self.comments = [self.auto_comment()]
        self.invoke("workflow_run")
        self.assertEqual(len(self.posts()), 1)
        self.assertIn("/preview.yml/dispatches", self.posts()[0][1])
        self.assertNotIn("force_rebuild", self.posts()[0][3]["inputs"])
        self.assertFalse(any("/contents/.preview-state/" in c[1] or c[1] == "/graphql"
                             for c in self.calls))

    def test_close_cancels_auto_and_dispatches_cleanup(self):
        self.comments = [self.auto_comment()]
        self.pr = live_pr(state="closed")
        self.invoke("pull_request_target", PR_NUMBER="391", ACTION="delete",
                    GITHUB_EVENT_ACTION="closed")
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(self.posts()[0][3]["inputs"]["action"], "delete")

    def test_reopen_revokes_prior_auto_approval(self):
        self.comments = [self.auto_comment()]
        self.events = [{"event": "closed", "created_at": "2026-11-20T09:10:00Z"},
                       {"event": "reopened", "created_at": "2026-11-20T09:20:00Z"}]
        self.invoke("pull_request_target", PR_NUMBER="391", GITHUB_EVENT_ACTION="synchronize")
        self.assertEqual(len(self.posts()), 2)
        self.assertIn("/auto-mode.yml/dispatches", self.posts()[0][1])
        self.assertIn("/approval.yml/dispatches", self.posts()[1][1])
        self.calls.clear()
        self.invoke("workflow_run")
        self.assertEqual(len(self.posts()), 1)
        self.assertIn("/preview.yml/dispatches", self.posts()[0][1])
        self.assertFalse(any("/contents/.preview-state/" in c[1] for c in self.calls))

    def test_reopen_requires_new_auto_command_before_future_commits(self):
        self.comments = [self.auto_comment(created_at="2026-11-20T09:25:00Z")]
        self.events = [{"event": "reopened", "created_at": "2026-11-20T09:20:00Z"}]
        self.invoke("pull_request_target", PR_NUMBER="391", GITHUB_EVENT_ACTION="synchronize")
        self.assertEqual(len(self.posts()), 1)
        self.assertIn("/preview.yml/dispatches", self.posts()[0][1])

    def test_edited_auto_comment_does_not_authorize_new_commits(self):
        self.comments = [self.auto_comment(updated_at="2026-11-20T09:05:00Z")]
        self.invoke("pull_request_target", PR_NUMBER="391", GITHUB_EVENT_ACTION="synchronize")
        self.assertEqual(len(self.posts()), 2)
        self.assertIn("/auto-mode.yml/dispatches", self.posts()[0][1])
        self.assertIn("/approval.yml/dispatches", self.posts()[1][1])

    def test_deleted_auto_comment_revokes_permission(self):
        self.comments = [self.auto_comment()]
        self.deleted_auto = True
        self.invoke("pull_request_target", PR_NUMBER="391", GITHUB_EVENT_ACTION="synchronize")
        self.assertEqual(len(self.posts()), 2)
        self.assertIn("/auto-mode.yml/dispatches", self.posts()[0][1])
        self.assertEqual(self.posts()[0][3]["inputs"]["action"], "clear")
        self.assertNotIn("head_sha", self.posts()[0][3]["inputs"])
        self.assertIn("/approval.yml/dispatches", self.posts()[1][1])

    def test_writer_permission_is_rechecked_for_auto_on_each_commit(self):
        self.comments = [self.auto_comment()]
        self.permission = "read"
        self.invoke("pull_request_target", PR_NUMBER="391", GITHUB_EVENT_ACTION="synchronize")
        self.assertEqual(len(self.posts()), 2)
        self.assertIn("/auto-mode.yml/dispatches", self.posts()[0][1])
        self.assertIn("/approval.yml/dispatches", self.posts()[1][1])

    def test_repeated_commands_from_same_user_require_one_permission_lookup(self):
        self.comments = [self.auto_comment()] * 50
        self.permission = "read"
        self.invoke("pull_request_target", PR_NUMBER="391", GITHUB_EVENT_ACTION="synchronize")
        lookups = [c for c in self.calls if c[1].endswith("/maintainer/permission")]
        self.assertEqual(len(lookups), 1)

    def test_irrelevant_issue_history_does_not_break_auto_approval(self):
        self.comments = [self.auto_comment()]
        self.events = [{"event": "commented", "created_at": UPDATED}] * 100
        self.invoke("pull_request_target", PR_NUMBER="391", GITHUB_EVENT_ACTION="synchronize")
        self.assertIn("/preview.yml/dispatches", self.posts()[0][1])

    def test_auto_comment_invalid_on_a_different_pr(self):
        self.comments = [dict(self.auto_comment(), issue_url="https://api.github.com/repos/cryptoadvance/specter-diy/issues/392")]
        self.invoke("pull_request_target", PR_NUMBER="391", GITHUB_EVENT_ACTION="synchronize")
        self.assertIn("/approval.yml/dispatches", self.posts()[-1][1])

    def test_workflow_includes_build_auto_comment_trigger(self):
        workflow = (ROOT / ".github/workflows/pr-build-dispatch.yml").read_text()
        self.assertIn("github.event.comment.body == '/build-auto'", workflow)
        self.assertIn("GITHUB_EVENT_ACTION:", workflow)

    def test_workflow_and_trust_boundary(self):
        workflow = (ROOT / ".github/workflows/pr-build-dispatch.yml").read_text()
        self.assertIn("workflow_run:", workflow)
        self.assertIn("types: [in_progress]", workflow)
        self.assertIn("issue_comment:", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("github.event.comment.body == '/build'", workflow)
        self.assertIn("ref: @@{{ github.event.repository.default_branch }}".replace("@@", "$"), workflow)
        self.assertNotIn("pull-requests: write", workflow)
        self.assertNotIn("issues: write", workflow)
        self.assertNotIn("pull_request.head.repo.full_name", workflow)
        self.assertNotIn("pull_request_target:\n    types: [edited", workflow)


if __name__ == "__main__":
    unittest.main()
