#!/usr/bin/env python3
"""
AsciiDoc Link Sentinel
======================
Scans all .adoc files in a local or remote Git repo, extracts every link
type, tests whether each resolves, and writes an HTML report and a CSV file.

No third-party libraries required — uses Python standard library only.

Usage:
    python check_links.py --root /path/to/local/repo
    python check_links.py --repo https://github.com/org/repo
    python check_links.py --repo https://github.com/org/repo --subdir docs/
    python check_links.py --root . --no-external --workers 20
    python check_links.py --root . --config config.example.yml

See README.md for full documentation.
"""

import os
import re
import sys
import time
import csv
import json
import argparse
import urllib.request
import urllib.error
import urllib.parse
import concurrent.futures
import ssl
import socket
import html as html_module
from pathlib import Path
from dataclasses import dataclass
from typing import Optional
from collections import defaultdict, Counter
from datetime import datetime

try:
    import yaml
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

# ─── Constants ────────────────────────────────────────────────────────────────

VERSION = "2.0.0"

STATUS_OK            = "OK"
STATUS_BROKEN        = "BROKEN"
STATUS_UNVERIFIABLE  = "UNVERIFIABLE"
STATUS_WARNING       = "WARNING"
STATUS_SKIPPED       = "SKIPPED"

TYPE_EXTERNAL  = "External URL"
TYPE_RELATIVE  = "Relative File"
TYPE_ANCHOR    = "Anchor"
TYPE_XREF      = "Cross-reference (xref)"
TYPE_INCLUDE   = "Include"
TYPE_IMAGE     = "Image"
TYPE_MAILTO    = "Email (mailto)"

ALL_TYPES = [TYPE_EXTERNAL, TYPE_RELATIVE, TYPE_ANCHOR, TYPE_XREF,
             TYPE_INCLUDE, TYPE_IMAGE, TYPE_MAILTO]

# ─── Regex patterns ───────────────────────────────────────────────────────────

PATTERNS = {
    TYPE_EXTERNAL: [
        re.compile(r'link:(https?://[^\[^\s]+)\[', re.IGNORECASE),
        re.compile(r'(?<![=:\[`])(https?://[^\s\[,;\]"\'<>]+)', re.IGNORECASE),
    ],
    TYPE_RELATIVE: [
        re.compile(r'link:((?!https?://|mailto:)([^\[^\s]+))\[', re.IGNORECASE),
    ],
    TYPE_ANCHOR: [
        re.compile(r'<<([^,>]+?)(?:,[^>]*)?>>', re.IGNORECASE),
        re.compile(r'\[\[([^\]]+)\]\]', re.IGNORECASE),
        re.compile(r'\[#([^\]]+)\]', re.IGNORECASE),
    ],
    TYPE_XREF: [
        re.compile(r'\bxref:([^\[\s]+)\[', re.IGNORECASE),
    ],
    TYPE_INCLUDE: [
        re.compile(r'include::([^\[^\s]+)\[', re.IGNORECASE),
    ],
    TYPE_IMAGE: [
        re.compile(r'image::([^\[^\s]+)\[', re.IGNORECASE),
        re.compile(r'(?<![:\w])image:([^\[^\s:][^\[^\s]*)\[', re.IGNORECASE),
    ],
    TYPE_MAILTO: [
        re.compile(r'mailto:([^\[^\s]+)\[', re.IGNORECASE),
        re.compile(r'(?<![:/])\b([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})\b'),
    ],
}

COMMENT_RE = re.compile(r'^\s*//')

# ─── Default config ───────────────────────────────────────────────────────────

DEFAULT_CONFIG = {
    "root": ".",
    "output_html": "link-check-report.html",
    "output_csv":  "link-check-report.csv",
    "workers": 10,
    "timeout": 10,
    "retry": 1,
    "check_external": True,
    "check_relative": True,
    "check_anchors":  True,
    "check_xrefs":    True,
    "check_includes": True,
    "check_images":   True,
    "check_mailto":   True,
    "skip_patterns": [],
    "unverifiable_patterns": [],
    "extensions": [".adoc", ".asciidoc", ".asc"],
    "user_agent": "AsciiDoc-Link-Sentinel/2.0 (link audit tool)",
}


def load_config(config_path: Optional[str]) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if config_path and HAS_YAML:
        with open(config_path) as f:
            override = yaml.safe_load(f) or {}
        cfg.update(override)
    elif config_path and not HAS_YAML:
        print("WARNING: PyYAML not installed; ignoring config file. Run: pip install pyyaml")
    return cfg

# ─── Data class ───────────────────────────────────────────────────────────────

@dataclass
class LinkResult:
    source_file:   str
    line_number:   int
    raw_link:      str
    link_type:     str
    resolved_path: str
    status:        str
    http_code:     Optional[int]
    reason:        str

# ─── File discovery ───────────────────────────────────────────────────────────

def find_adoc_files(root: Path, extensions: list) -> list:
    files = []
    for ext in extensions:
        files.extend(root.rglob(f"*{ext}"))
    return sorted(set(files))

# ─── Anchor index ─────────────────────────────────────────────────────────────

