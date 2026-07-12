#!/usr/bin/env python3
"""Pass A — stream ChatGPT conversations.json into a lossless canonical JSONL.

Reads the export one conversation at a time (never byte-chunked, flat memory),
quarantines conversations that fail instead of dying, and emits a coverage
report that enumerates everything unknown so Pass B decisions are evidence-based.

Outputs (default root ~/Documents/AOS/ChatMuseum/):
  canonical/conversations_canonical.jsonl   one museum.canonical.v1 line per conversation
  canonical/rejects.jsonl                   quarantined conversations + tracebacks
  canonical/coverage_report.json            the falsification report

Usage:
  python pass_a_extract.py [--input FILE] [--output DIR] [--limit N]
"""

import argparse
import hashlib
import json
import sys
import time
import traceback
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

VERSION = "pass_a v0.1.0"
APP_NAME = "ChatMuseum"
CANONICAL_SCHEMA = "museum.canonical.v1"

# Content types with a decided handling plan (see contract/SCHEMA.md and the
# 0712 discussion). Anything outside this set lands in unknown_content_types
# and blocks "done" until triaged.
KNOWN_CONTENT_TYPES = {
    "text",
    "multimodal_text",
    "code",
    "execution_output",
    "thoughts",
    "reasoning_recap",
    "user_editable_context",
    "model_editable_context",
    "tether_browsing_display",
    "tether_quote",
    "computer_output",
    "system_error",
}


def json_default(o):
    if isinstance(o, Decimal):
        f = float(o)
        i = int(f)
        return i if f == i else f
    raise TypeError(f"not JSON serializable: {type(o).__name__}")


# U+2028/U+2029/U+0085 are legal unescaped in JSON strings but are line
# terminators to splitlines()-style readers — escape them so every consumer
# agrees on what a "line" is.
def jsonl_safe(line):
    return (line.replace("\u2028", "\\u2028")
                .replace("\u2029", "\\u2029")
                .replace("\u0085", "\\u0085"))


def iter_conversations_stdlib(path, chunk_size=1 << 20):
    """Fallback element-streamer: stdlib only, one array element at a time."""
    dec = json.JSONDecoder()
    with open(path, "r", encoding="utf-8") as f:
        buf = ""
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                raise ValueError("empty or whitespace-only input")
            buf += chunk
            s = buf.lstrip()
            if s:
                if s[0] != "[":
                    raise ValueError("input is not a top-level JSON array")
                buf = s[1:]
                break
        while True:
            buf = buf.lstrip()
            while buf[:1] == ",":
                buf = buf[1:].lstrip()
            if buf[:1] == "]":
                return
            try:
                obj, end = dec.raw_decode(buf)
            except json.JSONDecodeError:
                more = f.read(chunk_size)
                if not more:
                    if not buf.strip():
                        return
                    raise
                buf += more
                continue
            yield obj
            buf = buf[end:]


def iter_conversations(path):
    try:
        import ijson
    except ImportError:
        print("[pass_a] ijson not available — using stdlib streamer", file=sys.stderr)
        yield from iter_conversations_stdlib(path)
        return
    with open(path, "rb") as f:
        try:
            gen = ijson.items(f, "item", use_float=True)
        except TypeError:  # ijson < 3.1 lacks use_float; Decimals handled by json_default
            f.seek(0)
            gen = ijson.items(f, "item")
        yield from gen


