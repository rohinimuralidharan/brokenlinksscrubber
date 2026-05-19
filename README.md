# adoc-link-sentinel

> **Scan any AsciiDoc documentation repo for broken links — in one command.**

`adoc-link-sentinel` is a Python tool that reads every `.adoc` file in a Git
repository, extracts every type of link it can find, tests whether each one
resolves, and writes a colour-coded **HTML report** and a **CSV file** —
both using Python's standard library only. No corporate-approval headaches,
no pip installs required to run the reports.

---

## Contents

- [What it checks](#what-it-checks)
- [Quick start](#quick-start)
- [Installation](#installation)
- [Usage](#usage)
- [Reading the reports](#reading-the-reports)
- [Configuration file](#configuration-file)
- [Status meanings](#status-meanings)
- [Troubleshooting](#troubleshooting)
- [Repo layout](#repo-layout)

---

## What it checks

| Link type | AsciiDoc syntax | How it is tested |
|-----------|----------------|-----------------|
| **External URL** | `link:https://example.com[text]` or bare `https://...` | HTTP request (HEAD then GET); bot-blocked sites → UNVERIFIABLE |
| **Relative file** | `link:../other/page.adoc[text]` | File exists on disk relative to the source file |
| **Cross-reference** | `xref:file.adoc#section[text]` | Target file exists; anchor ID is defined inside it |
| **Anchor** | `[[my-id]]` / `[#my-id]` / `<<my-id>>` | Full anchor index built across all files first |
| **Include** | `include::path/to/file.adoc[]` | Included file exists on disk |
| **Image** | `image::path/to/img.png[]` | Image file found relative to source, or in common image dirs |
| **Email** | `mailto:user@example.com[]` or bare address | Email format validation |

Comment lines (`//`) are always skipped.

---

## Quick start

```bash
# 1. Install optional dependency (only needed for config file support)
pip install pyyaml       # skip this if you don't use a config file

# 2a. Scan a remote GitHub repo (clones automatically, no checkout needed)
python check_links.py --repo https://github.com/your-org/your-docs-repo

# 2b. Scan a local repo
python check_links.py --root /path/to/your/repo

# 3. Open the report — no extra software needed
open link-check-report.html        # macOS
start link-check-report.html       # Windows
xdg-open link-check-report.html    # Linux
```

Two output files are always created together:

| File | Format | Open with |
|------|--------|-----------|
| `link-check-report.html` | Interactive HTML — filterable, sortable | Any browser |
| `link-check-report.csv` | Raw data, one row per link | Excel, Google Sheets, Numbers, any text editor |

---

## Installation

### Requirements

| Requirement | Version | Notes |
|-------------|---------|-------|
| Python | 3.10+ | Check with `python3 --version` |
| git | Any recent | Required only for `--repo` (remote clone) |
| pyyaml | 6.0+ | **Optional** — only needed if using a config file |

No other libraries are required. The HTML and CSV reports are written using
Python's built-in modules only.

### Install steps

```bash
# Clone this tool
git clone https://github.com/your-org/adoc-link-sentinel.git
cd adoc-link-sentinel

# Optional: install pyyaml only if you want to use a config file
pip install pyyaml
```

> **Tip: virtual environment**
> ```bash
> python3 -m venv .venv
> source .venv/bin/activate      # macOS / Linux
> .venv\Scripts\activate         # Windows
> pip install pyyaml
> ```

---

## Usage

### Scan a remote GitHub or GitLab repo

The tool clones the repo into a temporary directory, scans it, writes the
reports to your current directory, then deletes the clone automatically.

```bash
python check_links.py --repo https://github.com/org/my-docs
```

With a subdirectory (if docs live in a subfolder):

```bash
python check_links.py --repo https://github.com/org/my-docs --subdir docs/
```

Private repo — use a Personal Access Token:

```bash
python check_links.py --repo https://<YOUR_TOKEN>@github.com/org/private-repo
```

### Scan a local repo

```bash
python check_links.py --root /path/to/my-repo
python check_links.py --root .                   # current directory
python check_links.py --root ./docs              # subdirectory only
```

### All options

| Flag | Default | Description |
|------|---------|-------------|
| `--repo URL` | — | GitHub/GitLab HTTPS URL to clone and scan |
| `--root PATH` | `.` | Local repo path to scan |
| `--subdir PATH` | — | Subdirectory within the repo to scan |
| `--output-html FILE` | `link-check-report.html` | HTML report output path |
| `--output-csv FILE` | `link-check-report.csv` | CSV report output path |
| `--config FILE` | — | Path to YAML config file (requires pyyaml) |
| `--workers N` | `10` | Parallel threads for external URL checks |
| `--timeout N` | `10` | HTTP timeout in seconds per URL |
| `--no-external` | off | Skip all external URL checks (much faster) |
| `--no-anchors` | off | Skip anchor checks |
| `--no-includes` | off | Skip include directive checks |

### Examples

```bash
# Fast scan — skip slow external URL checks
python check_links.py --root . --no-external

# Save reports to a specific folder
python check_links.py --root . \
  --output-html ~/Desktop/my-report.html \
  --output-csv  ~/Desktop/my-report.csv

# More parallel workers for large repos with many external links
python check_links.py --repo https://github.com/org/repo --workers 25

# Scan only the 'content/' subdirectory of a remote repo
python check_links.py --repo https://github.com/org/repo --subdir content/

# Use a config file
python check_links.py --root . --config config.example.yml
```

---

## Reading the reports

### HTML report (`link-check-report.html`)

Open in any browser — Chrome, Firefox, Edge, Safari.

- **Summary cards** at the top show totals at a glance
- **Breakdown table** shows counts by link type
- **Top files** shows which files have the most broken links
- **All Links table** is filterable by status and link type, searchable
  by file name, URL, or reason, and sortable by any column
- Rows are colour-coded: red = BROKEN, amber = WARNING/UNVERIFIABLE

Start by setting the **Status filter to "Broken"** to see only what needs fixing.

### CSV report (`link-check-report.csv`)

One row per link. Open directly in Excel, Google Sheets, or Numbers — no
conversion needed. Columns:

| Column | Description |
|--------|-------------|
| Source File | Relative path of the `.adoc` file containing the link |
| Line | Line number in that file |
| Link Type | Category (External URL, Relative File, Xref, etc.) |
| Raw Link | Exactly as written in the source |
| Resolved Path | What was actually tested (full path or full URL) |
| Status | OK / BROKEN / UNVERIFIABLE / WARNING / SKIPPED |
| HTTP Code | Status code for external links (blank for local checks) |
| Reason | Plain-English explanation |

Once open in a spreadsheet, filter the **Status column to "BROKEN"** for a
clean triage list.

---

## Status meanings

| Status | Meaning | Action |
|--------|---------|--------|
| **OK** | Link resolves correctly | None |
| **BROKEN** | File not found, HTTP 4xx/5xx, anchor undefined | Fix the link |
| **WARNING** | Partial match — e.g. anchor exists but in a different file | Review and fix |
| **UNVERIFIABLE** | Server blocks automated requests (403/429/503), localhost URLs, or AsciiDoc `{attributes}` in paths | Verify manually in a browser |
| **SKIPPED** | Type was disabled via CLI flag or config | Intentional |

---

## Configuration file

For repeated use or to exclude known patterns, copy `config.example.yml`:

```bash
cp config.example.yml my-config.yml
python check_links.py --root . --config my-config.yml
```

Key settings:

```yaml
workers: 20              # more threads = faster external checks
timeout: 15              # increase for slow external sites

# Skip links matching these regex patterns (silently excluded from results)
skip_patterns:
  - "^http://localhost"
  - "internal\\.company\\.com"

# Mark these as UNVERIFIABLE instead of testing them
unverifiable_patterns:
  - "staging\\.mycompany\\.com"
```

See `config.example.yml` for all options with full documentation.

---

## Troubleshooting

**"No AsciiDoc files found"**
The tool scans for `.adoc`, `.asciidoc`, and `.asc` files. Check that `--root`
points to the right directory, or use `--subdir` to target a subfolder.

**"git clone failed"**
Check the URL is correct and the repo is public, or supply a Personal Access
Token for private repos. Confirm git is installed: `git --version`.

**All external URLs show as UNVERIFIABLE**
The machine has no internet access. Use `--no-external` for a local-only pass
and check external URLs separately from a machine with internet.

**Links with `{attribute}` in the path are UNVERIFIABLE**
AsciiDoc attribute references like `{docdir}` cannot be resolved without
running Asciidoctor. This is a known limitation — see `HOW_IT_WORKS.md`.

**False positives — OK links flagged as broken**
Add the pattern to `skip_patterns` in the config file.

---

## Repo layout

```
adoc-link-sentinel/
│
├── check_links.py          ← the tool (only file you need to run)
├── config.example.yml      ← copy and edit for custom settings
├── requirements.txt        ← pyyaml only (optional)
│
├── README.md               ← you are here
├── HOW_IT_WORKS.md         ← conceptual overview of the tool's logic
│
└── tests/
    ├── README.md                    ← how to run the test
    └── sample-repo/                 ← ready-to-run test repo
        ├── docs/
        │   ├── index.adoc           (contains intentional broken links)
        │   ├── images/logo.png
        │   └── guides/
        │       └── install.adoc
        └── shared/
            └── warnings.adoc
```

### Running the included test

```bash
python check_links.py \
  --root tests/sample-repo \
  --output-html tests/sample-report.html \
  --output-csv  tests/sample-report.csv
```

You should see **11 broken links** and **1 warning** detected. Open
`tests/sample-report.html` in a browser to see the full formatted report.

---

## Exit codes

| Code | Meaning |
|------|---------|
| `0` | No broken links found |
| `1` | One or more broken links found |

Useful in shell scripts:
```bash
python check_links.py --root . && echo "All links OK" || echo "Broken links found"
```
