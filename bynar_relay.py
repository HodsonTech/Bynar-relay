#!/usr/bin/env python3
"""Bynar Relay: a two-pane, Norton Commander-style browser for Hugging Face
model caches. Left pane is the internal hub, right pane is the secondary
(external) hub. Browse both as trees; copy or move whole models across.

Every copy is verified file-by-file before a move removes the original.
Stdlib only (curses + pathlib).

Usage:
    bynar_relay.py
    bynar_relay.py --external /Volumes/Sandisk/huggingface-cache

Keys:
    Up/Down       move cursor          Enter / Right   expand folder
    Left          collapse / go up     Tab             switch pane
    Space         tag a model          F2 / p          change this pane's folder
    F5 / c        copy to other pane   F6 / m          move to other pane
    r             refresh              q / F10         quit
"""

import argparse
import curses
import json
import os
import shutil
import sys
import textwrap
import threading
import time
from pathlib import Path

try:
    from huggingface_hub import scan_cache_dir
except ImportError:  # main() prints a friendly message instead
    scan_cache_dir = None

DEFAULT_INTERNAL = Path.home() / ".cache" / "huggingface" / "hub"
_USER = os.environ.get("USER") or Path.home().name
# Where external drives appear: macOS /Volumes; Linux desktop automounts
# (/media/<user>, /run/media/<user>) and manual mounts (/mnt).
VOLUME_ROOTS = [
    Path("/Volumes"),
    Path("/media") / _USER,
    Path("/run/media") / _USER,
    Path("/mnt"),
]
SKIP_VOLUMES = {"Macintosh HD", "Time Machine", ".timemachine"}
# Where a hub folder usually lives on an external drive, relative to the volume.
CANDIDATE_SUBPATHS = ["huggingface-cache/hub", "hub", "huggingface/hub"]

# Short human notes per model (repo id -> note), kept outside the HF cache.
NOTES_PATH = Path.home() / ".config" / "bynar-relay" / "notes.json"
NOTES = {}


def load_notes():
    try:
        data = json.loads(NOTES_PATH.read_text())
        NOTES.clear()
        NOTES.update({str(k): str(v) for k, v in data.items()})
    except (OSError, ValueError):
        NOTES.clear()


def save_notes():
    NOTES_PATH.parent.mkdir(parents=True, exist_ok=True)
    NOTES_PATH.write_text(json.dumps(NOTES, indent=2, sort_keys=True) + "\n")


# Norton Commander palette: color pair ids
P_TEXT, P_BORDER, P_HEAD, P_SELECT, P_MENU, P_KEYNUM, P_KEYLBL, P_CURSOR = range(1, 9)
P_FLAG_N, P_FLAG_BANG, P_FLAG_EQ, P_FLAG_G, P_FLAG_M, P_FLAG_S = range(9, 15)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def human(n):
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


def pretty(model_dir):
    return model_dir.name.removeprefix("models--").replace("--", "/")


def tree_size(path):
    """Bytes of real files (symlinks are skipped; their targets live in blobs/)."""
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            p = os.path.join(root, name)
            if not os.path.islink(p):
                total += os.path.getsize(p)
    return total


def manifest(path):
    """Map of relative path -> what the file resolves to (kind, size, or broken).
    Symlinks are followed, so a copy that dereferences blobs compares equal."""
    out = {}
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, path)
            real = os.path.realpath(full)
            if os.path.isdir(real):
                out[rel] = ("dir", None)
            elif os.path.isfile(real):
                out[rel] = ("file", os.path.getsize(real))
            else:
                out[rel] = ("broken", os.readlink(full) if os.path.islink(full) else None)
    return out


def nearest_existing(path):
    p = path
    while not p.exists() and p != p.parent:
        p = p.parent
    return p


def list_volumes():
    """Attached external volumes (not the internal disk, not Time Machine)."""
    vols = []
    for root in VOLUME_ROOTS:
        if not root.is_dir():
            continue
        for vol in sorted(root.iterdir()):
            if vol.name in SKIP_VOLUMES or vol.is_symlink() or not vol.is_dir():
                continue
            vols.append(vol)
    return vols


def find_external_hubs():
    """Existing hub folders on attached volumes."""
    found = []
    for vol in list_volumes():
        for sub in CANDIDATE_SUBPATHS:
            hub = vol / sub
            if hub.is_dir():
                found.append(hub)
                break
    return found


def is_volume_root(path):
    return any(path.parent == root for root in VOLUME_ROOTS)


def normalize_hub(path):
    """Accept a hub folder, the cache folder that contains hub/, or a bare
    volume (new cache goes in <volume>/huggingface-cache/hub)."""
    path = path.expanduser()
    if is_volume_root(path):
        return path / "huggingface-cache" / "hub"
    if path.name != "hub" and (path / "hub").is_dir():
        return path / "hub"
    return path


