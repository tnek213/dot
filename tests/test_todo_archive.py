"""Tests for the monthly todo archive in dot_local/bin/executable_todo."""

import contextlib
import gzip
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

TODO = Path(__file__).resolve().parent.parent / "dot_local" / "bin" / "executable_todo"
NOW = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)


def load_todo(env: dict):
    """Load the todo script as a fresh module under the given environment."""
    with mock.patch.dict(os.environ, env, clear=False):
        if "XDG_DATA_HOME" not in env:
            os.environ.pop("XDG_DATA_HOME", None)
        loader = importlib.machinery.SourceFileLoader("todo_under_test", str(TODO))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
    return module


def task(task_id: int, title: str = "", **extra) -> dict:
    return {"id": task_id, "title": title or f"Task {task_id}", "done": True,
            "project_id": 7, **extra}


def legacy_entry(task_id: int, purged_at: str, title: str = "") -> dict:
    return {"purged_at": purged_at, "task": task(task_id, title),
            "comments": [{"id": task_id * 10, "comment": "a comment"}]}


def write_jsonl(path: Path, entries: list, gz: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(e) + "\n" for e in entries)
    if gz:
        with gzip.open(path, "wt", encoding="utf-8") as f:
            f.write(text)
    else:
        path.write_text(text)


def read_jsonl(path: Path) -> list:
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


class ArchiveTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.xdg = Path(self.tmp.name) / "xdg"
        self.home.mkdir()
        # The migration reports on stderr what it moved.
        stderr = mock.patch.object(sys, "stderr", io.StringIO())
        stderr.start()
        self.addCleanup(stderr.stop)
        self.todo = self.load({"HOME": str(self.home), "XDG_DATA_HOME": str(self.xdg)})

    def load(self, env):
        todo = load_todo(env)
        patcher = mock.patch.object(todo, "now_utc", return_value=NOW)
        patcher.start()
        self.addCleanup(patcher.stop)
        return todo

    @property
    def archive(self) -> Path:
        return self.todo.ARCHIVE_DIR

    @property
    def legacy(self) -> Path:
        return self.home / ".local" / "share" / "todo" / "purged.jsonl"

    def run_cli(self, *argv) -> str:
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["todo", *argv]), \
                mock.patch.dict(os.environ, {"HOME": str(self.home)}), \
                contextlib.redirect_stdout(out):
            self.todo.main()
        return out.getvalue()

    def entry(self, task_id: int, stamp: str) -> dict:
        return self.todo.task_entry(task(task_id), [], archived_at=stamp)

    def month_files(self) -> list:
        return sorted(f.name for f in self.archive.iterdir() if not f.name.startswith("."))


class TestArchiveDir(ArchiveTestCase):
    def test_xdg_data_home_set(self):
        self.assertEqual(self.todo.ARCHIVE_DIR, self.xdg / "todo" / "archive")

    def test_xdg_data_home_unset(self):
        todo = load_todo({"HOME": str(self.home)})
        self.assertEqual(todo.ARCHIVE_DIR, self.home / ".local" / "share" / "todo" / "archive")

    def test_xdg_data_home_empty(self):
        todo = load_todo({"HOME": str(self.home), "XDG_DATA_HOME": ""})
        self.assertEqual(todo.ARCHIVE_DIR, self.home / ".local" / "share" / "todo" / "archive")

    def test_xdg_data_home_relative(self):
        todo = load_todo({"HOME": str(self.home), "XDG_DATA_HOME": "relative/data"})
        self.assertEqual(todo.ARCHIVE_DIR, self.home / ".local" / "share" / "todo" / "archive")

    def test_legacy_path_ignores_xdg(self):
        self.assertEqual(self.todo.LEGACY_PURGED_PATH, self.legacy)