def summarize_conversation(conv):
    """Derived stats + structural anomaly checks. Never mutates conv."""
    mapping = conv.get("mapping") or {}
    roles = Counter()
    content_types = Counter()
    recipients = Counter()
    model_slugs = Counter()
    metadata_keys = Counter()
    node_keys = Counter()
    message_keys = Counter()
    anomalies = []

    n_hidden = n_weight_zero = n_ctime_null = n_dict_part_nodes = 0
    n_visible = 0
    roots, orphans = [], []
    n_missing_child_refs = n_parent_child_asymmetry = 0

    for nid, node in mapping.items():
        node_keys.update(node.keys())
        parent = node.get("parent")
        if not parent:
            roots.append(nid)
        elif parent not in mapping:
            orphans.append(nid)
        else:
            if nid not in (mapping[parent].get("children") or []):
                n_parent_child_asymmetry += 1
        for child in node.get("children") or []:
            if child not in mapping:
                n_missing_child_refs += 1

        m = node.get("message")
        if not m:
            roles["<null-message>"] += 1
            continue
        message_keys.update(m.keys())
        role = (m.get("author") or {}).get("role") or "<no-role>"
        roles[role] += 1
        content = m.get("content") or {}
        ctype = content.get("content_type") or "<no-content-type>"
        content_types[ctype] += 1
        recipient = m.get("recipient") or "all"
        recipients[recipient] += 1
        metadata = m.get("metadata") or {}
        if isinstance(metadata, dict):
            metadata_keys.update(metadata.keys())
            if metadata.get("model_slug"):
                model_slugs[metadata["model_slug"]] += 1
        hidden = bool(isinstance(metadata, dict) and metadata.get("is_visually_hidden_from_conversation"))
        weight_zero = m.get("weight") == 0
        n_hidden += hidden
        n_weight_zero += weight_zero
        n_ctime_null += m.get("create_time") is None
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []
        has_dict_parts = any(isinstance(p, dict) for p in parts)
        n_dict_part_nodes += has_dict_parts

        # Museum-visible estimate (Pass B default projection rule, v1):
        if (
            role in ("user", "assistant")
            and recipient == "all"
            and not hidden
            and not weight_zero
            and ctype in ("text", "multimodal_text")
        ):
            has_text = any(isinstance(p, str) and p.strip() for p in parts)
            if has_text or has_dict_parts:
                n_visible += 1

    if len(roots) != 1:
        anomalies.append(f"root-count={len(roots)}")
    if orphans:
        anomalies.append(f"orphan-nodes={len(orphans)}")
    if n_missing_child_refs:
        anomalies.append(f"missing-child-refs={n_missing_child_refs}")
    if n_parent_child_asymmetry:
        anomalies.append(f"parent-child-asymmetry={n_parent_child_asymmetry}")
    current_node = conv.get("current_node")
    if not current_node:
        anomalies.append("current-node-missing")
    elif current_node not in mapping:
        anomalies.append("current-node-not-in-mapping")

    summary = {
        "id": conv.get("conversation_id") or conv.get("id"),
        "title": conv.get("title"),
        "create_time": conv.get("create_time"),
        "update_time": conv.get("update_time"),
        "n_nodes": len(mapping),
        "n_visible_estimate": n_visible,
        "roles": dict(roles),
        "content_types": dict(content_types),
        "flags": {
            "hidden": n_hidden,
            "weight_zero": n_weight_zero,
            "create_time_null": n_ctime_null,
            "dict_part_nodes": n_dict_part_nodes,
        },
        "anomalies": anomalies,
    }
    internals = {
        "recipients": recipients,
        "model_slugs": model_slugs,
        "metadata_keys": metadata_keys,
        "node_keys": node_keys,
        "message_keys": message_keys,
    }
    return summary, internals


