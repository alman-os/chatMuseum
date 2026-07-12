#!/usr/bin/env python3
"""Pass B — project museum.canonical.v1 into llama.cpp webui import JSONL.

Reduces each ChatGPT conversation tree to its user-visible tree (splice-and-rewire,
sibling order preserved from children[] arrays — never time-sorted) and emits one
contract-shaped .jsonl per conversation (see contract/SCHEMA.md).

Outputs (default root ~/Documents/AOS/ChatMuseum/):
  llamacpp/<date>_conv_<id8>_<slug>.jsonl   importable museum pieces (only .jsonl here)
  reports/manifest.jsonl                    one line per emitted conversation
  reports/projection_report.json            drops-by-reason, render stats, skips, rejects

Usage:
  python pass_b_project.py [--input FILE] [--output DIR] [--limit N]
                           [--conv-id UUID] [--name-prefix STR]
"""

import argparse
import json
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

VERSION = "pass_b v0.1.0"
APP_NAME = "ChatMuseum"
HARNESS = "llama.app"
VISIBLE_CONTENT_TYPES = ("text", "multimodal_text")

# Drop-reason priority: a node is counted under the FIRST reason that applies.
REASONS = (
    "null_message", "role_system", "role_tool", "role_other",
    "recipient_tool", "hidden", "weight_zero", "content_type", "empty_content",
)


def drop_reason(node):
    """None if the node is museum-visible, else the drop reason."""
    m = node.get("message")
    if not m:
        return "null_message"
    role = (m.get("author") or {}).get("role")
    if role == "system":
        return "role_system"
    if role == "tool":
        return "role_tool"
    if role not in ("user", "assistant"):
        return "role_other"
    if (m.get("recipient") or "all") != "all":
        return "recipient_tool"
    metadata = m.get("metadata") or {}
    if isinstance(metadata, dict) and metadata.get("is_visually_hidden_from_conversation"):
        return "hidden"
    if m.get("weight") == 0:
        return "weight_zero"
    content = m.get("content") or {}
    if content.get("content_type") not in VISIBLE_CONTENT_TYPES:
        return "content_type"
    parts = content.get("parts") if isinstance(content.get("parts"), list) else []
    has_text = any(isinstance(p, str) and p.strip() for p in parts)
    has_media = any(isinstance(p, dict) for p in parts)
    if not (has_text or has_media):
        return "empty_content"
    return None


def render_parts(parts, stats):
    """ChatGPT parts (strings + media dicts) → one markdown string."""
    pieces = []
    for p in parts:
        if isinstance(p, str):
            if p.strip():
                pieces.append(p)
        elif isinstance(p, dict):
            kind = p.get("content_type") or "<dict-no-ct>"
            stats["dict_parts_rendered"][kind] += 1
            if kind == "audio_transcription":
                text = (p.get("text") or "").strip()
                if text:
                    pieces.append(text)  # actual spoken content — render as speech
            elif kind == "image_asset_pointer":
                w, h = p.get("width"), p.get("height")
                dims = f" {w}×{h}" if w and h else ""
                pieces.append(f"*[image attachment{dims}]*")
            elif kind == "audio_asset_pointer":
                pieces.append("*[audio attachment]*")
            elif kind == "real_time_user_audio_video_asset_pointer":
                pieces.append("*[voice session attachment]*")
            else:
                stats["unknown_dict_parts"][kind] += 1
                pieces.append(f"*[attachment: {kind}]*")
    return "\n\n".join(pieces)


def render_content(message, stats):
    content = message.get("content") or {}
    parts = content.get("parts") if isinstance(content.get("parts"), list) else []
    rendered = render_parts(parts, stats)
    metadata = message.get("metadata") or {}
    attachments = metadata.get("attachments") if isinstance(metadata, dict) else None
    if isinstance(attachments, list):
        notes = []
        for a in attachments:
            if isinstance(a, dict) and a.get("name"):
                stats["file_attachment_notes"] += 1
                notes.append(f"*[attached file: {a['name']}]*")
        if notes:
            rendered = "\n\n".join(([rendered] if rendered else []) + notes)
    return rendered


# U+2028/U+2029/U+0085 are legal unescaped in JSON strings but are line
# terminators to splitlines()-style readers — escape them so every consumer
# agrees on what a "line" is.
def jsonl_safe(line):
    return (line.replace("\u2028", "\\u2028")
                .replace("\u2029", "\\u2029")
                .replace("\u0085", "\\u0085"))


def slugify(title, max_len=20):
    slug = re.sub(r"[^a-z0-9]+", "_", (title or "").lower()).strip("_")
    return slug[:max_len].rstrip("_") or "untitled"


def to_ms(seconds):
    if isinstance(seconds, (int, float)) and seconds > 0:
        return int(seconds * 1000)
    return None


