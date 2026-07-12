# Projection rules — the edge-case catalog

Everything here was measured on a real 162MB / 916-conversation / 54,041-node export
(2026-07-12). Counts are that corpus; expect drift on other exports — that's what the
coverage report is for.

## Drop-reason priority (first match wins; count every drop)

1. `null_message` — mapping node with `message: null` (the root; 1 per conversation)
2. `role_system` — includes `user_editable_context` custom-instruction injections (2,945)
3. `role_tool` — tool outputs, browsing results, `sonic_webpage` voice-mode web cards (5,284)
4. `role_other` — future-proofing; unseen so far
5. `recipient_tool` — assistant→tool calls, `recipient != "all"`: python, dalle, canvas/canmore,
   web, bio/memory, plugins, research, computer-use… ~37 distinct recipients observed (2,375)
6. `hidden` — `metadata.is_visually_hidden_from_conversation: true`, includes
   `app_pairing_content` (952)
7. `weight_zero` — soft-deleted/deprioritized (49)
8. `content_type` — visible roles but non-visible types: `thoughts`, `reasoning_recap`,
   `code`, `execution_output`, `tether_browsing_display`, `tether_quote`,
   `computer_output`, `system_error` … (605)
9. `empty_content` — aborted/blank turns: no non-blank string part and no dict part (2,546)

Keep = survives all nine. Rewire kept children onto the nearest kept ancestor
(splice-and-rewire) with an **iterative** DFS following `children[]` order — recursion
blows Python's stack on 1,000+-node conversations, and order must be preserved because
the arrays are the sibling semantics.

## Content-type zoo (observed)

`text` 45,796 · `multimodal_text` 3,713 · `code` 1,091 · `tether_browsing_display` 629 ·
`tether_quote` 552 · `thoughts` 372 · `execution_output` 328 · `user_editable_context` 284 ·
`reasoning_recap` 233 · `sonic_webpage` 74 · `system_error` 41 · `computer_output` 6 ·
`app_pairing_content` 6 · `super_widget` 206 (2026-01 export; role=tool + weight=0 —
doubly auto-dropped; holds a `widgets` payload). Only `text` + `multimodal_text` are
museum-visible. New types WILL appear; triage each via the coverage report's sample
conversation ids before deciding, then record the decision here.

Exporter drift also happens at the conversation level: newer exports add keys to every
conversation object (2025-07→2026-01 added `context_scopes`, `is_read_only`,
`is_study_mode`, `owner`, `pinned_time`, `sugar_item_visible`). Harmless to the
projection (it reads mapping/title/times/current_node/default_model_slug only) but it
makes naive whole-object diffs scream "everything changed" — subdivide by
update_time + node count (see update_museum.py).

## Dict parts inside `content.parts` (exactly 4 kinds observed)

| kind | render |
|---|---|
| `audio_transcription` | **its `text` field, as normal content** — this is the user's/assistant's actual spoken words in voice chats; dropping it deletes the conversation |
| `image_asset_pointer` | `*[image attachment W×H]*` (binary lives outside the export) |
| `audio_asset_pointer` | `*[audio attachment]*` |
| `real_time_user_audio_video_asset_pointer` | `*[voice session attachment]*` |
| anything new | `*[attachment: kind]*` + count it as unknown in the report |

Join rendered pieces with `\n\n`. Also: `metadata.attachments` on user messages (file
uploads) → append `*[attached file: name]*` notes; the file bytes aren't in the export.

## Timestamps

- ChatGPT: float seconds, frequently `null` (1,298 nulls observed). Target: int ms.
- Fill nulls as parent+1 during a BFS of the projected tree (parent resolved first);
  clamp child > parent so paths stay monotonic.
- Conversation `create_time` seeds the root; `update_time` → `lastModified`.
- **Never use timestamps for ordering siblings** — that's `children[]`'s job.

## JSONL hygiene

- `json.dumps(…, ensure_ascii=False, separators=(",", ":"))` one object per line, `\n`
  newlines, UTF-8 no BOM.
- Escape `U+2028`, `U+2029`, `U+0085` in the serialized line (`jsonl_safe()`): they are
  legal raw inside JSON strings, but `splitlines()`-style readers treat them as line
  terminators and shatter records mid-string. The llama.cpp webui splits on `\n` only and
  would survive — other consumers won't. (119 lines carried them in the reference corpus.)
- ijson's default backend yields `Decimal` for numbers → `use_float=True`, plus a
  `default=` handler that turns stray Decimals into int-when-integral else float.

## Structural validation (run per conversation before writing; quarantine on failure)

- Exactly one root: `type == "root"`, `parent == null`, first line after the session.
- All message ids unique; `convId` uniform and equal to session id.
- Parent/children symmetry both directions; every referenced id exists.
- `currNode` empty or present in the tree.
- Every `content` a str; every `timestamp` an int.

## The falsification loop (how you know you're done)

- Pass A coverage report: `rejects == 0` and `unknown_content_types` all triaged.
- Pass B report: every dropped node counted under exactly one reason
  (`nodes_in == emitted + sum(drops)` must close to zero slack).
- Cross-check: Pass A's independent `n_visible_estimate` total == Pass B emitted
  messages − one root per conversation. The two passes implement the visibility rule
  separately; agreement to the exact message is the point.
- Determinism: re-running the whole chain reproduces identical counts (and identical
  filenames — they derive from conversation data, not wall clock).

## Museum semantics

- The `.jsonl` files on disk are the immutable source of truth; webui copies are
  disposable (re-import at will — import skips existing conversation ids).
- Continue = webui Fork (fresh uuids + `forkedFromConversationId`), never editing the
  imported original. Mark museum pieces visibly, e.g. session name prefix `🏛 `.
- Default output root is `~/Documents/AOS/ChatMuseum/` (`canonical/`, `llamacpp/`, `reports/`); every script takes `--output` / `--museum-root` to override.
- The raw export and every derived JSONL contain private conversations — gitignore them;
  only deliberately-benign fixtures belong in the repo's `contract/`.
