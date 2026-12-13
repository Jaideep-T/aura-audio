"""Playlist file import/export: M3U, M3U8, PLS and XSPF."""
from __future__ import annotations

import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

PLAYLIST_EXTS = (".m3u", ".m3u8", ".pls", ".xspf")
PLAYLIST_FILTER = "Playlists (*.m3u *.m3u8 *.pls *.xspf);;M3U8 (*.m3u8);;M3U (*.m3u);;PLS (*.pls);;XSPF (*.xspf)"


def is_url(path: str) -> bool:
    # two or more letters, so that a sloppy "C://Music/x.mp3" stays a local path
    return bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]+://", path or "")) and not path.lower().startswith("file://")


def log_name(path: str) -> str:
    """Path for messages and logs: stream URLs lose their query (it holds login tokens)."""
    return path.split("?", 1)[0] if is_url(path) else path


def _resolve(entry: str, base_dir: str | None) -> str:
    entry = entry.strip()
    if entry.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(entry)
        local = urllib.parse.unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:", local):
            local = local[1:]
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            local = "//" + parsed.netloc + local
        return os.path.normpath(local)
    if is_url(entry):
        return entry
    if base_dir and not os.path.isabs(entry):
        entry = os.path.join(base_dir, entry)
    return os.path.normpath(entry)


def parse_m3u(text: str, base_dir: str | None = None) -> list[dict]:
    items: list[dict] = []
    pending: dict = {}
    for raw in text.splitlines():
        line = raw.strip().lstrip("﻿")
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            body = line[8:]
            dur, _, title = body.partition(",")
            try:
                pending["duration"] = max(0.0, float(dur.split()[0]))
            except (ValueError, IndexError):
                pass
            title = title.strip()
            if " - " in title:
                artist, _, t = title.partition(" - ")
                pending["artist"], pending["title"] = artist.strip(), t.strip()
            elif title:
                pending["title"] = title
            continue
        if line.startswith("#"):
            continue
        item = {"path": _resolve(line, base_dir)}
        item.update(pending)
        pending = {}
        items.append(item)
    return items


def parse_pls(text: str, base_dir: str | None = None) -> list[dict]:
    entries: dict[int, dict] = {}
    for raw in text.splitlines():
        line = raw.strip()
        m = re.match(r"^(File|Title|Length)(\d+)\s*=\s*(.*)$", line, re.IGNORECASE)
        if not m:
            continue
        key, idx, value = m.group(1).lower(), int(m.group(2)), m.group(3).strip()
        entry = entries.setdefault(idx, {})
        if key == "file":
            entry["path"] = _resolve(value, base_dir)
        elif key == "title" and value:
            entry["title"] = value
        elif key == "length":
            try:
                length = float(value)
                if length > 0:
                    entry["duration"] = length
            except ValueError:
                pass
    return [entries[i] for i in sorted(entries) if "path" in entries[i]]


def parse_xspf(text: str, base_dir: str | None = None) -> list[dict]:
    root = ET.fromstring(text)
    ns = ""
    if root.tag.startswith("{"):
        ns = root.tag.split("}")[0] + "}"
    items: list[dict] = []
    for track in root.iter(f"{ns}track"):
        loc = track.find(f"{ns}location")
        if loc is None or not (loc.text or "").strip():
            continue
        target = loc.text.strip()
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target):
            target = urllib.parse.unquote(target)      # relative URI reference
        item = {"path": _resolve(target, base_dir)}
        for tag, key in (("title", "title"), ("creator", "artist"), ("album", "album")):
            el = track.find(f"{ns}{tag}")
            if el is not None and el.text:
                item[key] = el.text.strip()
        dur = track.find(f"{ns}duration")
        if dur is not None and dur.text:
            try:
                item["duration"] = int(dur.text) / 1000.0
            except ValueError:
                pass
        items.append(item)
    return items


def parse_text(text: str, kind: str, base_dir: str | None = None) -> list[dict]:
    kind = kind.lower().lstrip(".")
    if kind == "pls" or text.lstrip().lower().startswith("[playlist]"):
        return parse_pls(text, base_dir)
    if kind == "xspf" or text.lstrip().startswith("<?xml") or "<playlist" in text[:500]:
        return parse_xspf(text, base_dir)
    return parse_m3u(text, base_dir)


def read_playlist(path: str) -> list[dict]:
    with open(path, "rb") as fh:
        raw = fh.read()
    utf16 = ("utf-16",) if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ()
    text = ""
    for enc in utf16 + ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    ext = os.path.splitext(path)[1]
    return parse_text(text, ext, os.path.dirname(os.path.abspath(path)))


def _display(item: dict) -> str:
    artist, title = str(item.get("artist") or ""), str(item.get("title") or "")
    text = f"{artist} - {title}" if artist and title else title or os.path.basename(item["path"])
    return " ".join(text.split())       # a line break in a tag would corrupt the file


def write_playlist(path: str, items: list[dict]) -> None:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pls":
        lines = ["[playlist]"]
        for i, item in enumerate(items, 1):
            lines.append(f"File{i}={item['path']}")
            lines.append(f"Title{i}={_display(item)}")
            dur = item.get("duration") or 0
            lines.append(f"Length{i}={int(dur) if dur else -1}")
        lines += [f"NumberOfEntries={len(items)}", "Version=2"]
        Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    elif ext == ".xspf":
        ns = "http://xspf.org/ns/0/"
        ET.register_namespace("", ns)
        root = ET.Element(f"{{{ns}}}playlist", version="1")
        tracklist = ET.SubElement(root, f"{{{ns}}}trackList")
        for item in items:
            tr = ET.SubElement(tracklist, f"{{{ns}}}track")
            p = item["path"]
            ET.SubElement(tr, f"{{{ns}}}location").text = p if is_url(p) else Path(p).absolute().as_uri()
            if item.get("title"):
                ET.SubElement(tr, f"{{{ns}}}title").text = str(item["title"])
            if item.get("artist"):
                ET.SubElement(tr, f"{{{ns}}}creator").text = str(item["artist"])
            if item.get("album"):
                ET.SubElement(tr, f"{{{ns}}}album").text = str(item["album"])
            if item.get("duration"):
                ET.SubElement(tr, f"{{{ns}}}duration").text = str(int(float(item["duration"]) * 1000))
        tree = ET.ElementTree(root)
        tree.write(path, encoding="utf-8", xml_declaration=True)
    else:
        lines = ["#EXTM3U"]
        for item in items:
            dur = int(item.get("duration") or -1)
            lines.append(f"#EXTINF:{dur},{_display(item)}")
            lines.append(item["path"])
        encoding = "utf-8" if ext == ".m3u8" else "utf-8-sig"
        Path(path).write_text("\n".join(lines) + "\n", encoding=encoding)