def project_conversation(conv, stats):
    """conv (verbatim ChatGPT) → (session_dict, [message_dicts]) or raises."""
    mapping = conv.get("mapping") or {}
    conv_id = conv.get("conversation_id") or conv.get("id")
    if not conv_id or not mapping:
        raise ValueError("missing conversation_id or mapping")

    roots = [nid for nid, node in mapping.items() if not node.get("parent")]
    if len(roots) != 1:
        raise ValueError(f"expected exactly 1 root, found {len(roots)}")
    root_id = roots[0]

    # --- splice-and-rewire: DFS in children[] order, attach kept nodes to nearest kept ancestor
    kept, proj_children = [], {root_id: []}
    visited = set()
    stack = [(child, root_id) for child in reversed(mapping[root_id].get("children") or [])]
    while stack:
        nid, anchor = stack.pop()
        if nid in visited or nid not in mapping:
            continue  # missing refs / cycles: coverage says none, but never crash the run
        visited.add(nid)
        node = mapping[nid]
        reason = drop_reason(node)
        if reason is None:
            kept.append(nid)
            proj_children[anchor].append(nid)
            proj_children[nid] = []
            anchor = nid
        else:
            stats["drops_by_reason"][reason] += 1
        stack.extend((child, anchor) for child in reversed(node.get("children") or []))

    if not kept:
        return None, None  # nothing visible — skip this conversation

    # --- currNode: nearest kept ancestor of ChatGPT's current_node ("" → webui default)
    curr = conv.get("current_node")
    while curr and curr not in proj_children:
        curr = (mapping.get(curr) or {}).get("parent")
    curr_node = curr if (curr and curr != root_id) else ""

    # --- timestamps: ms, missing filled parent+1 (BFS ⇒ parent always resolved first)
    conv_created_ms = to_ms(conv.get("create_time")) or int(time.time() * 1000)
    ts = {root_id: conv_created_ms}
    proj_parent = {root_id: None}
    order = [root_id]
    queue = [root_id]
    while queue:
        pid = queue.pop(0)
        for cid in proj_children[pid]:
            proj_parent[cid] = pid
            m = mapping[cid]["message"]
            ts[cid] = to_ms(m.get("create_time")) or (ts[pid] + 1)
            if ts[cid] <= ts[pid]:
                ts[cid] = ts[pid] + 1  # keep child times monotonic vs parent
            order.append(cid)
            queue.append(cid)

    default_model = conv.get("default_model_slug")
    messages = [{
        "id": root_id, "convId": conv_id, "type": "root", "timestamp": ts[root_id],
        "role": "system", "content": "", "parent": None, "children": proj_children[root_id],
    }]
    for nid in order[1:]:
        m = mapping[nid]["message"]
        role = (m.get("author") or {}).get("role")
        out = {
            "id": nid, "convId": conv_id, "type": "text", "timestamp": ts[nid],
            "role": role, "content": render_content(m, stats),
            "parent": proj_parent[nid], "children": proj_children[nid],
        }
        if role == "user":
            out["extra"] = []
        else:
            metadata = m.get("metadata") or {}
            out["model"] = (metadata.get("model_slug") if isinstance(metadata, dict) else None) or default_model
        if proj_parent[nid] != root_id and role == mapping[proj_parent[nid]]["message"].get("author", {}).get("role"):
            stats["same_role_adjacent"] += 1
        messages.append(out)

    session = {
        "type": "session", "harness": HARNESS, "id": conv_id,
        "name": conv.get("title") or "Untitled",
        "lastModified": to_ms(conv.get("update_time")) or conv_created_ms,
        "currNode": curr_node, "thinkingEnabled": False,
    }
    return session, messages