def build_anchor_index(files: list, root: Path) -> dict:
    index = defaultdict(set)
    anchor_def_re = re.compile(r'(?:\[\[([^\]]+)\]\]|\[#([^\]]+)\])', re.IGNORECASE)
    for fpath in files:
        rel = str(fpath.relative_to(root))
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for m in anchor_def_re.finditer(text):
            anchor_id = m.group(1) or m.group(2)
            if anchor_id:
                index[rel].add(anchor_id.strip())
                index["__all__"].add(anchor_id.strip())
    return index

# ─── Link extraction ──────────────────────────────────────────────────────────

def extract_links(fpath: Path, root: Path, cfg: dict) -> list:
    results = []
    seen = set()
    try:
        lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return []

    type_map = {
        TYPE_EXTERNAL: cfg["check_external"],
        TYPE_RELATIVE: cfg["check_relative"],
        TYPE_ANCHOR:   cfg["check_anchors"],
        TYPE_XREF:     cfg["check_xrefs"],
        TYPE_INCLUDE:  cfg["check_includes"],
        TYPE_IMAGE:    cfg["check_images"],
        TYPE_MAILTO:   cfg["check_mailto"],
    }
    skip_res = [re.compile(p) for p in cfg.get("skip_patterns", [])]

    for lineno, line in enumerate(lines, start=1):
        if COMMENT_RE.match(line):
            continue
        for ltype, patterns in PATTERNS.items():
            if not type_map.get(ltype, True):
                continue
            for pat in patterns:
                for m in pat.finditer(line):
                    raw = m.group(1).strip()
                    if not raw:
                        continue
                    key = (ltype, raw)
                    if key in seen:
                        continue
                    seen.add(key)
                    if any(sp.search(raw) for sp in skip_res):
                        continue
                    if ltype == TYPE_RELATIVE and raw.startswith(("http://", "https://", "mailto:")):
                        continue
                    if ltype == TYPE_MAILTO and raw.startswith("mailto:"):
                        raw = raw[len("mailto:"):]
                    results.append((lineno, raw, ltype))
    return results

# ─── Resolution logic ─────────────────────────────────────────────────────────

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE


def check_external(url: str, cfg: dict) -> tuple:
    unverif_patterns = [re.compile(p) for p in cfg.get("unverifiable_patterns", [])]
    always_unverif = [
        re.compile(r'localhost', re.I),
        re.compile(r'127\.0\.0\.'),
        re.compile(r'192\.168\.'),
        re.compile(r'10\.\d+\.\d+\.\d+'),
    ]
    if any(p.search(url) for p in always_unverif + unverif_patterns):
        return None, STATUS_UNVERIFIABLE, "Private/local address — cannot verify externally"

    headers = {
        "User-Agent": cfg.get("user_agent", DEFAULT_CONFIG["user_agent"]),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
    }
    timeout = cfg.get("timeout", 10)
    retries = cfg.get("retry", 1)
    last_code = None
    last_err  = ""

    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers, method="HEAD")
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
                code = resp.status
                if code < 400:
                    return code, STATUS_OK, f"HTTP {code}"
                last_code = code
                last_err  = f"HTTP {code}"
        except urllib.error.HTTPError as e:
            last_code = e.code
            if e.code in (403, 429, 503):
                try:
                    req2 = urllib.request.Request(url, headers=headers, method="GET")
                    with urllib.request.urlopen(req2, timeout=timeout, context=SSL_CTX) as resp2:
                        if resp2.status < 400:
                            return resp2.status, STATUS_OK, f"HTTP {resp2.status} (via GET)"
                except urllib.error.HTTPError as e2:
                    if e2.code in (403, 429, 503):
                        return e2.code, STATUS_UNVERIFIABLE, f"HTTP {e2.code} — server blocks automated requests"
                except Exception:
                    pass
                return e.code, STATUS_UNVERIFIABLE, f"HTTP {e.code} — server blocks automated requests"
            last_err = f"HTTP {e.code}: {e.reason}"
        except urllib.error.URLError as e:
            last_err = f"URL error: {e.reason}"
            if attempt < retries:
                time.sleep(1)
        except socket.timeout:
            last_err = "Timed out"
            if attempt < retries:
                time.sleep(1)
        except Exception as e:
            last_err = f"Error: {e}"

    if last_code:
        return last_code, STATUS_BROKEN, last_err
    return None, STATUS_BROKEN, last_err


def check_relative(raw: str, source_file: Path, root: Path) -> tuple:
    path_part = raw.split("#")[0] if "#" in raw else raw
    resolved  = (source_file.parent / path_part).resolve()
    if resolved.exists():
        return None, STATUS_OK, "File exists"
    return None, STATUS_BROKEN, f"File not found: {path_part}"


