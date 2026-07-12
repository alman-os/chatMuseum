#!/usr/bin/env python3
"""Incremental museum update — merge a newer ChatGPT export into the existing museum.

Runs Pass A on the new export (full falsification loop on fresh data), classifies every
conversation against the museum canonical by exact content compare, then rebuilds the
projection deterministically:

  new        → appended to the museum canonical
  changed    → replaces its canonical line; the old line is archived (append-only)
               to canonical/superseded.jsonl — nothing is ever destroyed
  identical  → kept as-is (original ingested_at provenance preserved)
  absent     → present in museum, missing from the new export (deleted in ChatGPT);
               kept — the museum is an archive, deletions upstream don't propagate

The llamacpp/ projection is wiped and fully regenerated from the merged canonical
(cheap + deterministic by design), then two zips are built:
  <date>_museum_full_<N>.zip    everything (fresh installs / webui reset)
  <date>_museum_delta_<M>.zip   new + changed only (incremental import; note the webui
                                skips existing conversation ids, so changed conversations
                                only refresh there if their stale copies are deleted first
                                — the files on disk are the source of truth regardless)

Usage:
  .venv/bin/python update_museum.py --new-export FILE [--museum-root DIR]
"""

import argparse
import json
import os
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent


def run_pass(script, args_list):
    cmd = [sys.executable, str(REPO / script)] + args_list
    print(f"[update] running {script} …", flush=True)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    sys.stdout.write(proc.stdout)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        raise RuntimeError(f"{script} failed with exit {proc.returncode}")
    return proc