def validate_projection(session, messages):
    """Contract invariants — raise on any violation so the file is quarantined, not written."""
    ids = [m["id"] for m in messages]
    if len(ids) != len(set(ids)):
        raise AssertionError("duplicate message ids")
    by_id = {m["id"]: m for m in messages}
    roots = [m for m in messages if m["parent"] is None]
    if len(roots) != 1 or roots[0]["type"] != "root" or messages[0] is not roots[0]:
        raise AssertionError("root invariant violated")
    for m in messages:
        if m["convId"] != session["id"]:
            raise AssertionError("convId mismatch")
        if not isinstance(m["content"], str) or not isinstance(m["timestamp"], int):
            raise AssertionError("content/timestamp type violation")
        if m["parent"] is not None:
            if m["parent"] not in by_id:
                raise AssertionError("dangling parent")
            if m["id"] not in by_id[m["parent"]]["children"]:
                raise AssertionError("parent/children asymmetry")
        for c in m["children"]:
            if c not in by_id or by_id[c]["parent"] != m["id"]:
                raise AssertionError("children/parent asymmetry")
    if session["currNode"] and session["currNode"] not in by_id:
        raise AssertionError("currNode not in tree")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", default=str(Path.home() / "Documents" / "AOS" / APP_NAME / "canonical" / "conversations_canonical.jsonl"))
    ap.add_argument("--output", default=None, help=f"output root (default ~/Documents/AOS/{APP_NAME})")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--conv-id", default=None, help="project only this conversation id (debug)")
    ap.add_argument("--name-prefix", default="🏛 ", help="prefix for session names (museum marker); '' to disable")
    args = ap.parse_args()

    out_root = Path(args.output).expanduser() if args.output else Path.home() / "Documents" / "AOS" / APP_NAME
    pieces_dir = out_root / "llamacpp"
    reports_dir = out_root / "reports"
    pieces_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    stats = {
        "drops_by_reason": Counter(),
        "dict_parts_rendered": Counter(),
        "unknown_dict_parts": Counter(),
        "file_attachment_notes": 0,
        "same_role_adjacent": 0,
    }
    totals = Counter()
    skipped_zero_visible = []
    rejects = []
    t0 = time.time()

    manifest_path = reports_dir / "manifest.jsonl"
    with open(manifest_path, "w", encoding="utf-8", newline="\n") as manifest:
        for line in open(Path(args.input).expanduser(), encoding="utf-8"):
            envelope = json.loads(line)
            conv = envelope["conversation"]
            conv_id = envelope["summary"]["id"]
            if args.conv_id and conv_id != args.conv_id:
                continue
            if args.limit is not None and totals["conversations_in"] >= args.limit:
                break
            totals["conversations_in"] += 1
            try:
                session, messages = project_conversation(conv, stats)
                if session is None:
                    skipped_zero_visible.append(conv_id)
                    continue
                session["name"] = f"{args.name_prefix}{session['name']}"
                validate_projection(session, messages)

                stamp = datetime.fromtimestamp(session["lastModified"] / 1000).strftime("%Y-%m-%d_%H-%M-%S")
                fname = f"{stamp}_conv_{conv_id[:8]}_{slugify(conv.get('title'))}.jsonl"
                fpath = pieces_dir / fname
                with open(fpath, "w", encoding="utf-8", newline="\n") as f:
                    f.write(jsonl_safe(json.dumps(session, ensure_ascii=False, separators=(",", ":"))) + "\n")
                    for m in messages:
                        f.write(jsonl_safe(json.dumps({"type": "message", "message": m}, ensure_ascii=False, separators=(",", ":"))) + "\n")

                totals["emitted"] += 1
                totals["messages_emitted"] += len(messages)
                totals["nodes_in"] += envelope["summary"]["n_nodes"]
                manifest.write(jsonl_safe(json.dumps({
                    "file": fname, "id": conv_id, "name": session["name"],
                    "n_nodes_in": envelope["summary"]["n_nodes"],
                    "n_messages_emitted": len(messages),
                    "currNode_set": bool(session["currNode"]),
                    "lastModified": session["lastModified"],
                }, ensure_ascii=False)) + "\n")
            except Exception as e:
                totals["rejected"] += 1
                rejects.append({"conversation_id": conv_id, "error": f"{type(e).__name__}: {e}"})

    report = {
        "schema": "museum.projection.v1",
        "version": VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "input": args.input,
        "totals": dict(totals),
        "duration_seconds": round(time.time() - t0, 1),
        "drops_by_reason": dict(stats["drops_by_reason"]),
        "dict_parts_rendered": dict(stats["dict_parts_rendered"]),
        "unknown_dict_parts": dict(stats["unknown_dict_parts"]),
        "file_attachment_notes": stats["file_attachment_notes"],
        "same_role_adjacent_pairs": stats["same_role_adjacent"],
        "skipped_zero_visible": skipped_zero_visible,
        "rejects": rejects,
    }
    report_path = reports_dir / "projection_report.json"
    with open(report_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(f"[pass_b] done in {report['duration_seconds']}s")
    print(f"  conversations: {totals['conversations_in']}  emitted: {totals['emitted']}  "
          f"skipped(zero visible): {len(skipped_zero_visible)}  rejected: {totals['rejected']}")
    print(f"  messages emitted: {totals['messages_emitted']} (from {totals['nodes_in']} source nodes)")
    print(f"  drops: {dict(stats['drops_by_reason'])}")
    print(f"  media rendered: {dict(stats['dict_parts_rendered'])}")
    print(f"  unknown dict parts: {dict(stats['unknown_dict_parts']) or 'none'}")
    print(f"  pieces: {pieces_dir}")
    print(f"  report: {report_path}")
    if rejects:
        print(f"  REJECTS: {rejects[:5]}{' …' if len(rejects) > 5 else ''}")


if __name__ == "__main__":
    main()