class TestWriteAndRead(ArchiveTestCase):
    def test_entry_goes_to_file_of_its_utc_month(self):
        self.todo.archive_append(self.entry(1, "2026-10-31T23:59:59+00:00"))
        # 01:00 at UTC+2 is still October in UTC.
        self.todo.archive_append(self.entry(2, "2026-11-01T01:00:00+02:00"))
        self.todo.archive_append(self.entry(3, "2026-11-01T00:00:00+00:00"))
        self.assertEqual(self.month_files(), ["2026-10.jsonl", "2026-11.jsonl"])
        self.assertEqual([e["task"]["id"] for e in read_jsonl(self.archive / "2026-10.jsonl")],
                         [1, 2])
        self.assertEqual([e["task"]["id"] for e in read_jsonl(self.archive / "2026-11.jsonl")],
                         [3])

    def test_task_entry_shape(self):
        e = self.todo.task_entry(task(5), [{"id": 1}])
        self.assertEqual(e["kind"], "task")
        self.assertEqual(e["reason"], "purged")
        self.assertEqual(e["archived_at"], "2026-11-15T12:00:00+00:00")
        self.assertEqual(e["comments"], [{"id": 1}])

    def test_read_covers_plain_and_gzipped_files_in_order(self):
        write_jsonl(self.archive / "2026-08.jsonl.gz", [self.entry(1, "2026-08-02T00:00:00+00:00")],
                    gz=True)
        write_jsonl(self.archive / "2026-09.jsonl.gz", [self.entry(2, "2026-09-02T00:00:00+00:00")],
                    gz=True)
        write_jsonl(self.archive / "2026-09.jsonl", [self.entry(3, "2026-09-20T00:00:00+00:00")])
        write_jsonl(self.archive / "2026-11.jsonl", [self.entry(5, "2026-11-02T00:00:00+00:00")])
        write_jsonl(self.archive / "2026-10.jsonl", [self.entry(4, "2026-10-02T00:00:00+00:00")])
        (self.archive / "notes.txt").write_text("not an archive file\n")
        got = self.todo.read_archive()
        self.assertEqual([e["task"]["id"] for _, e in got], [1, 2, 3, 4, 5])
        self.assertEqual(got[1][0].name, "2026-09.jsonl.gz")


class TestMigration(ArchiveTestCase):
    OLD = [("2026-10-25T22:10:48+00:00", 101), ("2026-10-30T10:00:00+00:00", 102),
           ("2026-11-02T08:00:00+00:00", 103), ("2026-11-20T08:00:00+00:00", 104)]

    def write_legacy(self):
        write_jsonl(self.legacy, [legacy_entry(i, s) for s, i in self.OLD])

    def ids_by_file(self):
        return {f.name: [(e["task"]["id"], e["archived_at"]) for e in read_jsonl(f)]
                for f in self.todo.archive_files()}

    def test_entries_split_by_month_and_old_file_deleted(self):
        self.write_legacy()
        self.todo.read_archive()
        self.assertFalse(self.legacy.exists())
        self.assertEqual(self.ids_by_file(), {
            "2026-10.jsonl": [(101, self.OLD[0][0]), (102, self.OLD[1][0])],
            "2026-11.jsonl": [(103, self.OLD[2][0]), (104, self.OLD[3][0])],
        })
        first = read_jsonl(self.archive / "2026-10.jsonl")[0]
        self.assertEqual(first["kind"], "task")
        self.assertEqual(first["reason"], "purged")
        self.assertEqual(first["comments"], [{"id": 1010, "comment": "a comment"}])
        self.assertNotIn("purged_at", first)

    def test_old_file_deleted_only_after_the_check(self):
        self.write_legacy()
        seen = []
        real = self.todo.read_archive_unlocked

        def spy():
            seen.append(self.legacy.exists())
            return real()

        with mock.patch.object(self.todo, "read_archive_unlocked", side_effect=spy):
            self.todo.migrate_legacy_archive()
        self.assertEqual(seen, [True, True])
        self.assertFalse(self.legacy.exists())

    def test_mismatch_keeps_old_file_and_exits_1(self):
        self.write_legacy()
        real = self.todo.append_unlocked

        def drop_103(entry):
            if entry["task"]["id"] != 103:
                real(entry)

        with mock.patch.object(self.todo, "append_unlocked", side_effect=drop_103), \
                self.assertRaises(SystemExit) as cm:
            self.todo.migrate_legacy_archive()
        self.assertIn("[103]", str(cm.exception.code))
        self.assertTrue(self.legacy.exists())
        # The next run adds only the missing entry, then deletes the old file.
        self.todo.migrate_legacy_archive()
        self.assertFalse(self.legacy.exists())
        ids = sorted(i for v in self.ids_by_file().values() for i, _ in v)
        self.assertEqual(ids, [101, 102, 103, 104])

    def test_second_run_adds_nothing(self):
        self.write_legacy()
        self.todo.migrate_legacy_archive()
        before = self.ids_by_file()
        # The old file back again, as after a run that stopped before deleting it.
        self.write_legacy()
        self.todo.migrate_legacy_archive()
        self.assertEqual(self.ids_by_file(), before)
        self.assertFalse(self.legacy.exists())

    def test_interrupted_run_adds_only_what_is_missing(self):
        self.write_legacy()
        write_jsonl(self.archive / "2026-10.jsonl", [self.entry(101, self.OLD[0][0])])
        self.todo.migrate_legacy_archive()
        self.assertEqual(sum(len(v) for v in self.ids_by_file().values()), 4)
        self.assertFalse(self.legacy.exists())

    def test_purged_migrates(self):
        self.write_legacy()
        out = self.run_cli("purged")
        self.assertEqual(len(out.splitlines()), 4)
        self.assertIn("2026-10-25  ✓ [101] Task 101  (project 7)", out)
        self.assertFalse(self.legacy.exists())


