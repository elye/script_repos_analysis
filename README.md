# Git repository report

Turn a Git repository into a standalone HTML report. You need Python 3.9+ and Git. The generated report opens locally in a browser with JavaScript enabled; it needs no web server, JavaScript libraries or internet connection.

## Run

From this directory:

```sh
python3 repo_report.py /path/to/your/repo -o report.html
python3 repo_report.py /path/to/your/repo --ref main --granularity quarterly -o quarterly.html
python3 repo_report.py https://github.com/OWNER/REPO.git -o remote.html
```

Open the output in a browser (on macOS, `open report.html`). `--ref` accepts a branch, tag or commit and defaults to `HEAD`. Output defaults to `repo-report.html`; pass `--force` to replace it. Keep `repo_report.py` and `report_template.html` together if you move the script.

Local repositories are read in place. HTTPS and SSH URLs are cloned into a temporary bare repository, with no working-tree checkout. Git needs existing non-interactive credentials for private URLs; you can also clone separately and pass the local directory. Shallow clones work, but the report flags the incomplete history.

### Compare multiple repositories

Pass two or more local paths or Git URLs in one command:

```sh
python3 repo_report.py /path/to/ios /path/to/android https://github.com/OWNER/web.git --output-dir reports/mobile-web
open reports/mobile-web/index.html
```

The output folder (default `reports/`) contains an `index.html` overview, a `comparison.html` dashboard, and one HTML report per repository. The overview links to all reports. Keep the files together for the links to work offline. Repositories with the same name get distinct report filenames.

- **Repository trends:** Compare historical size, activity, active contributors, or an individual file type on the same calendar.
- **Authors:** Search or sort the author matrix to see how many commits each author made in each repository. Match identities by email after Git applies `.mailmap`; do not display the emails. Authors with distinct email addresses may appear separately. Name-only identities are not matched across repositories.
- **Pull requests:** If fetched, compare total, merged, open and closed-unmerged PRs, plus the share of closed PRs that were merged. Chart opened and merged PRs by period. Missing PR data is not counted as zero.

All reports in a batch use the same period size. With `auto`, the script uses the time from the earliest commit in the batch to the latest. Dates outside a repo’s available history appear as gaps, not zeros. `--ref` applies to every input; omit it to use each repository’s own `HEAD`. With `--github-prs`, the script uses each repository’s `origin` on the selected `--github-host`; unavailable PR totals are shown as missing, not zero. Use `--force` to replace existing output files.

### Reporting periods

| Time from earliest to latest reachable commit | Default |
| --- | --- |
| Up to 3 calendar months | Weekly |
| Over 3 and up to 9 calendar months | Monthly |
| Over 9 and up to 18 calendar months | Quarterly |
| Over 18 calendar months | Yearly |

Use `-g weekly`, `-g monthly`, `-g quarterly` or `-g yearly` to override. All Git dates are UTC committer dates. Size checkpoints fall on the first and last reachable commit dates, plus the calendar starts between them: Monday, the first of the month, January 1 / April 1 / July 1 / October 1, or January 1. The x-axis is proportional to elapsed time. Each repository line starts and stops at its own available data on the shared comparison axis. Commit and PR activity counts still use calendar periods; the first and last periods can be partial.

### Pull requests (optional)

```sh
python3 repo_report.py /path/to/your/repo --github-prs -o report-with-prs.html
python3 repo_report.py /path/to/your/repo --github-prs --github-repo OWNER/REPO -o report-with-prs.html
python3 repo_report.py /path/to/your/repo --github-prs --github-host git.example.com -o report-with-prs.html
```

Requires the GitHub CLI (`gh`) with existing access on GitHub.com or the GitHub Enterprise host you specify. The script uses `origin` if it matches the selected host, unless you pass `--github-repo`. It includes opened and merged PR trends and the ten most recently opened PRs visible to those credentials. These are repository-wide, not filtered to `--ref`. If the fetch fails, the Git report still generates with a warning. Without `--github-prs` the script does not call GitHub for PR data; Git history alone cannot reliably identify PRs.

## What the report counts

- **Repository size:** tracked regular files and physical lines on the selected ref’s first-parent history. Intermediate checkpoints use the latest state before 00:00 UTC on the boundary date. The first point includes the first day; the final point is the selected commit. Files from a feature branch appear once merged. Checkpoints without a new snapshot carry the previous one forward; dates before a first-parent snapshot are blank.
- **File types:** common extensions and special filenames map to a language or file type. Other files are grouped by their extension, or by having no extension. By default, the chart shows every type that made the top five in at least one sampled period, using the chosen metric. It plots their full history, including zero after a type disappears. The table shows how many snapshots each type ranked in. Toggle series to focus on fewer types, or switch to latest size, peak size, or the largest absolute declines. You can also pick any type and overlay another, or view each as a percentage of its own peak. A type added and removed between sampled snapshots may not appear.
- **Lines:** line counts include comments, blanks and a final line without a trailing newline. “Source lines” count recognized source types only; “All text lines” also include text such as Markdown, JSON and YAML. Git-tracked generated, vendored and lock files are included. Files with a PDF header or a NUL in their first 8 KiB are treated as binary. This includes many UTF-16 files. Binary files and blobs over `--max-blob-mib` (default 5 MiB) count as files but not as lines. Symlinks and submodules are counted separately and not followed.
- **Activity:** all commits reachable from the selected ref, including commits on merged branches. Merge commits are a subset of those commits, not a PR count. Git applies its normal `.mailmap` rules to author names and emails; the report groups authors by normalized email and displays names and counts, not emails.
- **Project types:** inferred from tracked manifests, framework declarations and build files at the tip. Android, iOS, macOS, Web, Backend, Flutter and React Native can overlap. A repository with no recognized markers is not assigned a type.

The report can contain private repository metadata, such as contributor names, paths used as project evidence, and optional PR titles. Share it only where that metadata is appropriate. Large histories can take time; the script reuses measurements for unchanged blobs and trees. Prefer coarser periods for an initial run on a large repository.

## Verify

```sh
python3 -m unittest -v
```

The tests build temporary Git repositories and do not need network access. `example-report.html` is generated from a synthetic repository with a feature merge, an inactive period, and a removed language.
