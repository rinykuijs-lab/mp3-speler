"""MP3 Manager: bibliotheek (32.000+ bestanden), playlists, tags en Sonos-weergave.

Gebruik:  python mp3_manager.py
Vereist:  pip install -r requirements.txt  (soco, mutagen, Pillow)
"""
import os
import queue
import random
import re
import socket
import sqlite3
import threading
import tkinter as tk
from io import BytesIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from urllib.parse import urlsplit
from urllib.request import url2pathname

from PIL import Image, ImageGrab, ImageTk
from mutagen import File as MutagenFile
from mutagen.easyid3 import EasyID3
from mutagen.id3 import APIC, ID3, ID3NoHeaderError
from soco import discover
from soco.data_structures import DidlMusicTrack, DidlResource, to_didl_string

DB_PATH = Path(__file__).with_name("library.db")
PORT = 8766
TRACK_BATCH_SIZE = 500  # houd de interface responsief bij grote bibliotheken
UNKNOWN = "(onbekend)"

COLUMNS = [  # (key, kop, breedte, sql-sortering)
    ("artist", "Artiest", 180, "artist COLLATE NOCASE {d}, album COLLATE NOCASE, track_no, title COLLATE NOCASE"),
    ("album", "Album", 180, "album COLLATE NOCASE {d}, artist COLLATE NOCASE, track_no, title COLLATE NOCASE"),
    ("track", "#", 40, "track_no {d}, title COLLATE NOCASE"),
    ("title", "Titel", 240, "title COLLATE NOCASE {d}, artist COLLATE NOCASE"),
    ("year", "Jaar", 60, "year {d}, artist COLLATE NOCASE, album COLLATE NOCASE, track_no"),
    ("genre", "Genre", 110, "genre COLLATE NOCASE {d}, artist COLLATE NOCASE, album COLLATE NOCASE, track_no"),
    ("duration", "Duur", 60, "duration {d}"),
    ("path", "Bestand", 300, "path COLLATE NOCASE {d}"),
]
SELECT = "SELECT id, artist, album, track_no, title, year, genre, duration, path FROM tracks"
TAG_FIELDS = [("artist", "Artiest"), ("album", "Album"), ("albumartist", "Albumartiest"),
              ("title", "Titel"), ("tracknumber", "Tracknummer"), ("date", "Jaar"), ("genre", "Genre")]


