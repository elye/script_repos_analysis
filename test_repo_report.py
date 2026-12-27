import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

import repo_report as rr


def command(*args, cwd=None, env=None):
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout.strip()


class CalendarTest(unittest.TestCase):
    def test_auto_intervals(self):
        start = date(2024, 1, 31)
        for last, expected in [(date(2024, 3, 31), "weekly"), (date(2024, 7, 31), "monthly"),
                               (date(2025, 1, 31), "quarterly"), (date(2026, 1, 31), "yearly")]:
            with self.subTest(last=last):
                self.assertEqual(rr.choose_granularity(start, last), expected)

    def test_calendar_boundaries(self):
        first, last = date(2024, 12, 31), date(2025, 1, 6)
        expected = {"weekly": ["2024-12-30", "2025-01-06"], "monthly": ["2024-12", "2025-01"],
                    "quarterly": ["2024 Q4", "2025 Q1"], "yearly": ["2024", "2025"]}
        for mode, labels in expected.items():
            self.assertEqual([label for _, _, label in rr.buckets(first, last, mode)], labels)

    def test_checkpoints_include_exact_endpoints_and_calendar_starts(self):
        cases = [
            ("weekly", "2024-01-03", "2024-01-17", ["2024-01-08", "2024-01-15"]),
            ("monthly", "2024-01-31", "2024-03-02", ["2024-02-01", "2024-03-01"]),
            ("quarterly", "2024-01-25", "2025-01-01", ["2024-04-01", "2024-07-01", "2024-10-01"]),
            ("yearly", "2022-10-05", "2024-02-02", ["2023-01-01", "2024-01-01"]),
        ]
        for mode, first, last, interior in cases:
            with self.subTest(mode=mode):
                days = rr.checkpoint_dates(date.fromisoformat(first), date.fromisoformat(last), mode)
                self.assertEqual([day.isoformat() for day in days], [first, *interior, last])
        day = date(2024, 1, 1)
        self.assertEqual(list(rr.checkpoint_dates(day, day, "yearly")), [day])


class RepositoryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "local-repo"
        self.repo.mkdir()
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "Alice Example")
        self.git("config", "user.email", "alice@example.test")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.hooksPath", str(self.root / "no-hooks"))

    def git(self, *args, env=None):
        return command("git", *args, cwd=self.repo, env=env)

    def put(self, name, content):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content) if isinstance(content, bytes) else path.write_text(content, encoding="utf-8")

    def dated_git(self, day, *args, author=None, email=None):
        env = {**os.environ, "GIT_AUTHOR_DATE": day, "GIT_COMMITTER_DATE": day}
        if author:
            env.update(GIT_AUTHOR_NAME=author, GIT_AUTHOR_EMAIL=email)
        return self.git(*args, env=env)

    def commit(self, day, message, **identity):
        self.git("add", "--all")
        self.dated_git(day, "commit", "-qm", message, **identity)
        return self.git("rev-parse", "HEAD")

    def history(self):
        self.put("main.py", "print('hello')\n\n# no trailing newline")
        self.put("old.rb", "puts :hello\n")
        self.put("asset.png", b"ab\0cd")
        self.put(".mailmap", "Alice Example <alice@example.test> Alias <alias@example.test>\n")
        (self.repo / "shortcut").symlink_to("main.py")
        first = self.commit("2024-01-05T05:30:00+00:00", "Initial")
        self.git("checkout", "-qb", "feature")
        self.put("feature.ts", "// a feature\nexport const answer = 42;\n")
        self.put("package.json", '{"dependencies":{"react-dom":"1","express":"1"}}')
        self.commit("2024-02-14T05:30:00+00:00", "Feature", author="Bob Example", email="bob@example.test")
        self.git("checkout", "-q", "main")
        self.dated_git("2024-03-10T05:30:00+00:00", "merge", "-q", "--no-ff", "-m", "Merge feature", "feature")
        (self.repo / "old.rb").unlink()
        self.put("main.py", "# cleaned\n")
        last = self.commit("2024-05-04T05:30:00+00:00", "Cleanup", author="Alias", email="alias@example.test")
        self.put("untracked.js", "never counted\n")
        return first, last

    def report(self, ref="HEAD", mode="monthly", limit=5 * 1024 * 1024):
        return rr.analyze(rr.Git(self.repo), self.repo.name, ref, mode, limit)

    def test_tree_and_activity_are_separate(self):
        first, last = self.history()
        report = self.report()
        jan, feb, mar, apr, may_start, may = report["snapshots"]
        self.assertEqual(report["head"], last)
        self.assertEqual([point["label"] for point in report["snapshots"]],
                         ["2024-01-05", "2024-02-01", "2024-03-01", "2024-04-01", "2024-05-01", "2024-05-04"])
        self.assertEqual([point["commits"] for point in report["activity"]], [1, 1, 1, 0, 1])
        self.assertEqual([point["partial"] for point in report["activity"]], [True, False, False, False, True])
        self.assertEqual([point["files"] for point in report["snapshots"]], [4, 4, 4, 6, 6, 5])
        self.assertEqual([point["lines"] for point in report["snapshots"]], [5, 5, 5, 8, 8, 5])
        self.assertEqual([point["source_lines"] for point in report["snapshots"]], [4, 4, 4, 6, 6, 3])
        self.assertEqual(feb["snapshot"], first)
        self.assertNotIn("TypeScript", mar["types"])
        self.assertEqual(apr["types"]["TypeScript"], {"files": 1, "lines": 2})
        self.assertEqual(apr["snapshot"], may_start["snapshot"])
        self.assertEqual(may["binary"], 1)
        self.assertEqual(may["symlinks"], 1)
        self.assertNotIn("Ruby", may["types"])
        self.assertIn("Ruby", report["types"])
        self.assertNotIn("JavaScript", report["types"])
        self.assertEqual(report["merges"], 1)
        self.assertEqual(report["authors"], [{"name": "Alice Example", "commits": 3}, {"name": "Bob Example", "commits": 1}])
        self.assertEqual({project["kind"] for project in report["projects"]}, {"Web", "Backend"})
        self.assertEqual(self.report("feature")["commits"], 2)

    def test_mobile_markers_large_files_and_gitlinks(self):
        self.put("README.md", "hi\n")
        first = self.commit("2024-01-01T10:00:00Z", "Initial")
        self.put("android/app/src/main/AndroidManifest.xml", "<manifest />\n")
        self.put("Client.xcodeproj/project.pbxproj", "SDKROOT = iphoneos;\n")
        self.put("big.txt", "x" * 100)
        self.put("large-binary", b"\x00" + b"x" * 100)
        self.git("add", "--all")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{first},linked-project")
        self.dated_git("2024-02-01T10:00:00Z", "commit", "-qm", "Platforms")
        report = self.report(limit=80)
        tip = report["snapshots"][-1]
        self.assertEqual({project["kind"] for project in report["projects"]}, {"Android", "iOS"})
        self.assertEqual((tip["files"], tip["binary"], tip["oversized"], tip["submodules"], tip["lines"]), (5, 1, 1, 1, 3))

    def test_pdf_headers_are_binary_and_graphql_counts_as_source(self):
        self.put("icons/logo.pdf", b"%PDF-1.6\n/Type /Page\n%%EOF\n")
        self.put("schema.graphqls", "type Query { id: ID }\n")
        self.commit("2024-01-01T10:00:00Z", "Add PDF and schema")
        tip = self.report()["snapshots"][-1]
        self.assertEqual((tip["files"], tip["binary"], tip["lines"], tip["source_lines"]), (2, 1, 1, 1))
        self.assertEqual(tip["types"][".pdf"], {"files": 1, "lines": 0})
        self.assertEqual(tip["types"]["GraphQL"], {"files": 1, "lines": 1})

    def test_nonmonotonic_dates_do_not_rewind_tip(self):
        self.put("old.py", "1\n")
        self.commit("2024-03-01T00:00:00Z", "Parent dated later")
        self.put("old.py", "1\n2\n")
        last = self.commit("2024-01-02T00:00:00Z", "Child dated earlier")
        snapshots = self.report()["snapshots"]
        self.assertEqual([p["snapshot"] for p in snapshots], [last, last, last])
        self.assertEqual([p["lines"] for p in snapshots], [2, 2, 2])

    def test_side_branch_can_predate_first_mainline_snapshot(self):
        self.put("main.py", "pass\n")
        self.commit("2024-03-01T00:00:00Z", "Root with later clock")
        self.git("checkout", "-qb", "feature")
        self.put("branch.py", "pass\n")
        self.commit("2024-01-01T00:00:00Z", "Feature with earlier clock")
        self.git("checkout", "-q", "main")
        self.dated_git("2024-04-01T00:00:00Z", "merge", "-q", "--no-ff", "-m", "Merge", "feature")
        report = self.report()
        january, february, march, april = report["snapshots"]
        self.assertIsNone(january["snapshot"])
        self.assertEqual(report["activity"][0]["commits"], 1)
        self.assertIsNone(february["snapshot"])
        self.assertIsNone(march["snapshot"])  # The root commit was later on March 1 (UTC).
        self.assertEqual(april["files"], 2)

    def test_shallow_and_bare_repositories(self):
        self.history()
        shallow = self.root / "shallow"
        bare = self.root / "bare.git"
        command("git", "clone", "-q", "--depth", "1", self.repo.as_uri(), str(shallow))
        command("git", "clone", "-q", "--bare", str(self.repo), str(bare))
        shallow_data = rr.analyze(rr.Git(shallow), "shallow", "HEAD", "auto", 100 * 1024)
        bare_data = rr.analyze(rr.Git(bare), "bare", "HEAD", "auto", 100 * 1024)
        self.assertTrue(shallow_data["shallow"])
        self.assertEqual(shallow_data["commits"], 1)
        self.assertEqual(shallow_data["snapshots"][0]["files"], 5)
        self.assertEqual(bare_data["commits"], 4)
        self.assertEqual(bare_data["contributors"], 2)

    def test_remote_url_clone_without_network(self):
        _, last = self.history()
        url = "https://example.test/owner/sample.git"
        overrides = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{self.repo.as_uri()}.insteadOf",
                     "GIT_CONFIG_VALUE_0": url}
        with patch.dict(os.environ, overrides):
            with rr.open_repo(url) as (git, name):
                temporary_clone = git.path
                data = rr.analyze(git, name, "main", "monthly", 100 * 1024)
                self.assertEqual((data["name"], data["head"], data["commits"]), ("sample", last, 4))
        self.assertFalse(temporary_clone.exists())

    def test_empty_repository_has_clear_error(self):
        with self.assertRaisesRegex(rr.ReportError, "repository non-empty"):
            self.report()

    def test_github_prs_separate_timeline_and_origin(self):
        self.git("remote", "add", "origin", "git@github.com:sample/project.git")
        git = rr.Git(self.repo)
        self.assertEqual(rr.github_repo_for(git, None), "sample/project")
        rows = [
            {"number": 1, "title": "One", "state": "closed", "created_at": "2023-12-31T23:59:00Z", "merged_at": "2024-02-01T00:00:00Z"},
            {"number": 2, "title": "Two", "state": "open", "created_at": "2024-03-01T00:00:00Z", "merged_at": None},
        ]
        with patch.object(rr, "run", return_value=b"\n".join(json.dumps(row).encode() for row in rows)) as runner:
            pr = rr.pull_requests(git, "sample/project", "monthly")
        self.assertIn("--paginate", runner.call_args.args[0])
        self.assertEqual((pr["total"], pr["merged"], pr["open"]), (2, 1, 1))
        self.assertEqual([p["opened"] for p in pr["points"]], [1, 0, 0, 1])
        self.assertEqual([p["merged"] for p in pr["points"]], [0, 0, 1, 0])
        self.assertEqual(pr["recent"][0]["number"], 2)

    def test_github_enterprise_host(self):
        git = rr.Git(self.repo)
        host = "git.example.test"
        self.git("remote", "add", "origin", f"git@{host}:sample/project.git")
        self.assertIsNone(rr.github_repo_for(git, None))
        self.assertEqual(rr.github_repo_for(git, None, host), "sample/project")
        args = rr.arguments([str(self.repo), "--github-prs", "--github-host", host.upper()])
        self.assertEqual(args.github_host, host)
        with patch.object(rr, "run", side_effect=[f"git@{host}:sample/project.git".encode(), b""]) as runner:
            pr = rr.pull_requests(git, None, "monthly", host)
        self.assertEqual(runner.call_args.args[0][:4], ["gh", "api", "--hostname", host])
        self.assertEqual(pr, {"repo": "sample/project", "host": host, "total": 0, "merged": 0, "open": 0, "points": [], "recent": []})

    def test_cli_writes_offline_html_and_protects_existing_output(self):
        self.history()
        output = self.root / "reports" / "test.html"
        argv = [sys.executable, str(Path(rr.__file__).resolve()), str(self.repo), "-g", "monthly", "-o", str(output)]
        command(*argv)
        page = output.read_text(encoding="utf-8")
        payload = re.search(r'<script type="application/json" id="report-data">(.*?)</script>', page).group(1)
        self.assertEqual(json.loads(payload)["commits"], 4)
        self.assertIn('id="type-chart"', page)
        self.assertNotIn("<script src", page)
        failed = subprocess.run(argv, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Output already exists", failed.stderr)
        self.assertEqual(output.read_text(encoding="utf-8"), page)
        command(*argv, "--force")

    def test_batch_cli_writes_linked_reports_and_aligns_different_histories(self):
        self.history()
        original = self.repo
        self.repo = self.root / "nested" / original.name
        self.repo.mkdir(parents=True)
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "Other Author")
        self.git("config", "user.email", "other@example.test")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.hooksPath", str(self.root / "no-hooks"))
        self.put("other.go", "package main\n")
        self.commit("2024-04-04T05:30:00Z", "First Go file")
        self.put("other.go", "package main\n\nfunc main() {}\n")
        self.commit("2024-08-03T05:30:00Z", "Go entrypoint", author="A. Example", email="ALICE@example.test")
        output = self.root / "reports"
        argv = [sys.executable, str(Path(rr.__file__).resolve()), str(original),
                "--output-dir", str(output), str(self.repo)]
        command(*argv)

        def load(filename):
            page = (output / filename).read_text(encoding="utf-8")
            return json.loads(re.search(r'<script type="application/json" id="report-data">(.*?)</script>', page).group(1))

        index = load("comparison.html")
        self.assertEqual(index["mode"], "monthly")
        self.assertEqual(index["bounds"], ["2024-01-05", "2024-08-03"])
        self.assertEqual(index["labels"], ["2024-01-05", "2024-02-01", "2024-03-01", "2024-04-01", "2024-04-04",
                                           "2024-05-01", "2024-05-04", "2024-06-01", "2024-07-01", "2024-08-01", "2024-08-03"])
        one, two = index["repositories"]
        self.assertEqual([repo["file"] for repo in (one, two)], ["local-repo.html", "local-repo-2.html"])
        self.assertEqual(two["label"], "local-repo (2)")
        self.assertEqual(one["activity"]["2024-04-01"]["commits"], 0)
        self.assertEqual(two["snapshots"]["2024-05-01"]["types"]["Go"]["lines"], 1)
        self.assertEqual(two["source_lines"], 3)
        self.assertNotIn("2024-06-01", one["snapshots"])
        self.assertNotIn("2024-03-01", two["snapshots"])
        self.assertIn("Ruby", index["types"])
        self.assertIn("Go", index["types"])
        self.assertEqual(index["authors"][0], {"name": "A. Example", "counts": [3, 1], "total": 4, "repositories": 2})
        landing = load("index.html")
        self.assertTrue(landing["overview"])
        self.assertEqual((landing["unique_authors"], landing["shared_authors"]), (3, 1))
        self.assertNotIn("snapshots", landing["repositories"][0])
        for filename in ("index.html", "comparison.html", one["file"], two["file"]):
            self.assertNotIn("@example.test", (output / filename).read_text(encoding="utf-8").lower())
        for repo in (one, two):
            detail = load(repo["file"])
            self.assertEqual(detail["comparison"], "comparison.html")
            self.assertEqual(detail["overview_link"], "index.html")
            self.assertEqual(detail["mode"], index["mode"])
            self.assertEqual(detail["head"], repo["head"])
        refused = subprocess.run(argv, capture_output=True, text=True)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("Output already exists", refused.stderr)
        self.assertEqual(load("comparison.html"), index)
        command(*argv, "--force", "-g", "quarterly")
        self.assertEqual(load("comparison.html")["labels"], ["2024-01-05", "2024-04-01", "2024-04-04", "2024-05-04", "2024-07-01", "2024-08-03"])
        self.assertEqual(load(one["file"])["mode"], "quarterly")

    def test_batch_failure_does_not_write_reports(self):
        self.history()
        output = self.root / "reports"
        argv = [sys.executable, str(Path(rr.__file__).resolve()), str(self.repo),
                str(self.root / "missing"), "--output-dir", str(output)]
        failed = subprocess.run(argv, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Could not prepare repository 2", failed.stderr)
        self.assertFalse(output.exists())

    def test_batch_filenames_reserve_index_and_are_case_insensitive(self):
        self.assertEqual(list(rr.batch_filenames(["Comparison", "Index", "FOO", "foo", "../#"])),
                         ["comparison-2.html", "index-2.html", "foo.html", "foo-2.html", "repository.html"])

    def test_author_comparison_keeps_name_only_and_different_emails_separate(self):
        first = {("email", "a@example.test"): rr.AuthorTally("Alex", 1, 3), ("name", "pat"): rr.AuthorTally("Pat", 1, 1)}
        second = {("email", "b@example.test"): rr.AuthorTally("Alex", 2, 2), ("name", "pat"): rr.AuthorTally("Pat", 2, 1)}
        result = rr.author_comparison([first, second])
        self.assertEqual({row["name"] for row in result}, {"Alex (1)", "Alex (2)", "Pat (1)", "Pat (2)"})
        self.assertTrue(all(row["repositories"] == 1 for row in result))
        self.assertNotIn("@", json.dumps(result))

    def test_pr_comparison_keeps_unavailable_distinct_from_zero(self):
        self.history()
        report = self.report()
        first, last = date.fromisoformat(report["first"]), date.fromisoformat(report["last"])
        point = {"label": "2023-12", "start": "2023-12-28", "end": "2023-12-30", "partial": True, "opened": 1, "merged": 0}
        pr = {"total": 1, "merged": 0, "open": 1, "points": [point]}
        reports = [{**report, "pull_requests": value} for value in (pr, None, {"total": 0, "merged": 0, "open": 0, "points": []})]
        index = rr.comparison_data(reports, ["one.html", "two.html", "three.html"], first, last, "monthly", [{}, {}, {}])
        one, two, three = index["repositories"]
        self.assertEqual(index["pr_labels"], ["2023-12-28"])
        self.assertEqual(index["pr_end"], "2023-12-30")
        self.assertEqual(one["pr_points"]["2023-12-28"], point)
        self.assertIsNone(two["prs"])
        self.assertEqual(three["prs"]["total"], 0)

    def test_embedded_data_escapes_repository_text(self):
        label = "</script><img src=x onerror=alert(1)> & text"
        page = rr.render({"name": label})
        self.assertNotIn(label, page)
        payload = re.search(r'<script type="application/json" id="report-data">(.*?)</script>', page).group(1)
        self.assertEqual(json.loads(payload)["name"], label)


if __name__ == "__main__":
    unittest.main()
