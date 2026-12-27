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
import os
import shutil
import sys
from pathlib import Path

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
    """Map of relative path -> (kind, size-or-target) for exact comparison."""
    out = {}
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, path)
            if os.path.islink(full):
                out[rel] = ("link", os.readlink(full))
            elif os.path.isdir(full):
                out[rel] = ("dir", None)
            else:
                out[rel] = ("file", os.path.getsize(full))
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
    if manifest(src) != manifest(tmp):
        shutil.rmtree(tmp)
        raise RuntimeError(f"verification failed for {pretty(src)}; nothing removed")
    os.rename(tmp, dst)
    return "copied"


# --------------------------------------------------------------------------
# pane: one hub folder shown as an expandable tree
# --------------------------------------------------------------------------

class Pane:
    def __init__(self, label, root):
        self.label = label
        self.root = Path(root) if root else None
        self.expanded = set()
        self.tagged = set()       # model directories tagged with Space
        self.rows = []            # (path, depth, is_dir)
        self.cursor = 0
        self.top = 0
        self._sizes = {}

    def set_root(self, root):
        self.root = root
        self.expanded.clear()
        self.tagged.clear()
        self.cursor = self.top = 0
        self.refresh()

    def children(self, d):
        try:
            entries = list(os.scandir(d))
        except OSError:
            return []
        entries.sort(key=lambda e: (not (e.is_dir(follow_symlinks=False)), e.name.lower()))
        return [Path(e.path) for e in entries]

    def refresh(self):
        self._sizes.clear()
        self.rows = []
        if self.root and self.root.is_dir():
            def walk(d, depth):
                for c in self.children(d):
                    isdir = c.is_dir() and not c.is_symlink()
                    self.rows.append((c, depth, isdir))
                    if isdir and c in self.expanded:
                        walk(c, depth + 1)
            walk(self.root, 0)
        self.cursor = min(self.cursor, max(len(self.rows) - 1, 0))

    def current(self):
        return self.rows[self.cursor] if self.rows else None

    def model_of(self, path):
        """The models--* folder that contains path, or None."""
        if not self.root:
            return None
        parts = path.relative_to(self.root).parts
        if parts and parts[0].startswith("models--"):
            return self.root / parts[0]
        return None

    def size_of(self, model_dir):
        if model_dir not in self._sizes:
            self._sizes[model_dir] = tree_size(model_dir)
        return self._sizes[model_dir]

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
        # jump to parent row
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

    def draw(self):
        scr = self.scr
        scr.erase()
        h, w = scr.getmaxyx()
        half = w // 2
        body = max(h - 4, 1)
        for i, p in enumerate(self.panes):
            x0 = 0 if i == 0 else half
            width = half if i == 0 else w - half
            free = ""
            if p.root and p.root.exists():
                free = f"  free {human(shutil.disk_usage(p.root).free)}"
            title = f" {p.label}: {p.root or '(no folder - press F2)'}{free} "
            self._put(0, x0, title.ljust(width)[:width - 1], width - 1,
                      curses.A_REVERSE if i == self.active else curses.A_BOLD)
            # keep cursor visible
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
                size = ""
                model = p.model_of(path)
                if model is not None and model == path:
                    size = human(p.size_of(path))
                text = f"{tag}{'  ' * depth}{marker}{path.name}"
                line = f"{text:<{max(width - 14, 10)}}{size:>12}"
                attr = 0
                if i == self.active and idx == p.cursor:
                    attr = curses.A_REVERSE
                elif isdir:
                    attr = curses.A_BOLD
                self._put(1 + r, x0, line, width - 1, attr)
        for y in range(1, h - 2):
            self._put(y, half - 1, "|", 1)
        status = self.message
        self._put(h - 2, 0, status.ljust(w)[:w - 1], w - 1, curses.A_REVERSE)
        help_line = "Tab switch  Enter open  Space tag  F5/c copy  F6/m move  F2/p path  r refresh  q quit"
        self._put(h - 1, 0, help_line[:w - 1], w - 1)
        scr.refresh()

    def _put(self, y, x, text, width, attr=0):
        try:
            self.scr.addnstr(y, x, text, width, attr)
        except curses.error:
            pass

    # ---- prompts -------------------------------------------------------

    def prompt(self, text, default=""):
        h, w = self.scr.getmaxyx()
        self._put(h - 2, 0, (text + " ").ljust(w)[:w - 1], w - 1, curses.A_REVERSE)
        self.scr.move(h - 2, min(len(text) + 1, w - 2))
        curses.echo()
        curses.curs_set(1)
        try:
            raw = self.scr.getstr(h - 2, min(len(text) + 1, w - 2), max(w - len(text) - 3, 1))
        except curses.error:
            raw = b""
        finally:
            curses.noecho()
            curses.curs_set(0)
        answer = raw.decode(errors="replace").strip()
        return answer or default

    def confirm(self, text):
        return self.prompt(text + " [y/N]").lower().startswith("y")

    # ---- actions -------------------------------------------------------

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
        if not answer:
            self.message = "Path unchanged."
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
        done, failed = 0, []
        for t in targets:
            self.message = f"{verb} {pretty(t)} ..."
            self.draw()
            try:
                copy_verified(t, dst.root)  # 'copied' or 'skipped' (identical already there)
                if move:
                    shutil.rmtree(t)
                done += 1
            except (RuntimeError, OSError) as e:
                failed.append(f"{pretty(t)}: {e}")
        if done:
            self.touched.add(dst.root)
        src.tagged.clear()
        src.refresh()
        dst.refresh()
        self.message = f"{verb} done: {done} ok" + (f", {len(failed)} failed - {failed[0]}" if failed else "")

    # ---- main loop -----------------------------------------------------

    def run(self):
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

    if not sys.stdin.isatty():
        sys.exit("Bynar Relay needs an interactive terminal.")

    internal = normalize_hub(args.internal)
    if args.external:
        external = normalize_hub(args.external)
    else:
        found = find_external_hubs()
        external = found[0] if found else None

    def run(stdscr):
        curses.curs_set(0)
        stdscr.keypad(True)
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
