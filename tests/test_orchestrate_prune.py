"""Tests for orchestrate --prune, --complete and the After: check in dot_local/bin/executable_orchestrate.

They run the real script with a fake `todo` (and `claude`) first on PATH. The fake todo
answers from a JSON state file and logs every call. A fake review-wait.py under the
temporary HOME answers with the exit code its state file gives the sprint.
"""

import fcntl
import json
import os
import pty
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ORCHESTRATE = (Path(__file__).resolve().parent.parent
               / "dot_local" / "bin" / "executable_orchestrate")
DAY = 86400

FAKE_TODO = r'''#!/usr/bin/env python3
import json, os, sys

state_file = os.environ["FAKE_TODO_STATE"]
state = json.load(open(state_file))
args = sys.argv[1:]
with open(os.environ["FAKE_TODO_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
projects = {p["id"]: p for p in state["projects"]}


def path(pid):
    parts = []
    while pid in projects:
        parts.append(projects[pid]["title"])
        pid = projects[pid]["parent"]
    return "/".join(reversed(parts))


def resolve(name):
    for pid in projects:
        if str(pid) == name or path(pid) == name:
            return pid
    sys.exit(f"Project '{name}' not found.")


def issue(name):
    return name.split("/")[0].lower() in state["issues"]


def tasks(pid):
    return state["tasks"].get(str(pid), [])


cmd = args[0]
if cmd == "projects":
    for name in state["issues"]:
        print(f"  [github.com/owner/{name}] {name} (issues)")
    for pid in projects:
        print(f"  [{pid}] {projects[pid]['title']}")
elif cmd == "project-show":
    if issue(args[1]):
        print(f"[github.com/owner/{args[1].split('/')[0]}] {args[1]}")
        sys.exit(0)
    pid = resolve(args[1])
    print(f"[{pid}] {path(pid)}")
    for line in projects[pid].get("description", "").splitlines():
        print(f"  {line}")
    for c in projects.values():
        if c["parent"] == pid:
            print(f"  sub: [{c['id']}] {c['title']}")
elif cmd == "list":
    name = args[args.index("-p") + 1]
    if issue(name):
        found = state.get("issue_tasks", {}).get(name, [])
    else:
        found = tasks(resolve(name))
    shown = [t for t in found if "--all" in args or not t["done"]]
    if not shown:
        print("No tasks." if "--all" in args else "No open tasks.")
    for t in shown:
        print(f"{'x' if t['done'] else ' '} [{t['id']}] task")
elif cmd == "project-rm":
    if issue(args[1]):
        sys.exit("an issue project")
    pid = resolve(args[1])
    if any(c["parent"] == pid for c in projects.values()):
        sys.exit(f"Refusing to delete [{pid}] {path(pid)}: it has subprojects.")
    if any(not t["done"] for t in tasks(pid)):
        sys.exit(f"Refusing to delete [{pid}] {path(pid)}: it has open tasks.")
    what = f"[{pid}] {path(pid)} ({len(tasks(pid))} task(s))"
    if "--yes" not in args:
        print(f"Would delete: {what}\n\n1 project to delete, re-run with --yes to apply.")
        sys.exit(0)
    state["projects"] = [p for p in state["projects"] if p["id"] != pid]
    json.dump(state, open(state_file, "w"))
    print(f"Deleted: {what}")
'''

FAKE_CLAUDE = '''#!/bin/sh
printf '%s\\n' "$*" >>"$FAKE_CLAUDE_LOG"
'''

FAKE_AGENT_RUN = "# Controller runner fixture.\n"

FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

assert sys.stdin.isatty() and sys.stdout.isatty()
run = Path(os.environ["ORCHESTRATE_RUN_DIR"])
with (run / "controller-args").open("a") as log:
    print(json.dumps(sys.argv[1:]), file=log)
'''


FAKE_REVIEW_WAIT = r'''#!/usr/bin/env python3
import json, os, sys

project = sys.argv[1]
with open(os.environ["FAKE_REVIEW_LOG"], "a") as log:
    log.write(project + "\n")
