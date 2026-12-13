#!/usr/bin/env python3
"""主 Claude が調査結果を brief に書き、herdr workspace 上の子 Claude へ委譲する。

brief は repo の外 (~/.claude/state/briefs/<repo>/<slug>.md) に置く。
worktree は別 checkout なので repo 内に置くと子から見えず、gitignore も要るため。
"""

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from learning import project_root

BRIEFS_DIR = Path.home() / ".claude" / "state" / "briefs"
LOCKS_DIR = Path.home() / ".claude" / "state" / "orch"
OWNER_WORKSPACE_LABEL = "orchestrate"
HELPER = Path.home() / ".claude" / "scripts" / "claude-in-herdr.sh"

# worktree には git 管理のファイルしか入らないが、子は担当 repo の
# ローカル設定や skill を使って作業するため、管理外のものだけ持ち込む。
LOCAL_CLAUDE_PATHS = [
    ".claude/settings.local.json",
    "CLAUDE.local.md",
    ".mcp.json",
    ".claude/skills",
    ".claude/agents",
]

_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_WORKSPACE_ID = re.compile(r"[A-Za-z0-9_-]+")
_GROUP = re.compile(r"[a-z][a-z0-9-]{0,19}")
SCOPES = ("repo", "global")
_ORCH_PROMPT = re.compile(r"/orch(\s|$)")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)

TEMPLATE = """# {slug}

<!-- 主が記入し、子は読んでから作業する。ここに書いた調査は子がやり直さない。 -->

## 目的

## 決定済みの前提と却下した案

## 関連ファイルと再利用できる実装

<!-- パス:行 と、そこで何が使えるか -->

## 触ってよい範囲と完了条件

## 結果

<!-- 子が完了時に記入する: 変更内容 / テスト・静的解析の結果 / 未解決事項 / ブランチとコミット -->
"""

CHILD_PROMPT = (
    "まず {brief} を読むこと。brief に書いてある調査はやり直さず、足りない点だけ調べる。"
    "完了したら brief の `## 結果` 節に変更内容、テスト・静的解析の結果、未解決事項、"
    "ブランチとコミットを記入してから、合い言葉で報告する。"
)


def validate_slug(slug):
    if not _SLUG.fullmatch(slug or ""):
        raise ValueError(f"slug は [a-z0-9-] で 40 文字以内、先頭は英数字にしてください: {slug!r}")
    return slug


def render_template(slug):
    return TEMPLATE.format(slug=slug)


def extract_section(text, heading):
    lines = text.splitlines()
    body = []
    inside = False
    for line in lines:
        if line.startswith("## "):
            if inside:
                break
            inside = line[3:].strip() == heading
            continue
        if inside:
            body.append(line)
    return _COMMENT.sub("", "\n".join(body)).strip()


def is_filled(text):
    return bool(extract_section(text, "目的"))


def has_result(text):
    return bool(extract_section(text, "結果"))


def resolve_root(directory):
    root = project_root(os.path.abspath(directory))
    if not root:
        raise ValueError(f"git リポジトリではありません: {directory}")
    return root


def _task_dir(root, base):
    return Path(base) / os.path.basename(root)


def _brief(root, slug, base):
    return _task_dir(root, base) / f"{validate_slug(slug)}.md"


def _meta(root, slug, base):
    return _task_dir(root, base) / f"{validate_slug(slug)}.json"


def ensure_brief(root, slug, base=BRIEFS_DIR):
    path = _brief(root, slug, base)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_template(slug))
    return str(path)


def worktree_path(root, slug):
    return os.path.join(os.path.dirname(root), f"{os.path.basename(root)}-{validate_slug(slug)}")


def _git(cwd, *args):
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise ValueError(proc.stderr.strip() or f"git {' '.join(args)} が失敗しました")
    return proc.stdout


def _copy_local_claude_files(root, worktree):
    out = _git(root, "ls-files", "--others", "-z", "--", *LOCAL_CLAUDE_PATHS)
    copied = []
    for rel in filter(None, out.split("\0")):
        dst = Path(worktree) / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(root) / rel, dst)
        copied.append(rel)
    return copied


