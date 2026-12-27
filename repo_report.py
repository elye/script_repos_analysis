#!/usr/bin/env python3
"""Summarize committed Git history in a standalone HTML report."""

import argparse
import bisect
import calendar
from collections import Counter, defaultdict
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile


SOURCE_EXTENSIONS = {
    "Assembly": "asm s", "C": "c h", "C#": "cs", "C++": "cc cpp cxx hh hpp hxx",
    "Clojure": "clj cljs cljc", "CSS": "css scss sass less", "Dart": "dart",
    "Elixir": "ex exs", "Erlang": "erl hrl", "F#": "fs fsx", "Go": "go",
    "GraphQL": "graphql graphqls gql", "Groovy": "groovy gradle", "Haskell": "hs", "HTML": "html htm", "Java": "java",
    "JavaScript": "js jsx mjs cjs", "Kotlin": "kt kts", "Lua": "lua",
    "Objective-C": "m mm", "OCaml": "ml mli", "Perl": "pl pm", "PHP": "php",
    "PowerShell": "ps1 psm1", "Protocol Buffers": "proto", "Python": "py pyi pyw",
    "R": "r", "Ruby": "rb rake", "Rust": "rs", "Scala": "scala sbt",
    "Shell": "sh bash zsh fish", "SQL": "sql", "Swift": "swift",
    "TypeScript": "ts tsx mts cts", "Vue": "vue", "Svelte": "svelte",
}
OTHER_EXTENSIONS = {
    "Build/Container": "cmake make mk", "CSV/TSV": "csv tsv", "INI": "ini cfg",
    "JSON": "json jsonc", "Markdown": "md markdown mdx", "Notebook": "ipynb",
    "Plain Text": "txt log", "Property List": "plist entitlements", "TOML": "toml",
    "XML": "xml xsd xsl xslt csproj props targets svg", "YAML": "yaml yml",
}
EXTENSION_TYPES = {ext: kind for kind, exts in {**SOURCE_EXTENSIONS, **OTHER_EXTENSIONS}.items()
                   for ext in exts.split()}
FILENAME_TYPES = {
    "dockerfile": "Build/Container", "containerfile": "Build/Container",
    "makefile": "Build/Container", "cmakelists.txt": "Build/Container",
    "gemfile": "Ruby", "rakefile": "Ruby", "fastfile": "Ruby", "podfile": "Ruby",
    "readme": "Plain Text", "license": "Plain Text", "copying": "Plain Text",
}
GRANULARITIES = ("weekly", "monthly", "quarterly", "yearly")
TEMPLATE = Path(__file__).with_name("report_template.html")
REMOTE = re.compile(r"^(?:https://[^/]+/.+|ssh://[^/]+/.+|[\w.-]+@[\w.-]+:.+)$", re.DOTALL)
GITHUB_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+",
                         re.ASCII | re.IGNORECASE)
GITHUB_REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", re.ASCII)


class ReportError(Exception):
    pass


def decoded(data):
    return data.decode("utf-8", errors="replace")


def run(command, *, cwd=None, env=None):
    try:
        result = subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except FileNotFoundError as exc:
        raise ReportError(f"Executable not found: {command[0]}") from exc
    if result.returncode:
        raise ReportError(decoded(result.stderr).strip() or f"{command[0]} exited with {result.returncode}")
    return result.stdout


class Git:
    def __init__(self, path):
        self.path = path
        self.env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
        self.command = ["git", "-c", "core.fsmonitor=false", "--no-replace-objects"]

    def call(self, *args):
        return run([*self.command, *args], cwd=self.path, env=self.env)