def copy_verified(src, dst_hub):
    """Copy one model into dst_hub. Returns 'copied', or 'skipped' if an
    identical copy already exists. Raises if verification fails."""
    dst = dst_hub / src.name
    if dst.exists():
        if manifest(src) == manifest(dst):
            return "skipped"
        raise RuntimeError(
            f"{pretty(src)} already exists at the destination and differs; "
            "remove it there first"
        )
    tmp = dst_hub / (src.name + ".partial")
    if tmp.exists():
        shutil.rmtree(tmp)
    shutil.copytree(src, tmp, symlinks=True)
    # Blobs may point into a shared store elsewhere in the hub; the copy must
    # carry the real contents so the destination works on its own.
    blobs_src, blobs_tmp = src / "blobs", tmp / "blobs"
    if blobs_src.is_dir():
        for name in os.listdir(blobs_src):
            if (blobs_src / name).is_symlink():
                real = os.path.realpath(blobs_src / name)
                if not os.path.isfile(real):
                    shutil.rmtree(tmp)
                    raise RuntimeError(f"{pretty(src)}: blob {name} is missing; nothing copied")
                staged = blobs_tmp / (name + ".materialize")
                shutil.copyfile(real, staged)
                os.replace(staged, blobs_tmp / name)
    if manifest(src) != manifest(tmp):
        shutil.rmtree(tmp)
        raise RuntimeError(f"verification failed for {pretty(src)}; nothing removed")
    os.rename(tmp, dst)
    return "copied"


def cache_repo(hub, name):
    """The Hugging Face cache's view of one model folder, or None."""
    for repo in scan_cache_dir(hub).repos:
        if Path(repo.repo_path).name == name:
            return repo
    return None


WEIGHT_SUFFIXES = (".safetensors", ".gguf", ".bin", ".pt", ".npz")


def has_weights(repo):
    """True if any file in the repo looks like model weights."""
    return any(f.file_name.endswith(WEIGHT_SUFFIXES)
               for rev in repo.revisions for f in rev.files)


def missing_weights(repo):
    """Files whose blob is absent (dangling symlinks)."""
    return sorted({f.file_name for rev in repo.revisions
                   for f in rev.files if not f.blob_path.exists()})


def shared_blobs_of(src_hub, repo):
    """Files in the hub's shared blob store that this model uses:
    {real path in the store: the model's own blob name}. The model's blobs/
    folder holds symlinks into the store, and a copy names its files that way."""
    store = Path(os.path.realpath(src_hub / "blobs"))
    out = {}
    for rv in repo.revisions:
        for f in rv.files:
            real = Path(os.path.realpath(f.blob_path))
            if real.is_file() and real.is_relative_to(store):
                out[real] = f.blob_path.name
    return out


def referenced_blobs(hub):
    """Every real blob path that some model in this hub still points to."""
    used = set()
    for r in scan_cache_dir(hub).repos:
        for rv in r.revisions:
            for f in rv.files:
                used.add(Path(os.path.realpath(f.blob_path)))
    return used


def same_bytes(a, b):
    """True if files a and b hold identical bytes (full read, no shortcuts)."""
    if os.path.getsize(a) != os.path.getsize(b):
        return False
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            ca, cb = fa.read(8 << 20), fb.read(8 << 20)
            if ca != cb:
                return False
            if not ca:
                return True


def delete_models_fully(hub, repos):
    """Remove whole models from a hub: their snapshots, unshared blobs, the
    model folder itself, and every shared blob file they used (with its .refs
    record) that no other model in the hub still uses."""
    shared = {}
    for r in repos:
        shared.update(shared_blobs_of(hub, r))
    hashes = [rv.commit_hash for r in repos for rv in r.revisions]
    scan_cache_dir(hub).delete_revisions(*hashes).execute()
    for r in repos:
        folder = Path(r.repo_path)
        if folder.exists():
            shutil.rmtree(folder)
    still = referenced_blobs(hub)
    for real in shared:
        if real in still:
            continue
        for path in (real, real.with_name(real.name + ".refs")):
            if path.exists():
                path.unlink()


def transfer_model(src_hub, dst_hub, name, move):
    """Copy one whole model, using the Hugging Face cache as the authority.
    Refuses incomplete models. For a move, the original is removed only after
    the destination is confirmed byte-for-byte: first through the cache's own
    delete (model folder and its unshared blobs), then the shared blob files
    this model alone used, with their .refs records. Nothing is left behind."""
    repo = cache_repo(src_hub, name)
    if repo is None:
        raise RuntimeError("the Hugging Face cache cannot read this model (files missing?); nothing copied")
    if not has_weights(repo):
        raise RuntimeError("no weight files in this model (looks incomplete); nothing copied")
    gone = missing_weights(repo)
    if gone:
        raise RuntimeError(f"{len(gone)} file(s) missing on the source (e.g. {gone[0]}); nothing copied")
    hashes = {rv.commit_hash for rv in repo.revisions}
    shared = shared_blobs_of(src_hub, repo)
    result = copy_verified(Path(repo.repo_path), dst_hub)
    copied = cache_repo(dst_hub, name)
    if (copied is None or missing_weights(copied)
            or {rv.commit_hash for rv in copied.revisions} != hashes):
        raise RuntimeError("the cache does not see a complete copy at the destination; original kept")
    if not move:
        return result

    # Byte-compare every shared blob against the destination's materialized copy
    # before anything on the source is removed.
    dst_blobs = dst_hub / name / "blobs"
    for real, blob in shared.items():
        if not same_bytes(real, dst_blobs / blob):
            raise RuntimeError(f"{blob}: destination copy differs from the source; original kept")

    delete_models_fully(src_hub, [repo])
    return result


