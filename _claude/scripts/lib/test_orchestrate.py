#!/usr/bin/env python3
"""orchestrate の単体テスト。

実行: python3 ~/.claude/scripts/lib/test_orchestrate.py -v
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import orchestrate  # noqa: E402


def git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True,
    ).stdout


def make_repo(parent, name="app"):
    root = Path(parent) / name
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    (root / "README.md").write_text("hello\n")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    return root


class FakeHerdr:
    def __init__(self, launch_rc=0, agents=None):
        self.launch_rc = launch_rc
        self.agents = agents or {}
        self.launched = []
        self.closed = []
        self.workspaces = {}
        self.closed_tabs = []
        self._next = 0

    def _id(self):
        self._next += 1
        return self._next

    def launch(self, directory, prompt, pane=None):
        self.launched.append((directory, prompt, pane))
        name = os.path.basename(directory)
        workspace_id = pane.split(":")[0] if pane else "w9"
        self.agents.setdefault(name, {"agent_status": "working", "workspace_id": workspace_id})
        return self.launch_rc, name

    def get(self, name):
        return self.agents.get(name)

    def close_workspace(self, workspace_id):
        self.closed.append(workspace_id)
        self.workspaces.pop(workspace_id, None)
        return True

    def workspace_exists(self, workspace_id):
        return workspace_id in self.workspaces

    def create_workspace(self, cwd, label, tab_label):
        workspace_id = f"wg{self._id()}"
        tab_id = f"{workspace_id}:t1"
        self.workspaces[workspace_id] = {"label": label, "tabs": {tab_id: tab_label}}
        return workspace_id, tab_id, f"{workspace_id}:p1"

    def create_tab(self, workspace_id, cwd, tab_label):
        n = self._id()
        tab_id = f"{workspace_id}:t{n}"
        self.workspaces[workspace_id]["tabs"][tab_id] = tab_label
        return tab_id, f"{workspace_id}:p{n}"

    def tab_ids(self, workspace_id):
        return list(self.workspaces.get(workspace_id, {}).get("tabs", {}))

    def close_tab(self, tab_id):
        self.closed_tabs.append(tab_id)
        self.workspaces[tab_id.split(":")[0]]["tabs"].pop(tab_id, None)
        return True


def fill(path, purpose="README に 1 行追加する"):
    text = Path(path).read_text()
    Path(path).write_text(text.replace("## 目的\n", f"## 目的\n\n{purpose}\n", 1))


class SlugTest(unittest.TestCase):
    def test_accepts_lowercase_digits_and_hyphen(self):
        self.assertEqual(orchestrate.validate_slug("order-csv-2"), "order-csv-2")

    def test_rejects_invalid(self):
        for bad in ["", "Order", "a b", "../x", "-x", "a_b", "x" * 41]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                orchestrate.validate_slug(bad)


class SectionTest(unittest.TestCase):
    def test_template_is_unfilled(self):
        text = orchestrate.render_template("demo")
        self.assertFalse(orchestrate.is_filled(text))
        self.assertFalse(orchestrate.has_result(text))

    def test_filled_purpose(self):
        text = orchestrate.render_template("demo").replace("## 目的\n", "## 目的\n\nやること\n", 1)
        self.assertTrue(orchestrate.is_filled(text))

    def test_extract_section_ignores_comments_and_stops_at_next_heading(self):
        text = "# t\n\n## 結果\n\n<!-- memo -->\n変更した\n\n## 次\n\nx\n"
        self.assertEqual(orchestrate.extract_section(text, "結果"), "変更した")

    def test_has_result(self):
        text = orchestrate.render_template("demo") + "\n- テスト通過\n"
        self.assertTrue(orchestrate.has_result(text))


class PathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(self.tmp.name)
        self.base = Path(self.tmp.name) / "briefs"

    def tearDown(self):
        self.tmp.cleanup()

    def test_resolve_root_from_main_and_linked_worktree(self):
        wt = Path(self.tmp.name) / "wt"
        git(self.repo, "worktree", "add", "-q", "-b", "x", str(wt))
        self.assertEqual(orchestrate.resolve_root(str(self.repo)), str(self.repo))
        self.assertEqual(orchestrate.resolve_root(str(wt / ".")), str(self.repo))

    def test_resolve_root_outside_git(self):
        with self.assertRaises(ValueError):
            orchestrate.resolve_root(self.tmp.name)

    def test_brief_path_creates_template_once(self):
        path = orchestrate.ensure_brief(str(self.repo), "demo", base=self.base)
        self.assertEqual(path, str(self.base / "app" / "demo.md"))
        self.assertIn("# demo", Path(path).read_text())
        Path(path).write_text("edited")
        orchestrate.ensure_brief(str(self.repo), "demo", base=self.base)
        self.assertEqual(Path(path).read_text(), "edited")

    def test_worktree_path_is_sibling(self):
        self.assertEqual(
            orchestrate.worktree_path(str(self.repo), "demo"),
            str(Path(self.tmp.name) / "app-demo"),
        )


class DispatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(self.tmp.name)
        self.base = Path(self.tmp.name) / "briefs"
        self.herdr = FakeHerdr()
        self.brief = orchestrate.ensure_brief(str(self.repo), "demo", base=self.base)

    def tearDown(self):
        self.tmp.cleanup()

    def dispatch(self):
        return orchestrate.dispatch(str(self.repo), "demo", self.herdr, base=self.base)

    def test_refuses_unfilled_brief(self):
        with self.assertRaises(ValueError):
            self.dispatch()
        self.assertEqual(self.herdr.launched, [])

    def test_creates_worktree_launches_child_and_records_meta(self):
        fill(self.brief)
        rc, lines = self.dispatch()
        wt = Path(self.tmp.name) / "app-demo"
        self.assertEqual(rc, 0)
        self.assertTrue((wt / "README.md").exists())
        self.assertEqual(git(wt, "branch", "--show-current").strip(), "task/demo")
        directory, prompt, pane = self.herdr.launched[0]
        self.assertEqual(directory, str(wt))
        self.assertIsNone(pane)
        self.assertIn(self.brief, prompt)
        self.assertIn("## 結果", prompt)
        meta = json.loads((self.base / "app" / "demo.json").read_text())
        self.assertEqual(meta["agent"], "app-demo")
        self.assertEqual(meta["workspace_id"], "w9")
        self.assertEqual(meta["branch"], "task/demo")
        self.assertEqual(meta["base"], git(self.repo, "rev-parse", "HEAD").strip())
        self.assertTrue(any("app-demo" in line for line in lines))

    def test_refuses_second_dispatch(self):
        fill(self.brief)
        self.dispatch()
        with self.assertRaises(ValueError):
            self.dispatch()

    def test_passes_through_blocked_exit_code(self):
        fill(self.brief)
        self.herdr.launch_rc = 3
        rc, _ = self.dispatch()
        self.assertEqual(rc, 3)
        self.assertTrue((self.base / "app" / "demo.json").exists())

    def test_copies_untracked_claude_files_only(self):
        (self.repo / ".claude" / "skills" / "s").mkdir(parents=True)
        (self.repo / ".claude" / "skills" / "s" / "SKILL.md").write_text("local skill")
        (self.repo / ".claude" / "settings.local.json").write_text("{}")
        (self.repo / "CLAUDE.local.md").write_text("local")
        (self.repo / ".claude" / "agents").mkdir()
        (self.repo / ".claude" / "agents" / "tracked.md").write_text("v1")
        (self.repo / "other.txt").write_text("not copied")
        git(self.repo, "add", "-f", ".claude/agents/tracked.md")
        git(self.repo, "commit", "-q", "-m", "agent")
        (self.repo / ".claude" / "agents" / "tracked.md").write_text("v2 uncommitted")
        fill(self.brief)
        _, lines = self.dispatch()
        wt = Path(self.tmp.name) / "app-demo"
        self.assertEqual((wt / ".claude" / "skills" / "s" / "SKILL.md").read_text(), "local skill")
        self.assertTrue((wt / ".claude" / "settings.local.json").exists())
        self.assertTrue((wt / "CLAUDE.local.md").exists())
        self.assertEqual((wt / ".claude" / "agents" / "tracked.md").read_text(), "v1")
        self.assertFalse((wt / "other.txt").exists())
        self.assertTrue(any("CLAUDE.local.md" in line for line in lines))


class StatusCollectCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(self.tmp.name)
        self.base = Path(self.tmp.name) / "briefs"
        self.herdr = FakeHerdr()
        self.brief = orchestrate.ensure_brief(str(self.repo), "demo", base=self.base)
        fill(self.brief)
        orchestrate.dispatch(str(self.repo), "demo", self.herdr, base=self.base)
        self.wt = Path(self.tmp.name) / "app-demo"

    def tearDown(self):
        self.tmp.cleanup()

    def test_status_lists_state_and_result(self):
        out = orchestrate.status(str(self.repo), self.herdr, base=self.base)
        self.assertIn("demo", out)
        self.assertIn("working", out)
        self.assertIn("結果: 未記入", out)
        Path(self.brief).write_text(Path(self.brief).read_text() + "\n完了した\n")
        self.herdr.agents["app-demo"]["agent_status"] = "done"
        out = orchestrate.status(str(self.repo), self.herdr, base=self.base)
        self.assertIn("done", out)
        self.assertIn("結果: 記入済み", out)

    def test_status_reports_missing_agent(self):
        self.herdr.agents.clear()
        out = orchestrate.status(str(self.repo), self.herdr, base=self.base)
        self.assertIn("不在", out)

    def test_status_without_tasks(self):
        other = make_repo(self.tmp.name, "other")
        self.assertIn("タスクはありません", orchestrate.status(str(other), self.herdr, base=self.base))

    def test_collect_shows_result_and_diff(self):
        Path(self.brief).write_text(Path(self.brief).read_text() + "\nREADME を更新した\n")
        (self.wt / "README.md").write_text("hello\nworld\n")
        git(self.wt, "commit", "-q", "-am", "update readme")
        out = orchestrate.collect(str(self.repo), "demo", base=self.base)
        self.assertIn("README を更新した", out)
        self.assertIn("update readme", out)
        self.assertIn("README.md", out)

    def test_cleanup_removes_worktree_closes_workspace_and_archives(self):
        orchestrate.cleanup(str(self.repo), "demo", self.herdr, base=self.base)
        self.assertFalse(self.wt.exists())
        self.assertEqual(self.herdr.closed, ["w9"])
        self.assertIn("task/demo", git(self.repo, "branch", "--list", "task/demo"))
        self.assertFalse(Path(self.brief).exists())
        archived = list((self.base / "app" / "archive").iterdir())
        self.assertEqual(len(archived), 2)

    def test_cleanup_refuses_dirty_worktree(self):
        (self.wt / "README.md").write_text("dirty\n")
        with self.assertRaises(ValueError):
            orchestrate.cleanup(str(self.repo), "demo", self.herdr, base=self.base)
        self.assertTrue(self.wt.exists())
        self.assertEqual(self.herdr.closed, [])


class FakeWorkspaces:
    def __init__(self, labels=None):
        self.labels = labels or {"w9": "dotfiles", "w3": "tods"}
        self.renames = []

    def label(self, workspace_id):
        return self.labels.get(workspace_id)

    def rename(self, workspace_id, label):
        self.renames.append((workspace_id, label))
        self.labels[workspace_id] = label
        return True


def add_pull_ref(repo, number, text):
    """GitHub の refs/pull/<n>/head を持つ origin を作り、repo に origin として登録する。"""
    origin = Path(repo).parent / f"{Path(repo).name}-origin"
    if not origin.exists():
        git(repo, "clone", "-q", "--bare", str(repo), str(origin))
        git(repo, "remote", "add", "origin", str(origin))
    work = Path(repo).parent / f"pr-{number}"
    git(repo, "worktree", "add", "-q", "--detach", str(work))
    (work / "PR.md").write_text(text)
    git(work, "add", "PR.md")
    git(work, "commit", "-q", "-m", f"pr {number}")
    sha = git(work, "rev-parse", "HEAD").strip()
    git(work, "push", "-q", str(origin), f"HEAD:refs/pull/{number}/head")
    git(repo, "worktree", "remove", "--force", str(work))
    return sha


class GroupDispatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(self.tmp.name)
        self.base = Path(self.tmp.name) / "briefs"
        self.groups = Path(self.tmp.name) / "orch"
        self.herdr = FakeHerdr()

    def tearDown(self):
        self.tmp.cleanup()

    def dispatch(self, slug, repo=None, **kw):
        repo = repo or self.repo
        brief = orchestrate.ensure_brief(str(repo), slug, base=self.base)
        fill(brief)
        return orchestrate.dispatch(
            str(repo), slug, self.herdr, base=self.base, groups_base=self.groups, **kw
        )

    def meta(self, slug, repo="app"):
        return json.loads((self.base / repo / f"{slug}.json").read_text())

    def test_repo_scope_reuses_workspace_and_adds_tabs(self):
        self.dispatch("a", group="impl")
        self.dispatch("b", group="impl")
        a, b = self.meta("a"), self.meta("b")
        self.assertEqual(a["workspace_id"], b["workspace_id"])
        ws = self.herdr.workspaces[a["workspace_id"]]
        self.assertEqual(ws["label"], "impl:app")
        self.assertEqual(sorted(ws["tabs"].values()), ["a", "b"])
        self.assertEqual(self.herdr.launched[1][2].split(":")[0], a["workspace_id"])

    def test_repo_scope_separates_repositories(self):
        other = make_repo(self.tmp.name, "other")
        self.dispatch("a", group="impl")
        self.dispatch("a", repo=other, group="impl")
        self.assertNotEqual(self.meta("a")["workspace_id"], self.meta("a", "other")["workspace_id"])

    def test_global_scope_shares_workspace_across_repositories(self):
        other = make_repo(self.tmp.name, "other")
        self.dispatch("review-app-1", group="review", scope="global")
        self.dispatch("review-other-2", repo=other, group="review", scope="global")
        ws_id = self.meta("review-app-1")["workspace_id"]
        self.assertEqual(ws_id, self.meta("review-other-2", "other")["workspace_id"])
        self.assertEqual(self.herdr.workspaces[ws_id]["label"], "review")

    def test_recreates_workspace_when_recorded_one_is_gone(self):
        self.dispatch("a", group="impl")
        old = self.meta("a")["workspace_id"]
        self.herdr.workspaces.pop(old)
        self.dispatch("b", group="impl")
        self.assertNotEqual(self.meta("b")["workspace_id"], old)

    def test_pr_checks_out_pull_head_and_labels_tab(self):
        sha = add_pull_ref(self.repo, 7, "pr seven\n")
        self.dispatch("review-app-7", group="review", scope="global", pr=7)
        meta = self.meta("review-app-7")
        wt = Path(meta["worktree"])
        self.assertEqual((wt / "PR.md").read_text(), "pr seven\n")
        self.assertEqual(meta["base"], sha)
        tabs = self.herdr.workspaces[meta["workspace_id"]]["tabs"]
        self.assertEqual(tabs[meta["tab_id"]], "app#7")

    def test_cleanup_closes_tab_and_last_tab_closes_workspace(self):
        self.dispatch("a", group="impl")
        self.dispatch("b", group="impl")
        ws_id = self.meta("a")["workspace_id"]
        orchestrate.cleanup(str(self.repo), "a", self.herdr, base=self.base, groups_base=self.groups)
        self.assertIn(ws_id, self.herdr.workspaces)
        self.assertEqual(self.herdr.closed, [])
        orchestrate.cleanup(str(self.repo), "b", self.herdr, base=self.base, groups_base=self.groups)
        self.assertEqual(self.herdr.closed, [ws_id])
        self.dispatch("c", group="impl")
        self.assertNotEqual(self.meta("c")["workspace_id"], ws_id)

    def test_rejects_invalid_group(self):
        with self.assertRaises(ValueError):
            self.dispatch("a", group="Bad Group")


class OwnerLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name) / "orch"
        self.alive = {"w9:p1", "w9:p2"}
        self.ws = FakeWorkspaces()

    def tearDown(self):
        self.tmp.cleanup()

    def acquire(self, session, pane, workspace="w9"):
        return orchestrate.acquire_owner(
            workspace, session, pane, lambda p: p in self.alive, self.ws, base=self.base
        )

    def release(self, session, workspace="w9"):
        orchestrate.release_owner(workspace, session, self.ws, base=self.base)

    def test_renames_workspace_and_restores_on_release(self):
        self.acquire("s1", "w9:p1")
        self.assertEqual(self.ws.labels["w9"], "orchestrate")
        self.release("s1")
        self.assertEqual(self.ws.labels["w9"], "dotfiles")

    def test_reacquire_does_not_rename_again(self):
        self.acquire("s1", "w9:p1")
        self.acquire("s1", "w9:p1")
        self.assertEqual(self.ws.renames, [("w9", "orchestrate")])

    def test_takeover_keeps_original_label(self):
        self.acquire("s1", "w9:p1")
        self.alive.discard("w9:p1")
        self.acquire("s2", "w9:p2")
        self.release("s2")
        self.assertEqual(self.ws.labels["w9"], "dotfiles")

    def test_refused_session_does_not_rename(self):
        self.acquire("s1", "w9:p1")
        with self.assertRaises(ValueError):
            self.acquire("s2", "w9:p2")
        self.assertEqual(self.ws.renames, [("w9", "orchestrate")])

    def test_first_session_becomes_owner(self):
        self.acquire("s1", "w9:p1")
        lock = json.loads((self.base / "owner-w9.json").read_text())
        self.assertEqual(lock["session_id"], "s1")
        self.assertEqual(lock["pane_id"], "w9:p1")

    def test_owner_can_acquire_again(self):
        self.acquire("s1", "w9:p1")
        self.acquire("s1", "w9:p1")

    def test_other_session_in_same_workspace_is_refused(self):
        self.acquire("s1", "w9:p1")
        with self.assertRaisesRegex(ValueError, "w9:p1"):
            self.acquire("s2", "w9:p2")

    def test_other_workspace_is_independent(self):
        self.acquire("s1", "w9:p1")
        self.acquire("s2", "w3:p1", workspace="w3")

    def test_takes_over_when_owner_pane_is_gone(self):
        self.acquire("s1", "w9:p1")
        self.alive.discard("w9:p1")
        self.acquire("s2", "w9:p2")
        lock = json.loads((self.base / "owner-w9.json").read_text())
        self.assertEqual(lock["session_id"], "s2")

    def test_release_only_by_owner(self):
        self.acquire("s1", "w9:p1")
        self.release("s2")
        self.assertTrue((self.base / "owner-w9.json").exists())
        self.assertEqual(self.ws.labels["w9"], "orchestrate")
        self.release("s1")
        self.assertFalse((self.base / "owner-w9.json").exists())

    def test_rejects_unsafe_workspace_id(self):
        with self.assertRaises(ValueError):
            self.acquire("s1", "w9:p1", workspace="../x")


class PromptHookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name) / "orch"
        self.alive = {"w9:p1", "w9:p2"}

    def tearDown(self):
        self.tmp.cleanup()

    def hook(self, prompt, session, pane="w9:p1", workspace="w9"):
        return orchestrate.prompt_hook(
            {"session_id": session, "prompt": prompt},
            {"HERDR_WORKSPACE_ID": workspace, "HERDR_PANE_ID": pane},
            lambda p: p in self.alive,
            FakeWorkspaces(),
            base=self.base,
        )

    def test_ignores_other_prompts(self):
        self.assertIsNone(self.hook("/orchestra", "s1"))
        self.assertIsNone(self.hook("orch して", "s1"))
        self.assertFalse((self.base / "owner-w9.json").exists())

    def test_orch_claims_ownership(self):
        self.assertIsNone(self.hook("/orch 注文 API", "s1"))
        self.assertTrue((self.base / "owner-w9.json").exists())

    def test_blocks_second_session(self):
        self.hook("/orch a", "s1")
        out = self.hook("/orch", "s2", pane="w9:p2")
        self.assertEqual(out["decision"], "block")
        self.assertIn("w9:p1", out["reason"])

    def test_noop_outside_herdr(self):
        out = orchestrate.prompt_hook(
            {"session_id": "s1", "prompt": "/orch x"}, {}, lambda p: True, FakeWorkspaces(), base=self.base
        )
        self.assertIsNone(out)


class ClaimFromEnvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name) / "orch"

    def tearDown(self):
        self.tmp.cleanup()

    def claim(self, session, pane):
        env = {"HERDR_WORKSPACE_ID": "w9", "HERDR_PANE_ID": pane, "CLAUDE_CODE_SESSION_ID": session}
        orchestrate.claim_from_env(env, lambda p: True, FakeWorkspaces(), base=self.base)

    def test_refuses_when_other_session_owns_workspace(self):
        self.claim("s1", "w9:p1")
        with self.assertRaises(ValueError):
            self.claim("s2", "w9:p2")

    def test_skips_without_session_id(self):
        orchestrate.claim_from_env({"HERDR_WORKSPACE_ID": "w9"}, lambda p: True, FakeWorkspaces(), base=self.base)
        self.assertFalse((self.base / "owner-w9.json").exists())


if __name__ == "__main__":
    unittest.main()
