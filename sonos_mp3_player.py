import socket
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

from soco import discover


PORT = 8765
selected_file = None
http_server = None
sonos_targets = []


class MP3Handler(BaseHTTPRequestHandler):
    """Serve only the one MP3 selected in the app."""

    def do_GET(self):
        self._send_file()

    def do_HEAD(self):
        self._send_file(head_only=True)

    def _send_file(self, head_only=False):
        if self.path.split("?", 1)[0] != "/audio.mp3" or selected_file is None:
            self.send_error(404)
            return

        try:
            file_size = selected_file.stat().st_size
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
                with selected_file.open("rb") as audio:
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
    global selected_file
    filename = filedialog.askopenfilename(
        title="Kies een MP3-bestand",
        filetypes=[("MP3-bestanden", "*.mp3"), ("Alle bestanden", "*.*")]
    )
    if filename:
        selected_file = Path(filename)
        file_label.config(text=str(selected_file), foreground="black")
        status_label.config(text="MP3-bestand geselecteerd.")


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
    if selected_file is None:
        messagebox.showinfo("Sonos MP3 Player", "Kies eerst een MP3-bestand.")
        return
    index = speaker_box.current()
    if index < 0 or index >= len(sonos_targets):
        messagebox.showinfo("Sonos MP3 Player", "Zoek eerst Sonos-speakers en selecteer een speaker of groep.")
        return

    target = sonos_targets[index]
    audio_file = selected_file
    play_button.config(state="disabled")
    status_label.config(text="Afspelen starten...")

    def worker():
        try:
            start_server()
            ip = get_lan_ip()
            url = f"http://{ip}:{PORT}/audio.mp3"
            device = resolve_group(target).coordinator
            device.play_uri(
                url,
                title=audio_file.stem,
                mime_type="audio/mpeg"
            )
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
    status_label.config(text=f"Afspelen gestart op {name}.")


app = tk.Tk()
app.title("Sonos MP3 Player")
app.resizable(False, False)
app.geometry("540x290")

main = ttk.Frame(app, padding=16)
main.pack(fill="both", expand=True)

ttk.Label(main, text="MP3-bestand").pack(anchor="w")
file_row = ttk.Frame(main)
file_row.pack(fill="x", pady=(4, 12))
file_label = ttk.Label(file_row, text="Nog geen bestand gekozen", width=48)
file_label.pack(side="left", fill="x", expand=True)
ttk.Button(file_row, text="Kies MP3...", command=choose_file).pack(side="right", padx=(8, 0))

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
volume_slider = ttk.Scale(volume_row, from_=0, to=100, orient="horizontal",
                          command=volume_changed)
volume_slider.set(20)
volume_slider.pack(side="left", fill="x", expand=True, padx=10)
volume_slider.bind("<ButtonRelease-1>", apply_volume)
volume_value = ttk.Label(volume_row, text="20%", width=5, anchor="e")
volume_value.pack(side="right")

play_button = ttk.Button(main, text="Afspelen", command=play_mp3)
play_button.pack(anchor="w", pady=(2, 12))

status_label = ttk.Label(main, text="Kies een MP3 en zoek je Sonos-speaker of groep.", wraplength=500)
status_label.pack(anchor="w")

app.mainloop()

if http_server is not None:
    http_server.shutdown()
    http_server.server_close()
