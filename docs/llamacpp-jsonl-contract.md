# llama.cpp webui conversation JSONL — contract + importer behavior

Ground truth is always a fresh export from the target webui build (create → branch by
editing → fork → export). This file records the schema as verified 2026-07-12 and the
importer mechanics as read from the served bundle. If reality diffs from this file,
reality wins — then update this file.

## File layout

One conversation per file. Line 1 = `session` object; every further line =
`{"type":"message","message":{…}}`. Filename convention (webui's own):

```
YYYY-MM-DD_HH-MM-SS_conv_<first-8-of-uuid>_<slug>.jsonl
```

`slug` = name lowercased, non-alphanumerics → `_`, ~20 chars max, trailing `_` stripped.

## Session line

```json
{"type":"session","harness":"llama.app","id":"<uuid>","name":"<title>",
 "lastModified":1783737502531,"currNode":"","thinkingEnabled":false}
```

| field | notes |
|---|---|
| `id` | conversation uuid; every message's `convId` must equal it |
| `lastModified` | **integer milliseconds** epoch |
| `currNode` | tip of default-rendered path; `""` = webui picks; populated value valid (set it to ChatGPT's mapped `current_node`) |
| `thinkingEnabled` | optional bool |
| `forkedFromConversationId` | optional; present only on webui-created forks |

## Message line (`message` object)

| field | notes |
|---|---|
| `id` | node uuid; only needs internal consistency (webui rewrites ids on fork) — keep ChatGPT's originals |
| `convId` | == session `id` on every message |
| `type` | `"root"` for the single root, `"text"` otherwise |
| `role` | `system` \| `user` \| `assistant` |
| `content` | plain string, rendered as markdown |
| `parent` | `null` only on root |
| `children` | ordered id array — **array order IS sibling order** |
| `timestamp` | integer milliseconds |
| `extra` | user messages: attachment list, e.g. `{"type":"TEXT","name":"Pasted","size":3727,"content":"…"}`; `[]` fine |
| `model` | assistant messages: string or null |
| `completionId`, `timings` | assistant, optional, local-generation bookkeeping — omit on imports |

Root shape: `{"type":"root","role":"system","content":"","parent":null, …}` — maps 1:1 to
ChatGPT's null-message mapping root.

## ChatGPT → llama.cpp field mapping

```
conversation_id      → session.id             title           → session.name
update_time × 1000   → session.lastModified   current_node    → session.currNode (nearest kept ancestor)
mapping node id      → message.id             parent/children → parent/children (order preserved)
author.role          → role                   create_time × 1000 → timestamp
metadata.model_slug  → model  (fallback conv.default_model_slug)
content.parts        → content (strings joined; dict parts rendered — see projection-rules.md)
```

ChatGPT timestamps are float **seconds** (sometimes null); target uses int **milliseconds**.

## Importer behavior (read from the served webui bundle)

`parseImportFile(file)`:
- Accept list: `.json`, `.jsonl`, `.zip`. **The picker takes ONE file per import** — zip
  is the designed bulk path ("Export … as a ZIP of JSONL files" / "Import … from a
  previously exported ZIP or JSONL file").
- Zip path: unzip in memory, parse **every entry whose name ends with `.jsonl`**
  (case-insensitive). This is why Finder's `__MACOSX/._name.jsonl` AppleDouble entries
  break it: they match the filter but contain binary (`00 05 16 07 … "Mac OS X"`).
  Build zips with CLI `zip -X archive.zip *.jsonl` from inside the folder.
- `parseSessionsJsonl(text)`: split on `"\n"`, skip blank lines, `JSON.parse` each line.
  A new `{"type":"session"}` line starts a new conversation → **one .jsonl may carry many
  concatenated sessions**. It strips `type` and `harness` from the session and keeps the
  rest verbatim. A `message` line before any `session` line is an error.
- `importConversations(items)`: for each conversation, if a conversation with the same
  `id` already exists it is **skipped** (console warning), otherwise inserted; messages
  written by `put`. Net effect: imports are idempotent by conversation id — safe to
  re-import the full archive after adding conversations.
- After parsing, the UI shows a selection dialog listing all parsed conversations; user
  confirms which to import.
- Fork (`forkConversation`): copies the resolved path to the chosen node with **fresh
  uuids**, sets `forkedFromConversationId` + `currNode`. The sidebar nests forks under
  their source conversation — which is what makes "museum piece + fork to continue" a
  first-class UX.

## Verification checklist before shipping

1. Emulate the importer: per file, `split("\n")` → `JSON.parse` each non-empty line →
   first record is a session → zero failures.
2. Session count == conversation count; message count == Pass A visible estimate + one
   root per conversation.
3. Shape-diff vs fresh fixtures: field names + JSON types per line kind identical
   (optional fields may be absent).
4. Zip audit: every entry ends `.jsonl`, no `__MACOSX`, no `._*` entries.