def group_label(group, scope, root):
    if not _GROUP.fullmatch(group or ""):
        raise ValueError(f"group は [a-z0-9-] で 20 文字以内、先頭は英字にしてください: {group!r}")
    if scope not in SCOPES:
        raise ValueError(f"scope は {' / '.join(SCOPES)} のどちらかにしてください: {scope!r}")
    return group if scope == "global" else f"{group}:{os.path.basename(root)}"


def _groups_file(groups_base):
    return Path(groups_base) / "groups.json"


def _load_groups(groups_base):
    path = _groups_file(groups_base)
    return json.loads(path.read_text()) if path.exists() else {}


def _save_groups(groups_base, groups):
    path = _groups_file(groups_base)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(groups, ensure_ascii=False, indent=2) + "\n")


def _open_group_tab(herdr, label, cwd, tab_label, groups_base):
    """グループの workspace に tab を足し、(workspace_id, tab_id, pane_id) を返す。

    記録した workspace が閉じられていれば作り直す。作ったばかりの workspace は
    最初から 1 tab あるので、それを 1 件目のタスクに使う。
    """
    groups = _load_groups(groups_base)
    workspace_id = groups.get(label)
    if workspace_id and herdr.workspace_exists(workspace_id):
        tab_id, pane_id = herdr.create_tab(workspace_id, cwd, tab_label)
    else:
        workspace_id, tab_id, pane_id = herdr.create_workspace(cwd, label, tab_label)
        groups[label] = workspace_id
        _save_groups(groups_base, groups)
    return workspace_id, tab_id, pane_id


def _add_worktree(root, worktree, branch, pr):
    if pr is None:
        base_commit = _git(root, "rev-parse", "HEAD").strip()
        _git(root, "worktree", "add", "-q", "-b", branch, worktree)
        return base_commit
    _git(root, "fetch", "-q", "origin", f"refs/pull/{int(pr)}/head")
    base_commit = _git(root, "rev-parse", "FETCH_HEAD").strip()
    _git(root, "worktree", "add", "-q", "-b", branch, worktree, base_commit)
    return base_commit