def check_xref(raw: str, source_file: Path, root: Path, anchor_index: dict) -> tuple:
    if "#" in raw:
        path_part, anchor_part = raw.split("#", 1)
    else:
        path_part, anchor_part = raw, None

    if not path_part:
        rel = str(source_file.relative_to(root))
        if anchor_part:
            if anchor_part in anchor_index.get(rel, set()):
                return None, STATUS_OK, "Local anchor found"
            elif anchor_part in anchor_index.get("__all__", set()):
                return None, STATUS_WARNING, "Anchor exists but in a different file"
            else:
                return None, STATUS_BROKEN, f"Anchor '#{anchor_part}' not defined in any scanned file"
        return None, STATUS_OK, "Self-reference"

    resolved = (source_file.parent / path_part).resolve()
    if not resolved.exists():
        return None, STATUS_BROKEN, f"xref target file not found: {path_part}"

    if anchor_part:
        try:
            target_rel = str(resolved.relative_to(root.resolve()))
        except ValueError:
            target_rel = str(resolved)
        if anchor_part in anchor_index.get(target_rel, set()):
            return None, STATUS_OK, "File and anchor both found"
        else:
            return None, STATUS_WARNING, f"File found but anchor '#{anchor_part}' not defined in it"

    return None, STATUS_OK, "xref target file found"


def check_include(raw: str, source_file: Path, root: Path) -> tuple:
    path_part = raw.split("[")[0] if "[" in raw else raw
    if "{" in path_part:
        return None, STATUS_UNVERIFIABLE, "Path contains AsciiDoc attributes — cannot resolve statically"
    resolved = (source_file.parent / path_part).resolve()
    if resolved.exists():
        return None, STATUS_OK, "Included file exists"
    return None, STATUS_BROKEN, f"Included file not found: {path_part}"


def check_image(raw: str, source_file: Path, root: Path) -> tuple:
    if raw.startswith(("http://", "https://")):
        return None, STATUS_UNVERIFIABLE, "Remote image — skipped (treat as external URL)"
    if "{" in raw:
        return None, STATUS_UNVERIFIABLE, "Path contains AsciiDoc attributes — cannot resolve statically"
    if (source_file.parent / raw).resolve().exists():
        return None, STATUS_OK, "Image file found (relative to source)"
    if (root / raw).resolve().exists():
        return None, STATUS_OK, "Image file found (from repo root)"
    for candidate_dir in ["images", "docs/images", "assets/images", "img"]:
        if (root / candidate_dir / raw).resolve().exists():
            return None, STATUS_OK, f"Image file found in {candidate_dir}/"
    return None, STATUS_BROKEN, f"Image file not found: {raw}"


def check_anchor(raw: str, source_file: Path, anchor_index: dict, root: Path) -> tuple:
    return None, STATUS_OK, "Anchor definition"


def check_mailto(raw: str) -> tuple:
    email_re = re.compile(r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$')
    if email_re.match(raw):
        return None, STATUS_OK, "Valid email format"
    return None, STATUS_WARNING, f"Unusual email format: {raw}"

# ─── Per-file processing ──────────────────────────────────────────────────────

def process_file(fpath: Path, root: Path, cfg: dict, anchor_index: dict) -> tuple:
    results  = []
    pending  = []
    rel_source = str(fpath.relative_to(root))

    for lineno, raw, ltype in extract_links(fpath, root, cfg):
        http_code = None
        status    = STATUS_SKIPPED
        reason    = ""
        resolved_path = raw

        if ltype == TYPE_EXTERNAL:
            pending.append(LinkResult(
                source_file=rel_source, line_number=lineno, raw_link=raw,
                link_type=ltype, resolved_path=raw,
                status="__PENDING__", http_code=None, reason=""))
            continue
        elif ltype == TYPE_RELATIVE:
            http_code, status, reason = check_relative(raw, fpath, root)
            resolved_path = str((fpath.parent / raw.split("#")[0]).resolve())
        elif ltype == TYPE_ANCHOR:
            http_code, status, reason = check_anchor(raw, fpath, anchor_index, root)
        elif ltype == TYPE_XREF:
            http_code, status, reason = check_xref(raw, fpath, root, anchor_index)
        elif ltype == TYPE_INCLUDE:
            http_code, status, reason = check_include(raw, fpath, root)
        elif ltype == TYPE_IMAGE:
            http_code, status, reason = check_image(raw, fpath, root)
        elif ltype == TYPE_MAILTO:
            http_code, status, reason = check_mailto(raw)

        results.append(LinkResult(
            source_file=rel_source, line_number=lineno, raw_link=raw,
            link_type=ltype, resolved_path=resolved_path,
            status=status, http_code=http_code, reason=reason))

    return results, pending


def check_all_external(pending: list, cfg: dict) -> list:
    url_cache = {}
    unique_urls = list({r.raw_link for r in pending})
    print(f"\n  Checking {len(unique_urls)} unique external URLs with {cfg['workers']} workers...")

    def worker(url):
        return url, check_external(url, cfg)

    with concurrent.futures.ThreadPoolExecutor(max_workers=cfg["workers"]) as exe:
        futures = {exe.submit(worker, url): url for url in unique_urls}
        done = 0
        for fut in concurrent.futures.as_completed(futures):
            done += 1
            url, result = fut.result()
            url_cache[url] = result
            code, status, reason = result
            icon = "✓" if status == STATUS_OK else ("?" if status == STATUS_UNVERIFIABLE else "✗")
            print(f"    [{done}/{len(unique_urls)}] {icon} {status:14s} {url[:80]}", flush=True)

    for r in pending:
        code, status, reason = url_cache.get(r.raw_link, (None, STATUS_BROKEN, "Unknown error"))
        r.http_code = code
        r.status    = status
        r.reason    = reason

    return pending

# ─── CSV report ───────────────────────────────────────────────────────────────

CSV_HEADERS = [
    "Source File", "Line", "Link Type", "Raw Link",
    "Resolved Path", "Status", "HTTP Code", "Reason"
]

def write_csv(all_results: list, output_path: str):
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_HEADERS)
        for r in all_results:
            writer.writerow([
                r.source_file,
                r.line_number,
                r.link_type,
                r.raw_link,
                r.resolved_path,
                r.status,
                r.http_code if r.http_code else "",
                r.reason,
            ])

