import socket
import threading
import tkinter as tk
from uuid import uuid4
from tkinter import filedialog, messagebox, ttk
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from soco import discover


PORT = 8765
selected_files = ()
served_files = {}
http_server = None
sonos_targets = []


class MP3Handler(BaseHTTPRequestHandler):
    """Serve only files explicitly added by the app."""

    def do_GET(self):
        self._send_file()

    def do_HEAD(self):
        self._send_file(head_only=True)

    def _send_file(self, head_only=False):
        audio_file = served_files.get(self.path.split("?", 1)[0])
        if audio_file is None:
            self.send_error(404)
            return

        try:
            file_size = audio_file.stat().st_size
            start, end = 0, file_size - 1
            range_header = self.headers.get("Range")

            if range_header:
                try:
                    unit, value = range_header.split("=", 1)
                    if unit.strip() != "bytes":
                        raise ValueError
                    first, last = value.split("-", 1)
                    if first:
                        start = int(first)
                    if last:
                        end = min(int(last), file_size - 1)
                    if start > end or start >= file_size:
                        raise ValueError
                except ValueError:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.end_headers()
                    return

                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            else:
                self.send_response(200)

            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Connection", "close")
            self.end_headers()

            if not head_only:
                with audio_file.open("rb") as audio:
                    audio.seek(start)
                    remaining = end - start + 1
                    while remaining:
                        chunk = audio.read(min(64 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
        except (OSError, ConnectionError):
            pass

    def log_message(self, format, *args):
        pass


def get_lan_ip():
    """Find the IPv4 address Sonos can use to reach this PC."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        return sock.getsockname()[0]
    finally:
        sock.close()


def start_server():
    global http_server
    if http_server is None:
        http_server = ThreadingHTTPServer(("0.0.0.0", PORT), MP3Handler)
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()


def choose_file():
    global selected_files
    filename = filedialog.askopenfilename(
        title="Kies een MP3-bestand",
        filetypes=[("MP3-bestanden", "*.mp3"), ("Alle bestanden", "*.*")]
    )
    if filename:
        selected_files = (Path(filename),)
        file_label.config(text=filename, foreground="black")
        status_label.config(text="MP3-bestand geselecteerd.")


def choose_folder():
    global selected_files
    folder = filedialog.askdirectory(title="Kies een map met MP3-bestanden")
    if not folder:
        return
    try:
        files = sorted(
            (path for path in Path(folder).iterdir()
             if path.is_file() and path.suffix.lower() == ".mp3"),
            key=lambda path: (path.name.casefold(), path.name),
        )
    except OSError as exc:
        messagebox.showerror("Sonos MP3 Player", f"Map lezen is mislukt:\n{exc}")
        return
    if not files:
        messagebox.showinfo("Sonos MP3 Player", "Deze map bevat geen MP3-bestanden.")
        return
    selected_files = tuple(files)
    file_label.config(text=f"{folder} ({len(files)} MP3-bestanden)", foreground="black")
    status_label.config(text=f"{len(files)} MP3-bestand(en) geselecteerd, op bestandsnaam gesorteerd.")


def find_sonos():
    status_label.config(text="Sonos-speakers en groepen zoeken...")
    play_button.config(state="disabled")
    search_button.config(state="disabled")

    def worker():
        try:
            found = discover(timeout=5)
            targets = build_targets(found or [])
            app.after(0, lambda: update_devices(targets))
        except Exception as exc:
            message = f"Sonos zoeken is mislukt:\n{exc}"
            app.after(0, lambda: show_error(message))

    threading.Thread(target=worker, daemon=True).start()


def build_targets(devices):
    """List individual speakers and each existing multi-speaker group once."""
    targets = []
    groups = {}
    for device in devices:
        targets.append({
            "name": f"Speaker: {device.player_name} ({device.ip_address})",
            "device": device,
            "group_id": None,
        })
        group = device.group
        if group is not None and len(group.members) > 1:
            groups[group.uid] = group

    for group in groups.values():
        names = sorted((member.player_name for member in group.members), key=str.lower)
        targets.append({
            "name": f"Groep: {' + '.join(names)}",
            "device": group.coordinator,
            "group_id": group.uid,
            "members": frozenset(member.ip_address for member in group.members),
        })
    return sorted(targets, key=lambda target: target["name"].lower())


def resolve_group(target):
    """Resolve the current group, rejecting an outdated group selection."""
    group = target["device"].group
    if group is None:
        raise ValueError("De Sonos-groep is niet beschikbaar. Zoek opnieuw.")
    if target["group_id"] is not None and (
        group.uid != target["group_id"]
        or frozenset(member.ip_address for member in group.members) != target["members"]
    ):
        raise ValueError("De Sonos-groep is gewijzigd. Zoek opnieuw.")
    return group


def update_devices(targets):
    global sonos_targets
    sonos_targets = targets
    names = [target["name"] for target in targets]
    speaker_box["values"] = names
    if names:
        speaker_box.current(0)
        selected_speaker_changed()
    else:
        speaker_box.set("")
        status_label.config(
            text="Geen Sonos gevonden. Controleer of pc en Sonos op hetzelfde netwerk zitten."
        )
    play_button.config(state="normal")
    search_button.config(state="normal")


def show_error(message):
    play_button.config(state="normal")
    search_button.config(state="normal")
    status_label.config(text="Er is iets misgegaan.")
    messagebox.showerror("Sonos MP3 Player", message)


def selected_speaker_changed(event=None):
    index = speaker_box.current()
    if index < 0 or index >= len(sonos_targets):
        return

    target = sonos_targets[index]
    status_label.config(text="Volume ophalen...")
    def worker():
        try:
            volume = (resolve_group(target).volume if target["group_id"] is not None
                      else target["device"].volume)
            app.after(0, lambda: set_volume_slider(volume, target))
        except Exception as exc:
            message = f"Volume ophalen mislukt: {exc}"
            app.after(0, lambda: set_target_status(target, message))

    threading.Thread(target=worker, daemon=True).start()


def target_is_selected(target):
    index = speaker_box.current()
    return 0 <= index < len(sonos_targets) and sonos_targets[index] is target


def set_target_status(target, message):
    if target_is_selected(target):
        status_label.config(text=message)


def set_volume_slider(volume, target):
    if not target_is_selected(target):
        return
    volume_slider.set(volume)
    volume_value.config(text=f"{int(float(volume))}%")
    status_label.config(text=f"Geselecteerd: {target['name']}.")


def volume_changed(value):
    volume_value.config(text=f"{int(float(value))}%")


def apply_volume(event=None):
    index = speaker_box.current()
    if index < 0 or index >= len(sonos_targets):
        return

    volume = int(float(volume_slider.get()))
    target = sonos_targets[index]
    status_label.config(text=f"Volume instellen op {volume}%...")

    def worker():
        try:
            if target["group_id"] is not None:
                resolve_group(target).volume = volume
            else:
                target["device"].volume = volume
            message = f"Volume ingesteld op {volume}% voor {target['name']}."
            app.after(0, lambda: set_target_status(target, message))
        except Exception as exc:
            message = f"Volume instellen mislukt: {exc}"
            app.after(0, lambda: set_target_status(target, message))

    threading.Thread(target=worker, daemon=True).start()


def play_mp3():
    if not selected_files:
        messagebox.showinfo("Sonos MP3 Player", "Kies eerst een MP3-bestand of een map.")
        return
    index = speaker_box.current()
    if index < 0 or index >= len(sonos_targets):
        messagebox.showinfo("Sonos MP3 Player", "Zoek eerst Sonos-speakers en selecteer een speaker of groep.")
        return

    target = sonos_targets[index]
    audio_files = selected_files
    play_button.config(state="disabled")
    search_button.config(state="disabled")
    status_label.config(text="Afspelen starten...")

    def worker():
        try:
            start_server()
            ip = get_lan_ip()
            device = resolve_group(target).coordinator
            tracks = []
            for audio_file in audio_files:
                path = f"/audio/{uuid4().hex}.mp3"
                served_files[path] = audio_file
                tracks.append((audio_file, f"http://{ip}:{PORT}{path}"))
            if len(tracks) == 1:
                audio_file, url = tracks[0]
                device.play_uri(url, title=audio_file.stem, mime_type="audio/mpeg")
            else:
                first_position = None
                for audio_file, url in tracks:
                    position = device.add_uri_to_queue(
                        url, title=audio_file.stem, mime_type="audio/mpeg"
                    )
                    if first_position is None:
                        first_position = position
                device.play_mode = "NORMAL"
                device.play_from_queue(first_position - 1)
            app.after(0, lambda: playback_started(target["name"]))
        except Exception as exc:
            message = (
                f"Afspelen starten is mislukt:\n{exc}\n\n"
                "Controleer ook of Windows Firewall Python toegang tot het privénetwerk geeft."
            )
            app.after(0, lambda: show_error(message))

    threading.Thread(target=worker, daemon=True).start()


def playback_started(name):
    play_button.config(state="normal")
    search_button.config(state="normal")
    status_label.config(text=f"Afspelen gestart op {name}.")


app = tk.Tk()
app.title("Sonos MP3 Player")
app.resizable(False, False)
app.geometry("540x320")

main = ttk.Frame(app, padding=16)
main.pack(fill="both", expand=True)

ttk.Label(main, text="MP3-bestand of map").pack(anchor="w")
file_row = ttk.Frame(main)
file_row.pack(fill="x", pady=(4, 4))
ttk.Button(file_row, text="Kies MP3...", command=choose_file).pack(side="left")
ttk.Button(file_row, text="Kies map...", command=choose_folder).pack(side="left", padx=(8, 0))
file_label = ttk.Label(main, text="Nog geen bestand of map gekozen", width=65)
file_label.pack(fill="x", pady=(0, 12))

ttk.Label(main, text="Sonos-speaker of bestaande groep").pack(anchor="w")
speaker_row = ttk.Frame(main)
speaker_row.pack(fill="x", pady=(4, 12))
speaker_box = ttk.Combobox(speaker_row, state="readonly", width=42)
speaker_box.pack(side="left", fill="x", expand=True)
speaker_box.bind("<<ComboboxSelected>>", selected_speaker_changed)
search_button = ttk.Button(speaker_row, text="Zoeken", command=find_sonos)
search_button.pack(side="right", padx=(8, 0))

volume_row = ttk.Frame(main)
volume_row.pack(fill="x", pady=(0, 10))
ttk.Label(volume_row, text="Volume").pack(side="left")
volume_value = ttk.Label(volume_row, text="20%", width=5, anchor="e")
volume_slider = ttk.Scale(volume_row, from_=0, to=100, orient="horizontal",
                          command=volume_changed)
volume_slider.set(20)
volume_slider.pack(side="left", fill="x", expand=True, padx=10)
volume_slider.bind("<ButtonRelease-1>", apply_volume)
volume_value.pack(side="right")

play_button = ttk.Button(main, text="Afspelen", command=play_mp3)
play_button.pack(anchor="w", pady=(2, 12))

status_label = ttk.Label(main, text="Kies een MP3 of map en zoek je Sonos-speaker of groep.", wraplength=500)
status_label.pack(anchor="w")

app.mainloop()

if http_server is not None:
    http_server.shutdown()
    http_server.server_close()