def dispatch(root, slug, herdr, base=BRIEFS_DIR, group=None, scope="repo", pr=None, groups_base=LOCKS_DIR):
    brief = _brief(root, slug, base)
    meta_path = _meta(root, slug, base)
    label = group_label(group, scope, root) if group else None
    if not brief.exists():
        raise ValueError(f"brief がありません。先に brief-path で作成してください: {brief}")
    if not is_filled(brief.read_text()):
        raise ValueError(f"brief の「目的」が未記入です: {brief}")
    if meta_path.exists():
        raise ValueError(f"{slug} は dispatch 済みです。status で状態を確認してください")

    worktree = worktree_path(root, slug)
    branch = f"task/{slug}"
    base_commit = _add_worktree(root, worktree, branch, pr)
    copied = _copy_local_claude_files(root, worktree)

    workspace_id = tab_id = pane_id = None
    if label:
        repo = os.path.basename(root)
        if pr is not None:
            tab_label = f"{repo}#{int(pr)}"
        else:
            tab_label = slug if scope == "repo" else f"{repo}:{slug}"
        workspace_id, tab_id, pane_id = _open_group_tab(herdr, label, worktree, tab_label, groups_base)

    rc, agent = herdr.launch(worktree, CHILD_PROMPT.format(brief=brief), pane=pane_id)
    if not workspace_id:
        info = herdr.get(agent) if agent else None
        workspace_id = (info or {}).get("workspace_id")
    meta = {
        "slug": slug,
        "agent": agent,
        "workspace_id": workspace_id,
        "tab_id": tab_id,
        "group": label,
        "worktree": worktree,
        "branch": branch,
        "base": base_commit,
        "copied": copied,
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")

    lines = [
        f"brief: {brief}",
        f"worktree: {worktree}",
        f"branch: {branch}",
        f"agent: {agent or '(起動失敗)'}",
    ]
    if copied:
        lines.append("copied: " + ", ".join(copied))
    if rc == 3:
        lines.append("子は承認ダイアログ待ちのため指示を未送信です。承認後に次を実行してください:")
        lines.append(f"  herdr agent prompt {agent} {json.dumps(CHILD_PROMPT.format(brief=brief), ensure_ascii=False)}")
    return rc, lines


def _load_meta(path):
    return json.loads(Path(path).read_text())


def status(root, herdr, base=BRIEFS_DIR):
    task_dir = _task_dir(root, base)
    metas = sorted(task_dir.glob("*.json")) if task_dir.is_dir() else []
    if not metas:
        return f"{os.path.basename(root)} に dispatch 中のタスクはありません"
    rows = []
    for meta_path in metas:
        meta = _load_meta(meta_path)
        info = herdr.get(meta["agent"]) if meta.get("agent") else None
        state = info.get("agent_status", "unknown") if info else "不在"
        brief = meta_path.with_suffix(".md")
        result = "記入済み" if brief.exists() and has_result(brief.read_text()) else "未記入"
        rows.append(f"{meta['slug']}\t{state}\t結果: {result}\t{meta['worktree']}")
    return "\n".join(rows)


def collect(root, slug, base=BRIEFS_DIR):
    meta_path = _meta(root, slug, base)
    if not meta_path.exists():
        raise ValueError(f"{slug} は dispatch されていません")
    meta = _load_meta(meta_path)
    brief = _brief(root, slug, base)
    result = extract_section(brief.read_text(), "結果") if brief.exists() else ""
    parts = [f"# {slug} ({meta['branch']})", "", "## 結果", result or "(未記入)"]
    worktree = meta["worktree"]
    if os.path.isdir(worktree):
        parts += [
            "", "## コミット", _git(worktree, "log", "--oneline", f"{meta['base']}..HEAD").strip() or "(なし)",
            "", "## 変更ファイル (base との差分、未コミット含む)",
            _git(worktree, "diff", "--stat", meta["base"]).strip() or "(なし)",
            "", "## 未コミット", _git(worktree, "status", "--short").strip() or "(なし)",
        ]
    else:
        parts += ["", f"worktree がありません: {worktree}"]
    return "\n".join(parts)


def _close_task_place(herdr, meta, groups_base):
    workspace_id = meta.get("workspace_id")
    if not workspace_id:
        return []
    tab_id = meta.get("tab_id")
    if tab_id:
        messages = [f"herdr tab {tab_id} を" + ("閉じました" if herdr.close_tab(tab_id) else "閉じられませんでした")]
        if herdr.tab_ids(workspace_id):
            return messages
    else:
        messages = []
    closed = herdr.close_workspace(workspace_id)
    messages.append(f"herdr workspace {workspace_id} を" + ("閉じました" if closed else "閉じられませんでした"))
    if meta.get("group"):
        groups = _load_groups(groups_base)
        if groups.get(meta["group"]) == workspace_id:
            del groups[meta["group"]]
            _save_groups(groups_base, groups)
    return messages


def cleanup(root, slug, herdr, base=BRIEFS_DIR, groups_base=LOCKS_DIR):
    meta_path = _meta(root, slug, base)
    if not meta_path.exists():
        raise ValueError(f"{slug} は dispatch されていません")
    meta = _load_meta(meta_path)
    worktree = meta["worktree"]
    copied = set(meta.get("copied", []))
    messages = []

    if os.path.isdir(worktree):
        dirty = [
            line for line in _git(worktree, "status", "--porcelain", "-uall").splitlines()
            if line[3:] not in copied
        ]
        if dirty:
            raise ValueError("worktree に未コミットの変更があるため削除しません:\n" + "\n".join(dirty))
        for rel in copied:
            Path(worktree, rel).unlink(missing_ok=True)
        _git(root, "worktree", "remove", worktree)
        messages.append(f"worktree を削除しました: {worktree} (ブランチ {meta['branch']} は残しています)")

    messages += _close_task_place(herdr, meta, groups_base)

    archive = _task_dir(root, base) / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    for src in (_brief(root, slug, base), meta_path):
        if src.exists():
            shutil.move(str(src), str(archive / f"{slug}-{stamp}{src.suffix}"))
    messages.append(f"brief を {archive} に移しました")
    return messages


def _owner_lock(workspace_id, base):
    if not _WORKSPACE_ID.fullmatch(workspace_id or ""):
        raise ValueError(f"herdr の workspace ID が不正です: {workspace_id!r}")
    return Path(base) / f"owner-{workspace_id}.json"


def acquire_owner(workspace_id, session_id, pane_id, pane_alive, workspaces, base=LOCKS_DIR):
    """1 つの herdr workspace で /orch の主になれるセッションを 1 つに限り、workspace 名を変える。

    主の pane が閉じられていれば、SessionEnd hook が走らずに残った lock とみなして引き継ぐ。
    その場合 workspace 名は既に変わっているので、前の lock が記録した元の名前を引き継ぐ。
    """
    path = _owner_lock(workspace_id, base)
    original_label = None
    if path.exists():
        lock = _load_meta(path)
        if lock.get("session_id") == session_id:
            return
        if pane_alive(lock.get("pane_id")):
            raise ValueError(
                f"herdr workspace {workspace_id} では別の主 Claude (pane {lock.get('pane_id')}) が"
                " /orch を使用中です。そのセッションで続けるか、別の workspace で実行してください"
            )
        original_label = lock.get("original_label")
    else:
        original_label = workspaces.label(workspace_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = {
        "session_id": session_id,
        "pane_id": pane_id,
        "original_label": original_label,
        "acquired_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    path.write_text(json.dumps(lock, ensure_ascii=False, indent=2) + "\n")
    workspaces.rename(workspace_id, OWNER_WORKSPACE_LABEL)


def release_owner(workspace_id, session_id, workspaces, base=LOCKS_DIR):
    path = _owner_lock(workspace_id, base)
    if not path.exists():
        return
    lock = _load_meta(path)
    if lock.get("session_id") != session_id:
        return
    path.unlink()
    if lock.get("original_label"):
        workspaces.rename(workspace_id, lock["original_label"])


def prompt_hook(hook_input, env, pane_alive, workspaces, base=LOCKS_DIR):
    workspace_id = env.get("HERDR_WORKSPACE_ID")
    if not workspace_id or not _ORCH_PROMPT.match(hook_input.get("prompt") or ""):
        return None
    try:
        acquire_owner(
            workspace_id, hook_input.get("session_id"), env.get("HERDR_PANE_ID"), pane_alive, workspaces, base
        )
    except ValueError as e:
        return {"decision": "block", "reason": str(e)}
    return None


def claim_from_env(env, pane_alive, workspaces, base=LOCKS_DIR):
    # 「子に任せて」のように自然文で skill が起動すると prompt hook では検出できないため、
    # brief-path / dispatch でも同じ lock を確かめる。
    workspace_id = env.get("HERDR_WORKSPACE_ID")
    session_id = env.get("CLAUDE_CODE_SESSION_ID")
    if workspace_id and session_id:
        acquire_owner(workspace_id, session_id, env.get("HERDR_PANE_ID"), pane_alive, workspaces, base)


def pane_alive(pane_id):
    if not pane_id:
        return False
    proc = subprocess.run(["herdr", "pane", "get", pane_id], capture_output=True, text=True)
    return proc.returncode == 0 and "pane_not_found" not in proc.stdout


class HerdrWorkspaces:
    def label(self, workspace_id):
        proc = subprocess.run(["herdr", "workspace", "get", workspace_id], capture_output=True, text=True)
        if proc.returncode != 0:
            return None
        try:
            return json.loads(proc.stdout)["result"]["workspace"]["label"]
        except (ValueError, KeyError, TypeError):
            return None

    def rename(self, workspace_id, label):
        proc = subprocess.run(["herdr", "workspace", "rename", workspace_id, label], capture_output=True, text=True)
        return proc.returncode == 0


def _herdr_json(*args):
    proc = subprocess.run(["herdr", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise ValueError(f"herdr {' '.join(args)} が失敗しました: {proc.stderr.strip() or proc.stdout.strip()}")
    return json.loads(proc.stdout)["result"]


class Herdr:
    def launch(self, directory, prompt, pane=None):
        cmd = [str(HELPER), *(["--pane", pane] if pane else []), directory, prompt]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True)
        lines = proc.stdout.splitlines()
        return proc.returncode, (lines[0].strip() if lines else None)

    def workspace_exists(self, workspace_id):
        proc = subprocess.run(["herdr", "workspace", "get", workspace_id], capture_output=True, text=True)
        return proc.returncode == 0 and '"error"' not in proc.stdout

    def create_workspace(self, cwd, label, tab_label):
        result = _herdr_json("workspace", "create", "--cwd", cwd, "--label", label, "--no-focus")
        tab_id = result["tab"]["tab_id"]
        subprocess.run(["herdr", "tab", "rename", tab_id, tab_label], capture_output=True)
        return result["workspace"]["workspace_id"], tab_id, result["root_pane"]["pane_id"]

    def create_tab(self, workspace_id, cwd, tab_label):
        result = _herdr_json("tab", "create", "--workspace", workspace_id, "--cwd", cwd, "--label", tab_label)
        return result["tab"]["tab_id"], result["root_pane"]["pane_id"]

    def tab_ids(self, workspace_id):
        try:
            return [t["tab_id"] for t in _herdr_json("tab", "list", "--workspace", workspace_id)["tabs"]]
        except (ValueError, KeyError, TypeError):
            return []

    def close_tab(self, tab_id):
        proc = subprocess.run(["herdr", "tab", "close", tab_id], capture_output=True, text=True)
        return proc.returncode == 0

    def get(self, name):
        proc = subprocess.run(["herdr", "agent", "get", name], capture_output=True, text=True)
        if proc.returncode != 0:
            return None
        try:
            return json.loads(proc.stdout)["result"]["agent"]
        except (ValueError, KeyError, TypeError):
            return None

    def close_workspace(self, workspace_id):
        proc = subprocess.run(["herdr", "workspace", "close", workspace_id], capture_output=True, text=True)
        return proc.returncode == 0


def _parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", default=os.getcwd(), help="対象リポジトリ (省略時は cwd)")
    parser = argparse.ArgumentParser(prog="orchestrate.sh")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("brief-path", "collect", "cleanup"):
        sub.add_parser(name, parents=[common]).add_argument("slug")
    dispatch_parser = sub.add_parser("dispatch", parents=[common])
    dispatch_parser.add_argument("slug")
    dispatch_parser.add_argument("--group", help="子を tab として並べるグループ名 (省略時はタスクごとに workspace を作る)")
    dispatch_parser.add_argument("--scope", choices=SCOPES, default="repo", help="グループの範囲 (既定: repo)")
    dispatch_parser.add_argument("--pr", type=int, help="この PR の head から worktree を作る")
    sub.add_parser("status", parents=[common])
    sub.add_parser("hook-prompt")
    sub.add_parser("hook-session-end")
    return parser


def _run_hook(cmd):
    try:
        hook_input = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(hook_input, dict):
        return 0
    if cmd == "hook-prompt":
        out = prompt_hook(hook_input, os.environ, pane_alive, HerdrWorkspaces())
        if out:
            print(json.dumps(out, ensure_ascii=False))
        return 0
    workspace_id = os.environ.get("HERDR_WORKSPACE_ID")
    if workspace_id:
        try:
            release_owner(workspace_id, hook_input.get("session_id"), HerdrWorkspaces())
        except ValueError:
            pass
    return 0


def main(argv=None):
    args = _parser().parse_args(argv)
    if args.cmd.startswith("hook-"):
        return _run_hook(args.cmd)
    herdr = Herdr()
    try:
        if args.cmd in ("brief-path", "dispatch"):
            claim_from_env(os.environ, pane_alive, HerdrWorkspaces())
        root = resolve_root(args.repo)
        if args.cmd == "brief-path":
            print(ensure_brief(root, args.slug))
            return 0
        if args.cmd == "dispatch":
            rc, lines = dispatch(root, args.slug, herdr, group=args.group, scope=args.scope, pr=args.pr)
            print("\n".join(lines))
            return rc
        if args.cmd == "status":
            print(status(root, herdr))
            return 0
        if args.cmd == "collect":
            print(collect(root, args.slug))
            return 0
        if args.cmd == "cleanup":
            print("\n".join(cleanup(root, args.slug, herdr)))
            return 0
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