def sha256_of(path, bufsize=1 << 23):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(bufsize)
            if not block:
                return h.hexdigest()
            h.update(block)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", default="main_conversations_sample.json")
    ap.add_argument("--output", default=None, help=f"output root (default ~/Documents/AOS/{APP_NAME})")
    ap.add_argument("--limit", type=int, default=None, help="process only the first N conversations (smoke runs)")
    ap.add_argument("--source", default="chatgpt")
    args = ap.parse_args()

    in_path = Path(args.input).expanduser()
    out_root = Path(args.output).expanduser() if args.output else Path.home() / "Documents" / "AOS" / APP_NAME
    canon_dir = out_root / "canonical"
    canon_dir.mkdir(parents=True, exist_ok=True)
    canonical_path = canon_dir / "conversations_canonical.jsonl"
    rejects_path = canon_dir / "rejects.jsonl"
    report_path = canon_dir / "coverage_report.json"

    ingested_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    t0 = time.time()

    totals = Counter()
    agg = {
        "roles": Counter(),
        "content_types": Counter(),
        "recipients": Counter(),
        "model_slugs": Counter(),
        "default_model_slugs": Counter(),
        "conversation_keys": Counter(),
        "node_keys": Counter(),
        "message_keys": Counter(),
        "metadata_keys": Counter(),
        "flags": Counter(),
        "anomaly_kinds": Counter(),
    }
    unknown_ctypes = {}      # ctype -> [ (conv_id, count) sample ]
    anomaly_samples = {}     # kind -> [conv ids]
    visible_counts = []
    node_counts = []
    roundtrip_checked = 0
    rejects_fh = None

    with open(canonical_path, "w", encoding="utf-8", newline="\n") as out:
        try:
            for i, conv in enumerate(iter_conversations(in_path)):
                if args.limit is not None and i >= args.limit:
                    break
                totals["conversations_in"] += 1
                try:
                    summary, internals = summarize_conversation(conv)
                    envelope = {
                        "schema": CANONICAL_SCHEMA,
                        "source": args.source,
                        "source_index": i,
                        "ingested_at": ingested_at,
                        "summary": summary,
                        "conversation": conv,
                    }
                    line = jsonl_safe(json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), default=json_default))
                    out.write(line + "\n")

                    if roundtrip_checked < 3:  # prove losslessness on the first few
                        if json.loads(line)["conversation"] != conv:
                            raise AssertionError("canonical round-trip mismatch")
                        roundtrip_checked += 1

                    totals["ok"] += 1
                    totals["nodes"] += summary["n_nodes"]
                    node_counts.append(summary["n_nodes"])
                    visible_counts.append(summary["n_visible_estimate"])
                    agg["roles"].update(summary["roles"])
                    agg["content_types"].update(summary["content_types"])
                    agg["conversation_keys"].update(conv.keys())
                    agg["flags"].update(summary["flags"])
                    for key in ("recipients", "model_slugs", "metadata_keys", "node_keys", "message_keys"):
                        agg[key].update(internals[key])
                    if conv.get("default_model_slug"):
                        agg["default_model_slugs"][conv["default_model_slug"]] += 1
                    for ctype, count in summary["content_types"].items():
                        if ctype not in KNOWN_CONTENT_TYPES:
                            samples = unknown_ctypes.setdefault(ctype, [])
                            if len(samples) < 3:
                                samples.append({"conversation_id": summary["id"], "count": count})
                    for anomaly in summary["anomalies"]:
                        kind = anomaly.split("=")[0]
                        agg["anomaly_kinds"][kind] += 1
                        samples = anomaly_samples.setdefault(kind, [])
                        if len(samples) < 5:
                            samples.append(summary["id"])
                except Exception:
                    totals["rejected"] += 1
                    if rejects_fh is None:
                        rejects_fh = open(rejects_path, "w", encoding="utf-8", newline="\n")
                    try:
                        raw = json.dumps(conv, ensure_ascii=False, default=json_default)
                    except Exception:
                        raw = repr(conv)[:200000]
                    rejects_fh.write(jsonl_safe(json.dumps({
                        "schema": "museum.reject.v1",
                        "source_index": i,
                        "error": traceback.format_exc(limit=3).strip().splitlines()[-1],
                        "traceback": traceback.format_exc(),
                        "conversation_raw": raw,
                    }, ensure_ascii=False)) + "\n")

                if (i + 1) % 100 == 0:
                    print(f"[pass_a] {i + 1} conversations… ({time.time() - t0:.0f}s)", file=sys.stderr)
        finally:
            if rejects_fh is not None:
                rejects_fh.close()

    if totals["conversations_in"] == 0:
        print("[pass_a] no conversations parsed — aborting", file=sys.stderr)
        sys.exit(2)

    def top(counter, n=40):
        return dict(counter.most_common(n))

    visible_sorted = sorted(visible_counts)
    node_sorted = sorted(node_counts)
    report = {
        "schema": "museum.coverage.v1",
        "version": VERSION,
        "generated_at": ingested_at,
        "input": {
            "path": str(in_path),
            "bytes": in_path.stat().st_size,
            "sha256": sha256_of(in_path) if args.limit is None else None,
        },
        "args": {"limit": args.limit, "source": args.source},
        "totals": dict(totals),
        "duration_seconds": round(time.time() - t0, 1),
        "roles": dict(agg["roles"]),
        "content_types": dict(agg["content_types"]),
        "unknown_content_types": unknown_ctypes,
        "recipients": dict(agg["recipients"]),
        "flags": dict(agg["flags"]),
        "anomalies": {"counts_by_kind": dict(agg["anomaly_kinds"]), "sample_conversation_ids": anomaly_samples},
        "conversation_keys": dict(agg["conversation_keys"]),
        "node_keys": dict(agg["node_keys"]),
        "message_keys": dict(agg["message_keys"]),
        "metadata_keys_distinct": len(agg["metadata_keys"]),
        "metadata_keys_top": top(agg["metadata_keys"]),
        "models": {
            "model_slug": dict(agg["model_slugs"]),
            "default_model_slug": dict(agg["default_model_slugs"]),
        },
        "nodes_per_conversation": {
            "min": node_sorted[0], "median": node_sorted[len(node_sorted) // 2], "max": node_sorted[-1],
        },
        "visible_turns_per_conversation": {
            "total": sum(visible_sorted),
            "min": visible_sorted[0], "median": visible_sorted[len(visible_sorted) // 2], "max": visible_sorted[-1],
        },
    }
    with open(report_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(f"[pass_a] done in {report['duration_seconds']}s")
    print(f"  conversations: {totals['conversations_in']}  ok: {totals['ok']}  rejected: {totals['rejected']}")
    print(f"  nodes: {totals['nodes']}  visible-turn estimate: {report['visible_turns_per_conversation']['total']}")
    print(f"  unknown content types: {sorted(unknown_ctypes) or 'none'}")
    print(f"  anomalies: {dict(agg['anomaly_kinds']) or 'none'}")
    print(f"  canonical: {canonical_path}")
    print(f"  report:    {report_path}")
    if totals["rejected"]:
        print(f"  rejects:   {rejects_path}")


if __name__ == "__main__":
    main()