class TestRotate(ArchiveTestCase):
    MONTHS = ["2025-10", "2025-11", "2025-12", "2026-09", "2026-10", "2026-11"]

    def setUp(self):
        super().setUp()
        for m in self.MONTHS:
            write_jsonl(self.archive / f"{m}.jsonl",
                        [self.entry(i, f"{m}-0{i}T00:00:00+00:00") for i in (1, 2)])
        self.lines = {m: (self.archive / f"{m}.jsonl").read_text().splitlines()
                      for m in self.MONTHS}

    def test_dry_run_changes_nothing(self):
        before = {f.name: f.read_bytes() for f in self.archive.iterdir()}
        out = self.run_cli("archive-rotate")
        self.assertEqual({f.name: f.read_bytes() for f in self.archive.iterdir()}, before)
        self.assertIn("gzip 2026-10.jsonl", out)
        self.assertIn("delete 2025-11.jsonl", out)
        self.assertIn("--yes", out)
        self.assertNotIn("2026-11", out)

    def test_yes_gzips_past_months_and_deletes_old_ones(self):
        self.run_cli("archive-rotate", "--yes")
        self.assertEqual(self.month_files(), [
            "2025-12.jsonl.gz", "2026-09.jsonl.gz", "2026-10.jsonl.gz", "2026-11.jsonl"])
        for m in ("2025-12", "2026-09", "2026-10"):
            with gzip.open(self.archive / f"{m}.jsonl.gz", "rt", encoding="utf-8") as f:
                self.assertEqual(f.read().splitlines(), self.lines[m])
        self.assertEqual((self.archive / "2026-11.jsonl").read_text().splitlines(),
                         self.lines["2026-11"])
        self.assertEqual(self.run_cli("archive-rotate", "--yes").strip(), "Nothing to rotate.")

    def test_keep_months(self):
        self.run_cli("archive-rotate", "--keep-months", "2", "--yes")
        self.assertEqual(self.month_files(), ["2026-10.jsonl.gz", "2026-11.jsonl"])

    def test_keep_months_below_one_refused(self):
        with self.assertRaises(SystemExit):
            self.run_cli("archive-rotate", "--keep-months", "0", "--yes")
        self.assertEqual(len(self.month_files()), len(self.MONTHS))

    def test_gzip_merges_with_an_existing_gz(self):
        write_jsonl(self.archive / "2026-10.jsonl.gz", [self.entry(9, "2026-10-01T00:00:00+00:00")],
                    gz=True)
        self.run_cli("archive-rotate", "--yes")
        ids = [e["task"]["id"] for e in read_jsonl(self.archive / "2026-10.jsonl.gz")]
        self.assertEqual(ids, [9, 1, 2])
        self.assertFalse((self.archive / "2026-10.jsonl").exists())