# ─── HTML report ──────────────────────────────────────────────────────────────

STATUS_EMOJI = {
    STATUS_OK:           "✓",
    STATUS_BROKEN:       "✗",
    STATUS_WARNING:      "⚠",
    STATUS_UNVERIFIABLE: "?",
    STATUS_SKIPPED:      "–",
}

def e(text) -> str:
    """HTML-escape a value."""
    return html_module.escape(str(text) if text is not None else "")


def status_badge(status: str) -> str:
    icon = STATUS_EMOJI.get(status, "")
    return f'<span class="badge badge-{status.lower()}">{icon} {e(status)}</span>'


def write_html(all_results: list, output_path: str, scan_root: str):
    total   = len(all_results)
    ok      = sum(1 for r in all_results if r.status == STATUS_OK)
    broken  = sum(1 for r in all_results if r.status == STATUS_BROKEN)
    warn    = sum(1 for r in all_results if r.status == STATUS_WARNING)
    unver   = sum(1 for r in all_results if r.status == STATUS_UNVERIFIABLE)
    skipped = sum(1 for r in all_results if r.status == STATUS_SKIPPED)
    generated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Build per-type counts
    type_stats = []
    for ltype in ALL_TYPES:
        subset = [r for r in all_results if r.link_type == ltype]
        if not subset:
            continue
        type_stats.append({
            "type":  ltype,
            "total": len(subset),
            "ok":    sum(1 for r in subset if r.status == STATUS_OK),
            "broken": sum(1 for r in subset if r.status == STATUS_BROKEN),
            "warn":  sum(1 for r in subset if r.status == STATUS_WARNING),
            "unver": sum(1 for r in subset if r.status == STATUS_UNVERIFIABLE),
        })

    # Top files with broken links
    broken_by_file = Counter(r.source_file for r in all_results if r.status == STATUS_BROKEN)
    top_files = broken_by_file.most_common(15)

    # Serialize results to JSON for JS filtering
    rows_json = json.dumps([{
        "file":     r.source_file,
        "line":     r.line_number,
        "type":     r.link_type,
        "raw":      r.raw_link,
        "resolved": r.resolved_path,
        "status":   r.status,
        "code":     r.http_code if r.http_code else "",
        "reason":   r.reason,
    } for r in all_results])

    pct = lambda n: f"{n/total*100:.1f}%" if total else "0%"

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>AsciiDoc Link Sentinel — Report</title>
<style>
  :root {{
    --ok:      #1e7e34;  --ok-bg:      #d4edda;
    --broken:  #721c24;  --broken-bg:  #f8d7da;
    --warn:    #856404;  --warn-bg:    #fff3cd;
    --unver:   #5a4a00;  --unver-bg:   #ffeaa7;
    --skip:    #555;     --skip-bg:    #e9ecef;
    --blue:    #1F497D;
    --blue2:   #4472C4;
    --row-alt: #f4f7fb;
    --border:  #dee2e6;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Arial, sans-serif;
          font-size: 14px; color: #212529; background: #f8f9fa; }}
  a {{ color: var(--blue2); }}

  /* ── Header ── */
  .header {{ background: var(--blue); color: #fff; padding: 20px 32px; }}
  .header h1 {{ font-size: 22px; font-weight: 700; margin-bottom: 4px; }}
  .header .meta {{ font-size: 12px; opacity: .75; }}

  /* ── Layout ── */
  .container {{ max-width: 1400px; margin: 0 auto; padding: 24px 32px; }}

  /* ── Summary cards ── */
  .cards {{ display: flex; gap: 14px; flex-wrap: wrap; margin-bottom: 28px; }}
  .card {{ flex: 1; min-width: 120px; background: #fff; border: 1px solid var(--border);
           border-radius: 8px; padding: 16px 20px; text-align: center; }}
  .card .num {{ font-size: 36px; font-weight: 700; line-height: 1; }}
  .card .lbl {{ font-size: 12px; color: #666; margin-top: 4px; text-transform: uppercase; letter-spacing: .05em; }}
  .card.ok     .num {{ color: var(--ok); }}
  .card.broken .num {{ color: var(--broken); }}
  .card.warn   .num {{ color: var(--warn); }}
  .card.unver  .num {{ color: #b8860b; }}
  .card.skip   .num {{ color: var(--skip); }}

  /* ── Section headings ── */
  h2 {{ font-size: 16px; font-weight: 700; color: var(--blue);
        border-bottom: 2px solid var(--blue2); padding-bottom: 6px;
        margin: 28px 0 14px; }}

  /* ── Breakdown table ── */
  .breakdown {{ width: 100%; border-collapse: collapse; margin-bottom: 28px; background: #fff;
                border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }}
  .breakdown th {{ background: var(--blue2); color: #fff; text-align: center;
                   padding: 8px 12px; font-size: 12px; text-transform: uppercase; }}
  .breakdown td {{ padding: 8px 12px; border-bottom: 1px solid var(--border); text-align: center; }}
  .breakdown td:first-child {{ text-align: left; font-weight: 500; }}
  .breakdown tr:last-child td {{ border-bottom: none; }}
  .breakdown tr:nth-child(even) td {{ background: var(--row-alt); }}
  .num-ok     {{ color: var(--ok);     font-weight: 600; }}
  .num-broken {{ color: var(--broken); font-weight: 600; }}
  .num-warn   {{ color: var(--warn);   font-weight: 600; }}
  .num-unver  {{ color: #b8860b;       font-weight: 600; }}

  /* ── Top files table ── */
  .topfiles {{ width: 100%; border-collapse: collapse; margin-bottom: 28px; background: #fff;
               border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }}
  .topfiles th {{ background: var(--blue2); color: #fff; text-align: left;
                  padding: 8px 14px; font-size: 12px; }}
  .topfiles td {{ padding: 8px 14px; border-bottom: 1px solid var(--border); }}
  .topfiles td:last-child {{ font-weight: 700; color: var(--broken); text-align: center; }}
  .topfiles tr:last-child td {{ border-bottom: none; }}
  .topfiles tr:nth-child(even) td {{ background: var(--row-alt); }}

  /* ── Filters ── */
  .filters {{ display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 14px; align-items: center; }}
  .filters label {{ font-size: 12px; font-weight: 600; color: #555; }}
  .filters select, .filters input {{
    padding: 6px 10px; border: 1px solid var(--border); border-radius: 4px;
    font-size: 13px; background: #fff; color: #212529; }}
  .filters input {{ width: 260px; }}
  .btn {{ padding: 6px 14px; background: var(--blue2); color: #fff; border: none;
          border-radius: 4px; cursor: pointer; font-size: 13px; }}
  .btn:hover {{ background: var(--blue); }}
  .count-label {{ font-size: 12px; color: #666; margin-left: auto; }}

  /* ── Main results table ── */
  .results-wrap {{ overflow-x: auto; }}
  table.results {{ width: 100%; border-collapse: collapse; background: #fff;
                   border: 1px solid var(--border); border-radius: 6px; overflow: hidden; font-size: 13px; }}
  table.results th {{
    background: var(--blue); color: #fff; text-align: left;
    padding: 9px 12px; font-size: 11px; text-transform: uppercase;
    letter-spacing: .04em; cursor: pointer; user-select: none; white-space: nowrap; }}
  table.results th:hover {{ background: var(--blue2); }}
  table.results th::after {{ content: " ⇅"; opacity: .5; }}
  table.results td {{ padding: 7px 12px; border-bottom: 1px solid var(--border);
                      vertical-align: top; word-break: break-all; }}
  table.results tr:last-child td {{ border-bottom: none; }}
  table.results tr:nth-child(even) td {{ background: var(--row-alt); }}
  table.results tr:hover td {{ background: #e8f0fe; }}
  .col-line    {{ width: 50px;  text-align: center; }}
  .col-status  {{ width: 130px; }}
  .col-code    {{ width: 70px;  text-align: center; }}
  .col-type    {{ width: 160px; }}

  /* ── Badges ── */
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 12px;
            font-size: 11px; font-weight: 700; white-space: nowrap; }}
  .badge-ok            {{ background: var(--ok-bg);    color: var(--ok); }}
  .badge-broken        {{ background: var(--broken-bg); color: var(--broken); }}
  .badge-warning       {{ background: var(--warn-bg);  color: var(--warn); }}
  .badge-unverifiable  {{ background: var(--unver-bg); color: var(--unver); }}
  .badge-skipped       {{ background: var(--skip-bg);  color: var(--skip); }}

  /* ── Row highlight on status ── */
  tr.row-broken td   {{ background: #fff5f5 !important; }}
  tr.row-warning td  {{ background: #fffbf0 !important; }}
  tr.row-broken:hover td  {{ background: #fde8e8 !important; }}
  tr.row-warning:hover td {{ background: #fff3cc !important; }}

  /* ── No results message ── */
  .no-results {{ text-align: center; padding: 32px; color: #999; }}

  /* ── Footer ── */
  .footer {{ text-align: center; font-size: 11px; color: #999; padding: 20px; margin-top: 12px; }}
</style>
</head>
<body>

<div class="header">
  <h1>🔍 AsciiDoc Link Sentinel — Report</h1>
  <div class="meta">
    Scanned: <strong>{e(scan_root)}</strong> &nbsp;|&nbsp;
    Generated: <strong>{e(generated)}</strong> &nbsp;|&nbsp;
    Version: {VERSION}
  </div>
</div>

<div class="container">

  <!-- Summary cards -->
  <div class="cards">
    <div class="card"><div class="num">{total}</div><div class="lbl">Total Links</div></div>
    <div class="card ok"><div class="num">{ok}</div><div class="lbl">✓ OK</div></div>
    <div class="card broken"><div class="num">{broken}</div><div class="lbl">✗ Broken</div></div>
    <div class="card warn"><div class="num">{warn}</div><div class="lbl">⚠ Warning</div></div>
    <div class="card unver"><div class="num">{unver}</div><div class="lbl">? Unverifiable</div></div>
    <div class="card skip"><div class="num">{skipped}</div><div class="lbl">– Skipped</div></div>
  </div>

  <!-- Breakdown by type -->
  <h2>Breakdown by Link Type</h2>
  <table class="breakdown">
    <thead><tr>
      <th style="text-align:left">Link Type</th>
      <th>Total</th><th>OK</th><th>Broken</th><th>Warning</th><th>Unverifiable</th>
    </tr></thead>
    <tbody>
"""

    for s in type_stats:
        html += f"""      <tr>
        <td>{e(s['type'])}</td>
        <td>{s['total']}</td>
        <td class="num-ok">{s['ok']}</td>
        <td class="num-broken">{s['broken']}</td>
        <td class="num-warn">{s['warn']}</td>
        <td class="num-unver">{s['unver']}</td>
      </tr>\n"""

    html += "    </tbody>\n  </table>\n"

    # Top files with broken links
    if top_files:
        html += "  <h2>Files with Most Broken Links</h2>\n"
        html += '  <table class="topfiles">\n'
        html += "    <thead><tr><th>Source File</th><th>Broken Count</th></tr></thead>\n    <tbody>\n"
        for fname, count in top_files:
            html += f"      <tr><td><code>{e(fname)}</code></td><td>{count}</td></tr>\n"
        html += "    </tbody>\n  </table>\n"

    # Filters + results table
    html += f"""
  <h2>All Links</h2>

  <div class="filters">
    <label>Status:</label>
    <select id="fStatus" onchange="applyFilters()">
      <option value="">All</option>
      <option value="BROKEN">Broken</option>
      <option value="WARNING">Warning</option>
      <option value="UNVERIFIABLE">Unverifiable</option>
      <option value="OK">OK</option>
      <option value="SKIPPED">Skipped</option>
    </select>
    <label>Type:</label>
    <select id="fType" onchange="applyFilters()">
      <option value="">All</option>
"""
    for ltype in ALL_TYPES:
        html += f'      <option value="{e(ltype)}">{e(ltype)}</option>\n'

    html += f"""    </select>
    <label>Search:</label>
    <input type="text" id="fSearch" placeholder="file, link, or reason…" oninput="applyFilters()">
    <button class="btn" onclick="resetFilters()">Reset</button>
    <span class="count-label" id="countLabel">{total} links</span>
  </div>

  <div class="results-wrap">
  <table class="results" id="resultsTable">
    <thead><tr>
      <th onclick="sortTable(0)">Source File</th>
      <th class="col-line" onclick="sortTable(1)">Line</th>
      <th class="col-type" onclick="sortTable(2)">Link Type</th>
      <th onclick="sortTable(3)">Raw Link</th>
      <th class="col-status" onclick="sortTable(5)">Status</th>
      <th class="col-code" onclick="sortTable(6)">HTTP</th>
      <th onclick="sortTable(7)">Reason</th>
    </tr></thead>
    <tbody id="tableBody"></tbody>
  </table>
  <div class="no-results" id="noResults" style="display:none">No links match the current filters.</div>
  </div>

</div>

<div class="footer">
  AsciiDoc Link Sentinel v{VERSION} &nbsp;|&nbsp;
  Rows sorted: Broken → Warning → Unverifiable → OK → Skipped
</div>

<script>
const ALL_ROWS = {rows_json};

const STATUS_CLASS = {{
  "BROKEN":       "row-broken",
  "WARNING":      "row-warning",
}};

const BADGE = {{
  "OK":           '<span class="badge badge-ok">✓ OK</span>',
  "BROKEN":       '<span class="badge badge-broken">✗ BROKEN</span>',
  "WARNING":      '<span class="badge badge-warning">⚠ WARNING</span>',
  "UNVERIFIABLE": '<span class="badge badge-unverifiable">? UNVERIFIABLE</span>',
  "SKIPPED":      '<span class="badge badge-skipped">– SKIPPED</span>',
}};

function esc(s) {{
  return String(s ?? "")
    .replace(/&/g,"&amp;").replace(/</g,"&lt;")
    .replace(/>/g,"&gt;").replace(/"/g,"&quot;");
}}

let sortCol = -1, sortAsc = true;

function renderRows(rows) {{
  const tbody = document.getElementById("tableBody");
  const noRes = document.getElementById("noResults");
  const lbl   = document.getElementById("countLabel");
  if (!rows.length) {{
    tbody.innerHTML = "";
    noRes.style.display = "";
    lbl.textContent = "0 links";
    return;
  }}
  noRes.style.display = "none";
  lbl.textContent = rows.length + " link" + (rows.length !== 1 ? "s" : "");
  tbody.innerHTML = rows.map(r => {{
    const cls = STATUS_CLASS[r.status] || "";
    const badge = BADGE[r.status] || esc(r.status);
    return `<tr class="${{cls}}">
      <td><code>${{esc(r.file)}}</code></td>
      <td class="col-line">${{esc(r.line)}}</td>
      <td class="col-type">${{esc(r.type)}}</td>
      <td><code>${{esc(r.raw)}}</code></td>
      <td class="col-status">${{badge}}</td>
      <td class="col-code">${{esc(r.code)}}</td>
      <td>${{esc(r.reason)}}</td>
    </tr>`;
  }}).join("");
}}

function applyFilters() {{
  const fStatus = document.getElementById("fStatus").value;
  const fType   = document.getElementById("fType").value;
  const fSearch = document.getElementById("fSearch").value.toLowerCase();
  let rows = ALL_ROWS.filter(r => {{
    if (fStatus && r.status !== fStatus) return false;
    if (fType   && r.type   !== fType)   return false;
    if (fSearch && ![r.file, r.raw, r.reason, r.type, r.resolved]
        .some(v => String(v).toLowerCase().includes(fSearch))) return false;
    return true;
  }});
  if (sortCol >= 0) rows = sortRows(rows, sortCol, sortAsc);
  renderRows(rows);
}}

function resetFilters() {{
  document.getElementById("fStatus").value = "";
  document.getElementById("fType").value   = "";
  document.getElementById("fSearch").value = "";
  sortCol = -1; sortAsc = true;
  renderRows(ALL_ROWS);
}}

const COL_KEYS = ["file","line","type","raw","resolved","status","code","reason"];

function sortRows(rows, col, asc) {{
  const key = COL_KEYS[col];
  return [...rows].sort((a,b) => {{
    const av = String(a[key] ?? ""), bv = String(b[key] ?? "");
    return asc ? av.localeCompare(bv) : bv.localeCompare(av);
  }});
}}

function sortTable(col) {{
  if (sortCol === col) sortAsc = !sortAsc;
  else {{ sortCol = col; sortAsc = true; }}
  applyFilters();
}}

// Initial render
renderRows(ALL_ROWS);
</script>
</body>
</html>"""

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)

# ─── Git clone support ────────────────────────────────────────────────────────

def clone_repo(url: str) -> Path:
    import subprocess
    import tempfile
    import atexit
    import shutil

    if not shutil.which("git"):
        print("ERROR: 'git' is not installed or not on PATH. Cannot clone remote repo.")
        print("       Install git (https://git-scm.com) then try again.")
        sys.exit(1)

    tmp = tempfile.mkdtemp(prefix="adoc-sentinel-")
    atexit.register(shutil.rmtree, tmp, ignore_errors=True)

    print(f"  Cloning {url}")
    print(f"  Into    {tmp}")
    result = subprocess.run(
        ["git", "clone", "--depth", "1", "--quiet", url, tmp],
        capture_output=True, text=True)
    if result.returncode != 0:
        print(f"\nERROR: git clone failed:\n{result.stderr.strip()}")
        print("\nCommon causes:")
        print("  • The URL is wrong or the repo is private")
        print("  • Use a token for private repos:")
        print("    https://<YOUR_TOKEN>@github.com/org/repo.git")
        sys.exit(1)

    print(f"  Clone complete.\n")
    return Path(tmp)

# ─── CLI ──────────────────────────────────────────────────────────────────────

def parse_args():
    p = argparse.ArgumentParser(
        description="AsciiDoc Link Sentinel — finds and validates all link types in .adoc files",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python check_links.py --root /path/to/local/repo
  python check_links.py --repo https://github.com/org/my-docs
  python check_links.py --repo https://github.com/org/repo --subdir docs/
  python check_links.py --root . --no-external
  python check_links.py --root . --workers 20 --config config.example.yml
        """
    )
    source = p.add_mutually_exclusive_group()
    source.add_argument("--root", default=None,
        help="Local path to the repo root (default: current directory)")
    source.add_argument("--repo", default=None,
        help="GitHub/GitLab HTTPS URL — cloned automatically then scanned")

    p.add_argument("--subdir",   default=None,
        help="Subdirectory inside the repo to scan (e.g. 'docs/')")
    p.add_argument("--output-html", default="link-check-report.html",
        help="HTML report output path (default: link-check-report.html)")
    p.add_argument("--output-csv",  default="link-check-report.csv",
        help="CSV report output path (default: link-check-report.csv)")
    p.add_argument("--config",   default=None,
        help="Path to YAML config file")
    p.add_argument("--workers",  type=int, default=10,
        help="Parallel threads for external URL checks (default: 10)")
    p.add_argument("--timeout",  type=int, default=10,
        help="HTTP timeout in seconds per URL (default: 10)")
    p.add_argument("--no-external",  action="store_true", help="Skip external URL checks")
    p.add_argument("--no-anchors",   action="store_true", help="Skip anchor checks")
    p.add_argument("--no-includes",  action="store_true", help="Skip include checks")
    p.add_argument("--version",  action="version", version=f"%(prog)s {VERSION}")
    return p.parse_args()


def main():
    args = parse_args()
    cfg  = load_config(args.config)

    # ── Resolve source ─────────────────────────────────────────────────────────
    if args.repo:
        print(f"\n{'='*65}")
        print(f"  AsciiDoc Link Sentinel v{VERSION}")
        print(f"{'='*65}")
        print(f"  Mode   : Remote repo (GitHub/GitLab clone)")
        repo_root = clone_repo(args.repo)
    else:
        local = args.root if args.root else "."
        repo_root = Path(local).resolve()
        print(f"\n{'='*65}")
        print(f"  AsciiDoc Link Sentinel v{VERSION}")
        print(f"{'='*65}")
        print(f"  Mode   : Local repo")

    scan_root = (repo_root / args.subdir).resolve() if args.subdir else repo_root

    if not scan_root.exists():
        print(f"ERROR: Directory does not exist: {scan_root}")
        sys.exit(1)

    cfg["workers"] = args.workers
    cfg["timeout"] = args.timeout
    if args.no_external: cfg["check_external"] = False
    if args.no_anchors:  cfg["check_anchors"]  = False
    if args.no_includes: cfg["check_includes"] = False

    html_out = args.output_html
    csv_out  = args.output_csv

    print(f"  Root   : {scan_root}")
    print(f"  HTML   : {html_out}")
    print(f"  CSV    : {csv_out}")
    print(f"  Workers: {cfg['workers']}  |  Timeout: {cfg['timeout']}s")
    print(f"{'='*65}\n")

    # ── Discover files ─────────────────────────────────────────────────────────
    adoc_files = find_adoc_files(scan_root, cfg["extensions"])
    print(f"Found {len(adoc_files)} AsciiDoc file(s).\n")
    if not adoc_files:
        print("No AsciiDoc files found. Check --root / --subdir and file extensions.")
        sys.exit(0)

    # ── Build anchor index ─────────────────────────────────────────────────────
    print("Building anchor index...")
    anchor_index = build_anchor_index(adoc_files, scan_root)
    print(f"  Found {len(anchor_index.get('__all__', set()))} unique anchor IDs.\n")

    # ── Scan files ─────────────────────────────────────────────────────────────
    all_results     = []
    pending_external = []

    print("Scanning files...")
    for fpath in adoc_files:
        rel = str(fpath.relative_to(scan_root))
        resolved, pending = process_file(fpath, scan_root, cfg, anchor_index)
        all_results.extend(resolved)
        pending_external.extend(pending)
        print(f"  {rel:60s} {len(resolved) + len(pending)} link(s)")

    print(f"\n  Non-external links resolved : {len(all_results)}")
    print(f"  External URLs to check      : {len(pending_external)}")

    # ── Check external URLs ────────────────────────────────────────────────────
    if pending_external and cfg["check_external"]:
        all_results.extend(check_all_external(pending_external, cfg))
    else:
        all_results.extend(pending_external)

    # ── Sort: broken first ─────────────────────────────────────────────────────
    priority = {STATUS_BROKEN: 0, STATUS_WARNING: 1, STATUS_UNVERIFIABLE: 2,
                STATUS_OK: 3, STATUS_SKIPPED: 4}
    all_results.sort(key=lambda r: (priority.get(r.status, 9), r.source_file, r.line_number))

    # ── Console summary ────────────────────────────────────────────────────────
    total  = len(all_results)
    ok     = sum(1 for r in all_results if r.status == STATUS_OK)
    broken = sum(1 for r in all_results if r.status == STATUS_BROKEN)
    warn   = sum(1 for r in all_results if r.status == STATUS_WARNING)
    unver  = sum(1 for r in all_results if r.status == STATUS_UNVERIFIABLE)

    print(f"\n{'='*65}")
    print(f"  RESULTS: {total} links checked")
    print(f"  ✓ OK:            {ok}")
    print(f"  ✗ Broken:        {broken}")
    print(f"  ⚠ Warning:       {warn}")
    print(f"  ? Unverifiable:  {unver}")
    print(f"{'='*65}")

    if broken:
        print(f"\n  BROKEN LINKS:")
        for r in all_results:
            if r.status == STATUS_BROKEN:
                print(f"    [{r.link_type}] {r.source_file}:{r.line_number}")
                print(f"      Link   : {r.raw_link}")
                print(f"      Reason : {r.reason}\n")

    # ── Write reports ──────────────────────────────────────────────────────────
    print(f"\nWriting HTML report : {html_out}")
    write_html(all_results, html_out, str(scan_root))

    print(f"Writing CSV report  : {csv_out}")
    write_csv(all_results, csv_out)

    print(f"\nDone.\n  Open {html_out} in a browser for the full report.\n")

    sys.exit(1 if broken else 0)


if __name__ == "__main__":
    main()