# --------------------------------------------------------------------------
# pane: one hub folder shown as an expandable tree
# --------------------------------------------------------------------------

class Pane:
    """One hub folder, listed through the Hugging Face cache API: models show
    by repo name (e.g. Org/Name), and expanding one shows its files."""

    def __init__(self, label, root):
        self.label = label
        self.root = Path(root) if root else None
        self.expanded = set()
        self.tagged = set()       # model folders tagged with Space
        self.rows = []            # (path, depth, is_dir)
        self.labels = {}          # path -> text shown in the list
        self.repos = {}           # model folder path -> cache repo info
        self.flags = {}           # model folder path -> flag info
        self.cursor = 0
        self.top = 0

    def set_root(self, root):
        self.root = root
        self.expanded.clear()
        self.tagged.clear()
        self.cursor = self.top = 0
        self.refresh()

    def refresh(self):
        self.rows = []
        self.labels = {}
        self.repos = {}
        self.flags = {}
        if self.root and self.root.is_dir():
            try:
                info = scan_cache_dir(self.root)
            except Exception:
                info = None
            for repo in sorted(info.repos if info else [], key=lambda r: r.repo_id.lower()):
                rp = Path(repo.repo_path)
                self.repos[rp] = repo
                label = repo.repo_id
                if NOTES.get(repo.repo_id):
                    label += f"  -- {NOTES[repo.repo_id]}"
                if repo.repo_type != "model":
                    label += f"  [{repo.repo_type}]"
                self.labels[rp] = label
                self.flags[rp] = {
                    "repo_id": repo.repo_id,
                    "incomplete": bool(missing_weights(repo)) or not has_weights(repo),
                    "fmt": model_format(repo),
                }
                self.rows.append((rp, 0, True))
                if rp in self.expanded:
                    for fp, name in repo_files(repo):
                        self.labels[fp] = name
                        self.rows.append((fp, 1, False))
        self.cursor = min(self.cursor, max(len(self.rows) - 1, 0))

    def current(self):
        return self.rows[self.cursor] if self.rows else None

    def name_of(self, path):
        return self.labels.get(path, path.name)

    def model_of(self, path):
        """The model folder that contains path, or None."""
        if path in self.repos:
            return path
        if not self.root:
            return None
        try:
            parts = path.relative_to(self.root).parts
        except ValueError:
            return None
        if parts and parts[0].startswith("models--"):
            return self.root / parts[0]
        return None

    def size_of(self, model_dir):
        repo = self.repos.get(model_dir)
        return repo.size_on_disk if repo else tree_size(model_dir)

    def toggle_expand(self, path):
        if path in self.expanded:
            self.expanded.discard(path)
        else:
            self.expanded.add(path)
        self.refresh()

    def collapse_or_parent(self):
        row = self.current()
        if not row:
            return
        path, depth, isdir = row
        if isdir and path in self.expanded:
            self.expanded.discard(path)
            self.refresh()
            return
        for i in range(self.cursor - 1, -1, -1):
            if self.rows[i][1] < depth:
                self.cursor = i
                return

    def targets(self):
        """Models to act on: tagged ones if any, else the model under the cursor."""
        if self.tagged:
            return sorted(self.tagged)
        row = self.current()
        if not row:
            return []
        m = self.model_of(row[0])
        return [m] if m else []


def model_format(repo):
    """G = GGUF, M = MLX (by name), S = safetensors, '' = unknown."""
    names = [f.file_name for rev in repo.revisions for f in rev.files]
    if any(n.endswith(".gguf") for n in names):
        return "G"
    if "mlx" in repo.repo_id.lower():
        return "M"
    if any(n.endswith(".safetensors") for n in names):
        return "S"
    return ""


FLAG_LEGEND = [
    "!   INCOMPLETE: weight files are missing or not fully downloaded",
    "\u2261   SAME MODEL is also in the other pane",
    "G   GGUF format",
    "M   MLX format (name contains mlx)",
    "S   SAFETENSORS format (standard Hugging Face weights)",
    "N   has a NOTE (press n to read or edit it)",
    "*   TAGGED for copy, move or delete (Space to tag)",
]


def describe_flags(info, other_ids):
    """Plain-words version of a model's flags, for the bottom line."""
    if info is None:
        return ""
    words = []
    if info["incomplete"]:
        words.append("[INCOMPLETE]")
    if info["repo_id"] in other_ids:
        words.append("[SAME MODEL ON OTHER PANE]")
    fmt = {"G": "GGUF", "M": "MLX", "S": "SAFETENSORS"}.get(info["fmt"])
    if fmt:
        words.append(f"[{fmt}]")
    if NOTES.get(info["repo_id"]):
        words.append("[NOTE]")
    return " ".join(words)


def repo_files(repo):
    """(path, name) for each file in the repo's main revision (or the newest)."""
    rev = repo.refs.get("main") or max(repo.revisions, key=lambda r: r.last_modified, default=None)
    if rev is None:
        return []
    out = []
    for f in rev.files:
        rel = f.file_path.relative_to(rev.snapshot_path)
        out.append((f.file_path, str(rel)))
    return sorted(out, key=lambda x: x[1].lower())