# ----------------------------------------------------------------- database
def compare_artist_names(left, right):
    left, right = left.casefold(), right.casefold()
    return (left > right) - (left < right)


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.create_collation("ARTIST_NOCASE", compare_artist_names)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS tracks(
        id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, mtime REAL,
        artist TEXT DEFAULT '', album TEXT DEFAULT '', albumartist TEXT DEFAULT '',
        title TEXT DEFAULT '', track_no INTEGER DEFAULT 0, year TEXT DEFAULT '',
        genre TEXT DEFAULT '', duration INTEGER DEFAULT 0);
    CREATE INDEX IF NOT EXISTS i_tracks_art ON tracks(artist COLLATE NOCASE, album COLLATE NOCASE, track_no);
    CREATE TABLE IF NOT EXISTS folders(path TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS playlists(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL);
    CREATE TABLE IF NOT EXISTS playlist_items(
        id INTEGER PRIMARY KEY, playlist_id INTEGER NOT NULL, pos INTEGER NOT NULL,
        track_id INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS i_pl_items ON playlist_items(playlist_id, pos);
    CREATE TABLE IF NOT EXISTS imported_playlists(
        source_path TEXT PRIMARY KEY, playlist_id INTEGER UNIQUE NOT NULL);
    CREATE TABLE IF NOT EXISTS automatic_playlists(
        kind TEXT PRIMARY KEY, playlist_id INTEGER UNIQUE NOT NULL);
    """)
    return conn


def normalized_path(path):
    """Bewaar een absoluut pad met de scheidingstekens van het platform."""
    return os.path.abspath(os.path.normpath(path))


def path_key(path):
    """Vergelijk Windows-paden onafhankelijk van hoofdletters en slashes."""
    return os.path.normcase(normalized_path(path))


def is_within(path, root):
    try:
        return os.path.commonpath((path, root)) == root
    except ValueError:  # Verschillende schijven op Windows.
        return False


def normalize_library_paths(conn):
    """Voeg dubbele paden samen zonder playlistitems of bestanden te verwijderen."""
    with conn:
        tracks = conn.execute("SELECT id, path FROM tracks ORDER BY id").fetchall()
        keepers = {}
        for track_id, path in tracks:
            key = path_key(path)
            if key in keepers:
                conn.execute("UPDATE playlist_items SET track_id=? WHERE track_id=?",
                             (keepers[key], track_id))
                conn.execute("DELETE FROM tracks WHERE id=?", (track_id,))
            else:
                keepers[key] = track_id
        # Eerst dubbelen verwijderen: anders kan de unieke padindex updates blokkeren.
        for track_id, path in tracks:
            if keepers[path_key(path)] == track_id:
                new_path = normalized_path(path)
                if new_path != path:
                    conn.execute("UPDATE tracks SET path=? WHERE id=?", (new_path, track_id))

        folders = [row[0] for row in conn.execute("SELECT path FROM folders")]
        normalized_folders = {}
        for folder in folders:
            normalized_folders.setdefault(path_key(folder), normalized_path(folder))
        if set(folders) != set(normalized_folders.values()):
            conn.execute("DELETE FROM folders")
            conn.executemany("INSERT INTO folders(path) VALUES(?)",
                             ((folder,) for folder in normalized_folders.values()))


def first(tags, key):
    value = tags.get(key) if tags else None
    return str(value[0]).strip() if value else ""


def parse_track_no(text):
    match = re.match(r"\s*(\d+)", text or "")
    return int(match.group(1)) if match else 0


def read_file_info(path):
    """Lees tags + duur. Geeft dict terug (ook voor bestanden zonder tags)."""
    info = dict(artist="", album="", albumartist="", title=Path(path).stem,
                track_no=0, year="", genre="", duration=0)
    try:
        audio = MutagenFile(path, easy=True)
        if audio is None:
            return info
        tags = audio.tags
        info["artist"] = first(tags, "artist")
        info["album"] = first(tags, "album")
        info["albumartist"] = first(tags, "albumartist")
        info["title"] = first(tags, "title") or info["title"]
        info["track_no"] = parse_track_no(first(tags, "tracknumber"))
        info["year"] = first(tags, "date")[:4]
        info["genre"] = first(tags, "genre")
        info["duration"] = int(audio.info.length) if audio.info else 0
    except Exception:
        pass
    return info


def import_m3u_playlists(conn, paths, progress):
    """Importeer iedere bron eenmaal, zonder lokaal bewerkte playlists te overschrijven."""
    imported = missing = errors = 0
    tracks = {path_key(path): tid for tid, path in conn.execute("SELECT id, path FROM tracks")}
    sources = {path_key(path) for (path,) in conn.execute(
        "SELECT s.source_path FROM imported_playlists s JOIN playlists p ON p.id=s.playlist_id")}
    names = {name.casefold() for (name,) in conn.execute("SELECT name FROM playlists")}
    for path in sorted(paths, key=str.casefold):
        source_key = path_key(path)
        if source_key in sources:
            continue
        progress(f"Playlist importeren: {os.path.basename(path)}")
        try:
            with open(path, "rb") as file:
                data = file.read()
            if data.startswith((b"\xff\xfe", b"\xfe\xff")):
                text = data.decode("utf-16")
            else:
                try:
                    text = data.decode("utf-8-sig")
                except UnicodeDecodeError:
                    text = data.decode("cp1252")
        except (OSError, UnicodeError):
            errors += 1
            continue

        ids = []
        for line in text.splitlines():
            entry = line.strip().strip('"')
            if not entry or entry.startswith("#"):
                continue
            if entry.lower().startswith("file:"):
                url = urlsplit(entry)
                if url.query or url.fragment:
                    missing += 1
                    continue
                entry = url2pathname(("//" + url.netloc if url.netloc else "") + url.path)
            elif re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", entry):
                missing += 1
                continue
            if not os.path.isabs(entry):
                entry = os.path.join(os.path.dirname(path), entry)
            tid = tracks.get(path_key(entry))
            if tid is None:
                missing += 1
            else:
                ids.append(tid)

        base = Path(path).stem or "Playlist"
        name, suffix = base, 2
        while name.casefold() in names:
            name = f"{base} ({suffix})"
            suffix += 1
        with conn:
            # Een verwijderde playlist mag bij opnieuw scannen opnieuw worden geïmporteerd.
            conn.execute("DELETE FROM imported_playlists WHERE source_path=?", (source_key,))
            pid = conn.execute("INSERT INTO playlists(name) VALUES(?)", (name,)).lastrowid
            conn.executemany("INSERT INTO playlist_items(playlist_id, pos, track_id) VALUES(?,?,?)",
                             ((pid, pos, tid) for pos, tid in enumerate(ids, 1)))
            conn.execute("INSERT INTO imported_playlists(source_path, playlist_id) VALUES(?,?)",
                         (source_key, pid))
        sources.add(source_key)
        names.add(name.casefold())
        imported += 1
    return imported, missing, errors


def scan_folders(folders, progress):
    """Incrementele scan; draait in een thread met een eigen databaseverbinding."""
    conn = connect()
    known = {path_key(p): (p, m) for p, m in conn.execute("SELECT path, mtime FROM tracks")}
    seen, added, count, failed = set(), 0, 0, set()
    playlist_paths = set()

    def walk_error(exc):
        if exc.filename:
            failed.add(path_key(exc.filename))
        else:
            failed.update(path_key(folder) for folder in folders)

    for folder in folders:
        folder = normalized_path(folder)
        for dirpath, _, files in os.walk(folder, onerror=walk_error):
            for name in files:
                if name.lower().endswith((".m3u", ".m3u8")):
                    playlist_paths.add(normalized_path(os.path.join(dirpath, name)))
                    continue
                if not name.lower().endswith(".mp3"):
                    continue
                path = normalized_path(os.path.join(dirpath, name))
                key = path_key(path)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    mtime = os.path.getmtime(path)
                except OSError:
                    continue
                count += 1
                previous = known.get(key)
                if previous is None or previous[1] != mtime:
                    if previous is not None:
                        path = previous[0]
                    info = read_file_info(path)
                    conn.execute(
                        """INSERT INTO tracks(path, mtime, artist, album, albumartist, title,
                               track_no, year, genre, duration)
                           VALUES(:path,:mtime,:artist,:album,:albumartist,:title,:track_no,:year,:genre,:duration)
                           ON CONFLICT(path) DO UPDATE SET mtime=:mtime, artist=:artist, album=:album,
                               albumartist=:albumartist, title=:title, track_no=:track_no, year=:year,
                               genre=:genre, duration=:duration""",
                        dict(info, path=path, mtime=mtime))
                    added += 1
                    if added % 500 == 0:
                        conn.commit()
                if count % 200 == 0:
                    progress(f"Scannen... {count} bestanden ({added} nieuw/gewijzigd)")
    # verwijder bestanden die niet meer bestaan binnen de gescande mappen
    roots = tuple(path_key(f) for f in folders)
    removed = 0
    for tid, path in conn.execute("SELECT id, path FROM tracks").fetchall():
        key = path_key(path)
        if (key not in seen and any(is_within(key, root) for root in roots)
                and not any(is_within(key, root) for root in failed)
                and not os.path.exists(path)):
            conn.execute("DELETE FROM tracks WHERE id=?", (tid,))
            conn.execute("DELETE FROM playlist_items WHERE track_id=?", (tid,))
            removed += 1
    conn.commit()
    imported, missing, errors = import_m3u_playlists(conn, playlist_paths, progress)
    conn.close()
    return count, added, removed, imported, missing, errors


def write_tags(path, changes):
    """changes: {easyid3-sleutel: waarde}; lege waarde verwijdert de tag."""
    try:
        tags = EasyID3(path)
    except ID3NoHeaderError:
        tags = EasyID3()
    for key, value in changes.items():
        if value:
            tags[key] = value
        elif key in tags:
            del tags[key]
    tags.save(path)


def get_cover(path):
    """Haal de eerste ingesloten MP3-hoesafbeelding op als (bytes, MIME-type)."""
    try:
        tags = ID3(path)
        pictures = tags.getall("APIC")
        if pictures:
            picture = pictures[0]
            return picture.data, picture.mime or "image/jpeg"
    except Exception:
        pass
    return None, None


def ensure_no_cover_playlist(conn):
    """Gebruik een eigen playlist, ook als een gewone playlist al zo heet."""
    row = conn.execute(
        "SELECT p.id FROM automatic_playlists a JOIN playlists p ON p.id=a.playlist_id "
        "WHERE a.kind='no_cover'").fetchone()
    if row:
        return row[0]
    names = {name.casefold() for (name,) in conn.execute("SELECT name FROM playlists")}
    base = "Zonder album art (automatisch)"
    name, suffix = base, 2
    while name.casefold() in names:
        name = f"{base} ({suffix})"
        suffix += 1
    with conn:
        conn.execute("DELETE FROM automatic_playlists WHERE kind='no_cover'")
        pid = conn.execute("INSERT INTO playlists(name) VALUES(?)", (name,)).lastrowid
        conn.execute("INSERT INTO automatic_playlists(kind, playlist_id) VALUES('no_cover', ?)", (pid,))
    return pid


def find_tracks_without_cover(tracks, progress):
    """Lees uitsluitend ingebedde ID3-afbeeldingen; sla onleesbare bestanden over."""
    missing, errors = [], 0
    for index, (track_id, path) in enumerate(tracks, 1):
        try:
            before = os.stat(path)
            try:
                pictures = ID3(path).getall("APIC")
            except ID3NoHeaderError:
                pictures = []
            after = os.stat(path)
            if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                raise OSError("Bestand is gewijzigd tijdens het lezen")
            if not pictures or not pictures[0].data:
                missing.append((track_id, path))
        except Exception:
            errors += 1
        if index % 500 == 0:
            progress(f"Album art controleren: {index}/{len(tracks)} bestanden...")
    return missing, errors


def encode_cover(source):
    """Maak van een afbeelding dezelfde JPEG als bij het kiezen van een bestand."""
    source.seek(0)
    with source.convert("RGB") as image:
        image.thumbnail((1200, 1200))
        out = BytesIO()
        image.save(out, format="JPEG", quality=90, optimize=True)
        return out.getvalue()


def set_cover(path, image_bytes, mime):
    """Vervang of verwijder ingesloten album art zonder audiogegevens te wijzigen."""
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()
    tags.delall("APIC")
    if image_bytes:
        tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=image_bytes))
    tags.save(path, v2_version=3)


# ------------------------------------------------------------ http (voor Sonos)
class TrackHandler(BaseHTTPRequestHandler):
    """Serveert /t/<id>.mp3 vanuit de database, met Range-ondersteuning."""

    def do_GET(self):
        self._send()

    def do_HEAD(self):
        self._send(head_only=True)

    def _lookup(self):
        match = re.fullmatch(r"/t/(\d+)\.mp3", self.path.split("?", 1)[0])
        if not match:
            return None
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute("SELECT path FROM tracks WHERE id=?", (int(match.group(1)),)).fetchone()
        finally:
            conn.close()
        return Path(row[0]) if row else None

    def _send(self, head_only=False):
        cover_match = re.fullmatch(r"/cover/(\d+)\.(?:jpg|jpeg)", self.path.split("?", 1)[0])
        if cover_match:
            conn = sqlite3.connect(DB_PATH)
            try:
                row = conn.execute("SELECT path FROM tracks WHERE id=?", (int(cover_match.group(1)),)).fetchone()
            finally:
                conn.close()
            cover, mime = get_cover(row[0]) if row else (None, None)
            if not cover:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(cover)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if not head_only:
                self.wfile.write(cover)
            return

        audio_file = self._lookup()
        if audio_file is None or not audio_file.is_file():
            self.send_error(404)
            return
        try:
            size = audio_file.stat().st_size
            start, end = 0, size - 1
            rng = self.headers.get("Range")
            if rng:
                try:
                    unit, value = rng.split("=", 1)
                    if unit.strip() != "bytes":
                        raise ValueError
                    a, b = value.split("-", 1)
                    if a:
                        start = int(a)
                    if b:
                        end = min(int(b), size - 1)
                    if start > end or start >= size:
                        raise ValueError
                except ValueError:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only:
                with audio_file.open("rb") as f:
                    f.seek(start)
                    remaining = end - start + 1
                    while remaining:
                        chunk = f.read(min(64 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
        except (OSError, ConnectionError):
            pass

    def log_message(self, *args):
        pass


def lan_ip():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        return sock.getsockname()[0]
    finally:
        sock.close()


def fmt_duration(seconds):
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds else ""


def sonos_time_seconds(value):
    """Zet Sonos-tijden zoals 0:03:42 om; onbekende waarden blijven None."""
    try:
        parts = str(value).split(":")
        if len(parts) != 3:
            return None
        hours, minutes, seconds = (int(part) for part in parts)
        if hours < 0 or not 0 <= minutes < 60 or not 0 <= seconds < 60:
            return None
        return hours * 3600 + minutes * 60 + seconds
    except (TypeError, ValueError):
        return None


def sonos_time_string(seconds):
    hours, remainder = divmod(max(0, int(seconds)), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


# ---------------------------------------------------------------------- GUI
class TagDialog(tk.Toplevel):
    def __init__(self, parent, rows):
        super().__init__(parent)
        self.title(f"Tags bewerken ({len(rows)} bestand{'en' if len(rows) != 1 else ''})")
        self.transient(parent)
        self.result = None
        self.initial = {}
        self.vars = {}
        frame = ttk.Frame(self, padding=12)
        frame.pack(fill="both", expand=True)
        if len(rows) > 1:
            ttk.Label(frame, text="Leeg veld = ongewijzigd laten (bij verschillende waarden).",
                      foreground="#555").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        for i, (key, label) in enumerate(TAG_FIELDS, start=1):
            values = {r.get(key, "") for r in rows}
            initial = values.pop() if len(values) == 1 else ""
            self.initial[key] = initial
            self.vars[key] = tk.StringVar(value=initial)
            ttk.Label(frame, text=label).grid(row=i, column=0, sticky="w", pady=2)
            ttk.Entry(frame, textvariable=self.vars[key], width=44).grid(row=i, column=1, pady=2, padx=(8, 0))
        buttons = ttk.Frame(frame)
        buttons.grid(row=len(TAG_FIELDS) + 1, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Opslaan", command=self.save).pack(side="left")
        ttk.Button(buttons, text="Annuleren", command=self.destroy).pack(side="left", padx=(8, 0))
        self.bind("<Return>", lambda e: self.save())
        self.bind("<Escape>", lambda e: self.destroy())
        self.grab_set()

    def save(self):
        self.result = {k: v.get().strip() for k, v in self.vars.items()
                       if v.get().strip() != self.initial[k]}
        self.destroy()


class PlaylistChooser(tk.Toplevel):
    def __init__(self, parent, names):
        super().__init__(parent)
        self.withdraw()
        self.title("Toevoegen aan playlist")
        self.transient(parent)
        self.result = None
        frame = ttk.Frame(self, padding=12)
        frame.pack()
        ttk.Label(frame, text="Kies een playlist of typ een nieuwe naam:").pack(anchor="w")
        self.box = ttk.Combobox(frame, values=names, width=40)
        self.box.pack(pady=8)
        if names:
            self.box.current(0)
        row = ttk.Frame(frame)
        row.pack(anchor="e")
        ttk.Button(row, text="OK", command=self.ok).pack(side="left")
        ttk.Button(row, text="Annuleren", command=self.destroy).pack(side="left", padx=(8, 0))
        self.bind("<Return>", lambda e: self.ok())
        self.update_idletasks()
        x = parent.winfo_x() + (parent.winfo_width() - self.winfo_reqwidth()) // 2
        y = parent.winfo_y() + (parent.winfo_height() - self.winfo_reqheight()) // 2
        self.geometry(f"+{x}+{y}")
        self.deiconify()
        self.grab_set()
        self.box.focus_set()

    def ok(self):
        self.result = self.box.get().strip() or None
        self.destroy()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("MP3 Manager")
        self.geometry("1664x760")
        self.conn = connect()
        normalize_library_paths(self.conn)
        self.no_cover_playlist_id = ensure_no_cover_playlist(self.conn)
        self.sort_key, self.sort_desc = "artist", False
        self.filter = None            # None | (artist|None, album|None)
        self.artist_nodes = {}        # iid -> filter
        self.devices = []
        self.http = None
        self.msgs = queue.Queue()
        self.scanning = False
        self.pq_ids, self.pq_index, self.pq_gen = [], -1, 0
        self.pq_active, self.pq_was_playing, self.pq_coord = False, False, None
        self._seek_dragging = False
        self._seek_in_progress = False
        self._seek_revision = 0
        self._playback_duration = 0
        self.playing_track_id = None
        self.detail_track_id = None
        self._track_rows = []
        self._track_load_job = None
        self._pending_track_selection = None
        self._detail_selections = {}
        self._confirming_track_switch = False
        self._selected_artist_iid = "all"
        self._displayed_playlist_id = None
        self._pending_cover = None
        self._detail_save_in_progress = False
        self._cover_revision = 0
        self._cover_saves = 0
        self._cover_refreshing = False
        self._cover_refresh_pending = False

        self.build_ui()
        self.refresh_artists()
        self.refresh_tracks()
        self.refresh_playlists()
        self.after(200, self.poll_messages)
        self.after(100, self.refresh_no_cover_playlist)
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    # ------------------------------------------------------------ opbouw
    def build_ui(self):
        self.status = tk.StringVar(value="Voeg een map toe om je bibliotheek te scannen.")
        main = self.main_content = ttk.PanedWindow(self, orient="horizontal")
        main.pack(fill="both", expand=True, padx=6, pady=6)
        notebook = self.notebook = ttk.Notebook(main)
        lib = ttk.Frame(notebook)
        pls = ttk.Frame(notebook)
        notebook.add(lib, text="Bibliotheek")
        notebook.add(pls, text="Playlists")
        self.build_library(lib)
        self.build_playlists(pls)
        main.add(notebook, weight=4)
        self.build_details(main)
        main.add(self.details, weight=1)

        def initial_detail_width(event):
            main.unbind("<Map>")
            main.after_idle(lambda: main.sashpos(0, max(0, main.winfo_width() - 340)))

        main.bind("<Map>", initial_detail_width)
        self.status_label_widget = ttk.Label(self, textvariable=self.status, anchor="w", relief="sunken")
        self.status_label_widget.pack(fill="x", side="bottom")
        self.build_sonos_bar()

    def build_library(self, parent):
        bar = ttk.Frame(parent)
        bar.pack(fill="x", pady=4)
        ttk.Button(bar, text="Map toevoegen + scannen...", command=self.add_folder).pack(side="left")
        ttk.Button(bar, text="Alles opnieuw scannen", command=self.rescan).pack(side="left", padx=6)
        ttk.Label(bar, text="Zoeken:").pack(side="left", padx=(16, 4))
        self.search = tk.StringVar()
        self._search_job = None
        self.search.trace_add("write", lambda *a: self.schedule_search())
        ttk.Entry(bar, textvariable=self.search, width=36).pack(side="left")
        self.count_label = ttk.Label(bar, text="")
        self.count_label.pack(side="left", padx=12)

        paned = ttk.PanedWindow(parent, orient="horizontal")
        paned.pack(fill="both", expand=True)

        left = ttk.Frame(paned)
        browse_bar = ttk.Frame(left)
        browse_bar.pack(fill="x", pady=(0, 4))
        ttk.Label(browse_bar, text="Tonen:").pack(side="left", padx=(0, 4))
        self.browse_mode = ttk.Combobox(browse_bar, values=("Artiesten", "Albums"),
                                        state="readonly", width=12)
        self.browse_mode.current(0)
        self.browse_mode.pack(side="left", fill="x", expand=True)
        self.browse_mode.bind("<<ComboboxSelected>>", self.change_browse_mode)
        tree_frame = ttk.Frame(left)
        tree_frame.pack(fill="both", expand=True)
        self.artist_tree = ttk.Treeview(tree_frame, show="tree", selectmode="browse")
        sb = ttk.Scrollbar(tree_frame, command=self.artist_tree.yview)
        self.artist_tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.artist_tree.pack(side="left", fill="both", expand=True)
        self.artist_tree.bind("<<TreeviewSelect>>", self.on_artist_select)
        self.artist_tree.bind("<<TreeviewOpen>>", self.on_artist_open)
        paned.add(left, weight=1)

        right = ttk.Frame(paned)
        self.tree = ttk.Treeview(right, columns=["playing"] + [c[0] for c in COLUMNS], show="headings",
                                 displaycolumns=("playing", "track", "title", "duration", "artist", "album",
                                                 "year", "genre", "path"), selectmode="extended")
        self.tree.heading("playing", text="▶")
        self.tree.column("playing", width=32, minwidth=32, stretch=False, anchor="center")
        self.tree.tag_configure("playing", background="#d9edf7")
        for key, head, width, _ in COLUMNS:
            self.tree.heading(key, text=head, command=lambda k=key: self.sort_by(k))
            self.tree.column(key, width=width, anchor="e" if key in ("track", "year", "duration") else "w")
        sb2 = ttk.Scrollbar(right, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb2.set)
        sb2.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda e: self.play_library())
        self.tree.bind("<<TreeviewSelect>>", self.preview_selected_cover)
        paned.add(right, weight=4)

        bottom = ttk.Frame(parent)
        bottom.pack(fill="x", side="bottom", pady=4, before=paned)
        ttk.Button(bottom, text="Toevoegen aan playlist...", command=self.add_to_playlist).pack(side="left")
        ttk.Button(bottom, text="Afspelen op Sonos", command=self.play_library).pack(side="left")
        ttk.Button(bottom, text="Willekeurig afspelen", command=self.shuffle_library).pack(side="left", padx=6)

    def build_details(self, parent):
        self.details = ttk.LabelFrame(parent, text="Geselecteerd nummer", padding=10)
        self.detail_photo = None
        self.detail_cover = ttk.Label(self.details, text="Geen album art", anchor="center")
        self.detail_cover.pack(fill="x", pady=(0, 10))
        self.cover_pending_label = ttk.Label(self.details, text="", foreground="#995500", wraplength=250)
        self.cover_pending_label.pack(fill="x")
        self.detail_vars = {}
        self.detail_initial = {}
        self.detail_labels = {}
        self.detail_entries = {}
        for key, field in TAG_FIELDS:
            line = ttk.Frame(self.details)
            line.pack(fill="x", anchor="w", pady=2)
            ttk.Label(line, text=f"{field}:", width=13, anchor="nw").pack(side="left", anchor="nw")
            variable = tk.StringVar()
            entry = ttk.Entry(line, textvariable=variable, state="disabled")
            entry.pack(side="left", fill="x", expand=True)
            self.detail_vars[key] = variable
            self.detail_entries[key] = entry
            variable.trace_add("write", self.update_detail_save_button)
        for field in ("Duur", "Bestand"):
            line = ttk.Frame(self.details)
            line.pack(fill="x", anchor="w", pady=2)
            ttk.Label(line, text=f"{field}:", width=13, anchor="nw").pack(side="left", anchor="nw")
            value = ttk.Label(line, text="", wraplength=250, justify="left", anchor="nw")
            value.pack(side="left", fill="x", expand=True, anchor="nw")
            self.detail_labels[field] = value
        detail_actions = ttk.Frame(self.details)
        detail_actions.pack(fill="x", pady=(10, 0))
        ttk.Button(detail_actions, text="Selecteer huidig nummer",
                   command=self.select_playing_track).pack(fill="x", pady=2)
        self.save_detail_button = ttk.Button(
            detail_actions, text="Tags opslaan", command=self.save_detail_tags, state="disabled")
        self.save_detail_button.pack(fill="x", pady=2)
        cover_actions = ttk.LabelFrame(detail_actions, text="Album art", padding=4)
        cover_actions.pack(fill="x", pady=(6, 0))
        for column, (text, command) in enumerate((
                ("Kiezen", self.choose_detail_cover),
                ("Plakken", self.paste_detail_cover),
                ("Verwijderen", self.remove_detail_cover))):
            cover_actions.columnconfigure(column, weight=1, uniform="cover_actions")
            ttk.Button(cover_actions, text=text, command=command).grid(row=0, column=column, sticky="ew", padx=2)

    def build_playlists(self, parent):
        paned = ttk.PanedWindow(parent, orient="horizontal")
        paned.pack(fill="both", expand=True, pady=4)

        left = ttk.Frame(paned)
        self.pl_list = tk.Listbox(left, exportselection=False, width=30)
        self.pl_list.pack(fill="both", expand=True)
        self.pl_list.bind("<<ListboxSelect>>", self.on_playlist_select)
        ttk.Button(left, text="Ververs playlist zonder album art",
                   command=self.refresh_no_cover_playlist).pack(fill="x", pady=4, before=self.pl_list)
        row = ttk.Frame(left)
        row.pack(fill="x", pady=4)
        ttk.Button(row, text="Nieuw", command=self.new_playlist).pack(side="left")
        ttk.Button(row, text="Hernoem", command=self.rename_playlist).pack(side="left", padx=4)
        ttk.Button(row, text="Verwijder", command=self.delete_playlist).pack(side="left")
        paned.add(left, weight=1)

        right = ttk.Frame(paned)
        self.playlist_info = ttk.Label(right, text="Geen playlist geselecteerd", anchor="w")
        self.playlist_info.pack(side="top", fill="x", pady=(0, 4))
        self.pl_sort_key = None
        self.pl_sort_desc = False
        self.pl_sort_headers = (("position", "Positie", 70), ("title", "Titel", 280),
                                ("duration", "Duur", 70), ("artist", "Artiest", 200),
                                ("album", "Album", 200), ("year", "Jaar", 70))
        cols = tuple(key for key, _, _ in self.pl_sort_headers)
        self.pl_tree = ttk.Treeview(right, columns=cols, show="headings", selectmode="extended")
        for key, head, width in self.pl_sort_headers:
            self.pl_tree.heading(key, text=head, command=lambda k=key: self.sort_playlist_items(k))
            self.pl_tree.column(key, width=width, anchor="e" if key in ("year", "duration") else "w")
        sb = ttk.Scrollbar(right, command=self.pl_tree.yview)
        self.pl_tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.pl_tree.pack(side="left", fill="both", expand=True)
        self.pl_tree.bind("<Double-1>", lambda e: self.play_playlist())
        self.pl_tree.bind("<<TreeviewSelect>>", self.preview_selected_playlist_track)
        row = ttk.Frame(right)
        row.pack(fill="x", side="bottom", pady=4, before=self.pl_tree)
        for text, cmd in (("Omhoog", lambda: self.move_item(-1)), ("Omlaag", lambda: self.move_item(1)),
                          ("Verwijder uit lijst", self.remove_items),
                          ("Toevoegen aan playlist...", self.add_playlist_items_to_playlist),
                          ("Exporteer M3U...", self.export_m3u),
                          ("Afspelen op Sonos", self.play_playlist),
                          ("Willekeurig afspelen", self.shuffle_playlist)):
            ttk.Button(row, text=text, command=cmd).pack(side="left", padx=(0, 6))
        paned.add(right, weight=4)

    def build_sonos_bar(self):
        bar = self.sonos_bar = ttk.LabelFrame(self, text="Sonos", padding=6)
        bar.pack(fill="x", side="bottom", padx=6, pady=(0, 4))
        ttk.Button(bar, text="Zoek Sonos", command=self.find_sonos).pack(side="left")
        self.speaker_box = ttk.Combobox(bar, state="readonly", width=36)
        self.speaker_box.pack(side="left", padx=6)
        self.speaker_box.bind("<<ComboboxSelected>>", lambda e: self.load_volume_controls())
        for text, cmd in (("⏮", "previous"), ("⏯ Pauze/Hervat", "toggle"), ("⏭", "next"), ("⏹", "stop")):
            ttk.Button(bar, text=text, command=lambda c=cmd: self.transport(c)).pack(side="left", padx=2)
        ttk.Label(bar, text="Volume").pack(side="left", padx=(16, 4))
        self.volume = ttk.Scale(bar, from_=0, to=100, orient="horizontal", length=180)
        self.volume.pack(side="left")
        self.volume.bind("<ButtonRelease-1>", self.apply_volume)
        self.cover_photo = None
        self.cover_preview = ttk.Label(bar, text="Geen hoes", anchor="center", width=12)
        self.cover_preview.pack(side="right", padx=(10, 4))
        self.now_playing = ttk.Label(bar, text="", width=28, wraplength=190)
        self.now_playing.pack(side="right", padx=4)
        progress = ttk.Frame(bar)
        progress.pack(side="bottom", fill="x", pady=(6, 0))
        self.progress_current = ttk.Label(progress, text="0:00", width=6, anchor="e")
        self.progress_current.pack(side="left", padx=(0, 6))
        self.seek_scale = ttk.Scale(progress, from_=0, to=1, orient="horizontal", state="disabled")
        self.seek_scale.pack(side="left", fill="x", expand=True)
        self.seek_scale.bind("<ButtonPress-1>", self.begin_seek)
        self.seek_scale.bind("<ButtonRelease-1>", self.finish_seek)
        self.progress_total = ttk.Label(progress, text="0:00", width=6, anchor="w")
        self.progress_total.pack(side="left", padx=(6, 0))
        self.member_volume_area = ttk.LabelFrame(self, text="Volume per speaker / stereopaar", padding=6)
        self.member_volume_rows = ttk.Frame(self.member_volume_area)
        self.member_volume_rows.pack(fill="x")
        self.member_volume_controls = {}

    # ------------------------------------------------------------ bibliotheek
    def set_status(self, text):
        self.status.set(text)

    def poll_messages(self):
        try:
            while True:
                kind, payload = self.msgs.get_nowait()
                if kind == "status":
                    self.set_status(payload)
                elif kind == "scan_done":
                    self.scanning = False
                    count, added, removed, imported, missing, errors = payload
                    self.set_status(f"Scan klaar: {count} bestanden, {added} nieuw/gewijzigd, {removed} verwijderd; "
                                    f"{imported} playlists geïmporteerd, {missing} nummers niet gevonden, "
                                    f"{errors} playlists niet leesbaar.")
                    self.refresh_artists()
                    self.refresh_tracks()
                    selected = self.current_playlist()
                    self.refresh_playlists(selected[0] if selected else None)
                    self.refresh_no_cover_playlist()
                elif kind == "call":
                    payload()
        except queue.Empty:
            pass
        self.after(200, self.poll_messages)

    def post(self, kind, payload):
        self.msgs.put((kind, payload))

    def add_folder(self):
        folder = filedialog.askdirectory(title="Kies je muziekmap")
        if folder:
            folder = normalized_path(folder)
            existing = (path_key(row[0]) for row in self.conn.execute("SELECT path FROM folders"))
            if path_key(folder) not in existing:
                self.conn.execute("INSERT INTO folders(path) VALUES(?)", (folder,))
            self.conn.commit()
            self.start_scan([folder])

    def rescan(self):
        folders = [r[0] for r in self.conn.execute("SELECT path FROM folders")]
        if not folders:
            messagebox.showinfo("MP3 Manager", "Voeg eerst een map toe.")
            return
        self.start_scan(folders)

    def start_scan(self, folders):
        if self.scanning:
            messagebox.showinfo("MP3 Manager", "Er loopt al een scan.")
            return
        self.scanning = True
        self._cover_revision += 1
        self._cover_refresh_pending = True

        def worker():
            try:
                result = scan_folders(folders, lambda m: self.post("status", m))
                self.post("scan_done", result)
            except Exception as exc:
                message = f"Scan mislukt:\n{exc}"
                def scan_failed(message=message):
                    self.scanning = False
                    messagebox.showerror("MP3 Manager", message)
                    self.refresh_no_cover_playlist()
                self.post("call", scan_failed)

        threading.Thread(target=worker, daemon=True).start()
        self.set_status("Scannen gestart...")

    def change_browse_mode(self, event=None):
        self.refresh_artists()
        self.refresh_tracks()

    def refresh_artists(self, preserve_filter=False):
        previous_filter = self.filter if preserve_filter else None
        self.artist_tree.delete(*self.artist_tree.get_children())
        self.artist_nodes.clear()
        self.artist_tree.insert("", "end", iid="all", text="Alle muziek")
        self.artist_nodes["all"] = None
        if self.browse_mode.get() == "Albums":
            rows = self.conn.execute(
                "SELECT album, CASE WHEN COUNT(DISTINCT NULLIF(TRIM(artist),'') COLLATE ARTIST_NOCASE) > 1 "
                "THEN 'Diversen' ELSE COALESCE(MAX(NULLIF(TRIM(artist),'')), ?) END, COUNT(*) "
                "FROM tracks WHERE TRIM(COALESCE(album,'')) <> '' AND LOWER(TRIM(album)) <> LOWER(?) "
                "GROUP BY album ORDER BY album COLLATE NOCASE", (UNKNOWN, UNKNOWN))
            for i, (album, artist, n) in enumerate(rows):
                iid = f"album{i}"
                self.artist_nodes[iid] = (None, album)
                self.artist_tree.insert("", "end", iid=iid,
                                       text=f"{album} ({artist}) ({n})")
        else:
            rows = self.conn.execute(
                "SELECT MIN(COALESCE(artist,'') COLLATE BINARY), COUNT(*) FROM tracks "
                "GROUP BY COALESCE(artist,'') COLLATE ARTIST_NOCASE "
                "ORDER BY COALESCE(artist,'') COLLATE ARTIST_NOCASE")
            for i, (artist, n) in enumerate(rows):
                iid = f"a{i}"
                self.artist_nodes[iid] = (artist, None)
                self.artist_tree.insert("", "end", iid=iid, text=f"{artist or UNKNOWN} ({n})")
                self.artist_tree.insert(iid, "end", iid=f"{iid}_dummy", text="...")
        self.filter = None
        if preserve_filter:
            for iid, node_filter in list(self.artist_nodes.items()):
                if self.artist_filters_equal(node_filter, previous_filter):
                    self.filter = node_filter
                    self.artist_tree.selection_set(iid)
                    self.artist_tree.focus(iid)
                    break
                if (previous_filter and previous_filter[0] is not None
                        and previous_filter[1] is not None
                        and self.artist_filters_equal(node_filter, (previous_filter[0], None))):
                    self.artist_tree.focus(iid)
                    self.on_artist_open(None)
                    self.artist_tree.item(iid, open=True)
                    for child in self.artist_tree.get_children(iid):
                        if self.artist_filters_equal(self.artist_nodes.get(child), previous_filter):
                            self.filter = self.artist_nodes[child]
                            self.artist_tree.selection_set(child)
                            self.artist_tree.focus(child)
                            break
                    break
            if not self.artist_tree.selection():
                self.artist_tree.selection_set("all")
                self.artist_tree.focus("all")
        elif not self.artist_tree.selection():
            self.artist_tree.selection_set("all")
            self.artist_tree.focus("all")
        self._selected_artist_iid = self.artist_tree.selection()[0]

    @staticmethod
    def artist_filters_equal(left, right):
        if left is None or right is None:
            return left is right
        left_artist, left_album = left
        right_artist, right_album = right
        same_artist = (left_artist is right_artist if left_artist is None or right_artist is None
                       else left_artist.casefold() == right_artist.casefold())
        return same_artist and left_album == right_album

    def on_artist_open(self, event):
        iid = self.artist_tree.focus()
        children = self.artist_tree.get_children(iid)
        if len(children) == 1 and children[0].endswith("_dummy"):
            self.artist_tree.delete(children[0])
            artist = self.artist_nodes[iid][0]
            for j, (album, n) in enumerate(self.conn.execute(
                    "SELECT album, COUNT(*) FROM tracks WHERE COALESCE(artist,'') = ? COLLATE ARTIST_NOCASE "
                    "AND TRIM(COALESCE(album,'')) <> '' AND LOWER(TRIM(album)) <> LOWER(?) "
                    "GROUP BY album ORDER BY album COLLATE NOCASE", (artist, UNKNOWN))):
                cid = f"{iid}_{j}"
                self.artist_nodes[cid] = (artist, album)
                self.artist_tree.insert(iid, "end", iid=cid,
                                       text=f"{album} ({artist or UNKNOWN}) ({n})")

    def on_artist_select(self, event):
        sel = self.artist_tree.selection()
        if not sel:
            return
        selected_iid = sel[0]
        selected_filter = self.artist_nodes.get(selected_iid)
        if selected_filter == self.filter:
            self._selected_artist_iid = selected_iid
            return
        if not self.confirm_detail_changes_discard():
            restore_iid = self._selected_artist_iid
            if not self.artist_tree.exists(restore_iid):
                restore_iid = "all"
            self.artist_tree.selection_set(restore_iid)
            self.artist_tree.focus(restore_iid)
            return
        self.clear_track_details()
        self._selected_artist_iid = selected_iid
        self.filter = selected_filter
        self.refresh_tracks(select_first=True)

    def schedule_search(self):
        if self._search_job:
            self.after_cancel(self._search_job)
        self._search_job = self.after(300, self.refresh_tracks)

    def sort_by(self, key):
        self.sort_desc = (not self.sort_desc) if key == self.sort_key else False
        self.sort_key = key
        self.refresh_tracks()

    def refresh_tracks(self, preserve_selection=None, select_first=False):
        if self._search_job:
            self.after_cancel(self._search_job)
            self._search_job = None
        if self._track_load_job:
            self.after_cancel(self._track_load_job)
            self._track_load_job = None
        where, args = [], []
        if self.filter:
            if self.filter[0] is not None:
                where.append("COALESCE(artist,'') = ? COLLATE ARTIST_NOCASE")
                args.append(self.filter[0])
            if self.filter[1] is not None:
                where.append("album=?")
                args.append(self.filter[1])
        for word in self.search.get().split():
            where.append("(artist||' '||album||' '||title||' '||genre||' '||year) LIKE ?")
            args.append(f"%{word}%")
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        order = next(c[3] for c in COLUMNS if c[0] == self.sort_key).format(d="DESC" if self.sort_desc else "")
        self._track_rows = self.conn.execute(f"{SELECT}{clause} ORDER BY {order}", args).fetchall()
        available = {r[0] for r in self._track_rows}
        if (preserve_selection and not set(preserve_selection).issubset(available)
                and (self.filter or self.search.get())):
            # Gewijzigde tags kunnen buiten het actieve filter of de zoekopdracht vallen.
            self.filter = None
            self.artist_tree.selection_set("all")
            self.artist_tree.focus("all")
            self.search.set("")
            self.refresh_tracks(preserve_selection)
            return
        selection = preserve_selection or ([self._track_rows[0][0]] if select_first and self._track_rows else [])
        self._pending_track_selection = [tid for tid in selection if tid in available] or None
        self.tree.delete(*self.tree.get_children())
        self.load_track_batch(0)
        if select_first and not self._track_rows:
            self.clear_track_details()

    def load_track_batch(self, start):
        end = min(start + TRACK_BATCH_SIZE, len(self._track_rows))
        for r in self._track_rows[start:end]:
            playing = r[0] == self.playing_track_id
            self.tree.insert("", "end", iid=str(r[0]), tags=("playing",) if playing else (), values=(
                "▶" if playing else "", r[1], r[2], r[3] or "", r[4], r[5], r[6], fmt_duration(r[7]), r[8]))
        if self._pending_track_selection and all(
                self.tree.exists(str(tid)) for tid in self._pending_track_selection):
            selected = [str(tid) for tid in self._pending_track_selection]
            self._pending_track_selection = None
            self.tree.selection_set(selected)
            self.tree.focus(selected[0])
            self.tree.see(selected[0])
        total = len(self._track_rows)
        if end < total:
            self.count_label.config(text=f"{end} van {total} nummers laden...")
            self._track_load_job = self.after(1, lambda: self.load_track_batch(end))
        else:
            self.count_label.config(text=f"{total} nummers")
            self._track_load_job = None

    def selected_ids(self):
        return [int(i) for i in self.tree.selection()]

    def select_playing_track(self):
        track_id = self.playing_track_id
        if track_id is None:
            self.set_status("Er wordt geen nummer door MP3 Manager afgespeeld.")
            return
        if not self.conn.execute("SELECT 1 FROM tracks WHERE id=?", (track_id,)).fetchone():
            self.set_status("Het huidige nummer staat niet meer in de bibliotheek.")
            return
        if self.notebook.index("current") == 1:
            playlist = self.current_playlist()
            item = self.conn.execute(
                "SELECT id FROM playlist_items WHERE playlist_id=? AND track_id=? ORDER BY pos LIMIT 1",
                (playlist[0], track_id)).fetchone() if playlist else None
            if not item:
                self.set_status("Het huidige nummer staat niet in de geselecteerde playlist.")
                return
            if track_id != self.detail_track_id:
                if not self.confirm_detail_changes_discard():
                    return
                self.clear_track_details()
            item_id = str(item[0])
            self.pl_tree.selection_set(item_id)
            self.pl_tree.focus(item_id)
            self.pl_tree.see(item_id)
            self.select_detail_track(track_id, self.pl_tree)
            return
        if track_id != self.detail_track_id:
            if not self.confirm_detail_changes_discard():
                return
            self.clear_track_details()

        self.notebook.select(0)
        item = str(track_id)
        if self._search_job or not any(row[0] == track_id for row in self._track_rows):
            # Herstel de selectie ook als een zoekopdracht of filter het nummer verbergt.
            self.refresh_tracks(preserve_selection=[track_id])
        elif self.tree.exists(item):
            self._pending_track_selection = None
            self.tree.selection_set(item)
            self.tree.focus(item)
            self.tree.see(item)
            self.select_detail_track(track_id, self.tree)
        else:
            # De rij komt nog mee in een volgende laadbatch.
            self._pending_track_selection = [track_id]

    def mark_playing_track(self, track_id):
        """Werk uitsluitend de oude en nieuwe rij bij; verander de selectie niet."""
        old_id = self.playing_track_id
        self.playing_track_id = track_id
        for item_id, playing in ((old_id, False), (track_id, True)):
            if item_id is not None and self.tree.exists(str(item_id)):
                self.tree.set(str(item_id), "playing", "▶" if playing else "")
                self.tree.item(str(item_id), tags=("playing",) if playing else ())

    def detail_tags_changed(self):
        return (self.detail_track_id is not None and (self._pending_cover is not None or any(
            variable.get().strip() != self.detail_initial.get(key, "")
            for key, variable in self.detail_vars.items())))

    def update_detail_save_button(self, *_):
        if not hasattr(self, "save_detail_button"):
            return
        state = "normal" if self.detail_tags_changed() and not self._detail_save_in_progress else "disabled"
        self.save_detail_button.configure(state=state)

    def restore_detail_selection(self, tree):
        saved_track, saved_items = self._detail_selections.get(tree, (None, ()))
        items = [item for item in saved_items if tree.exists(item)] if saved_track == self.detail_track_id else []
        if tree is self.tree and not items and self.tree.exists(str(self.detail_track_id)):
            items = [str(self.detail_track_id)]
        tree.selection_set(items)
        if items:
            tree.focus(items[0])
            tree.see(items[0])

    def confirm_detail_changes_discard(self):
        if self._detail_save_in_progress:
            self.set_status("Wacht tot het opslaan is voltooid.")
            return False
        if not self.detail_tags_changed():
            return True
        self._confirming_track_switch = True
        try:
            discard = messagebox.askyesno(
                "Niet-opgeslagen wijzigingen",
                "De tags of album art zijn gewijzigd maar niet opgeslagen.\n\n"
                "Wijzigingen verwerpen en een andere selectie maken?",
                parent=self)
        finally:
            self._confirming_track_switch = False
        if discard:
            self._pending_cover = None
            self.cover_pending_label.configure(text="")
        return discard

    def select_detail_track(self, track_id, tree):
        if self._confirming_track_switch:
            return
        if track_id != self.detail_track_id and not self.confirm_detail_changes_discard():
            self.restore_detail_selection(tree)
            return
        self._detail_selections[tree] = (track_id, tree.selection())
        if track_id != self.detail_track_id or not self.detail_tags_changed():
            self.show_track_details(track_id)

    def clear_details_for_multiple_selection(self, tree, selection):
        if not self.confirm_detail_changes_discard():
            self.restore_detail_selection(tree)
            return
        self.clear_track_details()
        self._detail_selections[tree] = (None, tuple(selection))

    def preview_selected_cover(self, event=None):
        ids = self.selected_ids()
        if self._pending_track_selection:
            if not ids:
                return
            # Een nieuwe keuze van de gebruiker gaat vóór het herstellen van de oude selectie.
            self._pending_track_selection = None
        if len(ids) > 1:
            self.clear_details_for_multiple_selection(self.tree, self.tree.selection())
            return
        if ids:
            self.select_detail_track(ids[0], self.tree)
        elif not self.detail_tags_changed():
            self.clear_track_details()

    def preview_selected_playlist_track(self, event=None):
        selection = self.pl_tree.selection()
        if len(selection) > 1:
            self.clear_details_for_multiple_selection(self.pl_tree, selection)
            return
        if not selection:
            if not self.detail_tags_changed():
                self.clear_track_details()
            return
        row = self.conn.execute("SELECT track_id FROM playlist_items WHERE id=?", (int(selection[0]),)).fetchone()
        if row:
            self.select_detail_track(row[0], self.pl_tree)

    def clear_track_details(self):
        self.detail_track_id = None
        for variable in self.detail_vars.values():
            variable.set("")
        for entry in self.detail_entries.values():
            entry.configure(state="disabled")
        self.detail_initial = {}
        for value in self.detail_labels.values():
            value.configure(text="")
        self.detail_photo = None
        self.detail_cover.configure(image="", text="Geen selectie")
        self.cover_pending_label.configure(text="")
        self.update_detail_save_button()

    def show_track_details(self, track_id):
        row = self.conn.execute(
            "SELECT title, artist, album, albumartist, track_no, year, genre, duration, path "
            "FROM tracks WHERE id=?", (track_id,)).fetchone()
        if not row:
            self.clear_track_details()
            return
        self.detail_track_id = track_id
        for entry in self.detail_entries.values():
            entry.configure(state="normal")
        values = {"title": row[0] or "", "artist": row[1] or "", "album": row[2] or "",
                  "albumartist": row[3] or "", "tracknumber": str(row[4] or ""),
                  "date": row[5] or "", "genre": row[6] or ""}
        self.detail_initial = values.copy()
        for key, value in values.items():
            self.detail_vars[key].set(value)
        self.detail_labels["Duur"].configure(text=fmt_duration(row[7]))
        self.detail_labels["Bestand"].configure(text=row[8] or "")
        cover = self._pending_cover[1] if self._pending_cover and track_id in self._pending_cover[0] else get_cover(row[8])[0]
        self.display_detail_cover(cover)
        self.update_detail_save_button()

    def display_detail_cover(self, cover):
        if cover:
            try:
                image = Image.open(BytesIO(cover)).convert("RGB")
                image.thumbnail((240, 240))
                self.detail_photo = ImageTk.PhotoImage(image)
                self.detail_cover.configure(image=self.detail_photo, text="")
            except Exception:
                self.detail_photo = None
                self.detail_cover.configure(image="", text="Ongeldige album art")
        else:
            self.detail_photo = None
            self.detail_cover.configure(image="", text="Geen album art")

    def show_cover(self, track_id, label=None):
        row = self.conn.execute("SELECT path FROM tracks WHERE id=?", (track_id,)).fetchone()
        cover, _ = get_cover(row[0]) if row else (None, None)
        if cover:
            try:
                image = Image.open(BytesIO(cover)).convert("RGB")
                image.thumbnail((112, 112))
                self.cover_photo = ImageTk.PhotoImage(image)
                self.cover_preview.configure(image=self.cover_photo, text="")
            except Exception:
                self.cover_photo = None
                self.cover_preview.configure(image="", text="Ongeldige hoes")
        else:
            self.cover_photo = None
            self.cover_preview.configure(image="", text="Geen hoes")
        if label is not None:
            self.now_playing.configure(text=label)

    def choose_cover(self, ids=None):
        ids = self.selected_ids() if ids is None else ids
        if not ids:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst één of meer nummers.")
            return
        path = filedialog.askopenfilename(
            title="Kies album art", filetypes=[("Afbeeldingen", "*.jpg *.jpeg *.png *.webp *.bmp *.gif"),
                                               ("Alle bestanden", "*.*")])
        if not path:
            return
        try:
            with Image.open(path) as source:
                cover = encode_cover(source)
        except Exception as exc:
            messagebox.showerror("MP3 Manager", f"Afbeelding openen mislukt:\n{exc}")
            return
        self.stage_cover(ids, cover, "image/jpeg")

    def paste_cover(self, ids=None):
        ids = self.selected_ids() if ids is None else ids
        if not ids:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst één of meer nummers.")
            return
        try:
            clipboard = ImageGrab.grabclipboard()
            if isinstance(clipboard, Image.Image):
                with clipboard:
                    cover = encode_cover(clipboard)
            elif isinstance(clipboard, list) and len(clipboard) == 1:
                with Image.open(clipboard[0]) as source:
                    cover = encode_cover(source)
            else:
                messagebox.showinfo("MP3 Manager", "Kopieer eerst één afbeelding naar het klembord.")
                return
        except Exception as exc:
            messagebox.showerror("MP3 Manager", f"Afbeelding van klembord lezen mislukt:\n{exc}")
            return
        self.stage_cover(ids, cover, "image/jpeg")

    def choose_detail_cover(self):
        if self.detail_track_id is None:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst een nummer.")
            return
        self.choose_cover([self.detail_track_id])

    def paste_detail_cover(self):
        if self.detail_track_id is None:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst een nummer.")
            return
        self.paste_cover([self.detail_track_id])

    def remove_cover(self, ids=None):
        ids = self.selected_ids() if ids is None else ids
        if not ids:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst één of meer nummers.")
            return
        if messagebox.askyesno("Album art verwijderen", f"Album art verwijderen uit {len(ids)} bestand(en)?"):
            self.stage_cover(ids, None, None)

    def remove_detail_cover(self):
        if self.detail_track_id is None:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst een nummer.")
            return
        self.remove_cover([self.detail_track_id])

    def stage_cover(self, ids, image_bytes, mime):
        if self._detail_save_in_progress:
            self.set_status("Wacht tot het opslaan is voltooid.")
            return
        if self.detail_track_id not in ids:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst het nummer in de bibliotheek.")
            return
        ids = tuple(dict.fromkeys(ids))
        if (self._pending_cover and set(self._pending_cover[0]) != set(ids)
                and not messagebox.askyesno("Album art", "De nog niet opgeslagen albumartwijziging voor "
                                            "een andere selectie vervangen?", parent=self)):
            return
        self._pending_cover = (ids, image_bytes, mime)
        self.display_detail_cover(image_bytes)
        self.cover_pending_label.configure(text=f"Album art gewijzigd voor {len(ids)} nummer(s); nog niet opgeslagen.")
        self.update_detail_save_button()
        self.set_status("Album art staat klaar. Klik op 'Tags opslaan' om de wijziging te bewaren.")

    # ------------------------------------------------------------ tags
    def edit_tags(self):
        if self._detail_save_in_progress:
            self.set_status("Wacht tot het opslaan is voltooid.")
            return
        self.edit_tag_ids(self.selected_ids())

    def edit_detail_tags(self):
        if self.detail_track_id is None:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst een nummer.")
            return
        self.edit_tag_ids([self.detail_track_id])

    def save_detail_tags(self):
        if self._detail_save_in_progress:
            self.set_status("Wacht tot het opslaan is voltooid.")
            return
        if self.detail_track_id is None:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst een nummer.")
            return
        changes = {key: variable.get().strip() for key, variable in self.detail_vars.items()
                   if variable.get().strip() != self.detail_initial.get(key, "")}
        if not changes and self._pending_cover is None:
            self.set_status("Geen wijzigingen om op te slaan.")
            return
        row = self.conn.execute(
            "SELECT id, path, artist, album, albumartist, title, track_no, year, genre "
            "FROM tracks WHERE id=?", (self.detail_track_id,)).fetchone()
        if not row:
            self.clear_track_details()
            return
        tid, path, artist, album, albumartist, title, track_no, year, genre = row
        track = dict(id=tid, path=path, artist=artist, album=album, albumartist=albumartist,
                     title=title, tracknumber=str(track_no or ""), date=year, genre=genre)
        self._detail_save_in_progress = True
        self.update_detail_save_button()
        self.save_tag_rows([track] if changes else [], changes, self.detail_track_id,
                           pending_cover=self._pending_cover, detail_save=True)

    def edit_tag_ids(self, ids):
        if not ids:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst nummers.")
            return
        detail_id = self.detail_track_id
        marks = ",".join("?" * len(ids))
        cur = self.conn.execute(
            f"SELECT id, path, artist, album, albumartist, title, track_no, year, genre FROM tracks "
            f"WHERE id IN ({marks})", ids)
        rows = []
        for tid, path, artist, album, albumartist, title, track_no, year, genre in cur:
            rows.append(dict(id=tid, path=path, artist=artist, album=album, albumartist=albumartist,
                             title=title, tracknumber=str(track_no or ""), date=year, genre=genre))
        dialog = TagDialog(self, rows)
        self.wait_window(dialog)
        if not dialog.result:
            return
        self.save_tag_rows(rows, dialog.result, detail_id)

    def save_tag_rows(self, rows, changes, detail_id=None, pending_cover=None, detail_save=False):
        self.set_status("Wijzigingen opslaan...")
        self._cover_saves += 1
        self._cover_revision += 1
        if self._cover_refreshing:
            self._cover_refresh_pending = True

        def worker():
            errors = []
            saved_ids = []
            covers_saved = []
            conn = None
            try:
                conn = connect()
                for r in rows:
                    try:
                        write_tags(r["path"], changes)
                        sets = {"mtime": os.path.getmtime(r["path"])}
                        for key, value in changes.items():
                            if key == "tracknumber":
                                sets["track_no"] = parse_track_no(value)
                            elif key == "date":
                                sets["year"] = value[:4]
                            else:
                                sets[key] = value
                        conn.execute("UPDATE tracks SET " + ",".join(f"{k}=?" for k in sets) + " WHERE id=?",
                                     (*sets.values(), r["id"]))
                        saved_ids.append(r["id"])
                    except Exception as exc:
                        errors.append(f"Tags {os.path.basename(r['path'])}: {exc}")
                if pending_cover:
                    ids, image_bytes, mime = pending_cover
                    for tid in ids:
                        try:
                            row = conn.execute("SELECT path FROM tracks WHERE id=?", (tid,)).fetchone()
                            if not row:
                                raise ValueError("Nummer niet meer in de bibliotheek")
                            path = row[0]
                            set_cover(path, image_bytes, mime)
                            conn.execute("UPDATE tracks SET mtime=? WHERE id=?", (os.path.getmtime(path), tid))
                            covers_saved.append(tid)
                        except Exception as exc:
                            errors.append(f"Album art nummer {tid}: {exc}")
                conn.commit()
            except Exception as exc:
                saved_ids.clear()
                covers_saved.clear()
                errors.append(f"Opslaan mislukt: {exc}")
            finally:
                if conn is not None:
                    conn.close()

            def done():
                if detail_save:
                    self._detail_save_in_progress = False
                covers_saved_set = set(covers_saved)
                self._cover_saves -= 1
                if pending_cover:
                    if covers_saved:
                        self.update_no_cover_items(covers_saved, bool(pending_cover[1]))
                if self._cover_refresh_pending:
                    self.refresh_no_cover_playlist()
                if pending_cover and self._pending_cover is pending_cover:
                    remaining = tuple(tid for tid in pending_cover[0] if tid not in covers_saved_set)
                    self._pending_cover = (remaining, pending_cover[1], pending_cover[2]) if remaining else None
                    self.cover_pending_label.configure(
                        text=f"Album art nog niet opgeslagen voor {len(remaining)} nummer(s)." if remaining else "")
                if self.pq_active and self.pq_index >= 0 and self.pq_ids[self.pq_index] in covers_saved_set:
                    self.show_cover(self.pq_ids[self.pq_index], self.now_playing.cget("text"))
                if self.detail_track_id in saved_ids:
                    row = self.conn.execute(
                        "SELECT artist, album, albumartist, title, track_no, year, genre FROM tracks WHERE id=?",
                        (self.detail_track_id,)).fetchone()
                    if row:
                        saved = dict(zip(("artist", "album", "albumartist", "title", "tracknumber", "date", "genre"),
                                         (row[0] or "", row[1] or "", row[2] or "", row[3] or "",
                                          str(row[4] or ""), row[5] or "", row[6] or "")))
                        for key in changes:
                            self.detail_initial[key] = saved[key]
                self.update_detail_save_button()
                if saved_ids:
                    selected = self.selected_ids()
                    self.refresh_artists(preserve_filter=True)
                    self.refresh_tracks(preserve_selection=selected)
                if errors:
                    messagebox.showerror("MP3 Manager", "Fouten:\n" + "\n".join(errors[:10]))
                    self.set_status("Niet alle wijzigingen konden worden opgeslagen.")
                else:
                    self.set_status("Wijzigingen opgeslagen.")
            self.post("call", done)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------ playlists
    def refresh_no_cover_playlist(self):
        if self.scanning or self._cover_saves or self._cover_refreshing:
            self._cover_refresh_pending = True
            return
        self._cover_refresh_pending = False
        self._cover_refreshing = True
        revision = self._cover_revision
        self.set_status("Album art controleren in de hele bibliotheek...")

        def worker():
            try:
                conn = connect()
                try:
                    tracks = conn.execute(
                        "SELECT id, path FROM tracks ORDER BY artist COLLATE NOCASE, "
                        "album COLLATE NOCASE, track_no, title COLLATE NOCASE, id").fetchall()
                finally:
                    conn.close()
                missing, errors = find_tracks_without_cover(tracks, lambda text: self.post("status", text))
                self.post("call", lambda: self.finish_no_cover_refresh(revision, missing, errors))
            except Exception as exc:
                message = str(exc)
                self.post("call", lambda message=message: self.finish_no_cover_refresh(revision, None, message))

        threading.Thread(target=worker, daemon=True).start()

    def finish_no_cover_refresh(self, revision, missing, errors):
        self._cover_refreshing = False
        if revision != self._cover_revision or self.scanning or self._cover_saves:
            self._cover_refresh_pending = True
        elif missing is None:
            self.set_status(f"Playlist zonder album art bijwerken mislukt: {errors}")
        else:
            current_tracks = dict(self.conn.execute("SELECT id, path FROM tracks"))
            desired = [tid for tid, path in missing if current_tracks.get(tid) == path]
            desired_set = set(desired)
            existing = self.conn.execute(
                "SELECT id, track_id FROM playlist_items WHERE playlist_id=? ORDER BY pos",
                (self.no_cover_playlist_id,)).fetchall()
            existing_ids = {tid for _, tid in existing}
            with self.conn:
                self.conn.executemany("DELETE FROM playlist_items WHERE id=?",
                                      ((iid,) for iid, tid in existing if tid not in desired_set))
                position = self.conn.execute(
                    "SELECT COALESCE(MAX(pos), 0) FROM playlist_items WHERE playlist_id=?",
                    (self.no_cover_playlist_id,)).fetchone()[0]
                additions = [tid for tid in desired if tid not in existing_ids]
                self.conn.executemany(
                    "INSERT INTO playlist_items(playlist_id, pos, track_id) VALUES(?,?,?)",
                    ((self.no_cover_playlist_id, position + i, tid) for i, tid in enumerate(additions, 1)))
            if (self.current_playlist() or (None,))[0] == self.no_cover_playlist_id:
                was_empty = not self.pl_tree.get_children()
                self.refresh_playlist_items()
                items = self.pl_tree.get_children()
                if was_empty and items and self.detail_track_id is None:
                    self.pl_tree.selection_set(items[0])
                    self.pl_tree.focus(items[0])
                    self.pl_tree.see(items[0])
            self.set_status(f"Playlist zonder album art: {len(desired)} tracks; {errors} bestanden niet gecontroleerd.")
        if self._cover_refresh_pending:
            self.refresh_no_cover_playlist()

    def update_no_cover_items(self, track_ids, has_cover):
        with self.conn:
            for tid in track_ids:
                if has_cover:
                    self.conn.execute("DELETE FROM playlist_items WHERE playlist_id=? AND track_id=?",
                                      (self.no_cover_playlist_id, tid))
                elif not self.conn.execute(
                        "SELECT 1 FROM playlist_items WHERE playlist_id=? AND track_id=?",
                        (self.no_cover_playlist_id, tid)).fetchone():
                    self.conn.execute(
                        "INSERT INTO playlist_items(playlist_id, pos, track_id) "
                        "SELECT ?, COALESCE(MAX(pos), 0)+1, ? FROM playlist_items WHERE playlist_id=?",
                        (self.no_cover_playlist_id, tid, self.no_cover_playlist_id))
        if (self.current_playlist() or (None,))[0] == self.no_cover_playlist_id:
            self.refresh_playlist_items()

    def refresh_playlists(self, select=None):
        self.playlists = self.conn.execute("SELECT id, name FROM playlists ORDER BY name COLLATE NOCASE").fetchall()
        self.pl_list.delete(0, "end")
        for _, name in self.playlists:
            self.pl_list.insert("end", name)
        if select is not None:
            for i, (pid, _) in enumerate(self.playlists):
                if pid == select:
                    self.pl_list.selection_set(i)
        if (self.current_playlist() or (None,))[0] != self._displayed_playlist_id:
            self.on_playlist_select()
        else:
            self.refresh_playlist_items()

    def current_playlist(self):
        sel = self.pl_list.curselection()
        return self.playlists[sel[0]] if sel else None

    def on_playlist_select(self, event=None):
        if self._confirming_track_switch:
            return
        pl = self.current_playlist()
        playlist_id = pl[0] if pl else None
        if playlist_id == self._displayed_playlist_id:
            return
        first = self.conn.execute(
            "SELECT i.track_id FROM playlist_items i JOIN tracks t ON t.id=i.track_id "
            "WHERE i.playlist_id=? ORDER BY i.pos LIMIT 1", (playlist_id,)).fetchone() if pl else None
        first_track_id = first[0] if first else None
        if first_track_id != self.detail_track_id:
            if not self.confirm_detail_changes_discard():
                self.pl_list.selection_clear(0, "end")
                for i, (pid, _) in enumerate(self.playlists):
                    if pid == self._displayed_playlist_id:
                        self.pl_list.selection_set(i)
                        break
                return
            self.clear_track_details()
        self._displayed_playlist_id = playlist_id
        self.refresh_playlist_items()
        items = self.pl_tree.get_children()
        if items:
            self.pl_tree.selection_set(items[0])
            self.pl_tree.focus(items[0])
            self.pl_tree.see(items[0])

    def refresh_playlist_items(self):
        selected = self.pl_tree.selection()
        self.pl_tree.delete(*self.pl_tree.get_children())
        pl = self.current_playlist()
        if not pl:
            self.playlist_info.configure(text="Geen playlist geselecteerd")
            return
        rows = self.conn.execute(
            "SELECT i.id, t.title, t.artist, t.album, t.year, t.duration FROM playlist_items i "
            "JOIN tracks t ON t.id=i.track_id WHERE i.playlist_id=? ORDER BY i.pos", (pl[0],))
        count = total_duration = unknown_duration = 0
        for position, (iid, title, artist, album, year, dur) in enumerate(rows, 1):
            self.pl_tree.insert("", "end", iid=str(iid),
                                values=(position, title, fmt_duration(dur), artist, album, year or ""))
            count += 1
            if dur and dur > 0:
                total_duration += dur
            else:
                unknown_duration += 1
        info = f"Tracks: {count}   |   Totale speelduur: {sonos_time_string(total_duration)}"
        if unknown_duration:
            info += f" ({unknown_duration} met onbekende duur)"
        self.playlist_info.configure(text=info)
        self._apply_playlist_sort()
        selected = [iid for iid in selected if self.pl_tree.exists(iid)]
        if selected:
            self.pl_tree.selection_set(selected)

    def sort_playlist_items(self, key):
        if key == self.pl_sort_key:
            self.pl_sort_desc = not self.pl_sort_desc
        else:
            self.pl_sort_key = key
            self.pl_sort_desc = False
        self._apply_playlist_sort()

    def _apply_playlist_sort(self):
        for key, heading, _ in self.pl_sort_headers:
            marker = (" ▼" if self.pl_sort_desc else " ▲") if key == self.pl_sort_key else ""
            self.pl_tree.heading(key, text=heading + marker)
        if self.pl_sort_key is None:
            return

        def sort_value(item):
            value = self.pl_tree.set(item, self.pl_sort_key)
            if self.pl_sort_key in ("position", "year"):
                try:
                    return (0, int(value))
                except ValueError:
                    return (1, value.casefold())
            if self.pl_sort_key == "duration":
                try:
                    minutes, seconds = value.split(":")
                    return (0, int(minutes) * 60 + int(seconds))
                except (ValueError, TypeError):
                    return (1, -1)
            return value.casefold()

        items = sorted(self.pl_tree.get_children(""), key=sort_value, reverse=self.pl_sort_desc)
        for index, item in enumerate(items):
            self.pl_tree.move(item, "", index)

    def ask_name(self, title, initial=""):
        dialog = PlaylistChooser(self, [])
        dialog.title(title)
        dialog.box.set(initial)
        self.wait_window(dialog)
        return dialog.result

    def new_playlist(self):
        name = self.ask_name("Nieuwe playlist")
        if name:
            pid = self.create_playlist(name)
            self.refresh_playlists(pid)

    def create_playlist(self, name):
        row = self.conn.execute("SELECT id FROM playlists WHERE name=?", (name,)).fetchone()
        if row:
            return row[0]
        pid = self.conn.execute("INSERT INTO playlists(name) VALUES(?)", (name,)).lastrowid
        self.conn.commit()
        return pid

    def rename_playlist(self):
        pl = self.current_playlist()
        if not pl:
            return
        if pl[0] == self.no_cover_playlist_id:
            messagebox.showinfo("MP3 Manager", "Deze automatische playlist kan niet worden hernoemd.")
            return
        name = self.ask_name("Playlist hernoemen", pl[1])
        if name:
            try:
                self.conn.execute("UPDATE playlists SET name=? WHERE id=?", (name, pl[0]))
                self.conn.commit()
            except sqlite3.IntegrityError:
                messagebox.showerror("MP3 Manager", "Die naam bestaat al.")
            self.refresh_playlists(pl[0])

    def delete_playlist(self):
        pl = self.current_playlist()
        if pl and pl[0] == self.no_cover_playlist_id:
            messagebox.showinfo("MP3 Manager", "Deze automatische playlist kan niet worden verwijderd.")
            return
        if pl and messagebox.askyesno("MP3 Manager", f"Playlist '{pl[1]}' verwijderen?"):
            if not self.confirm_detail_changes_discard():
                return
            self.clear_track_details()
            self.conn.execute("DELETE FROM playlist_items WHERE playlist_id=?", (pl[0],))
            self.conn.execute("DELETE FROM imported_playlists WHERE playlist_id=?", (pl[0],))
            self.conn.execute("DELETE FROM playlists WHERE id=?", (pl[0],))
            self.conn.commit()
            self.refresh_playlists()

    def add_to_playlist(self):
        selected = set(self.tree.selection())
        ids = [int(i) for i in self.tree.get_children() if i in selected]
        self.add_track_ids_to_playlist(ids)

    def add_playlist_items_to_playlist(self):
        source = self.current_playlist()
        selected = set(self.pl_tree.selection())
        if not source or not selected:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst nummers.")
            return
        tracks_by_item = {str(iid): tid for iid, tid in self.conn.execute(
            "SELECT id, track_id FROM playlist_items WHERE playlist_id=?", (source[0],))}
        ids = [tracks_by_item[iid] for iid in self.pl_tree.get_children()
               if iid in selected and iid in tracks_by_item]
        self.add_track_ids_to_playlist(ids, source_playlist_id=source[0])

    def add_track_ids_to_playlist(self, ids, source_playlist_id=None):
        if not ids:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst nummers.")
            return
        dialog = PlaylistChooser(self, [n for _, n in self.conn.execute(
            "SELECT id, name FROM playlists WHERE id<>? AND id<>? ORDER BY name COLLATE NOCASE",
            (self.no_cover_playlist_id, source_playlist_id if source_playlist_id is not None else -1))])
        self.wait_window(dialog)
        if not dialog.result:
            return
        pid = self.create_playlist(dialog.result)
        if pid == self.no_cover_playlist_id:
            messagebox.showinfo("MP3 Manager", "De automatische playlist wordt automatisch gevuld.")
            return
        if pid == source_playlist_id:
            messagebox.showinfo("MP3 Manager", "Kies een andere playlist.")
            return
        pos = self.conn.execute("SELECT COALESCE(MAX(pos), 0) FROM playlist_items WHERE playlist_id=?",
                                (pid,)).fetchone()[0]
        self.conn.executemany("INSERT INTO playlist_items(playlist_id, pos, track_id) VALUES(?,?,?)",
                              [(pid, pos + n + 1, t) for n, t in enumerate(ids)])
        self.conn.commit()
        self.refresh_playlists(source_playlist_id if source_playlist_id is not None else pid)
        self.set_status(f"{len(ids)} nummer(s) toegevoegd aan '{dialog.result}'.")

    def remove_items(self):
        if (self.current_playlist() or (None,))[0] == self.no_cover_playlist_id:
            messagebox.showinfo("MP3 Manager", "De automatische playlist wordt automatisch bijgewerkt.")
            return
        sel = self.pl_tree.selection()
        if sel:
            self.conn.executemany("DELETE FROM playlist_items WHERE id=?", [(int(i),) for i in sel])
            self.conn.commit()
            self.refresh_playlist_items()

    def move_item(self, direction):
        pl = self.current_playlist()
        if pl and pl[0] == self.no_cover_playlist_id:
            messagebox.showinfo("MP3 Manager", "De automatische playlist wordt automatisch bijgewerkt.")
            return
        sel = [int(i) for i in self.pl_tree.selection()]
        if not pl or not sel:
            return
        order = [int(i) for i in self.pl_tree.get_children()]
        indexes = sorted(order.index(i) for i in sel)
        if direction < 0:
            for idx in indexes:
                if idx > 0 and order[idx - 1] not in sel:
                    order[idx - 1], order[idx] = order[idx], order[idx - 1]
        else:
            for idx in reversed(indexes):
                if idx < len(order) - 1 and order[idx + 1] not in sel:
                    order[idx + 1], order[idx] = order[idx], order[idx + 1]
        self.conn.executemany("UPDATE playlist_items SET pos=? WHERE id=?",
                              [(n, i) for n, i in enumerate(order, 1)])
        self.conn.commit()
        self.pl_sort_key = None
        self.pl_sort_desc = False
        self.refresh_playlist_items()
        self.pl_tree.selection_set([str(i) for i in sel])

    def export_m3u(self):
        pl = self.current_playlist()
        if not pl:
            return
        path = filedialog.asksaveasfilename(defaultextension=".m3u8", initialfile=f"{pl[1]}.m3u8",
                                            filetypes=[("M3U8-playlist", "*.m3u8"), ("M3U", "*.m3u")])
        if not path:
            return
        rows = self.conn.execute(
            "SELECT t.duration, t.artist, t.title, t.path FROM playlist_items i "
            "JOIN tracks t ON t.id=i.track_id WHERE i.playlist_id=? ORDER BY i.pos", (pl[0],)).fetchall()
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write("#EXTM3U\n")
            for dur, artist, title, p in rows:
                f.write(f"#EXTINF:{dur},{artist} - {title}\n{p}\n")
        self.set_status(f"{len(rows)} nummers geëxporteerd naar {path}.")

    # ------------------------------------------------------------ sonos
    def find_sonos(self):
        self.set_status("Sonos-speakers zoeken...")

        def worker():
            try:
                found = discover(timeout=5) or []
                devices = sorted((d for d in found if d.is_visible), key=lambda d: d.player_name.casefold())
                targets = self.build_sonos_targets(devices)
                self.post("call", lambda: self.devices_found(devices, targets))
            except Exception as exc:
                self.post("call", lambda: messagebox.showerror("MP3 Manager", f"Zoeken mislukt:\n{exc}"))

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def visible_group_members(group):
        """Hide bonded stereo partners; Sonos exposes each stereo pair as one visible room."""
        return sorted((member for member in group.members if member.is_visible),
                      key=lambda member: (member.player_name.casefold(), member.ip_address))

    def build_sonos_targets(self, devices):
        targets, groups = [], {}
        for device in devices:
            targets.append({"name": f"Speaker: {device.player_name} ({device.ip_address})",
                            "device": device, "group_id": None})
            group = device.group
            if group is not None and len(self.visible_group_members(group)) > 1:
                groups[group.uid] = group
        for group in groups.values():
            members = self.visible_group_members(group)
            targets.append({
                "name": "Groep: " + " + ".join(member.player_name for member in members),
                "device": group.coordinator,
                "group_id": group.uid,
                "members": frozenset(member.ip_address for member in group.members),
            })
        return sorted(targets, key=lambda target: target["name"].casefold())

    def devices_found(self, devices, targets):
        self.devices = devices
        self.sonos_targets = targets
        self.speaker_box["values"] = [target["name"] for target in targets]
        if targets:
            self.speaker_box.current(0)
            self.set_status(f"{len(devices)} speaker(s) en {len(targets) - len(devices)} groep(en) gevonden.")
            self.load_volume_controls()
        else:
            self.speaker_box.set("")
            self.member_volume_area.pack_forget()
            self.set_status("Geen Sonos gevonden. Zitten pc en Sonos op hetzelfde netwerk?")

    def current_target(self):
        i = self.speaker_box.current()
        targets = getattr(self, "sonos_targets", [])
        return targets[i] if 0 <= i < len(targets) else None

    def current_device(self):
        target = self.current_target()
        return target["device"] if target else None

    def coordinator(self, device):
        group = device.group
        return group.coordinator if group else device

    @staticmethod
    def resolve_group(target):
        group = target["device"].group
        if group is None:
            raise ValueError("De Sonos-groep is niet meer beschikbaar. Zoek opnieuw.")
        if target["group_id"] is not None and (
                group.uid != target["group_id"]
                or frozenset(member.ip_address for member in group.members) != target["members"]):
            raise ValueError("De Sonos-groep is gewijzigd. Zoek opnieuw.")
        return group

    def run_sonos(self, action, error_prefix="Sonos"):
        device = self.current_device()
        if device is None:
            messagebox.showinfo("MP3 Manager", "Zoek eerst Sonos-speakers en kies er één.")
            return

        def worker():
            try:
                action(device)
            except Exception as exc:
                self.post("call", lambda: self.set_status(f"{error_prefix} mislukt: {exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def load_volume_controls(self):
        target = self.current_target()
        if target is None:
            return
        for child in self.member_volume_rows.winfo_children():
            child.destroy()
        self.member_volume_controls.clear()
        self.member_volume_area.pack_forget()

        def worker():
            try:
                if target["group_id"] is not None:
                    group = self.resolve_group(target)
                    volume = group.volume
                    members = [(member, member.volume) for member in self.visible_group_members(group)]
                else:
                    volume = target["device"].volume
                    members = []
                self.post("call", lambda: self.update_volume_controls(target, volume, members))
            except Exception as exc:
                message = f"Volume ophalen mislukt: {exc}"
                self.post("call", lambda message=message: self.set_status(message))

        threading.Thread(target=worker, daemon=True).start()

    def update_volume_controls(self, target, volume, members):
        if self.current_target() is not target:
            return
        self.volume.set(volume)
        for child in self.member_volume_rows.winfo_children():
            child.destroy()
        self.member_volume_controls.clear()
        if not members:
            self.member_volume_area.pack_forget()
            return
        for member, member_volume in members:
            row = ttk.Frame(self.member_volume_rows)
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=member.player_name, width=22).pack(side="left", anchor="w")
            value = ttk.Label(row, text=f"{int(member_volume)}%", width=5, anchor="e")
            slider = ttk.Scale(
                row, from_=0, to=100, orient="horizontal",
                command=lambda amount, ip=member.ip_address: self.member_volume_changed(ip, amount),
            )
            slider.set(member_volume)
            slider.pack(side="left", fill="x", expand=True, padx=8)
            value.pack(side="right")
            slider.bind("<ButtonRelease-1>", lambda event, ip=member.ip_address: self.apply_member_volume(ip))
            self.member_volume_controls[member.ip_address] = (slider, value, target)
        self.member_volume_area.pack(fill="x", side="bottom", padx=6, pady=(0, 4), after=self.sonos_bar)

    def member_volume_changed(self, ip_address, value):
        controls = self.member_volume_controls.get(ip_address)
        if controls:
            controls[1].configure(text=f"{int(float(value))}%")

    def apply_member_volume(self, ip_address):
        controls = self.member_volume_controls.get(ip_address)
        if not controls or self.current_target() is not controls[2]:
            return
        target = controls[2]
        amount = int(float(controls[0].get()))
        self.set_status(f"Volume van speaker instellen op {amount}%...")

        def worker():
            try:
                group = self.resolve_group(target)
                member = next(m for m in self.visible_group_members(group) if m.ip_address == ip_address)
                member.volume = amount
                message = f"Volume van {member.player_name} ingesteld op {amount}% ."
            except Exception as exc:
                message = f"Volume per speaker instellen mislukt: {exc}"
            self.post("call", lambda: self.set_status(message))

        threading.Thread(target=worker, daemon=True).start()

    def apply_volume(self, event=None):
        target = self.current_target()
        if target is None:
            return
        vol = int(float(self.volume.get()))
        self.set_status(f"Volume instellen op {vol}%...")

        def worker():
            try:
                if target["group_id"] is not None:
                    self.resolve_group(target).volume = vol
                else:
                    target["device"].volume = vol
                message = f"Volume ingesteld op {vol}% voor {target['name']}."
            except Exception as exc:
                message = f"Volume instellen mislukt: {exc}"
            self.post("call", lambda: self.set_status(message))

        threading.Thread(target=worker, daemon=True).start()

    def reset_playback_progress(self):
        self._seek_dragging = False
        self._seek_in_progress = False
        self._seek_revision += 1
        self._playback_duration = 0
        self.seek_scale.configure(from_=0, to=1, state="disabled")
        self.seek_scale.set(0)
        self.progress_current.configure(text="0:00")
        self.progress_total.configure(text="0:00")

    def begin_seek(self, event=None):
        if self.pq_active and self._playback_duration > 0 and not self._seek_in_progress:
            self._seek_dragging = True

    def finish_seek(self, event=None):
        self._seek_dragging = False
        if not self.pq_active or self.pq_coord is None or self._playback_duration <= 0:
            return
        target = min(self._playback_duration, max(0, int(round(float(self.seek_scale.get())))))
        self._seek_in_progress = True
        self._seek_revision += 1
        revision = self._seek_revision
        gen = self.pq_gen
        coord = self.pq_coord

        def worker():
            try:
                if gen != self.pq_gen:
                    return
                coord.seek(sonos_time_string(target))
                self.post("call", lambda: self.seek_finished(gen, revision, target))
            except Exception as exc:
                message = str(exc)
                self.post("call", lambda: self.seek_failed(gen, revision, message))

        threading.Thread(target=worker, daemon=True).start()

    def seek_finished(self, gen, revision, position):
        if gen != self.pq_gen or revision != self._seek_revision:
            return
        self._seek_in_progress = False
        self.seek_scale.set(position)
        self.progress_current.configure(text=fmt_duration(position))
        self.set_status(f"Afspeelpositie: {fmt_duration(position)}.")

    def seek_failed(self, gen, revision, error):
        if gen != self.pq_gen or revision != self._seek_revision:
            return
        self._seek_in_progress = False
        self.set_status(f"Zoeken in nummer mislukt: {error}")
        self.after(100, lambda: self.poll_playback(gen))

    def update_playback_progress(self, position, duration):
        if not duration or position is None:
            return
        self._playback_duration = duration
        self.progress_total.configure(text=fmt_duration(duration))
        if not self._seek_dragging and not self._seek_in_progress:
            position = min(position, duration)
            self.seek_scale.configure(from_=0, to=max(1, duration), state="normal")
            self.seek_scale.set(position)
            self.progress_current.configure(text=fmt_duration(position))

    # De afspeellijst wordt volledig door dit programma beheerd: de Sonos-wachtrij
    # wordt niet gebruikt. Elk nummer wordt los gestart met play_uri; zodra de Sonos
    # stopt, start het programma zelf het volgende nummer.
    def bg(self, action, error_prefix="Sonos"):
        def worker():
            try:
                action()
            except Exception as exc:
                message = f"{error_prefix} mislukt: {exc}"
                self.post("call", lambda message=message: self.set_status(message))
        threading.Thread(target=worker, daemon=True).start()
    def transport(self, command):
        if not self.pq_ids or self.pq_coord is None:
            return
        if command == "next":
            self.play_index(self.pq_index + 1)
        elif command == "previous":
            self.play_index(max(0, self.pq_index - 1))
        elif command == "stop":
            self.stop_playback()
        elif command == "toggle":
            coord = self.pq_coord
            def action():
                state = coord.get_current_transport_info()["current_transport_state"]
                if state == "PLAYING":
                    coord.pause()
                    self.post("call", lambda: self.set_status("Gepauzeerd."))
                else:
                    coord.play()
                    self.post("call", lambda: self.set_status("Afspelen hervat."))
            self.bg(action, "Pauze/hervat")
    def play_ids(self, ids):
        if not ids:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst nummers.")
            return
        device = self.current_device()
        if device is None:
            messagebox.showinfo("MP3 Manager", "Zoek eerst Sonos-speakers en kies er één.")
            return
        if self.http is None:
            try:
                self.http = ThreadingHTTPServer(("0.0.0.0", PORT), TrackHandler)
            except OSError as exc:
                messagebox.showerror("MP3 Manager", f"Webserver starten mislukt (poort {PORT}):\n{exc}")
                return
            threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.pq_gen += 1
        self.pq_ids = list(ids)
        self.pq_index = -1
        self.pq_active = True
        self.pq_coord = None
        self.mark_playing_track(None)
        self.set_status("Afspelen starten...")
        def resolve():
            coord = self.coordinator(device)
            def go():
                self.pq_coord = coord
                self.play_index(0)
            self.post("call", go)
        self.bg(resolve, "Afspelen")
    def play_index(self, index):
        if not self.pq_active or self.pq_coord is None:
            return
        self.mark_playing_track(None)
        if index >= len(self.pq_ids):
            self.pq_active = False
            self.pq_gen += 1
            self.reset_playback_progress()
            self.set_status("Afspeellijst afgelopen.")
            return
        self.pq_gen += 1
        gen = self.pq_gen
        self.pq_index = index
        self.pq_was_playing = False
        self.reset_playback_progress()
        tid = self.pq_ids[index]
        coord = self.pq_coord
        row = self.conn.execute("SELECT artist, title, album, duration FROM tracks WHERE id=?", (tid,)).fetchone()
        artist, title, album, duration = row or ("", "", "", 0)
        label = f"{artist} - {title}".strip(" -")
        self.show_cover(tid, f"Nu: {label}")
        track_path = self.conn.execute("SELECT path FROM tracks WHERE id=?", (tid,)).fetchone()[0]
        cover, _ = get_cover(track_path)
        self.set_status(f"Nummer {index + 1}/{len(self.pq_ids)} starten: {label}")
        def action():
            base_url = f"http://{lan_ip()}:{PORT}"
            uri = f"{base_url}/t/{tid}.mp3"
            cover_url = f"{base_url}/cover/{tid}.jpg"
            item = DidlMusicTrack(
                title=title or label, parent_id="0", item_id=f"MP3Manager/{tid}",
                resources=[DidlResource(uri, protocol_info="http-get:*:audio/mpeg:*",
                                        duration=sonos_time_string(duration) if duration else None)],
                artist=artist, album=album, album_art_uri=cover_url if cover else "",
            )
            coord.play_uri(uri, meta=to_didl_string(item), mime_type="audio/mpeg")
            self.post("call", lambda: self.track_started(gen, index, label))
        self.bg(action, "Afspelen")
    def track_started(self, gen, index, label):
        if gen != self.pq_gen or not self.pq_active:
            return
        self.mark_playing_track(self.pq_ids[index])
        self.set_status(f"Speelt nu ({index + 1}/{len(self.pq_ids)}): {label}")
        self.after(250, lambda: self.poll_playback(gen))
    def poll_playback(self, gen):
        if gen != self.pq_gen or not self.pq_active:
            return
        coord = self.pq_coord
        expected = f"/t/{self.pq_ids[self.pq_index]}.mp3"
        seek_revision = self._seek_revision
        def worker():
            try:
                state = coord.get_current_transport_info()["current_transport_state"]
                finished = False
                position = duration = None
                try:
                    info = coord.get_current_track_info()
                    uri = info.get("uri", "").split("?", 1)[0]
                    if uri.endswith(expected):
                        position = sonos_time_seconds(info.get("position"))
                        duration = sonos_time_seconds(info.get("duration"))
                    if state == "STOPPED":
                        finished = bool(uri.split("?", 1)[0].endswith(expected) and duration
                                        and position and position >= max(1, duration - 1))
                except Exception:
                    pass
                self.post("call", lambda: self.handle_state(
                    gen, state, finished, position, duration, seek_revision))
            except Exception:
                self.post("call", lambda: self.after(2000, lambda: self.poll_playback(gen)))
        threading.Thread(target=worker, daemon=True).start()
    def handle_state(self, gen, state, finished=False, position=None, duration=None, seek_revision=None):
        if gen != self.pq_gen or not self.pq_active:
            return
        if seek_revision == self._seek_revision:
            self.update_playback_progress(position, duration)
        if state == "PLAYING":
            self.pq_was_playing = True
        elif state == "STOPPED" and (self.pq_was_playing or finished):
            self.play_index(self.pq_index + 1)
            return
        self.after(1000, lambda: self.poll_playback(gen))
    def stop_playback(self):
        coord = self.pq_coord
        self.pq_active = False
        self.pq_gen += 1
        self.mark_playing_track(None)
        self.reset_playback_progress()
        if coord is not None:
            def action():
                coord.stop()
                self.post("call", lambda: self.set_status("Gestopt."))
            self.bg(action, "Stoppen")

    def play_library(self):
        sel = [int(i) for i in self.tree.selection()]
        if len(sel) == 1:  # speel de zichtbare lijst vanaf de selectie
            visible = [row[0] for row in self._track_rows]
            start = visible.index(sel[0])
            sel = visible[start:]
        else:
            selected = set(sel)
            sel = [row[0] for row in self._track_rows if row[0] in selected]
        self.play_ids(sel)

    def shuffle_library(self):
        selected = {int(item) for item in self.tree.selection()}
        # Een enkele selectie is meestal het huidige nummer, niet een beperking.
        ids = [row[0] for row in self._track_rows if len(selected) < 2 or row[0] in selected]
        random.shuffle(ids)
        self.play_ids(ids)

    def play_playlist(self):
        items = [int(i) for i in self.pl_tree.get_children()]
        if not items:
            return
        sel = [int(i) for i in self.pl_tree.selection()]
        if sel:
            items = items[items.index(sel[0]):]
        marks = ",".join("?" * len(items))
        mapping = dict(self.conn.execute(
            f"SELECT id, track_id FROM playlist_items WHERE id IN ({marks})", items))
        self.play_ids([mapping[i] for i in items])

    def shuffle_playlist(self):
        playlist = self.current_playlist()
        if not playlist:
            messagebox.showinfo("MP3 Manager", "Selecteer eerst een playlist.")
            return
        selected = {int(item) for item in self.pl_tree.selection()}
        rows = self.conn.execute(
            "SELECT i.id, i.track_id FROM playlist_items i "
            "JOIN tracks t ON t.id=i.track_id WHERE i.playlist_id=? ORDER BY i.pos, i.id",
            (playlist[0],),
        )
        ids = [track_id for item_id, track_id in rows if len(selected) < 2 or item_id in selected]
        random.shuffle(ids)
        self.play_ids(ids)

    def on_close(self):
        if self._detail_save_in_progress:
            messagebox.showinfo("MP3 Manager", "Wacht tot het opslaan is voltooid.")
            return
        if self.detail_tags_changed() and not messagebox.askyesno(
                "Niet-opgeslagen wijzigingen", "Wijzigingen verwerpen en het programma sluiten?", parent=self):
            return
        if self.http is not None:
            self.http.shutdown()
            self.http.server_close()
        self.conn.close()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()


