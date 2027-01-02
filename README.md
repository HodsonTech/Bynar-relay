# Bynar Relay

Bynar Relay moves open-weight AI models from one storage device to another. For
example, from the internal SSD in your Mac to an external SSD, or back again.
It works on whole models, not loose files: it copies each model with its
revisions and files intact, checks the copy, and only then removes the original.

Named after the Bynars, who moved their central computer's AI to the Enterprise for safekeeping in *Star Trek: The Next Generation* ("11001001"). Like them, this keeps your models safe while they move.

A two-pane, Norton Commander-style browser for Hugging Face model caches.
The left pane is your internal hub folder, the right pane is a secondary
folder (usually on an external drive). Browse both as trees and copy or move
whole models between them.

![Bynar Relay: two panes of Hugging Face models](docs/screenshot.png)

## Requirements

- macOS or Linux (x86-64 or ARM) with Python 3.9 or newer.
- `huggingface_hub` (`pip3 install huggingface_hub`). Moves and deletes go through its cache API.
- A real terminal (it won't run with output piped)

## Install

```sh
./packaging/install.sh
```

This builds a single file and installs it as `bynartui` in `~/.local/bin`.
Then run it from any terminal:

```sh
bynartui
bynartui --external "/Volumes/SomeDrive/huggingface-cache"
bynartui --internal ~/.cache/huggingface/hub --external /Volumes/SomeDrive/hub
```

Re-run the install script after you update the code. To run without installing:
`python3 bynar_relay.py`.

- **Left pane** defaults to `~/.cache/huggingface/hub`.
- **Right pane** defaults to the first Hugging Face hub folder found on an attached
  volume. It searches `/Volumes` (macOS), `/media/<user>` and `/run/media/<user>`
  (Linux desktop automounts), and `/mnt`, looking for `huggingface-cache/hub`,
  `hub`, or `huggingface/hub`. It skips Macintosh HD and Time Machine. Press F2 to point either pane somewhere else.
  If the drive has no cache yet, F2 suggests `<drive>/huggingface-cache/hub`,
  and that folder is created on the first copy. Typing a bare drive path also
  uses that location.

## Keys

| Key | Action |
| --- | --- |
| Up / Down, PgUp / PgDn | move cursor |
| Enter or Right | expand folder |
| Left | collapse folder, or go up to the parent |
| Tab | switch panes |
| Space | tag a model (tagged models are used instead of the cursor's model) |
| F5 or `c` | copy to the other pane |
| F6 or `m` | move to the other pane (copy, verify byte for byte, then remove the original and everything it leaves in the cache) |
| F2 or `p` | change this pane's folder |
| F8 or `d` | delete the model and the shared blobs only it used (asks yes/no, then you type DELETE in all caps) |
| F9 or `g` | clean up ghosts: delete every incomplete model (the `!` ones) in this pane, with the same confirmations |
| `n` or F4 | add or edit a note for the model |
| `?` or F1 | flag legend |
| `r` | refresh |
| `q` or F10 | quit |

Every transfer asks for confirmation and checks free space first.

## Flags

Each model row has a column of flags before its name, in this order:

| Column | Flag | Meaning |
| --- | --- | --- |
| 1 | `!` (red) | incomplete: weight files are missing or not fully downloaded, so it can't be moved |
| 2 | `≡` (cyan) | an identical model exists in the other pane |
| 3 | `G` / `M` / `S` | format: GGUF, MLX (from the name), or safetensors |
| 4 | `N` (yellow) | the model has a note |

Tagged models show `*` in the first column. The bottom line spells out the selected model's flags in words, and `?` or F1 opens the full legend.

## Ghosts

A ghost is a model folder with no weight files. Ghost cleanup deletes entries that have no attached weights, and these are sometimes created just by browsing the model hub in Unsloth or similar apps, which fetch only a config or chat template. Ghosts are flagged `!`. Pressing F9 shows a popup listing them before anything is deleted. Press F9 (or `g`) to delete all ghosts in the active pane. It asks yes/no, then you type DELETE in all caps, like the normal delete. Ghosts on the other pane are not touched.

## Notes

Press `n` on a model to open a note editor over the pane, for a short note such as `new, lightweight, MoE, 145 tok/s`. Press F2 to save or Esc to cancel.
The note shows after the model name. Notes are saved to
`~/.config/bynar-relay/notes.json`, outside the Hugging Face cache, so Hugging
Face tools never see them. Notes stay on the Mac that wrote them; they don't
travel with the model.

## Safety

- Models with no weight files, or with missing weight files, are refused
  and nothing is copied.
- A copy is written to `<model>.partial`, with the real contents of every
  blob, and compared with the source by resolved content. It is renamed into
  place only after the comparison matches, and the Hugging Face cache must
  then see every revision and file in the copy.
- A move removes the original only after that verified copy succeeds. Each
  shared blob is compared byte for byte with the copy first. Removal then goes
  through the Hugging Face cache API, followed by the model folder and every
  shared blob file (with its `.refs` record) that no other model still uses.
  Nothing of the moved model is left on the source.
- If an identical model is already at the destination, it is skipped. If a
  *different* model with the same name is there, the transfer refuses and
  leaves it alone.
- Deleting a model needs two confirmations: yes/no, then typing `DELETE` in
  all caps. Delete and ghost cleanup use the same removal as a move, so they
  also remove shared blobs only that model used. Deleting does not remove the
  model's note.

## Shared blob folders

Some caches keep blob files in a shared `blobs/` folder at the top of the hub,
not inside each model. Models in those caches point into it. A copy carries the
real files, so the destination works on its own. A move or delete removes the
model folder and every shared blob file (with its `.refs` record) that only
that model used. Shared blobs that another model still uses stay, so that
model is unaffected. For a move, each shared blob is compared byte for byte
with the copy before anything is removed.

## Hugging Face note

Hugging Face tools find models through `HF_HOME` or the default cache folder.
If you move models out of the folder your tools read from, they will stop
seeing them. Check your shell profile for `HF_HOME` before moving anything.

## License

MIT. See [LICENSE](LICENSE).