@contextmanager
def open_repo(source):
    path = Path(source).expanduser()
    if path.is_dir():
        root = path.resolve()
        git = Git(root)
        if git.call("rev-parse", "--is-bare-repository").strip() != b"true":
            root = Path(os.fsdecode(git.call("rev-parse", "--show-toplevel").rstrip(b"\n")))
        yield git, root.name or str(root)
    elif REMOTE.fullmatch(source):
        with tempfile.TemporaryDirectory(prefix="repo-report-") as temporary:
            path = Path(temporary) / "repo.git"
            git = Git(path)
            git.env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
            run([*git.command, "clone", "--bare", "--", source, str(path)], env=git.env)
            name = source.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
            yield git, name.removesuffix(".git")
    else:
        raise ReportError("Provide a local Git directory or an HTTPS/SSH Git repository URL.")


@dataclass(frozen=True)
class Commit:
    oid: bytes
    tree: bytes
    timestamp: int
    parents: tuple
    name: str
    email: str

    @property
    def day(self):
        return datetime.fromtimestamp(self.timestamp, timezone.utc).date()

    @property
    def author(self):
        email = self.email.strip().casefold()
        return ("email", email) if email else ("name", self.name.casefold())


def read_commits(git, head):
    fields = git.call("log", "-z", "--no-show-signature", "--no-notes", "--no-decorate", "--no-color",
                      "--encoding=UTF-8", "--format=%H%x00%T%x00%ct%x00%P%x00%aN%x00%aE", head, "--").split(b"\0")
    if fields[-1] == b"":
        fields.pop()
    if len(fields) % 6:
        raise ReportError("Git returned an unexpected commit log format.")
    return [Commit(oid, tree, int(timestamp), tuple(parents.split()), decoded(name), decoded(email))
            for oid, tree, timestamp, parents, name, email in zip(*(iter(fields),) * 6)]


def first_parent_history(commits, head):
    by_id = {commit.oid: commit for commit in commits}
    chain = []
    current = by_id.get(head.encode("ascii"))
    while current:
        chain.append(current)
        current = by_id.get(current.parents[0]) if current.parents else None
    return list(reversed(chain))


def add_months(day, months):
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def choose_granularity(start, end):
    for threshold, mode in zip((3, 9, 18), GRANULARITIES):
        if end <= add_months(start, threshold):
            return mode
    return "yearly"