# --------------------------------------------------------------------------
# the curses UI
# --------------------------------------------------------------------------

class App:
    def __init__(self, stdscr, internal, external):
        self.scr = stdscr
        self.panes = [Pane("INTERNAL", internal), Pane("EXTERNAL", external)]
        self.active = 0
        self.message = "Tab switches panes. F5/c copies, F6/m moves, Space tags, q quits."
        self.touched = set()      # hub folders that received models this session
        for p in self.panes:
            p.refresh()

    @property
    def cur(self):
        return self.panes[self.active]

    @property
    def other(self):
        return self.panes[1 - self.active]

    # ---- drawing -------------------------------------------------------

    def init_colors(self):
        if not curses.has_colors():
            return
        curses.start_color()
        blue, cyan, yellow = curses.COLOR_BLUE, curses.COLOR_CYAN, curses.COLOR_YELLOW
        white, black = curses.COLOR_WHITE, curses.COLOR_BLACK
        curses.init_pair(P_TEXT, white, blue)
        curses.init_pair(P_BORDER, cyan, blue)
        curses.init_pair(P_HEAD, yellow, blue)
        curses.init_pair(P_SELECT, black, cyan)
        curses.init_pair(P_MENU, black, cyan)
        curses.init_pair(P_KEYNUM, black, cyan)
        curses.init_pair(P_KEYLBL, white, black)
        curses.init_pair(P_CURSOR, white, white)  # solid white block cursor
        # flag cells: dark letter on a bright background (bright colors when available)
        bright = curses.COLORS >= 16
        def col(base, hi):
            return hi if bright else base
        curses.init_pair(P_FLAG_N, black, col(yellow, 11))     # post-it
        curses.init_pair(P_FLAG_BANG, white, col(curses.COLOR_RED, 9))
        curses.init_pair(P_FLAG_EQ, black, col(cyan, 14))
        curses.init_pair(P_FLAG_G, black, col(curses.COLOR_GREEN, 10))
        curses.init_pair(P_FLAG_M, black, col(curses.COLOR_MAGENTA, 13))
        curses.init_pair(P_FLAG_S, black, col(white, 15))

    def _box(self, y0, x0, y1, x1, title, active):
        w = x1 - x0 + 1
        border = curses.color_pair(P_BORDER) | curses.A_BOLD
        self._put(y0, x0, "\u2554" + "\u2550" * (w - 2) + "\u2557", w, border)
        for y in range(y0 + 1, y1):
            self._put(y, x0, "\u2551", 1, border)
            self._put(y, x1, "\u2551", 1, border)
        self._put(y1, x0, "\u255a" + "\u2550" * (w - 2) + "\u255d", w, border)
        label = f" {title} "[:max(w - 6, 0)]
        attr = (curses.color_pair(P_HEAD) | curses.A_BOLD) if active else curses.color_pair(P_TEXT)
        self._put(y0, x0 + 2, label, len(label), attr)

    def draw(self):
        scr = self.scr
        scr.erase()
        h, w = scr.getmaxyx()
        if h < 8 or w < 40:
            self._put(0, 0, "Terminal too small", w - 1)
            scr.refresh()
            return
        half = w // 2
        y0, y1 = 1, h - 3
        # menu bar
        self._put(0, 0, " Bynar Relay".ljust(w)[:w - 1], w - 1, curses.color_pair(P_MENU))
        for i, p in enumerate(self.panes):
            x0 = 0 if i == 0 else half
            x1 = half - 1 if i == 0 else w - 1
            inner_x = x0 + 1
            inner_w = x1 - x0 - 1
            title = f"{p.label}: {p.root or '(no folder - press F2)'}"
            self._box(y0, x0, y1, x1, title, i == self.active)
            # column header
            # rows: tag, then flag columns (! = ≡ format N), a gap, arrow, then the name
            head = ("        Name").ljust(max(inner_w - 12, 1)) + "Size".rjust(12)
            self._put(y0 + 1, inner_x, head[:inner_w], inner_w,
                      curses.color_pair(P_HEAD) | curses.A_BOLD)
            # list area
            list_top = y0 + 2
            other = self.panes[1 - i]
            other_ids = {rp_repo.repo_id for rp_repo in other.repos.values()}
            body = max(y1 - 1 - list_top, 1)
            if p.cursor < p.top:
                p.top = p.cursor
            if p.cursor >= p.top + body:
                p.top = p.cursor - body + 1
            for r in range(body):
                idx = p.top + r
                if idx >= len(p.rows):
                    break
                path, depth, isdir = p.rows[idx]
                marker = ("v " if path in p.expanded else "> ") if isdir else "  "
                tag = "*" if path in p.tagged else " "
                size = human(p.size_of(path)) if path in p.repos else ""
                text = f"{tag}     {'  ' * depth}{marker}{p.name_of(path)}"
                name_w = max(inner_w - 13, 1)
                line = f"{text[:name_w]:<{name_w}} {size:>12}"[:inner_w]
                if i == self.active and idx == p.cursor:
                    attr = curses.color_pair(P_SELECT)
                elif path in p.tagged:
                    attr = curses.color_pair(P_HEAD) | curses.A_BOLD
                elif isdir:
                    attr = curses.color_pair(P_TEXT) | curses.A_BOLD
                else:
                    attr = curses.color_pair(P_TEXT)
                self._put(list_top + r, inner_x, line.ljust(inner_w), inner_w, attr)
                info = p.flags.get(path)
                if info is not None:
                    cells = []
                    if info["incomplete"]:
                        cells.append((1, "!", P_FLAG_BANG))
                    if info["repo_id"] in other_ids:
                        cells.append((2, "\u2261", P_FLAG_EQ))
                    if info["fmt"]:
                        cells.append((3, info["fmt"], {"G": P_FLAG_G, "M": P_FLAG_M, "S": P_FLAG_S}[info["fmt"]]))
                    if NOTES.get(info["repo_id"]):
                        cells.append((4, "N", P_FLAG_N))
                    for col, ch, pair in cells:
                        self._put(list_top + r, inner_x + col, ch, 1,
                                  curses.color_pair(pair) | curses.A_BOLD)
            # info line inside the bottom of the pane
            free = ""
            if p.root and p.root.exists():
                free = f"free {human(shutil.disk_usage(p.root).free)}"
            left = ""
            if p.rows:
                cur_path = p.rows[p.cursor][0]
                left = cur_path.name if cur_path not in p.repos else p.repos[cur_path].repo_id
                if i == self.active:
                    words = describe_flags(p.flags.get(cur_path), other_ids)
                    if words:
                        left += "  " + words
            room = max(inner_w - len(free) - 2, 0)
            info = (" " + left)[:room].ljust(room) + " " + free if free else " " + left
            self._put(y1 - 1, inner_x, info[:inner_w].ljust(inner_w), inner_w,
                      curses.color_pair(P_HEAD) | curses.A_BOLD)
        # message line
        self._put(h - 2, 0, self.message.ljust(w)[:w - 1], w - 1,
                  curses.color_pair(P_HEAD) | curses.A_BOLD)
        # function-key bar
        keys = [("2", "Path"), ("4", "Note"), ("5", "Copy"), ("6", "Move"), ("8", "Delete"),
                ("9", "Ghosts"), ("Spc", "Tag"), ("r", "Refresh"), ("?", "Legend"), ("10", "Quit")]
        x = 0
        for num, label in keys:
            if x >= w - 1:
                break
            self._put(h - 1, x, num, len(num), curses.color_pair(P_KEYNUM))
            x += len(num)
            seg = label.ljust(max(8 - len(num), len(label)))
            self._put(h - 1, x, seg, len(seg), curses.color_pair(P_KEYLBL))
            x += len(seg)
        self._put(h - 1, x, " " * max(w - x - 1, 0), max(w - x - 1, 0),
                  curses.color_pair(P_KEYLBL))
        scr.bkgd(" ", curses.color_pair(P_TEXT))
        scr.refresh()

    def _put(self, y, x, text, width, attr=0):
        try:
            self.scr.addnstr(y, x, text, width, attr)
        except curses.error:
            pass

    # ---- prompts -------------------------------------------------------

    def prompt(self, text, default="", initial=""):
        """Line prompt on the message row. Enter accepts (or the default),
        Escape cancels and returns None, Backspace edits."""
        h, w = self.scr.getmaxyx()
        buf = list(initial)
        curses.curs_set(1)
        try:
            while True:
                line = text + " " + "".join(buf)
                self._put(h - 2, 0, line.ljust(w)[:w - 1], w - 1, curses.A_REVERSE)
                self.scr.move(h - 2, min(len(line), w - 2))
                self.scr.refresh()
                ch = self.scr.getch()
                if ch == 27:
                    return None
                if ch in (10, 13, curses.KEY_ENTER):
                    return "".join(buf).strip() or default
                if ch in (curses.KEY_BACKSPACE, 127, 8):
                    if buf:
                        buf.pop()
                elif 32 <= ch < 127:
                    buf.append(chr(ch))
        finally:
            curses.curs_set(0)

    def confirm(self, text):
        return (self.prompt(text + " [y/N]") or "").lower().startswith("y")

    def _sweep(self, frame):
        """Solid white block sliding across three dots on the message row."""
        h, w = self.scr.getmaxyx()
        x = w - 10
        pos = (0, 1, 2, 1)[frame % 4]
        for k in range(3):
            if k == pos:
                self._put(h - 2, x + k * 2, " ", 1, curses.color_pair(P_CURSOR))
            else:
                self._put(h - 2, x + k * 2, ".", 1,
                          curses.color_pair(P_HEAD) | curses.A_BOLD)

    def delete_models(self):
        p = self.cur
        chosen = [p.repos[m] for m in p.targets() if m in p.repos]
        if not chosen:
            self.message = "Nothing to delete: move the cursor onto a model, or tag some."
            return
        names = [r.repo_id for r in chosen]
        size = sum(r.size_on_disk for r in chosen)
        if not self.confirm(f"DELETE {len(chosen)} model(s), {human(size)}, from {p.label}?"):
            self.message = "Delete cancelled."
            return
        required = "DELETE"
        typed = self.prompt("Type DELETE (all caps) to confirm:", "")
        if typed is None or typed != required:
            self.message = "Confirmation did not match. Nothing deleted."
            return
        try:
            info = scan_cache_dir(p.root)
            fresh = [r for r in info.repos if r.repo_id in names]
            hashes = [rv.commit_hash for r in fresh for rv in r.revisions]
            if len(fresh) != len(names) or not hashes:
                self.message = "The cache cannot read one of these models, so nothing was deleted."
                return
            delete_models_fully(p.root, fresh)
            self.message = f"Deleted {len(fresh)} model(s)."
        except Exception as e:
            self.message = f"Delete failed: {e}. Nothing else was touched."
        p.tagged.clear()
        for pane in self.panes:
            pane.refresh()

    def _popup_box(self, title, lines):
        """Draw a centred box of plain text lines and wait for a key."""
        self.draw()
        h, w = self.scr.getmaxyx()
        lines = lines + ["", "Press any key to continue."]
        bw = min(max(len(s) for s in lines) + 4, w - 2)
        bh = min(len(lines) + 2, h - 2)
        bx, by = max((w - bw) // 2, 0), max((h - bh) // 2, 0)
        fill = curses.color_pair(P_TEXT)
        border = curses.color_pair(P_BORDER) | curses.A_BOLD
        for y in range(by, by + bh):
            self._put(y, bx, " " * bw, bw, fill)
        self._put(by, bx, "\u2554" + "\u2550" * (bw - 2) + "\u2557", bw, border)
        for y in range(by + 1, by + bh - 1):
            self._put(y, bx, "\u2551", 1, border)
            self._put(y, bx + bw - 1, "\u2551", 1, border)
        self._put(by + bh - 1, bx, "\u255a" + "\u2550" * (bw - 2) + "\u255d", bw, border)
        self._put(by, bx + 2, f" {title} ", len(title) + 2, curses.color_pair(P_HEAD) | curses.A_BOLD)
        for k, s in enumerate(lines[:bh - 2]):
            self._put(by + 1 + k, bx + 2, s, bw - 4, fill)
        self.scr.refresh()
        self.scr.getch()

    def clean_ghosts(self):
        """Delete every incomplete model (the '!' flag) in the active pane."""
        p = self.cur
        ghosts = [r for rp, r in p.repos.items() if p.flags.get(rp, {}).get("incomplete")]
        if not ghosts:
            self.message = "No ghosts: every model in this pane has its weight files."
            return
        names = sorted(r.repo_id for r in ghosts)
        size = sum(r.size_on_disk for r in ghosts)
        self._popup_box(f"Ghosts in {p.label}", [
            "Ghosts are model folders with no weight files.",
            "They are often left behind by browsing the model hub",
            "in Unsloth or similar apps.",
            "",
            *[f"  {n}" for n in names[:12]],
            *([f"  ...and {len(names) - 12} more"] if len(names) > 12 else []),
            "",
            f"{len(names)} ghost(s), {human(size)} in total. Next you confirm, then type DELETE.",
        ])
        if not self.confirm(f"DELETE {len(ghosts)} incomplete model(s), {human(size)}, from {p.label}?"):
            self.message = "Ghost cleanup cancelled."
            return
        typed = self.prompt("Type DELETE (all caps) to confirm:", "")
        if typed is None or typed != "DELETE":
            self.message = "Confirmation did not match. Nothing deleted."
            return
        try:
            info = scan_cache_dir(p.root)
            fresh = [r for r in info.repos if r.repo_id in names]
            hashes = [rv.commit_hash for r in fresh for rv in r.revisions]
            if len(fresh) != len(names) or not hashes:
                self.message = "The cache cannot read one of these models, so nothing was deleted."
                return
            delete_models_fully(p.root, fresh)
            self.message = f"Deleted {len(fresh)} ghost(s): {', '.join(names[:3])}{' ...' if len(names) > 3 else ''}"
        except Exception as e:
            self.message = f"Ghost cleanup failed: {e}. Nothing else was touched."
        p.tagged.clear()
        for pane in self.panes:
            pane.refresh()

    def _note_popup(self, repo_id, text):
        """Draw the note editor as a box centred in the active pane."""
        h, w = self.scr.getmaxyx()
        half = w // 2
        x0, x1 = (0, half - 1) if self.active == 0 else (half, w - 1)
        pane_w = x1 - x0 + 1
        pw = min(pane_w - 4, 60)
        ph = min(max(h - 8, 6), 14)
        px = x0 + (pane_w - pw) // 2
        py = max((h - ph) // 2, 1)
        fill = curses.color_pair(P_TEXT)
        border = curses.color_pair(P_BORDER) | curses.A_BOLD
        for y in range(py, py + ph):
            self._put(y, px, " " * pw, pw, fill)
        self._put(py, px, "\u2554" + "\u2550" * (pw - 2) + "\u2557", pw, border)
        for y in range(py + 1, py + ph - 1):
            self._put(y, px, "\u2551", 1, border)
            self._put(y, px + pw - 1, "\u2551", 1, border)
        self._put(py + ph - 1, px, "\u255a" + "\u2550" * (pw - 2) + "\u255d", pw, border)
        title = f" Note: {repo_id} "[:max(pw - 4, 0)]
        self._put(py, px + 2, title, len(title), curses.color_pair(P_HEAD) | curses.A_BOLD)
        inner_w = max(pw - 4, 1)
        lines = []
        for logical in text.split("\n"):
            lines.extend(textwrap.wrap(logical, inner_w, drop_whitespace=False,
                                       break_on_hyphens=False) or [""])
        rows = max(ph - 4, 1)
        visible = lines[-rows:]
        for k, ln in enumerate(visible):
            self._put(py + 1 + k, px + 2, ln, inner_w, fill)
        hint = "Enter newline   F2 save   Esc cancel"
        self._put(py + ph - 2, px + 2, hint[:inner_w], inner_w, fill)
        try:
            curses.curs_set(1)
            self.scr.move(py + 1 + len(visible) - 1, min(px + 2 + len(visible[-1]), px + pw - 3))
        except curses.error:
            pass
        self.scr.refresh()

    def show_legend(self):
        lines = FLAG_LEGEND + ["", "Press any key to close."]
        self.draw()
        h, w = self.scr.getmaxyx()
        bw = min(max(len(s) for s in lines) + 4, w - 2)
        bh = len(lines) + 2
        bx, by = max((w - bw) // 2, 0), max((h - bh) // 2, 0)
        fill = curses.color_pair(P_TEXT)
        border = curses.color_pair(P_BORDER) | curses.A_BOLD
        for y in range(by, by + bh):
            self._put(y, bx, " " * bw, bw, fill)
        self._put(by, bx, "\u2554" + "\u2550" * (bw - 2) + "\u2557", bw, border)
        for y in range(by + 1, by + bh - 1):
            self._put(y, bx, "\u2551", 1, border)
            self._put(y, bx + bw - 1, "\u2551", 1, border)
        self._put(by + bh - 1, bx, "\u255a" + "\u2550" * (bw - 2) + "\u255d", bw, border)
        self._put(by, bx + 2, " Flag legend ", 14, curses.color_pair(P_HEAD) | curses.A_BOLD)
        key_pairs = {"!": P_FLAG_BANG, "\u2261": P_FLAG_EQ, "G": P_FLAG_G,
                     "M": P_FLAG_M, "S": P_FLAG_S, "N": P_FLAG_N}
        for k, s in enumerate(lines):
            if s and s[0] in key_pairs:
                # same colored cell as in the list
                self._put(by + 1 + k, bx + 2, s[0], 1,
                          curses.color_pair(key_pairs[s[0]]) | curses.A_BOLD)
                self._put(by + 1 + k, bx + 3, s[1:], bw - 5, fill)
            elif s and s[0] == "*":
                self._put(by + 1 + k, bx + 2, "*", 1, curses.color_pair(P_HEAD) | curses.A_BOLD)
                self._put(by + 1 + k, bx + 3, s[1:], bw - 5, fill)
            else:
                self._put(by + 1 + k, bx + 2, s, bw - 4, fill)
        self.scr.refresh()
        self.scr.getch()

    def edit_note(self):
        p = self.cur
        row = p.current()
        model = p.model_of(row[0]) if row else None
        repo = p.repos.get(model) if model else None
        if repo is None:
            self.message = "Move the cursor onto a model to add a note."
            return
        text = NOTES.get(repo.repo_id, "")
        try:
            while True:
                self.draw()
                self._note_popup(repo.repo_id, text)
                ch = self.scr.getch()
                if ch == 27:
                    self.message = "Note unchanged."
                    return
                if ch == curses.KEY_F2:
                    break
                if ch in (10, 13, curses.KEY_ENTER):
                    text += "\n"
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    text = text[:-1]
                elif 32 <= ch < 127:
                    text += chr(ch)
        finally:
            try:
                curses.curs_set(0)
            except curses.error:
                pass
        text = text.strip()
        if text:
            NOTES[repo.repo_id] = text
            self.message = f"Note saved for {repo.repo_id}."
        else:
            NOTES.pop(repo.repo_id, None)
            self.message = f"Note cleared for {repo.repo_id}."
        try:
            save_notes()
        except OSError as e:
            self.message = f"Could not save notes: {e}"
        for pane in self.panes:
            pane.refresh()

    def change_path(self):
        default = ""
        if self.cur is self.panes[1]:
            found = find_external_hubs()
            vols = list_volumes()
            if found:
                default = str(found[0])
            elif vols:
                default = str(vols[0] / "huggingface-cache" / "hub")
        label = f"Folder for {self.cur.label}"
        if default:
            label += f" [Enter = {default}]"
        answer = self.prompt(label + ":", default)
        if answer is None:
            self.message = "Cancelled."
            return
        if not answer:
            self.message = "Path unchanged."
            return
        if any(ord(c) < 32 for c in answer):
            self.message = "That path has control characters in it. Unchanged."
            return
        self.cur.set_root(normalize_hub(Path(answer)))
        self.message = f"{self.cur.label} now shows {self.cur.root}"

    def transfer(self, move):
        src, dst = self.cur, self.other
        if not dst.root:
            self.message = "Other pane has no folder. Press F2 there first."
            return
        targets = [t for t in src.targets() if t.exists()]
        if not targets:
            self.message = "Nothing to transfer: move the cursor onto a models-- folder or tag one."
            return
        needed = sum(src.size_of(t) for t in targets)
        free = shutil.disk_usage(nearest_existing(dst.root)).free
        verb = "MOVE" if move else "COPY"
        names = ", ".join(pretty(t) for t in targets[:3]) + (" ..." if len(targets) > 3 else "")
        if free < needed * 1.05:
            self.message = f"Not enough space on {dst.label}: need {human(needed)}, free {human(free)}."
            return
        if not self.confirm(f"{verb} {len(targets)} model(s) ({human(needed)}) to {dst.root}? {names}"):
            self.message = "Cancelled."
            return

        dst.root.mkdir(parents=True, exist_ok=True)
        result = {"done": 0, "failed": []}
        progress = {"i": 0}

        def worker():
            for i, t in enumerate(targets):
                progress["i"] = i
                try:
                    transfer_model(src.root, dst.root, t.name, move)
                    result["done"] += 1
                except Exception as e:
                    result["failed"].append(f"{pretty(t)}: {e}")

        # Copy in a worker thread so the screen can keep animating.
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        frame = 0
        while thread.is_alive():
            i = progress["i"]
            h, w = self.scr.getmaxyx()
            text = f"{verb} {i + 1}/{len(targets)} {pretty(targets[i])}"
            self.message = text[:max(w - 14, 10)]
            self.draw()
            self._sweep(frame)
            self.scr.refresh()
            frame += 1
            time.sleep(0.12)
        thread.join()
        done, failed = result["done"], result["failed"]
        if done:
            self.touched.add(dst.root)
        src.tagged.clear()
        src.refresh()
        dst.refresh()
        self.message = f"{verb} done: {done} ok" + (f", {len(failed)} failed - {failed[0]}" if failed else "")

    # ---- main loop -----------------------------------------------------

    def run(self):
        self.init_colors()
        while True:
            self.draw()
            ch = self.scr.getch()
            p = self.cur
            if ch in (ord("q"), curses.KEY_F10):
                return
            elif ch == curses.KEY_UP:
                p.cursor = max(p.cursor - 1, 0)
            elif ch == curses.KEY_DOWN:
                p.cursor = min(p.cursor + 1, max(len(p.rows) - 1, 0))
            elif ch == curses.KEY_PPAGE:
                p.cursor = max(p.cursor - 10, 0)
            elif ch == curses.KEY_NPAGE:
                p.cursor = min(p.cursor + 10, max(len(p.rows) - 1, 0))
            elif ch in (curses.KEY_ENTER, 10, 13, curses.KEY_RIGHT):
                row = p.current()
                if row and row[2]:
                    p.toggle_expand(row[0])
            elif ch == curses.KEY_LEFT:
                p.collapse_or_parent()
            elif ch == 9:  # Tab
                self.active = 1 - self.active
            elif ch == 32:  # Space: tag model under cursor
                row = p.current()
                m = p.model_of(row[0]) if row else None
                if m is not None:
                    p.tagged.symmetric_difference_update({m})
            elif ch in (ord("n"), curses.KEY_F4):
                self.edit_note()
            elif ch in (ord("?"), curses.KEY_F1):
                self.show_legend()
            elif ch in (ord("d"), curses.KEY_F8):
                self.delete_models()
            elif ch in (ord("g"), curses.KEY_F9):
                self.clean_ghosts()
            elif ch in (curses.KEY_F2, ord("p")):
                self.change_path()
            elif ch in (curses.KEY_F5, ord("c")):
                self.transfer(move=False)
            elif ch in (curses.KEY_F6, ord("m")):
                self.transfer(move=True)
            elif ch == ord("r"):
                p.refresh()
                self.message = "Refreshed."


def main():
    ap = argparse.ArgumentParser(description="Bynar Relay: two-pane browser for Hugging Face model caches.")
    ap.add_argument("--internal", type=Path, default=DEFAULT_INTERNAL,
                    help=f"internal hub folder (default: {DEFAULT_INTERNAL})")
    ap.add_argument("--external", type=Path,
                    help="secondary hub folder (default: first one found on /Volumes)")
    args = ap.parse_args()

    load_notes()
    if scan_cache_dir is None:
        sys.exit("bynartui needs huggingface_hub. Install it with: pip3 install huggingface_hub")
    if not sys.stdin.isatty():
        sys.exit("bynartui needs an interactive terminal.")

    internal = normalize_hub(args.internal)
    if args.external:
        external = normalize_hub(args.external)
    else:
        found = find_external_hubs()
        external = found[0] if found else None

    def run(stdscr):
        curses.curs_set(0)
        stdscr.keypad(True)
        curses.set_escdelay(25)
        app = App(stdscr, internal, external)
        app.run()
        return app

    app = curses.wrapper(run)
    if app is not None:
        print_exit_notice(app.touched)


def print_exit_notice(touched):
    if not touched:
        return
    print()
    print("Thank you for using Bynar Relay.")
    for hub in sorted(touched):
        cache_root = hub.parent if hub.name == "hub" else hub
        print(f"Your new repo is at {cache_root}")
    print()
    print("You will need to update Unsloth Studio to see this new repo: open its")
    print("model folder settings and add the path above. (Unsloth Studio does not")
    print("read HF_HOME from your shell, so changing that variable won't do it.)")
    print()


if __name__ == "__main__":
    main()