code = json.load(open(os.environ["FAKE_REVIEW_STATE"])).get(project, 0)
if code == 1:
    print("review-wait: cannot list the pull requests of feat/y", file=sys.stderr)
    print(json.dumps({"waiting": [
        {"repo": "github.com/owner/app", "feature": "feat/x", "commit": "Add x",
         "pr": "https://github.com/owner/app/pull/7"},
        {"repo": "github.com/owner/app", "feature": "feat/y", "commit": "Add y", "pr": None},
    ], "landed": []}))
elif code == 0:
    print(json.dumps({"waiting": [], "landed": []}))
else:
    print("review-wait: git fetch origin in /src/app failed", file=sys.stderr)
sys.exit(code)
'''

# Logs its call, then runs the script as `uv run -q SCRIPT ARGS` would.
FAKE_UV = '''#!/bin/sh
printf '%s\\n' "$*" >>"$FAKE_UV_LOG"
shift 2
exec python3 "$@"
'''

STATE = {
    "issues": ["bwtidy"],
    "projects": [
        {"id": 1, "title": "Inbox", "parent": 0},
        {"id": 22, "title": "Orchestra", "parent": 0},
        {"id": 28, "title": "Alpha", "parent": 22},
        {"id": 29, "title": "Old", "parent": 28},
        {"id": 30, "title": "Young", "parent": 28},
        {"id": 31, "title": "Locked", "parent": 28},
        {"id": 32, "title": "Open", "parent": 28},
        {"id": 34, "title": "Later", "parent": 28,
         "description": "Waits for one.\nAfter: Orchestra/Alpha/Pruned"},
        {"id": 35, "title": "Blocked", "parent": 28,
         "description": "After: Orchestra/Alpha/Missing"},
        {"id": 40, "title": "Beta", "parent": 22},
        {"id": 41, "title": "Solo", "parent": 40},
        {"id": 50, "title": "Home", "parent": 0},
        {"id": 51, "title": "Stuff", "parent": 50},
    ],
    "tasks": {
        "29": [{"id": 101, "done": True}, {"id": 102, "done": True}],
        "32": [{"id": 103, "done": True}, {"id": 104, "done": False}],
        "41": [{"id": 105, "done": True}],
    },
}


class OrchestrateTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, text in (("todo", FAKE_TODO), ("claude", FAKE_CLAUDE), ("claude-usage", "#!/bin/sh\n")):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        self.state_file = self.tmp / "state.json"
        self.state_file.write_text(json.dumps(STATE))
        self.log = self.tmp / "todo.log"
        self.claude_log = self.tmp / "claude.log"
        self.root = self.tmp / "xdg-state" / "orchestrate"
        self.root.mkdir(parents=True)
        self.claude_tmp = self.tmp / "claude-tmp"
        (self.tmp / "home").mkdir()
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.tmp / "home"),
            "XDG_STATE_HOME": str(self.tmp / "xdg-state"),
            "CLAUDE_CODE_TMPDIR": str(self.claude_tmp),
            "FAKE_TODO_STATE": str(self.state_file),
            "FAKE_TODO_LOG": str(self.log),
            "FAKE_CLAUDE_LOG": str(self.claude_log),
        }
        for harness in (".claude", ".agents"):
            scripts = self.tmp / "home" / harness / "skills" / "specific-todo-run" / "scripts"
            scripts.mkdir(parents=True, exist_ok=True)
            (scripts / "agent-run.py").write_text(FAKE_AGENT_RUN)
        self.locks = []
        self.addCleanup(lambda: [f.close() for f in self.locks])

    def run_dir(self, name, project=None, days=None, locked=False) -> Path:
        d = self.root / name
        d.mkdir()
        (d / "lock").touch()
        if project is not None:
            (d / "project").write_text(project + "\n")
        if days is not None:
            (d / "completed").write_text("2026-11-01 10:00:00\n")
            stamp = time.time() - days * DAY - 60
            os.utime(d / "completed", (stamp, stamp))
        if locked:
            f = (d / "lock").open("a")
            fcntl.flock(f, fcntl.LOCK_EX)
            self.locks.append(f)
        return d

    def scratch(self, run_dir: Path) -> Path:
        s = (self.claude_tmp / f"claude-{os.getuid()}"
             / re.sub("[^A-Za-z0-9]", "-", str(run_dir)) / "session" / "scratchpad")
        s.mkdir(parents=True)
        (s / "big.log").write_text("x" * 100)
        return s.parent.parent

    def orchestrate(self, *args) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(ORCHESTRATE), *args], env=self.env, cwd=self.tmp,
                              capture_output=True, text=True, timeout=60)

    def project_ids(self) -> set:
        return {p["id"] for p in json.loads(self.state_file.read_text())["projects"]}

    def calls(self) -> list:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def rm_calls(self) -> list:
        return [c for c in self.calls() if c[0] == "project-rm"]


class TestPrune(OrchestrateTestCase):
    def setUp(self):
        super().setUp()
        self.old = self.run_dir("Orchestra-Alpha-Old", "Orchestra/Alpha/Old", days=6)
        self.young = self.run_dir("Orchestra-Alpha-Young", "Orchestra/Alpha/Young", days=4)
        self.locked = self.run_dir("Orchestra-Alpha-Locked", "Orchestra/Alpha/Locked", days=8,
                                   locked=True)
        self.open = self.run_dir("Orchestra-Alpha-Open", "Orchestra/Alpha/Open", days=9)
        self.running = self.run_dir("Orchestra-Alpha-Later", "Orchestra/Alpha/Later",
                                    locked=True)
        # From before the project file: found by its directory name only.
        self.solo = self.run_dir("Orchestra-Beta-Solo", days=7)
        self.issue = self.run_dir("bwtidy-Beta-Docs1", "bwtidy/Beta/Docs1", days=10)
        self.outside = self.run_dir("Home-Stuff", "Home/Stuff", days=10)
        self.scratch_young = self.scratch(self.young)
        self.scratch_locked = self.scratch(self.locked)
        self.scratch_running = self.scratch(self.running)
        self.scratch_open = self.scratch(self.open)
        (self.scratch_open / "session" / "worktree").mkdir()
        (self.scratch_open / "session" / "worktree" / ".git").write_text("gitdir: /elsewhere\n")

    def test_yes_deletes_old_sprints_and_emptied_effort(self):
        r = self.orchestrate("--prune", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        ids = self.project_ids()
        # Old (6 days) and Solo (matched by its directory) go, and Beta with its last sprint.
        self.assertNotIn(29, ids)
        self.assertNotIn(41, ids)
        self.assertNotIn(40, ids)
        # Young is 4 days old, Locked has a coordinator, Open an open todo.
        for kept in (1, 22, 28, 30, 31, 32, 34, 50, 51):
            self.assertIn(kept, ids)
        self.assertEqual(sorted(self.rm_calls()), [
            ["project-rm", "29", "--archive", "--yes"],
            ["project-rm", "40", "--archive", "--yes"],
            ["project-rm", "41", "--archive", "--yes"],
        ])
        self.assertIn("Deleted: [29] Orchestra/Alpha/Old (2 task(s))", r.stdout)
        self.assertIn("Deleted: [40] Orchestra/Beta (0 task(s))", r.stdout)
        self.assertIn("skip Orchestra/Alpha/Open: it has open todos", r.stdout)
        self.assertIn("skip Orchestra-Alpha-Locked: its coordinator is running", r.stdout)
        self.assertIn("skip bwtidy/Beta/Docs1: an issue project", r.stdout)
        self.assertIn("skip Home/Stuff: not under Orchestra", r.stdout)
        self.assertIn("deleted 2 sprint(s) and 1 effort(s), removed 1 scratchpad dir(s)",
                      r.stdout)
        # The run directories stay, with their completed files.
        self.assertTrue((self.old / "completed").exists())
        self.assertTrue((self.solo / "completed").exists())

    def test_scratchpads(self):
        r = self.orchestrate("--prune", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        # Removed at once, not after the 5 days.
        self.assertFalse(self.scratch_young.exists())
        self.assertTrue(self.scratch_locked.exists())
        self.assertTrue(self.scratch_running.exists())
        self.assertTrue(self.scratch_open.exists())
        self.assertIn(f"keep {self.scratch_open}: it holds a git worktree", r.stdout)

    def test_dry_run_deletes_nothing(self):
        before = self.state_file.read_text()
        r = self.orchestrate("--prune")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.state_file.read_text(), before)
        self.assertTrue(all("--yes" not in c for c in self.rm_calls()))
        self.assertIn("Would delete: [29] Orchestra/Alpha/Old (2 task(s))", r.stdout)
        self.assertIn("Would delete: [41] Orchestra/Beta/Solo (1 task(s))", r.stdout)
        self.assertIn("Would delete: [40] Orchestra/Beta (0 task(s))", r.stdout)
        self.assertNotIn("Young", r.stdout.replace(str(self.scratch_young), ""))
        self.assertIn(f"would remove {self.scratch_young}", r.stdout)
        for s in (self.scratch_young, self.scratch_locked, self.scratch_running, self.scratch_open):
            self.assertTrue(s.exists())
        self.assertFalse((self.old / "pruned").exists())
        self.assertIn("would delete 2 sprint(s) and 1 effort(s)", r.stdout)

    def test_effort_stays_while_a_sprint_is_left(self):
        self.orchestrate("--prune", "--yes")
        self.assertIn(28, self.project_ids())
        self.assertNotIn(["project-rm", "28", "--archive", "--yes"], self.rm_calls())

    def test_effort_goes_with_its_last_sprint(self):
        self.orchestrate("--prune", "--yes")
        state = json.loads(self.state_file.read_text())
        state["projects"] = [p for p in state["projects"] if p["id"] not in (31, 32, 34, 35)]
        self.state_file.write_text(json.dumps(state))
        stamp = time.time() - 6 * DAY
        os.utime(self.young / "completed", (stamp, stamp))
        r = self.orchestrate("--prune", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(30, self.project_ids())
        self.assertNotIn(28, self.project_ids())
        self.assertIn(22, self.project_ids())
        # The sprints pruned the first time are not reported again.
        self.assertNotIn("Alpha/Old", r.stdout)

    def test_older_than(self):
        r = self.orchestrate("--prune", "--older-than", "3", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(30, self.project_ids())
        self.assertEqual(self.orchestrate("--prune", "--older-than", "x").returncode, 2)

    def test_never_touches_orchestra_or_outside(self):
        self.run_dir("Orchestra", "Orchestra", days=30)
        self.run_dir("Inbox", days=30)
        r = self.orchestrate("--prune", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        touched = {c[1] for c in self.rm_calls()}
        self.assertEqual(touched & {"1", "22", "50", "51"}, set())
        self.assertIn("skip Inbox: no sprint under Orchestra has this directory", r.stdout)


class TestStart(OrchestrateTestCase):
    def test_pruned_dependency_with_completed_file_lets_sprint_start(self):
        self.run_dir("Orchestra-Alpha-Pruned", days=10)
        later = self.root / "Orchestra-Alpha-Later"
        scratch = self.scratch(later)
        r = self.orchestrate("Orchestra/Alpha/Later")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Run the Orchestra/Alpha/Later todos.", self.claude_log.read_text())
        self.assertNotIn(["project-show", "Orchestra/Alpha/Pruned"], self.calls())
        self.assertEqual((later / "project").read_text(), "Orchestra/Alpha/Later\n")
        self.assertTrue((later / "completed").exists())
        # Completed at the end of the run, so its scratchpad goes.
        self.assertFalse(scratch.exists())

    def test_codex_controller_selection_and_native_resume(self):
        project = "Orchestra/Alpha/Open"
        self.env.pop("GIT_CONFIG_COUNT", None)
        run = self.root / "Orchestra-Alpha-Open"
        codex = Path(self.env["PATH"].split(os.pathsep)[0]) / "codex"
        codex.write_text(FAKE_CODEX)
        codex.chmod(0o700)

        def interactive(*args):
            master, terminal = pty.openpty()
            try:
                result = subprocess.run(
                    ["bash", ORCHESTRATE, *args], env=self.env, stdin=terminal,
                    stdout=terminal, stderr=subprocess.PIPE, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
            finally:
                os.close(terminal)
                os.close(master)

        no_tty = self.orchestrate("--controller", "codex", project)
        self.assertIn("needs an interactive terminal", no_tty.stderr)
        interactive("--controller", "codex", "--model", "example", "--effort", "high", project)
        interactive("--resume", project)
        record = run / "controller.json"
        record.write_text(json.dumps({
            "backend": "codex", "session_id": "codex-test-id", "cwd": str(run),
        }))
        interactive("--resume", project)
        interactive("--resume", project)
        first, recent, migrated, resumed = map(
            json.loads, (run / "controller-args").read_text().splitlines()
        )
        self.assertIn("--model", first)
        self.assertNotIn("exec", first)
        self.assertTrue(any(arg.startswith("hooks.Stop=") and "stop-guard" in arg for arg in first))
        for args in (first, recent, migrated, resumed):
            self.assertIn("--dangerously-bypass-approvals-and-sandbox", args)
            self.assertFalse(any("GIT_CONFIG_COUNT" in arg for arg in args))
        stamp = Path(self.env["HOME"]) / ".local/state/orchestrate/last-start"
        self.assertIn(
            "shell_environment_policy.set.ORCHESTRATE_LAST_START=" + json.dumps(str(stamp)),
            first,
        )
        self.assertEqual(recent[:2], ["resume", "--last"])
        self.assertEqual(migrated[:2], ["resume", "--include-non-interactive"])
        self.assertIn("codex-test-id", migrated)
        self.assertIn("codex-test-id", resumed)
        self.assertIn("ORCHESTRATE_LAST_START", resumed[-1])

        interactive("--codex-profile", "custom", "--resume", project)
        custom = json.loads((run / "controller-args").read_text().splitlines()[-1])
        self.assertIn("--profile", custom)
        self.assertIn("custom", custom)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", custom)

        switched = self.orchestrate("--controller", "claude", "--resume", project)
        self.assertEqual(switched.returncode, 0, switched.stderr)
        self.assertIn("--session-id", self.claude_log.read_text())
        self.assertNotIn("--resume", self.claude_log.read_text())

    def test_dependency_without_completed_file_must_exist(self):
        r = self.orchestrate("Orchestra/Alpha/Blocked")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.claude_log.exists())

    def test_complete_names_run_dir(self):
        r = self.orchestrate("--complete", "30")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.root / "30" / "project").read_text(), "Orchestra/Alpha/Young\n")


class ReviewWaitTestCase(OrchestrateTestCase):
    def setUp(self):
        super().setUp()
        (self.bin / "uv").write_text(FAKE_UV)
        (self.bin / "uv").chmod(0o755)
        self.review_state = self.tmp / "review.json"
        self.review_state.write_text("{}")
        self.review_log = self.tmp / "review.log"
        self.uv_log = self.tmp / "uv.log"
        self.env.pop("CLAUDE_CONFIG_DIR", None)
        self.env.update({
            "FAKE_REVIEW_STATE": str(self.review_state),
            "FAKE_REVIEW_LOG": str(self.review_log),
            "FAKE_UV_LOG": str(self.uv_log),
        })
        self.install_review_wait(self.tmp / "home" / ".claude")

    def install_review_wait(self, config: Path) -> Path:
        script = config / "skills" / "specific-todo-run" / "scripts" / "review-wait.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(FAKE_REVIEW_WAIT)
        return script

    def waits(self, **codes):
        self.review_state.write_text(json.dumps(
            {k.replace("__", "/"): v for k, v in codes.items()}))

    def reviewed(self) -> list:
        if not self.review_log.exists():
            return []
        return self.review_log.read_text().splitlines()


class TestCompleteReviewWait(ReviewWaitTestCase):
    def test_completes_when_nothing_waits(self):
        r = self.orchestrate("--complete", "30")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.root / "30" / "completed").exists())
        # It gets the full path, not the short name typed.
        self.assertEqual(self.reviewed(), ["Orchestra/Alpha/Young"])
        self.assertIn("run -q ", self.uv_log.read_text())

    def test_refuses_while_a_review_waits(self):
        self.waits(Orchestra__Alpha__Young=1)
        r = self.orchestrate("--complete", "Orchestra/Alpha/Young")
        self.assertEqual(r.returncode, 1)
        self.assertFalse((self.root / "Orchestra-Alpha-Young" / "completed").exists())
        self.assertIn("waits for the merge of its reviewed features", r.stderr)
        self.assertIn("feat/x in github.com/owner/app: https://github.com/owner/app/pull/7",
                      r.stderr)
        self.assertIn("feat/y in github.com/owner/app: no open pull request", r.stderr)
        self.assertIn("cannot list the pull requests of feat/y", r.stderr)

    def test_refuses_on_a_fault(self):
        for code in (2, 3):
            with self.subTest(code=code):
                self.waits(Orchestra__Alpha__Young=code)
                r = self.orchestrate("--complete", "Orchestra/Alpha/Young")
                self.assertNotEqual(r.returncode, 0)
                self.assertFalse((self.root / "Orchestra-Alpha-Young" / "completed").exists())
                self.assertIn("git fetch origin in /src/app failed", r.stderr)
                self.assertIn(f"failed with exit {code}", r.stderr)

    def test_completes_without_the_script(self):
        (self.tmp / "home" / ".claude").rename(self.tmp / "home" / "claude-gone")
        r = self.orchestrate("--complete", "Orchestra/Alpha/Young")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.root / "Orchestra-Alpha-Young" / "completed").exists())
        self.assertEqual(self.reviewed(), [])

    def test_open_todos_refuse_before_review_wait(self):
        r = self.orchestrate("--complete", "Orchestra/Alpha/Open")
        self.assertEqual(r.returncode, 1)
        self.assertIn("still has open todos", r.stderr)
        self.assertEqual(self.reviewed(), [])

    def test_honors_claude_config_dir(self):
        config = self.tmp / "config"
        self.install_review_wait(config)
        (self.tmp / "home" / ".claude").rename(self.tmp / "home" / "claude-gone")
        self.env["CLAUDE_CONFIG_DIR"] = str(config)
        self.waits(Orchestra__Alpha__Young=1)
        r = self.orchestrate("--complete", "Orchestra/Alpha/Young")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.reviewed(), ["Orchestra/Alpha/Young"])

    def test_python3_without_uv(self):
        (self.bin / "uv").unlink()
        self.env["PATH"] = f"{self.bin}:/usr/bin:/bin"
        self.waits(Orchestra__Alpha__Young=1)
        r = self.orchestrate("--complete", "Orchestra/Alpha/Young")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.reviewed(), ["Orchestra/Alpha/Young"])
        self.assertFalse(self.uv_log.exists())

    def test_run_end_leaves_a_waiting_sprint_open(self):
        self.waits(Orchestra__Alpha__Young=1)
        r = self.orchestrate("Orchestra/Alpha/Young")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Run the Orchestra/Alpha/Young todos.", self.claude_log.read_text())
        self.assertFalse((self.root / "Orchestra-Alpha-Young" / "completed").exists())


class TestPruneReviewWait(ReviewWaitTestCase):
    def setUp(self):
        super().setUp()
        state = json.loads(self.state_file.read_text())
        state["issue_tasks"] = {"bwtidy/Beta/Bugs1": [{"id": 7, "done": True}],
                                "bwtidy/Beta/Bugs2": [{"id": 8, "done": False}]}
        self.state_file.write_text(json.dumps(state))
        # Sprints whose run ended with their reviews waiting.
        self.landed = self.run_dir("Orchestra-Alpha-Young", "Orchestra/Alpha/Young")
        self.waiting = self.run_dir("Orchestra-Beta-Solo")
        self.fault = self.run_dir("Orchestra-Alpha-Later", "Orchestra/Alpha/Later")
        self.issue = self.run_dir("bwtidy-Beta-Bugs1", "bwtidy/Beta/Bugs1")
        self.issue_open = self.run_dir("bwtidy-Beta-Bugs2", "bwtidy/Beta/Bugs2")
        self.open = self.run_dir("Orchestra-Alpha-Open", "Orchestra/Alpha/Open")
        self.locked = self.run_dir("Orchestra-Alpha-Locked", "Orchestra/Alpha/Locked",
                                   locked=True)
        self.other = self.root / "worktrees"
        self.other.mkdir()
        self.scratch_landed = self.scratch(self.landed)
        self.waits(Orchestra__Beta__Solo=1, Orchestra__Alpha__Later=2)

    def completed(self) -> set:
        return {d.name for d in self.root.iterdir() if (d / "completed").exists()}

    def test_yes_completes_the_sprints_whose_reviews_landed(self):
        r = self.orchestrate("--prune", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.completed(), {"Orchestra-Alpha-Young", "bwtidy-Beta-Bugs1"})
        self.assertIn("completed Orchestra/Alpha/Young", r.stdout)
        self.assertIn("completed bwtidy/Beta/Bugs1", r.stdout)
        self.assertIn("orchestrate: completed 2 sprint(s), deleted 0 sprint(s)", r.stdout)
        # A waiting review or open todos are not reported, a fault is.
        self.assertNotIn("Solo", r.stdout)
        self.assertNotIn("Open", r.stdout)
        self.assertNotIn("Bugs2", r.stdout)
        self.assertIn("skip Orchestra/Alpha/Later: Orchestra/Alpha/Later stays "
                      "open, review-wait.py failed with exit 2", r.stdout)
        self.assertEqual(sorted(self.reviewed()), [
            "Orchestra/Alpha/Later", "Orchestra/Alpha/Young", "Orchestra/Beta/Solo",
            "bwtidy/Beta/Bugs1"])
        # Freshly completed, it follows the 5-day rule: its scratchpad goes, the sprint stays.
        self.assertFalse(self.scratch_landed.exists())
        self.assertEqual(self.rm_calls(), [])
        self.assertIn(30, self.project_ids())
        self.assertFalse((self.other / "lock").exists())

    def test_a_later_prune_completes_once_the_review_landed(self):
        self.orchestrate("--prune", "--yes")
        self.waits()
        r = self.orchestrate("--prune", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("completed Orchestra/Beta/Solo", r.stdout)
        self.assertIn("Orchestra-Beta-Solo", self.completed())

    def test_dry_run_completes_nothing(self):
        r = self.orchestrate("--prune")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.completed(), set())
        self.assertIn("would complete Orchestra/Alpha/Young", r.stdout)
        self.assertIn("would complete bwtidy/Beta/Bugs1", r.stdout)
        self.assertNotIn("would complete Orchestra/Beta/Solo", r.stdout)
        self.assertNotIn("would complete Orchestra/Alpha/Later", r.stdout)
        self.assertIn("would complete 2 sprint(s), would delete 0 sprint(s)", r.stdout)
        self.assertTrue(self.scratch_landed.exists())

    def test_without_the_script_prune_completes_by_todos(self):
        (self.tmp / "home" / ".claude").rename(self.tmp / "home" / "claude-gone")
        r = self.orchestrate("--prune", "--yes")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.completed(), {
            "Orchestra-Alpha-Young", "Orchestra-Beta-Solo", "Orchestra-Alpha-Later",
            "bwtidy-Beta-Bugs1"})


if __name__ == "__main__":
    unittest.main()