class TestPurgeAndPurged(ArchiveTestCase):
    def test_purge_archives_each_task_before_deleting_it(self):
        tasks = {11: task(11, "First"), 12: task(12, "Second")}
        calls = []

        def api(method, path, body=None, **params):
            calls.append((method, path))
            tid = int(path.split("/")[2])
            if method == "DELETE":
                archived = [e["task"]["id"] for e in read_jsonl(self.archive / "2026-11.jsonl")]
                self.assertIn(tid, archived)
                return None
            if path.endswith("/comments"):
                return [{"id": 1, "comment": f"on {tid}"}]
            return tasks[tid]

        with mock.patch.object(self.todo, "project_ids", return_value=[7]), \
                mock.patch.object(self.todo, "api_all", return_value=list(tasks.values())), \
                mock.patch.object(self.todo, "api", side_effect=api):
            self.run_cli("purge", "--older-than", "20d", "--yes")
        self.assertEqual([c for c in calls if c[0] == "DELETE"],
                         [("DELETE", "/tasks/11"), ("DELETE", "/tasks/12")])
        entries = read_jsonl(self.archive / "2026-11.jsonl")
        self.assertEqual([(e["kind"], e["reason"], e["task"]["id"]) for e in entries],
                         [("task", "purged", 11), ("task", "purged", 12)])
        self.assertEqual(entries[0]["comments"], [{"id": 1, "comment": "on 11"}])
        self.assertEqual(entries[0]["archived_at"], "2026-11-15T12:00:00+00:00")

    def test_purge_dry_run_writes_nothing(self):
        with mock.patch.object(self.todo, "project_ids", return_value=[7]), \
                mock.patch.object(self.todo, "api_all", return_value=[task(11)]), \
                mock.patch.object(self.todo, "api", side_effect=AssertionError("no api call")):
            self.run_cli("purge")
        self.assertFalse(self.archive.exists())

    def test_purged_finds_task_in_gzipped_file(self):
        write_jsonl(self.archive / "2026-09.jsonl.gz",
                    [self.todo.task_entry(task(21, "Gzipped needle"), [],
                                          archived_at="2026-09-03T00:00:00+00:00")], gz=True)
        write_jsonl(self.archive / "2026-11.jsonl", [self.entry(22, "2026-11-03T00:00:00+00:00")])
        out = self.run_cli("purged", "needle")
        self.assertEqual(out, "  2026-09-03  ✓ [21] Gzipped needle  (project 7)\n")
        self.assertEqual(len(self.run_cli("purged").splitlines()), 2)

    def test_purged_id_prints_json_with_its_file(self):
        write_jsonl(self.archive / "2026-09.jsonl.gz", [self.entry(21, "2026-09-03T00:00:00+00:00")],
                    gz=True)
        got = json.loads(self.run_cli("purged", "--id", "21"))
        self.assertEqual(got["archive_file"], "2026-09.jsonl.gz")
        self.assertEqual(got["task"]["id"], 21)
        self.assertEqual(got["kind"], "task")
        with self.assertRaises(SystemExit):
            self.run_cli("purged", "--id", "99")

    def test_purged_finds_tasks_of_a_project_entry(self):
        project = {"kind": "project", "archived_at": "2026-11-04T00:00:00+00:00",
                   "project": {"id": 3, "title": "Old"}, "path": "A/Old",
                   "tasks": [self.todo.task_entry(task(31, "In a project"), [],
                                                  reason="project-deleted",
                                                  archived_at="2026-11-04T00:00:00+00:00")]}
        write_jsonl(self.archive / "2026-11.jsonl", [project])
        self.assertIn("[31] In a project", self.run_cli("purged", "project"))

    def test_nothing_purged_yet(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_cli("purged")
        self.assertEqual(cm.exception.code, "Nothing purged yet.")


class TestProjectRmArchive(ArchiveTestCase):
    PROJECTS = [
        {"id": 1, "title": "Inbox", "parent_project_id": 0},
        {"id": 22, "title": "Orchestra", "parent_project_id": 0},
        {"id": 28, "title": "Effort", "parent_project_id": 22},
        {"id": 29, "title": "Init", "parent_project_id": 28, "description": "a sprint"},
    ]

    def setUp(self):
        super().setUp()
        self.tasks = {29: [task(41, "First", project_id=29), task(42, "Second", project_id=29)]}
        self.calls = []

    def fake_api(self, method, path, body=None, **params):
        self.calls.append((method, path))
        parts = path.split("/")
        if method == "DELETE":
            if self.archive.exists():
                entries = read_jsonl(self.archive / "2026-11.jsonl")
            else:
                entries = []
                self.assertNotIn("--archive", sys.argv)
            if "--archive" in sys.argv:
                self.assertIn(int(parts[2]), [e["project"]["id"] for e in entries])
            return None
        if path.endswith("/comments"):
            return [{"id": int(parts[2]) * 10, "comment": f"on {parts[2]}"}]
        tid = int(parts[2])
        return {**next(t for ts in self.tasks.values() for t in ts if t["id"] == tid),
                "full": True}

    def fake_api_all(self, path, **params):
        if path == "/projects":
            return [dict(p) for p in self.PROJECTS]
        return [dict(t) for t in self.tasks.get(int(path.split("/")[2]), [])]

    def rm(self, *argv, default=None):
        if default is not None:
            self.todo.CFG["default_project"] = default
        with mock.patch.object(self.todo, "api", side_effect=self.fake_api), \
                mock.patch.object(self.todo, "api_all", side_effect=self.fake_api_all), \
                mock.patch.object(self.todo, "load_config", return_value=dict(self.todo.CFG)):
            return self.run_cli("project-rm", *argv)

    def test_entry_written_before_delete(self):
        out = self.rm("Orchestra/Effort/Init", "--archive", "--yes")
        self.assertIn("Deleted: [29] Orchestra/Effort/Init (2 task(s))", out)
        self.assertEqual(self.calls[-1], ("DELETE", "/projects/29"))
        [entry] = read_jsonl(self.archive / "2026-11.jsonl")
        self.assertEqual(entry["kind"], "project")
        self.assertEqual(entry["reason"], "pruned")
        self.assertEqual(entry["archived_at"], "2026-11-15T12:00:00+00:00")
        self.assertEqual(entry["path"], "Orchestra/Effort/Init")
        self.assertEqual(entry["project"]["id"], 29)
        self.assertEqual(entry["project"]["description"], "a sprint")
        self.assertEqual([t["task"]["id"] for t in entry["tasks"]], [41, 42])
        self.assertTrue(entry["tasks"][0]["task"]["full"])
        self.assertEqual(entry["tasks"][0]["kind"], "task")
        self.assertEqual(entry["tasks"][0]["comments"], [{"id": 410, "comment": "on 41"}])

    def test_empty_project_archived_too(self):
        self.tasks = {}
        self.rm("29", "--archive", "--yes")
        [entry] = read_jsonl(self.archive / "2026-11.jsonl")
        self.assertEqual(entry["tasks"], [])

    def test_dry_run_lists_project_and_task_count(self):
        out = self.rm("29", "--archive")
        self.assertIn("Would delete: [29] Orchestra/Effort/Init (2 task(s))", out)
        self.assertIn("--yes", out)
        self.assertNotIn("DELETE", [m for m, _ in self.calls])
        self.assertFalse(self.archive.exists())

    def refused(self, *argv, default=None) -> str:
        with self.assertRaises(SystemExit) as cm:
            self.rm(*argv, default=default)
        self.assertNotIn("DELETE", [m for m, _ in self.calls])
        self.assertFalse(self.archive.exists())
        return str(cm.exception.code)

    def test_refuses_open_task(self):
        self.tasks[29][1]["done"] = False
        self.assertIn("1 open task", self.refused("29", "--archive", "--yes"))

    def test_refuses_subprojects(self):
        self.tasks = {}
        self.assertIn("subproject", self.refused("28", "--archive", "--yes"))

    def test_refuses_default_project(self):
        self.tasks = {}
        self.assertIn("default project", self.refused("29", "--archive", "--yes", default=29))

    def test_refuses_issue_project(self):
        with mock.patch.dict(self.todo.REPOS, {"bwtidy": "github.com/o/bwtidy"}):
            self.assertIn("issue project", self.refused("bwtidy/Beta/Init", "--archive", "--yes"))

    def test_without_archive_refuses_done_tasks_as_before(self):
        self.assertIn("2 task(s)", self.refused("29", "--yes"))

    def test_without_archive_deletes_empty_project_unarchived(self):
        self.tasks = {}
        self.assertIn("Deleted: [29] Orchestra/Effort/Init", self.rm("29", "--yes"))
        self.assertEqual(self.calls, [("DELETE", "/projects/29")])
        self.assertFalse(self.archive.exists())

    def test_purged_finds_and_prints_project_entry(self):
        self.rm("29", "--archive", "--yes")
        out = self.run_cli("purged", "Effort/Init")
        self.assertEqual(out, "  2026-11-15  project [29] Orchestra/Effort/Init  (2 task(s))\n")
        everything = self.run_cli("purged").splitlines()
        self.assertEqual(len(everything), 3)
        self.assertIn("[41] First", everything[1])
        self.assertIn("[42] Second", self.run_cli("purged", "second"))
        got = json.loads(self.run_cli("purged", "--project-id", "29"))
        self.assertEqual(got["archive_file"], "2026-11.jsonl")
        self.assertEqual(got["path"], "Orchestra/Effort/Init")
        self.assertEqual(len(got["tasks"]), 2)
        self.assertEqual(json.loads(self.run_cli("purged", "--id", "42"))["task"]["id"], 42)
        with self.assertRaises(SystemExit):
            self.run_cli("purged", "--project-id", "99")


if __name__ == "__main__":
    unittest.main()