def build_zip(zip_path, pieces_dir, filenames):
    zip_path.unlink(missing_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for fname in sorted(filenames):
            z.write(pieces_dir / fname, fname)
    return zip_path.stat().st_size


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--new-export", required=True)
    ap.add_argument("--museum-root", default=str(Path.home() / "Documents" / "AOS" / "ChatMuseum"))
    args = ap.parse_args()

    root = Path(args.museum_root).expanduser()
    canonical_path = root / "canonical" / "conversations_canonical.jsonl"
    superseded_path = root / "canonical" / "superseded.jsonl"
    pieces_dir = root / "llamacpp"
    reports_dir = root / "reports"
    scratch = root / "canonical" / "incoming"
    scratch.mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    # --- 1. Pass A on the new export (own coverage report = falsification on fresh data)
    run_pass("pass_a_extract.py", ["--input", args.new_export, "--output", str(scratch)])
    new_canonical = scratch / "canonical" / "conversations_canonical.jsonl"
    new_coverage = json.load(open(scratch / "canonical" / "coverage_report.json", encoding="utf-8"))

    # --- 2. Classify against the museum by exact conversation compare
    new_lines = {}   # id -> (line, conv, summary)
    for line in open(new_canonical, encoding="utf-8"):
        env = json.loads(line)
        new_lines[env["summary"]["id"]] = (line.rstrip("\n"), env["conversation"], env["summary"])

    merged, superseded = [], []
    changed, identical, absent = [], [], []
    seen = set()
    for line in open(canonical_path, encoding="utf-8"):
        env = json.loads(line)
        cid = env["summary"]["id"]
        seen.add(cid)
        if cid not in new_lines:
            absent.append((cid, env["summary"].get("title")))
            merged.append(line.rstrip("\n"))
            continue
        nline, nconv, nsum = new_lines[cid]
        if env["conversation"] == nconv:
            identical.append(cid)
            merged.append(line.rstrip("\n"))          # keep first-seen provenance
        else:
            # "content": the conversation actually grew/changed in ChatGPT.
            # "format": exporter schema drift only (new fields on old data) — the
            # canonical is refreshed but the projected piece stays byte-identical,
            # so there is nothing to re-import for it.
            osum = env["summary"]
            kind = "content" if (osum.get("update_time") != nsum.get("update_time")
                                 or osum["n_nodes"] != nsum["n_nodes"]) else "format"
            changed.append({
                "id": cid, "kind": kind, "title": nsum.get("title"),
                "nodes_old": osum["n_nodes"], "nodes_new": nsum["n_nodes"],
                "update_time_old": osum.get("update_time"),
                "update_time_new": nsum.get("update_time"),
            })
            superseded.append(line.rstrip("\n"))
            merged.append(nline)
    new_ids = [cid for cid in new_lines if cid not in seen]
    merged.extend(new_lines[cid][0] for cid in new_ids)

    # --- 3. Persist: superseded archive (append-only), then atomic canonical rewrite
    if superseded:
        with open(superseded_path, "a", encoding="utf-8", newline="\n") as f:
            for line in superseded:
                f.write(line + "\n")
    tmp = canonical_path.with_suffix(".jsonl.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        for line in merged:
            f.write(line + "\n")
    os.replace(tmp, canonical_path)

    # --- 4. Full deterministic re-projection
    for f in pieces_dir.glob("*.jsonl"):
        f.unlink()
    run_pass("pass_b_project.py", ["--input", str(canonical_path), "--output", str(root)])

    # --- 5. Zips: full + delta (new + changed)
    manifest = {}
    for line in open(reports_dir / "manifest.jsonl", encoding="utf-8"):
        m = json.loads(line)
        manifest[m["id"]] = m["file"]
    changed_content = [c for c in changed if c["kind"] == "content"]
    changed_format = [c for c in changed if c["kind"] == "format"]
    delta_ids = set(new_ids) | {c["id"] for c in changed_content}
    stamp = datetime.now().strftime("%Y-%m-%d")
    full_zip = root / f"{stamp}_museum_full_{len(manifest)}.zip"
    full_bytes = build_zip(full_zip, pieces_dir, manifest.values())
    delta_zip = delta_bytes = None
    if delta_ids:
        delta_files = [manifest[c] for c in delta_ids if c in manifest]
        delta_zip = root / f"{stamp}_museum_delta_{len(delta_files)}.zip"
        delta_bytes = build_zip(delta_zip, pieces_dir, delta_files)

    # --- 6. Report
    report = {
        "schema": "museum.update.v1",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "new_export": {"path": args.new_export, "conversations": new_coverage["totals"]["ok"],
                       "rejected": new_coverage["totals"].get("rejected", 0),
                       "unknown_content_types": sorted(new_coverage["unknown_content_types"])},
        "classification": {
            "new": len(new_ids), "changed_content": len(changed_content),
            "changed_format_refresh": len(changed_format),
            "identical": len(identical), "absent_kept": len(absent),
        },
        "changed_content_samples": changed_content[:15],
        "absent_kept": [{"id": c, "title": t} for c, t in absent],
        "museum_total": len(manifest),
        "zips": {"full": {"path": str(full_zip), "bytes": full_bytes},
                 "delta": {"path": str(delta_zip), "bytes": delta_bytes} if delta_zip else None},
        "duration_seconds": round(time.time() - t0, 1),
    }
    with open(reports_dir / "update_report.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    c = report["classification"]
    print(f"[update] done in {report['duration_seconds']}s — museum now {len(manifest)} conversations")
    print(f"  new: {c['new']}  content-changed: {c['changed_content']}  format-refresh: {c['changed_format_refresh']}  "
          f"identical: {c['identical']}  absent(kept): {c['absent_kept']}")
    print(f"  new-export unknown content types: {report['new_export']['unknown_content_types'] or 'none'}")
    print(f"  full zip:  {full_zip.name} ({full_bytes/1e6:.1f} MB)")
    if delta_zip:
        print(f"  delta zip: {delta_zip.name} ({delta_bytes/1e6:.1f} MB) ← import this one")
    print(f"  report: {reports_dir / 'update_report.json'}")


if __name__ == "__main__":
    main()
