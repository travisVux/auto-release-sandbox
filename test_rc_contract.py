"""Isolated hosted smoke tests for the copied release automation sources.

Nothing reaches the network or executes external commands inside these tests.
All workflow registry calls and GitHub write methods use in-process fakes.
"""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main, mock
import json
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures" / "scripts"))
from release import cli, gates, github_api as gh, notes_and_draft, registry as reg, state_and_version as sv

A, B, C, D, E = (digit * 40 for digit in "abcde")
REPO = "LMCache/LMCache"
FLOOR_TAG = "v0.5.9"
HIGH_TAG = "v0.6.0rc1"
LOW_TAG = "v0.5.10rc1"
REQUIRED = list(gates.DEFAULT_REQUIRED_RC_CHECKS)
WRITE_CALLS = (
    "create_release",
    "patch_release",
    "comment_release_tracker",
    "upsert_release_tracker",
)
RANK = {sha: index for index, sha in enumerate((A, B, C, D, E))}


class ReleaseSmoke(TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        for target in ("socket.socket", "subprocess.Popen", "urllib.request.urlopen"):
            self.stack.enter_context(
                mock.patch(target, side_effect=AssertionError(f"blocked I/O: {target}"))
            )
        for call in WRITE_CALLS:
            self.stack.enter_context(
                mock.patch.object(gh, call, side_effect=AssertionError(f"unstubbed GitHub write: {call}"))
            )
        self.stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "GITHUB_REPOSITORY": REPO,
                    "EVENT_NAME": "schedule",
                    "GH_TOKEN": "mock-only-never-sent",
                    "GITHUB_STEP_SUMMARY": str(self.temp / "plan-summary.md"),
                },
                clear=True,
            )
        )

    def patch(self, module, name, *args, **kwargs):
        return self.stack.enter_context(mock.patch.object(module, name, *args, **kwargs))

    def fixture(self, *, head, history, tags, checks, draft=None):
        self.tags = tags
        self.checks_seen = []
        self.ranges = []
        self.status = checks
        releases = [{"id": 1, "draft": False, "prerelease": False, "tag_name": FLOOR_TAG}]
        releases += [
            {"id": 2, "draft": False, "prerelease": True, "tag_name": tag}
            for tag in tags if tag != FLOOR_TAG
        ]
        if draft:
            releases.append(draft)

        def run_git(args):
            if args == ["rev-parse", "origin/dev"]:
                return head
            self.assertEqual(
                args,
                ["rev-list", "--first-parent", f"--max-count={cli.RC_CANDIDATE_HISTORY_LIMIT}", head],
            )
            return "\n".join(history)

        def is_ancestor(sha, ref):
            return RANK[sha] <= RANK[head if ref == "origin/dev" else ref]

        def ci(repo, sha, *, strict_rc):
            self.assertEqual(repo, REPO)
            self.assertTrue(strict_rc)
            self.checks_seen.append(sha)
            statuses = self.status.get(sha, ("queued", "queued"))
            return {
                check: {"sha": sha, "status": state}
                for check, state in zip(REQUIRED, statuses)
            }

        def prs(repo, base, sha, *, pr_cache):
            self.ranges.append((base, sha))
            return []

        self.patch(gh, "run_git", side_effect=run_git)
        self.patch(gh, "is_ancestor", side_effect=is_ancestor)
        self.patch(gh, "list_tags", return_value=tags)
        self.patch(gh, "list_releases", return_value=releases)
        self.patch(gh, "list_open_release_trackers", return_value=[])
        self.patch(gh, "list_merged_prs_in_range", side_effect=prs)
        self.patch(gh, "collect_ci_results", side_effect=ci)
        self.patch(gh, "tag_sha", return_value=None)
        self.patch(cli, "_probe_active_rc_targets", return_value=(True, True, True, []))
        self.patch(
            reg,
            "probe_pypi_versions",
            return_value=reg.PyPIVersionsProbe(
                status=reg.RegistryStatus.PRESENT, versions=["0.5.9"]
            ),
        )
        self.create = self.patch(gh, "create_release", return_value={"id": 100})
        self.saved = self.patch(cli, "_sync_rc_draft_and_tracker")

    def plan(self):
        p = self.temp / "plan.json"
        n = self.temp / "prs.json"
        self.assertEqual(cli.cmd_plan(plan_out=p, prs_out=n), 0)
        return json.loads(p.read_text(encoding="utf-8"))

    def publish(self, plan):
        os.environ.update(
            NEXT_RC_TAG=plan["next_rc_tag"],
            TARGET_VERSION=plan["target_version"],
            TARGET_SHA=plan["target_sha"],
        )
        notes = self.temp / "notes.json"
        notes.write_text(
            json.dumps({"target_sha": plan["target_sha"], "rc_notes": "rc", "stable_notes": "stable"}),
            encoding="utf-8",
        )
        return cli.cmd_publish_rc(notes_in=notes)

    def test_cancelled_successor_falls_back_to_newest_passing_sha(self):
        self.fixture(
            head=C, history=[C, B, A], tags={FLOOR_TAG: A},
            checks={C: ("cancelled", "success"), B: ("success", "success")},
        )
        plan = self.plan()
        self.assertEqual(plan["target_sha"], B)
        self.assertEqual(plan["rc_gate_verdict"], "PASS")
        self.assertEqual(self.ranges, [(FLOOR_TAG, B), (FLOOR_TAG, B)])
        self.assertEqual(self.publish(plan), 0)
        self.assertEqual(self.create.call_args.args[1]["target_commitish"], B)
        self.assertEqual(self.checks_seen, [C, B, B, B])

    def test_docs_only_skip_cannot_override_cancelled_build(self):
        self.fixture(
            head=D, history=[D, C, B, A], tags={FLOOR_TAG: A},
            checks={D: ("skipped", "success"), C: ("cancelled", "success"), B: ("success", "success")},
        )
        plan = self.plan()
        self.assertEqual(plan["target_sha"], B)
        self.assertEqual(self.checks_seen, [D, C, B, B])

    def test_writer_does_not_reselect_on_flagged_source(self):
        self.fixture(
            head=C, history=[C, B, A], tags={FLOOR_TAG: A},
            checks={C: ("cancelled", "success"), B: ("success", "success")},
        )
        plan = self.plan()
        self.status[B] = ("failure", "success")
        self.status[C] = ("success", "success")
        self.assertEqual(self.publish(plan), 1)
        self.create.assert_not_called()
        self.saved.assert_not_called()
        self.assertEqual(self.checks_seen, [C, B, B, B])

    def test_no_eligible_sha_does_not_rewind_past_active_rc(self):
        self.fixture(
            head=D, history=[D, C, B, A], tags={FLOOR_TAG: A, LOW_TAG: B},
            checks={D: ("skipped", "success"), C: ("cancelled", "success"),
                    B: ("failure", "success"), A: ("success", "success")},
        )
        plan = self.plan()
        self.assertEqual(plan["decision"], "BLOCK_NO_GREEN_DEV")
        self.assertFalse(plan["should_cut_rc"])
        self.assertEqual((plan["target_sha"], plan["next_rc_tag"]), ("", ""))
        self.assertEqual(self.checks_seen, [D, C, B])
        self.assertEqual(self.ranges, [])
        self.create.assert_not_called()

    def test_confirmed_downgrade_survives_plan_and_mocked_locked_publish(self):
        manifest = {
            "schema_version": 1, "state": "RC_ACTIVE", "release_id": "7",
            "version": "0.5.10", "previous_stable": "0.5.9",
            "confirmed_downgrade": True, "downgraded_from_rc_tag": HIGH_TAG,
            "candidate": {"tag": LOW_TAG, "source_sha": B, "approved_sha": ""},
            "artifacts": {}, "publication": {},
        }
        draft = {
            "id": 7, "draft": True, "tag_name": "untagged-fixture", "name": "",
            "body": notes_and_draft.merge_draft_dashboard(
                existing_body=None, target_version="0.5.10", auto_notes="",
                auto_status="", manifest_block=sv.render_manifest(manifest),
            ),
        }
        self.assertEqual(cli._release_target_base_version(draft), "0.5.10")
        self.fixture(
            head=E, history=[E, D, C, B, A], tags={FLOOR_TAG: A, LOW_TAG: B, HIGH_TAG: A},
            checks={E: ("success", "success")},
            draft=draft,
        )
        plan = self.plan()
        self.assertEqual(plan["next_rc_tag"], "v0.5.10rc2")
        self.assertEqual(plan["target_sha"], E)
        self.assertEqual(self.publish(plan), 0)
        state = self.saved.call_args.kwargs["draft_manifest"]
        self.assertIs(state["confirmed_downgrade"], True)
        self.assertEqual(state["downgraded_from_rc_tag"], HIGH_TAG)
        self.assertEqual(state["version"], "0.5.10")

    def test_strict_run_selection_rejects_cross_sha_and_wrong_event(self):
        stub = {
            "check_suite_id": 1, "run_attempt": 2, "head_sha": B,
            "head_branch": "dev", "event": "push", "path": ".github/workflows/publish.yml",
        }
        read = self.patch(
            gh, "run_gh_json",
            side_effect=[
                [{"workflow_runs": [{**stub, "id": 10},
                                    {**stub, "id": 11, "event": "release"},
                                    {**stub, "id": 12, "head_sha": C}]}],
                [{"jobs": [
                    {"id": 100, "name": REQUIRED[0], "head_sha": B,
                     "status": "completed", "conclusion": "success"},
                    {"id": 101, "name": REQUIRED[1], "head_sha": C,
                     "status": "completed", "conclusion": "success"},
                ]}],
                {"statuses": [{"context": REQUIRED[1], "state": "success"},
                              {"context": "custom-check", "state": "success"}]},
            ],
        )
        ci = gh.collect_ci_results(REPO, B, strict_rc=True)
        self.assertIn("/actions/runs/10/attempts/2/jobs", read.call_args_list[1].args[0][-1])
        self.assertEqual(ci[REQUIRED[0]]["sha"], B)
        self.assertNotIn(REQUIRED[1], ci)
        self.assertEqual(ci["custom-check"]["status"], "success")


if __name__ == "__main__":
    main(verbosity=2)
