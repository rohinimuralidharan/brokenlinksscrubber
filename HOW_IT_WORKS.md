# How adoc-link-sentinel Works

This document explains the logic behind the tool — what it does at each step,
why it does it that way, and what you need to know to trust (or question) its results.

---

## The problem it solves

AsciiDoc documentation repos accumulate broken links over time. Files get renamed,
pages get deleted, anchors get reorganised, and external sites go offline. Because
AsciiDoc is a plain-text format processed at build time, there is no live browser
telling you a link is broken. The tool fills that gap by statically scanning every
`.adoc` file and testing each link as a standalone check.

---

## Step-by-step walkthrough

### Step 1 — Find AsciiDoc files

The tool walks the entire directory tree under `--root` (or the cloned repo) and
collects every file with a `.adoc`, `.asciidoc`, or `.asc` extension.

Files are sorted alphabetically so the output and Excel report are consistent
across runs.

> **Why not use Asciidoctor itself to parse the files?**
> Parsing with Asciidoctor requires installing Ruby and the gem, which adds
> friction. The tool deliberately uses regex-based extraction so it has no
> dependencies beyond Python and openpyxl. The tradeoff is that
> conditionally-included content (e.g. `ifdef::[]` blocks) is not evaluated —
> all includes inside such blocks are still checked.

---

### Step 2 — Build the anchor index

Before scanning any links, the tool reads every `.adoc` file once to collect
all anchor IDs defined anywhere in the repo.

Anchors are defined with:
- `[[my-anchor-id]]`
- `[#my-anchor-id]`

The result is a dictionary:

```
{
  "docs/install.adoc": {"install-start", "prerequisites", "next-steps"},
  "docs/index.adoc":   {"overview", "working-links"},
  "__all__":           {"install-start", "prerequisites", "next-steps", "overview", "working-links"}
}
```

The `__all__` set lets the tool answer two questions efficiently:
- Does this anchor exist anywhere? (for `<<anchor-ref>>` lookups)
- Does this anchor exist in this specific file? (for `xref:file.adoc#anchor` validation)

This step happens **before** link extraction so that all cross-file anchor
references can be validated accurately.

---

### Step 3 — Extract links from each file

The tool reads each `.adoc` file line by line. Comment lines (starting with `//`)
are skipped entirely.

For each non-comment line, a set of regular expressions is applied to detect
each link type:

| Link type | Pattern logic |
|-----------|--------------|
| External URL | `link:https://...[]` or bare `https://` not inside a macro |
| Relative file | `link:...[]` where the target does not start with `http` or `mailto:` |
| Anchor reference | `<<anchor-id>>` or `<<anchor-id,display text>>` |
| Anchor definition | `[[anchor-id]]` or `[#anchor-id]` |
| Cross-reference | `xref:path/to/file.adoc#section[]` |
| Include | `include::path/to/file.adoc[options]` |
| Image (block) | `image::path/to/image.png[]` |
| Image (inline) | `image:path/to/image.png[]` (single colon, not preceded by another colon) |
| Email | `mailto:user@example.com[]` or bare `user@example.com` |

Duplicates within the same file (same type + same raw link) are discarded.
External URLs are collected separately for parallel checking in Step 5.

---

### Step 4 — Resolve non-external links

All local link types are resolved immediately, file by file:

**Relative files** (`link:../other.adoc`)
Resolved relative to the directory of the source file using Python's `pathlib`.
If the resulting path exists on disk → OK. If not → BROKEN.

**Cross-references** (`xref:path/file.adoc#section`)
1. Resolve the file path relative to the source file's directory.
2. If the file does not exist → BROKEN.
3. If an anchor fragment is present, look it up in the anchor index for that file.
   - Found → OK
   - Not found in target file but exists elsewhere → WARNING
   - Not found anywhere → BROKEN

**Includes** (`include::path/file.adoc[]`)
Resolved relative to the source file's directory. If the path contains an
AsciiDoc attribute reference such as `{docdir}` it cannot be resolved
statically → UNVERIFIABLE.

**Images** (`image::path/img.png[]`)
Checked in three locations in order:
1. Relative to the source file's directory
2. Relative to the repo root
3. Common image directories: `images/`, `docs/images/`, `assets/images/`, `img/`

If the path contains an AsciiDoc attribute → UNVERIFIABLE.
Remote image URLs → UNVERIFIABLE (treated as external).

**Anchor definitions** (`[[id]]`, `[#id]`)
Always marked OK — a definition cannot be broken by definition.

**Anchor references** (`<<id>>`)
Looked up in the `__all__` anchor index. If not found in any scanned file → BROKEN.

**Emails** (`mailto:...` or bare address)
Validated against a standard email regex. Malformed formats → WARNING.

---

### Step 5 — Check external URLs in parallel

All collected external URLs are deduplicated (the same URL found in ten files
is only tested once) and then checked concurrently using a thread pool.

For each URL the tool:

1. Sends an HTTP **HEAD** request (lightweight — just headers, no body).
2. If that returns a bot-blocking code (403, 429, 503), retries with a **GET**
   request to rule out HEAD-specific blocking.