def bucket_start(day, mode):
    if mode == "weekly":
        return day - timedelta(days=day.weekday())
    if mode == "monthly":
        return day.replace(day=1)
    if mode == "quarterly":
        return date(day.year, ((day.month - 1) // 3) * 3 + 1, 1)
    return date(day.year, 1, 1)


def next_bucket(start, mode):
    if mode == "weekly":
        return start + timedelta(days=7)
    return add_months(start, {"monthly": 1, "quarterly": 3, "yearly": 12}[mode])


def buckets(first, last, mode):
    start = bucket_start(first, mode)
    while start <= last:
        until = next_bucket(start, mode)
        label = start.isoformat() if mode == "weekly" else {
            "monthly": start.strftime("%Y-%m"), "quarterly": f"{start.year} Q{(start.month - 1) // 3 + 1}",
            "yearly": str(start.year),
        }[mode]
        yield start, until, label
        start = until


def checkpoint_dates(first, last, mode):
    yield first
    for start, _, _ in buckets(first, last, mode):
        if first < start < last:
            yield start
    if first != last:
        yield last


def activity_periods(first, last, mode):
    for start, until, label in buckets(first, last, mode):
        end = until - timedelta(days=1)
        point = {"label": label, "start": max(first, start).isoformat(), "end": min(last, end).isoformat(),
                 "partial": first > start or last < end}
        yield start, point


@dataclass(frozen=True)
class BlobStats:
    lines: int = 0
    binary: bool = False
    oversized: bool = False


class BlobReader:
    """Use one persistent Git process and cache metrics by object ID."""

    def __init__(self, git, max_bytes):
        self.git = git
        self.max_bytes = max_bytes
        self.stats = {}
        self.metadata = {}

    def __enter__(self):
        self.process = subprocess.Popen([*self.git.command, "cat-file", "--batch"], cwd=self.git.path,
                                        env=self.git.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        return self

    def __exit__(self, exc_type, *_):
        if self.process.poll() is None and exc_type:
            self.process.terminate()
        self.process.stdin.close()
        self.process.stdout.close()
        if self.process.wait() and exc_type is None:
            raise ReportError("Git could not finish reading the repository's blobs.")

    def measure(self, oid):
        if oid not in self.stats:
            self.stats[oid] = self.read_blob(oid)
        return self.stats[oid]

    def small_text(self, oid):
        if oid not in self.metadata:
            self.metadata[oid] = self.read_blob(oid, metadata=True)
        return self.metadata[oid]

    def read_blob(self, oid, *, metadata=False):
        self.process.stdin.write(oid + b"\n")
        self.process.stdin.flush()
        out = self.process.stdout
        header = out.readline().split()
        if len(header) != 3 or header[1] != b"blob":
            raise ReportError(f"Git could not read blob {decoded(oid)}.")
        size = int(header[2])
        oversized = size > self.max_bytes
        collect = metadata and size <= 256 * 1024
        count = not oversized and not metadata
        sample = bytearray() if collect else None
        remaining, lines, binary, last = size, 0, False, None
        while remaining:
            chunk = out.read(min(remaining, 64 * 1024))
            if not chunk:
                raise ReportError(f"Git returned a truncated blob {decoded(oid)}.")
            if remaining == size:
                binary = b"\0" in chunk[:8192] or chunk.startswith(b"%PDF-")
            if count and not binary:
                lines += chunk.count(b"\n")
                last = chunk[-1]
            if sample is not None and not binary:
                sample.extend(chunk)
            remaining -= len(chunk)
        if out.read(1) != b"\n":
            raise ReportError("Git returned an unexpected blob delimiter.")
        if metadata:
            return decoded(sample) if sample is not None and not binary else ""
        return BlobStats(lines + int(last is not None and last != 10), binary, oversized and not binary)


def file_type(path):
    name = path.name.lower()
    if name.startswith(("dockerfile.", "containerfile.")):
        return "Build/Container"
    suffix = path.suffix.lower()
    return FILENAME_TYPES.get(name) or EXTENSION_TYPES.get(suffix[1:]) or suffix or "Other (no extension)"


def tree_entries(git, tree):
    for record in git.call("ls-tree", "-r", "-z", "--full-tree", decoded(tree)).split(b"\0"):
        if record:
            info, raw_path = record.split(b"\t", 1)
            mode, _, oid = info.split()
            yield mode, oid, PurePosixPath(decoded(raw_path))


def measure_tree(entries, blobs):
    totals = dict(files=0, lines=0, source_lines=0, binary=0, oversized=0, symlinks=0, submodules=0)
    types = defaultdict(lambda: {"files": 0, "lines": 0})
    for mode, oid, path in entries:
        if mode == b"120000":
            totals["symlinks"] += 1
            continue
        if mode == b"160000":
            totals["submodules"] += 1
            continue
        if mode not in (b"100644", b"100755"):
            continue
        kind = file_type(path)
        stats = blobs.measure(oid)
        types[kind]["files"] += 1
        types[kind]["lines"] += stats.lines
        totals["files"] += 1
        totals["lines"] += stats.lines
        if kind in SOURCE_EXTENSIONS:
            totals["source_lines"] += stats.lines
        totals["binary"] += stats.binary
        totals["oversized"] += stats.oversized
    return {**totals, "types": dict(types)}


def detect_projects(entries, blobs):
    found = defaultdict(list)
    possible_apple = []

    def add(kind, path, detail=None):
        evidence = str(path) + (f" ({detail})" if detail else "")
        if evidence not in found[kind] and len(found[kind]) < 4:
            found[kind].append(evidence)

    for mode, oid, path in entries:
        if mode not in (b"100644", b"100755"):
            continue
        name = path.name.lower()
        parts = {piece.lower() for piece in path.parts[:-1]}
        if parts & {"node_modules", "vendor", "third_party", "third-party", "pods"}:
            continue
        if name == "androidmanifest.xml":
            add("Android", path)
        elif name == "project.pbxproj" and path.parent.suffix.lower() == ".xcodeproj":
            text = blobs.small_text(oid)
            ios = "ios" in parts or re.search(r"\biphone(?:os|simulator)\b|\bIPHONEOS_DEPLOYMENT_TARGET\b", text)
            mac = re.search(r"\bmacosx\b|\bMACOSX_DEPLOYMENT_TARGET\b", text)
            if ios:
                add("iOS", path)
            if mac:
                add("macOS", path)
            if not (ios or mac):
                possible_apple.append(path)
        elif name == "podfile" and ("ios" in parts or re.search(r"platform\s+:ios\b", blobs.small_text(oid))):
            add("iOS", path)
        elif name in ("build.gradle", "build.gradle.kts"):
            if re.search(r"\bcom\.android\.(?:application|library|test|dynamic-feature)\b", blobs.small_text(oid)):
                add("Android", path, "Android Gradle plugin")
        elif name == "package.json":
            try:
                payload = json.loads(blobs.small_text(oid))
            except (ValueError, RecursionError):
                continue
            if not isinstance(payload, dict):
                continue
            deps = set()
            for key in ("dependencies", "devDependencies", "peerDependencies"):
                section = payload.get(key)
                if isinstance(section, dict):
                    deps.update(section)
            mobile = deps & {"react-native", "expo"}
            web = deps & {"react-dom", "react-native-web", "next", "vue", "nuxt", "@angular/core", "svelte", "vite", "astro"}
            backend = deps & {"express", "fastify", "koa", "@nestjs/core", "@hapi/hapi"}
            for kind, matches in (("React Native", mobile), ("Web", web), ("Backend", backend)):
                if matches:
                    add(kind, path, ", ".join(sorted(matches)))
        elif name == "pubspec.yaml" and re.search(r"(?m)^\s+flutter:\s*(?:#.*)?$", blobs.small_text(oid)):
            add("Flutter", path)
        elif name == "index.html" or name.startswith(("vite.config.", "next.config.", "svelte.config.", "astro.config.")):
            add("Web", path)
        elif name.endswith(".csproj") and "Microsoft.NET.Sdk.Web" in blobs.small_text(oid):
            add("Backend", path, "ASP.NET Core")
        elif name in ("pyproject.toml", "pipfile", "gemfile", "go.mod", "pom.xml", "cargo.toml") or (
            name.startswith("requirements") and name.endswith(".txt")
        ):
            match = re.search(r"(?i)\b(fastapi|django|flask|starlette|spring-boot-starter-web(?:flux)?|rails|"
                              r"gin-gonic/gin|labstack/echo|gofiber/fiber|actix-web|axum)\b", blobs.small_text(oid))
            if match:
                add("Backend", path, match.group(0))
    for path in possible_apple:
        add("Apple / Xcode (platform unclear)", path)
    return [{"kind": kind, "evidence": evidence} for kind, evidence in sorted(found.items())]


@dataclass(frozen=True)
class History:
    head: str
    days: list
    first: date
    last: date


def read_history(git, ref):
    try:
        head = decoded(git.call("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")).strip()
    except ReportError as exc:
        raise ReportError(f"Cannot resolve {ref!r} to a commit. Is the ref valid and the repository non-empty? {exc}") from exc
    commits = read_commits(git, head)
    if not commits:
        raise ReportError("No reachable commits found.")
    days = [(commit.day, commit) for commit in commits]
    return History(head, days, min(day for day, _ in days), max(day for day, _ in days))


def analyze(git, name, ref, granularity, max_bytes):
    history = read_history(git, ref)
    mode = granularity if granularity != "auto" else choose_granularity(history.first, history.last)
    return analyze_history(git, name, ref, history, mode, max_bytes)


@dataclass
class AuthorTally:
    name: str
    last: int
    commits: int = 0


def author_rollup(history):
    authors = {}
    for _, commit in history.days:
        key = commit.author
        if key not in authors:
            authors[key] = AuthorTally(commit.name or "(unknown)", commit.timestamp)
        entry = authors[key]
        if commit.name and (entry.name == "(unknown)" or
                            (commit.timestamp, commit.name) > (entry.last, entry.name)):
            entry.name, entry.last = commit.name, commit.timestamp
        entry.commits += 1
    return authors


def analyze_history(git, name, ref, history, mode, max_bytes, *, identities=None):
    head, days, first, last = history.head, history.days, history.first, history.last
    mainline = first_parent_history((commit for _, commit in days), head)
    activity = defaultdict(lambda: {"commits": 0, "merges": 0, "authors": set()})
    for day, commit in days:
        bucket = activity[bucket_start(day, mode)]
        bucket["commits"] += 1
        bucket["merges"] += len(commit.parents) > 1
        bucket["authors"].add(commit.author)

    # A skewed commit clock must not move snapshots backward along the first-parent chain.
    ordered = sorted((commit.day, index) for index, commit in enumerate(mainline))
    prior_dates = [day for day, _ in ordered]
    highest_indices = []
    highest = -1
    for _, index in ordered:
        highest = max(highest, index)
        highest_indices.append(highest)

    totals_by_tree = {}
    snapshots = []
    latest_tree = mainline[-1].tree
    latest_entries = list(tree_entries(git, latest_tree))
    all_types = set()
    with BlobReader(git, max_bytes) as blobs:
        for day in checkpoint_dates(first, last, mode):
            # Start and tip include the endpoint day. Interior dates are at UTC midnight.
            if day == last:
                position = len(prior_dates) - 1
            elif day == first:
                position = bisect.bisect_right(prior_dates, day) - 1
            else:
                position = bisect.bisect_left(prior_dates, day) - 1
            snapshot = {"label": day.isoformat(), "snapshot": None, "snapshot_date": None}
            if position >= 0:
                commit = mainline[highest_indices[position]]
                if commit.tree not in totals_by_tree:
                    entries = latest_entries if commit.tree == latest_tree else tree_entries(git, commit.tree)
                    totals_by_tree[commit.tree] = measure_tree(entries, blobs)
                snapshot.update(totals_by_tree[commit.tree], snapshot=decoded(commit.oid), snapshot_date=commit.day.isoformat())
                all_types.update(snapshot["types"])
            snapshots.append(snapshot)
        projects = detect_projects(latest_entries, blobs)

    periods = []
    for start, period in activity_periods(first, last, mode):
        bucket = activity[start]
        periods.append({**period, "commits": bucket["commits"], "merges": bucket["merges"],
                        "contributors": len(bucket["authors"])})
    latest = snapshots[-1]
    rollup = author_rollup(history)
    if identities is not None:
        identities.update(rollup)
    authors = [{"name": entry.name, "commits": entry.commits}
               for _, entry in sorted(rollup.items(), key=lambda item: (-item[1].commits, item[1].name.casefold(), item[0]))]
    return {
        "name": name, "ref": ref, "head": head, "first": first.isoformat(), "last": last.isoformat(),
        "mode": mode, "shallow": git.call("rev-parse", "--is-shallow-repository").strip() == b"true",
        "max_blob_mib": max_bytes // (1024 * 1024), "commits": len(days),
        "merges": sum(point["merges"] for point in periods), "contributors": len(authors),
        "authors": authors, "projects": projects, "snapshots": snapshots, "activity": periods,
        "types": sorted(all_types, key=lambda kind: (-latest["types"].get(kind, {}).get("lines", 0),
                                                     -latest["types"].get(kind, {}).get("files", 0), kind.casefold(), kind)),
    }


def github_repo_for(git, override, host="github.com"):
    if override:
        return override
    try:
        origin = decoded(git.call("config", "--get", "remote.origin.url")).strip()
    except ReportError:
        return None
    domain = re.escape(host)
    match = re.fullmatch(rf"(?:https://{domain}/|ssh://git@{domain}/|git@{domain}:)"
                         r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?", origin, re.ASCII | re.IGNORECASE)
    slug = "/".join(match.groups()) if match else None
    return slug if slug and GITHUB_REPO.fullmatch(slug) and slug.split("/")[1] not in (".", "..") else None


def pull_requests(git, override, mode, host="github.com"):
    repo = github_repo_for(git, override, host)
    if not repo:
        raise ReportError(f"No matching {host} origin found; check --github-host or pass --github-repo OWNER/REPO.")
    selector = '.[] | {number, title, state, created_at, merged_at}'
    output = run(["gh", "api", "--hostname", host, "--paginate", "--jq", selector,
                  f"repos/{repo}/pulls?state=all&per_page=100"],
                 env={**os.environ, "GH_PROMPT_DISABLED": "1"})
    rows = [json.loads(line) for line in output.splitlines() if line.strip()]

    def github_date(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).date()

    opened, merged = Counter(), Counter()
    dates = []
    for row in rows:
        day = github_date(row["created_at"])
        dates.append(day)
        opened[bucket_start(day, mode)] += 1
        if row["merged_at"]:
            day = github_date(row["merged_at"])
            dates.append(day)
            merged[bucket_start(day, mode)] += 1
    points = [{**period, "opened": opened[start], "merged": merged[start]}
              for start, period in activity_periods(min(dates), max(dates), mode)] if dates else []
    recent = [{"number": row["number"], "title": row["title"],
               "state": "merged" if row["merged_at"] else row["state"],
               "opened": github_date(row["created_at"]).isoformat()}
              for row in sorted(rows, key=lambda row: row["created_at"], reverse=True)[:10]]
    return {"repo": repo, "host": host, "total": len(rows), "merged": sum(merged.values()),
            "open": sum(row["state"] == "open" for row in rows), "points": points, "recent": recent}


def render(report):
    # Escape markup delimiters before embedding untrusted repository data in a script tag.
    payload = json.dumps(report, ensure_ascii=True, separators=(",", ":")).replace("<", "\\u003c").replace("&", "\\u0026")
    return TEMPLATE.read_text(encoding="utf-8").replace("__REPO_REPORT_DATA__", payload, 1)


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", nargs="+", help="one or more local Git directories or HTTPS/SSH Git repository URLs")
    parser.add_argument("--ref", default="HEAD", help="branch, tag or commit to analyze (default: HEAD)")
    parser.add_argument("-g", "--granularity", choices=("auto", *GRANULARITIES), default="auto",
                        help="calendar interval (default: auto)")
    parser.add_argument("-o", "--output", type=Path, help="single-repo HTML path (default: repo-report.html)")
    parser.add_argument("--output-dir", type=Path, help="multi-repo report directory (default: reports)")
    parser.add_argument("--max-blob-mib", type=int, default=5, help="skip line counting for blobs over this size (default: 5)")
    parser.add_argument("--github-prs", action="store_true", help="fetch repository-wide GitHub PRs using gh")
    parser.add_argument("--github-host", metavar="HOST", help="GitHub Enterprise hostname (default: github.com)")
    parser.add_argument("--github-repo", metavar="OWNER/REPO", help="override the GitHub repository for --github-prs")
    parser.add_argument("--force", action="store_true", help="allow replacing an existing report")
    args = parser.parse_intermixed_args(argv)
    if len(args.repo) > 1 and (args.output is not None or args.github_repo is not None):
        parser.error("--output and --github-repo only apply to one repository; use --output-dir for batch output")
    if len(args.repo) == 1 and args.output_dir is not None:
        parser.error("--output-dir requires multiple repositories; use --output for a single report")
    if args.max_blob_mib <= 0:
        parser.error("--max-blob-mib must be greater than zero")
    if args.github_host is not None and (not args.github_prs or not GITHUB_HOST.fullmatch(args.github_host)):
        parser.error("--github-host requires --github-prs and a DNS hostname without a scheme, port or path")
    args.github_host = (args.github_host or "github.com").lower()
    if args.github_repo and (not args.github_prs or not GITHUB_REPO.fullmatch(args.github_repo)
                            or args.github_repo.split("/")[-1] in (".", "..")):
        parser.error("--github-repo requires --github-prs and a GitHub OWNER/REPO")
    return args


def add_pull_requests(report, git, args):
    report["pull_requests"] = None
    report["pr_note"] = None
    if args.github_prs:
        try:
            report["pull_requests"] = pull_requests(git, args.github_repo, report["mode"], args.github_host)
        except (ReportError, ValueError, KeyError, TypeError) as exc:
            print(f"Warning: {report['name']}: GitHub PR data unavailable: {exc}", file=sys.stderr)
            report["pr_note"] = "GitHub PR data could not be fetched. See CLI output for details."


def check_output(output, force):
    if output.is_dir() and not output.is_symlink():
        raise ReportError(f"Output path is a directory: {output}")
    if not force and (output.exists() or output.is_symlink()):
        raise ReportError(f"Output already exists: {output}. Use --force or specify another path.")


def write_report(output, page, force):
    output.parent.mkdir(parents=True, exist_ok=True)
    if force:
        # Replace the directory entry, not the contents of a linked target.
        with tempfile.TemporaryDirectory(prefix=".repo-report-", dir=output.parent) as temp:
            draft = Path(temp) / "report.html"
            draft.write_text(page, encoding="utf-8")
            draft.replace(output)
    else:
        with output.open("x", encoding="utf-8") as file:
            file.write(page)


def batch_filenames(names):
    used = {"comparison", "index"}
    for name in names:
        slug = re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip(".-_")[:72] or "repository"
        key = slug
        suffix = 2
        while key in used:
            key = f"{slug}-{suffix}"
            suffix += 1
        used.add(key)
        yield f"{key}.html"


def author_comparison(identities):
    grouped = {}
    for column, authors in enumerate(identities):
        for (kind, key), author in authors.items():
            # Name-only identities cannot be matched reliably across repositories.
            identity = (kind, key, column if kind == "name" else -1)
            if identity not in grouped:
                grouped[identity] = {"name": author.name, "last": author.last, "counts": [0] * len(identities)}
            entry = grouped[identity]
            entry["counts"][column] = author.commits
            if author.name != "(unknown)" and (entry["name"] == "(unknown)" or author.last > entry["last"]):
                entry.update(name=author.name, last=author.last)
    rows = [{"name": entry["name"], "counts": entry["counts"], "total": sum(entry["counts"]),
             "repositories": sum(count > 0 for count in entry["counts"])} for entry in grouped.values()]
    rows.sort(key=lambda row: (-row["total"], row["name"].casefold(), row["counts"]))
    duplicates = Counter(row["name"].casefold() for row in rows)
    seen = Counter()
    for row in rows:
        name = row["name"].casefold()
        if duplicates[name] > 1:
            seen[name] += 1
            row["name"] += f" ({seen[name]})"
    return rows


def comparison_data(reports, filenames, first, last, mode, identities):
    labels = set()
    activity_labels = set()
    pr_labels = set()
    types = defaultdict(int)
    repositories = []
    seen_names = set()
    for report, filename in zip(reports, filenames):
        name = report["name"]
        label = name
        suffix = 2
        while label.casefold() in seen_names:
            label = f"{name} ({suffix})"
            suffix += 1
        seen_names.add(label.casefold())
        last_point = report["snapshots"][-1]
        for kind in report["types"]:
            types[kind] += last_point["types"].get(kind, {}).get("lines", 0)
        pr = report["pull_requests"]
        pr_points = {p["start"]: p for p in pr["points"]} if pr else {}
        snapshots = {p["label"]: {k: p[k] for k in ("files", "lines", "source_lines", "types") if k in p}
                     for p in report["snapshots"]}
        activity = {p["start"]: p for p in report["activity"]}
        labels.update(snapshots)
        activity_labels.update(activity)
        pr_labels.update(pr_points)
        repositories.append({
            "label": label, "file": filename,
            **{key: report[key] for key in ("head", "ref", "first", "last", "shallow", "commits", "contributors")},
            **{key: last_point[key] for key in ("files", "source_lines", "lines")},
            "projects": [project["kind"] for project in report["projects"]],
            "prs": None if pr is None else {key: pr[key] for key in ("total", "merged", "open")},
            "pr_points": pr_points,
            "snapshots": snapshots,
            "activity": activity,
        })
    pr_end = max((p["end"] for repo in repositories for p in repo["pr_points"].values()), default=None)
    return {"mode": mode, "labels": sorted(labels), "activity_labels": sorted(activity_labels),
            "bounds": [first.isoformat(), last.isoformat()], "repositories": repositories,
            "pr_labels": sorted(pr_labels), "pr_end": pr_end,
            "authors": author_comparison(identities),
            "types": sorted(types, key=lambda kind: (-types[kind], kind.casefold(), kind))}


def overview_data(comparison):
    repositories = [{key: value for key, value in repo.items() if key not in ("snapshots", "activity", "pr_points")}
                    for repo in comparison["repositories"]]
    return {"overview": True, "mode": comparison["mode"], "bounds": comparison["bounds"],
            "repositories": repositories, "unique_authors": len(comparison["authors"]),
            "shared_authors": sum(author["repositories"] > 1 for author in comparison["authors"])}


def write_batch_reports(folder, reports, filenames, comparison, force):
    paths = [folder / filename for filename in filenames]
    pages = [render({**report, "comparison": "comparison.html", "overview_link": "index.html"}) for report in reports]
    comparison_page = render(comparison)
    overview_page = render(overview_data(comparison))
    for path, page in zip(paths, pages):
        write_report(path, page, force)
        print(f"Report: {path.resolve()}")
    comparison_path = folder / "comparison.html"
    write_report(comparison_path, comparison_page, force)
    print(f"Comparison: {comparison_path.resolve()}")
    overview_path = folder / "index.html"
    write_report(overview_path, overview_page, force)
    print(f"Overview: {overview_path.resolve()}")


def run_batch(args):
    folder = (args.output_dir or Path("reports")).expanduser()
    for filename in ("index.html", "comparison.html"):
        check_output(folder / filename, args.force)
    max_bytes = args.max_blob_mib * 1024 * 1024
    reports, identities = [], []
    with ExitStack() as stack:
        repositories = []
        for source in args.repo:
            try:
                git, name = stack.enter_context(open_repo(source))
                history = read_history(git, args.ref)
            except (ReportError, OSError, ValueError) as exc:
                raise ReportError(f"Could not prepare repository {len(repositories) + 1}: {exc}") from exc
            repositories.append((git, name, history))
        first = min(history.first for _, _, history in repositories)
        last = max(history.last for _, _, history in repositories)
        mode = choose_granularity(first, last) if args.granularity == "auto" else args.granularity
        filenames = list(batch_filenames(name for _, name, _ in repositories))
        paths = [folder / filename for filename in filenames]
        for path in paths:
            check_output(path, args.force)
        for git, name, history in repositories:
            print(f"Analyzing {name} ({mode})", file=sys.stderr)
            author_ids = {}
            try:
                report = analyze_history(git, name, args.ref, history, mode, max_bytes, identities=author_ids)
            except (ReportError, OSError, ValueError) as exc:
                raise ReportError(f"Could not analyze {name}: {exc}") from exc
            add_pull_requests(report, git, args)
            reports.append(report)
            identities.append(author_ids)
    comparison = comparison_data(reports, filenames, first, last, mode, identities)
    write_batch_reports(folder, reports, filenames, comparison, args.force)


def main(argv=None):
    args = arguments(argv)
    try:
        if len(args.repo) > 1:
            run_batch(args)
        else:
            output = (args.output or Path("repo-report.html")).expanduser()
            check_output(output, args.force)
            with open_repo(args.repo[0]) as (git, name):
                report = analyze(git, name, args.ref, args.granularity, args.max_blob_mib * 1024 * 1024)
                add_pull_requests(report, git, args)
            write_report(output, render(report), args.force)
            print(f"Report: {output.resolve()}")
        return 0
    except (ReportError, OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
