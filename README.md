# chatMuseum

Import your ChatGPT history into llama.cpp's webui — every conversation, every edit branch, intact and read-only.

ChatGPT's `conversations.json` export stores each conversation as a tree: every edit and every regeneration is a branch. Most importers flatten that tree and mangle your history into phantom forks. llama.cpp's webui happens to store conversations as the *same kind of tree*, so nothing needs to be flattened — chatMuseum converts between the two formats losslessly, at any export size, in seconds. Your archive becomes a set of read-only "museum pieces" you can browse locally and fork onto a local model whenever you want to continue one.

## Table of contents

- [What this does](#what-this-does)
- [Requirements](#requirements)
- [Install](#install)
- [Quick start](#quick-start)
- [Updating with a newer export](#updating-with-a-newer-export)
- [How it works](#how-it-works)
- [Gotchas](#gotchas)
- [What you can do with it](#what-you-can-do-with-it)
- [The Claude skill](#the-claude-skill)
- [Privacy](#privacy)
- [Contributing](#contributing)
- [License](#license)

## What this does

- Converts a ChatGPT export (`conversations.json`, any size — streamed one conversation at a time, ~2 s per 160 MB) into one `.jsonl` file per conversation in the llama.cpp webui's own import format
- Preserves the full branch tree: edits, regenerations, sibling order, timestamps, and per-message model attribution (`gpt-4o`, `o3`, …)
- Voice chats keep their spoken words as text; images and file uploads become inline placeholders (the binaries aren't in ChatGPT's export)
- Strips tool plumbing — web browsing chatter, code-execution internals, hidden system injections — so conversations read exactly the way ChatGPT displayed them
- Bulk import: one zip, one click in the webui; re-imports are idempotent (the webui dedupes by conversation id)
- Incremental updates: merge a newer export later — new and changed conversations are detected by exact comparison and packed into a small delta zip; conversations you deleted in ChatGPT stay in your archive
- Keeps a lossless canonical archive of everything, plus a coverage report that flags any content type it has never seen before

Tested on a real 274 MB / 1,400-conversation export: full pipeline ~20 s, zero conversations rejected.

## Requirements

- **Python 3.9+**, no other hard dependencies — a stdlib fallback parser is built in
- **`ijson`** (`pip install -r requirements.txt`) — optional but strongly recommended; the C-backend streamer is what makes a 160 MB export parse in ~2 s
- **A llama.cpp build whose webui has conversation Import/Export** (Settings → Conversations). Recent builds (2025+) have it; if yours doesn't, update llama.cpp.

## Install

```bash
git clone https://github.com/alman-os/chatMuseum
cd chatMuseum
pip install -r requirements.txt
```

Three scripts, no package to install, no config files.

## Quick start

**1.** Download your ChatGPT export: chatgpt.com → Settings → Data controls → Export data. You'll get an email with a zip; the file you want inside is `conversations.json`.

**2.** Extract the lossless archive (Pass A):

```bash
python pass_a_extract.py --input conversations.json --output ./museum
```

Check the run summary: it should say `rejected: 0`. If it lists unknown content types, the pipeline still works — see [Contributing](#contributing).

**3.** Project into llama.cpp format (Pass B):

```bash
python pass_b_project.py --input ./museum/canonical/conversations_canonical.jsonl --output ./museum
```

**4.** Zip the pieces — **from the terminal, not Finder.** macOS Finder's "Compress" hides `__MACOSX/._*.jsonl` entries inside the zip, and the webui's importer crashes on them with `Unexpected token NUL … "Mac OS X"`:

```bash
cd museum/llamacpp && zip -X ../museum.zip *.jsonl && cd ../..
```

**5.** Import: open the webui → Settings → Conversations → Import → pick `museum.zip` → confirm the selection dialog. Done — conversations land in the sidebar with their original dates.

**6.** To continue a conversation on your local model, use the webui's **Fork** action. Don't type into the imported original — that's the museum doctrine: files on disk are the source of truth, webui copies are disposable, forks are where new life happens. Forks even nest under their originals in the sidebar.

Imported session names get a `🏛` prefix so museum pieces are recognizable at a glance. Pass `--name-prefix ""` to Pass B to disable that.

## Updating with a newer export

Months later, download a fresh export and run:

```bash
python update_museum.py --new-export newer_conversations.json --museum-root ./museum
```

Every conversation is classified by exact comparison against your archive:

| class | meaning | what happens |
|---|---|---|
| new | wasn't in the archive | added, included in delta zip |
| content-changed | actually grew or changed | archive updated (old version kept in `superseded.jsonl`), included in delta zip |
| format-refresh | only ChatGPT's exporter schema changed | archive refreshed silently, nothing to import |
| identical | byte-for-byte same conversation | untouched |
| absent | you deleted it in ChatGPT | **kept** — the museum never deletes |

Then import the `*_museum_delta_*.zip` it prints. Two things worth knowing: re-running with the same export is a no-op (that's the built-in sanity check), and the webui skips conversation ids it already has — so a content-changed conversation only refreshes there if you delete its stale copy in the webui first. Your on-disk archive is always current regardless.

## How it works

Two passes, never one — that separation is the whole design:

- **Pass A** streams the export and writes one lossless JSON line per conversation, plus a coverage report (role/content-type histograms, structural checks, unknown-content-type samples). It throws nothing away and never dies mid-run: a malformed conversation goes to `rejects.jsonl` with its traceback instead of killing the batch.
- **Pass B** reduces each tree to what ChatGPT actually displayed — keeping user/assistant turns, splicing out tool and system nodes while re-wiring children to their nearest kept ancestor — and emits files matching the webui's own export format field-for-field. Sibling order comes from the tree's `children[]` arrays, never from timestamps (many are null; sorting by time is how other tools invented phantom forks).

The target format was reverse-engineered from the webui's own exports and its bundled import code, not from documentation. Details live in [docs/llamacpp-jsonl-contract.md](docs/llamacpp-jsonl-contract.md) (schema + importer behavior) and [docs/projection-rules.md](docs/projection-rules.md) (the full edge-case catalog with observed counts).

## Gotchas

- **Finder zips break the import** — covered in [Quick start](#quick-start) step 4; always `zip -X` from the terminal
- **Reasoning/"thinking" text and tool internals are dropped by design** — the museum shows what ChatGPT showed you. The lossless archive still has everything if you change your mind later
- **Images don't render** — ChatGPT's export doesn't include the binaries, so you get `*[image attachment 1024×1024]*` placeholders where they sat
- **Old exports differ from new ones** — ChatGPT's exporter adds fields over time; `update_museum.py` knows the difference between that and real conversation changes
- **Keep exports out of git** — the included `.gitignore` covers `conversations.json`, the `museum/` output, and zips; they all contain your personal history

## What you can do with it

- Resurrect old research threads and continue them on a local model, offline
- Keep a permanent, greppable archive of your ChatGPT history that survives account changes — it's all plain JSONL on disk
- Compare local models against your old prompts: fork the same museum piece with different models loaded
- Feed the per-conversation files to anything else that reads JSONL — the format is documented

## The Claude skill

If you use Claude (Code or Desktop), `chatgpt-export-llama-jsonl.skill` in this repo packages the whole workflow — including the edge-case catalog and importer knowledge — as an installable skill. Install it and ask Claude to "import my ChatGPT export into llama.cpp"; it knows the rest.

## Privacy

Everything runs locally. No network calls, no telemetry, no accounts. Your export and everything derived from it stay on your machine — and they contain your entire chat history, so treat the output folders like you'd treat the export itself. This repo ships no conversation data.

## Contributing

Issues and PRs welcome. The most valuable report: run Pass A and paste the `unknown_content_types` list from your coverage report — ChatGPT adds new content types regularly (`sonic_webpage`, `app_pairing_content`, and `super_widget` were all found this way), and each one needs a keep-or-drop decision. Also interesting: importers for other sources (Claude, Claude Code, Cursor) targeting the same canonical format. Contributions are accepted under the project license below.

## License

This project is source-available under the PolyForm Shield License 1.0.0.

You may read the source, learn from it, and contribute. You may not sell, repackage, white-label, or distribute competing versions of this tool without a commercial license.

Commercial licensing: business@alman-os.com

See [LICENSE.md](LICENSE.md).