3. If the GET also returns 403/429/503 → marks as **UNVERIFIABLE** because
   the server is blocking automated requests, not necessarily broken for
   humans.
4. If the domain cannot be resolved (DNS failure) → **BROKEN**.
5. If a non-bot-blocking 4xx or 5xx is returned → **BROKEN**.
6. If the connection times out after the configured timeout → retried once,
   then marked **BROKEN** if still failing.

Private/local addresses (localhost, 127.0.0.1, 192.168.x.x, 10.x.x.x) are
always marked **UNVERIFIABLE** without being tested, because they are
unreachable from a general-purpose machine.

Results are cached: if the same URL appears in 20 files, the HTTP check runs
once and the result is applied to all 20 entries.

---

### Step 6 — Sort and report

Results are sorted so the most actionable items appear first:

```
BROKEN → WARNING → UNVERIFIABLE → OK → SKIPPED
```

Within each status group, results are sorted by source file then line number.

The Excel report is written with one row per link instance. The same broken
URL found in three files appears as three rows (one per file), so you know
exactly where to fix it.

---

## Why results are reliable

- **Anchor index is built before any link is checked** — cross-file anchor
  references are always validated against the complete picture, not just the
  files processed so far.
- **External URLs are deduplicated before checking** — the same URL is not
  hammered multiple times, which avoids rate-limiting false positives.
- **HEAD then GET fallback** — many servers return 403 to HEAD but serve
  content normally to GET. The two-step check avoids marking these as broken.
- **Comment lines are skipped** — links inside `//` comments are not reported.
- **Duplicate suppression per file** — if the same link appears twice on
  different lines in the same file, it is reported once with the first line
  number, avoiding noise.

---

## Known limitations and caveats

| Limitation | Detail |
|------------|--------|
| **AsciiDoc attributes in paths** | `include::{docdir}/file.adoc[]` — the `{docdir}` part cannot be resolved without running Asciidoctor. These are marked UNVERIFIABLE. |
| **`ifdef::`/`ifndef::` conditionals** | The tool does not evaluate conditional blocks. All links inside them are checked regardless of whether the condition would be true at build time. |
| **`imagesdir` attribute** | If the project sets a custom `:imagesdir:` at the top of a file, the tool does not parse that attribute. It checks three common locations but may miss images in unusual locations. |
| **JavaScript-rendered pages** | Some external sites require JS to load. The tool checks the HTTP response only — if the server returns 200 but the content loads later in JS, the link appears OK even if the destination page is effectively empty. |
| **Auth-gated URLs** | URLs behind a login wall will return 401 or redirect to a login page. These appear as BROKEN or UNVERIFIABLE. |
| **Relative links across mounted includes** | If an included file uses a relative link that is valid from the include location but not from the source file's location, it may appear broken. This is a structural issue in the docs, not a tool error. |
| **Inline code blocks** | Links inside `+...+` or `----` code blocks are extracted and checked. If a URL is shown as an example and is intentionally fictitious, add it to `skip_patterns` in the config. |
| **Rate limits** | Checking many external URLs rapidly may trigger rate limits on some servers, causing temporary 429 responses. The tool marks these UNVERIFIABLE rather than BROKEN. Reduce `--workers` if this is a concern. |

---

## How to trust the results on a new repo

Follow these steps on any repo you are scanning for the first time:

1. **Run the sample test first**
   ```bash
   python check_links.py --root tests/sample-repo --output tests/sample-report.xlsx
   ```
   Verify you see exactly 11 BROKEN and 1 WARNING. If you do not, something is
   wrong with your installation.

2. **Run without external checks first**
   ```bash
   python check_links.py --root /your/repo --no-external
   ```
   This resolves all local links instantly (no network needed). Review the
   results for local files and anchors before introducing network variability.

3. **Then add external checks**
   ```bash
   python check_links.py --root /your/repo
   ```
   Compare with the `--no-external` run. Any new BROKEN entries are external
   URL failures.

4. **Spot-check a sample of results manually**
   Pick 3–5 BROKEN links and verify them by hand (open the source file at the
   given line, try the link yourself). Pick 3–5 OK links and confirm they
   actually work. This gives you confidence in the tool's accuracy for your
   specific repo.

5. **Add false positives to skip_patterns**
   If you find OK links wrongly flagged (e.g. internal staging URLs, example
   domains in code blocks), add them to `skip_patterns` in the config file.

6. **Save the config for future runs**
   Once tuned, save your config as `my-project-config.yml` and always pass
   `--config my-project-config.yml` so results are consistent across runs.

---

## Interpreting UNVERIFIABLE results

UNVERIFIABLE does not mean broken. It means the tool could not make an
automated determination. The most common causes:

- **403/429/503 from the server** — the site blocks bots. Open the URL in a
  browser to check manually.
- **Localhost or private IP** — only reachable on specific networks.
- **AsciiDoc attributes in paths** — needs Asciidoctor to resolve.

A reasonable rule: treat UNVERIFIABLE external URLs as a manual-check list,
not as a list of broken links.
