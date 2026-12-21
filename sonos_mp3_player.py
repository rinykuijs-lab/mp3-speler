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
sonos_devices = []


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
    status_label.config(text="Sonos-speakers zoeken...")
    play_button.config(state="disabled")

    def worker():
        global sonos_devices
        try:
            found = discover(timeout=5)
            devices = sorted(found or [], key=lambda d: d.player_name.lower())
            app.after(0, lambda: update_devices(devices))
        except Exception as exc:
            app.after(0, lambda: show_error(f"Sonos zoeken is mislukt:\n{exc}"))

    threading.Thread(target=worker, daemon=True).start()


def update_devices(devices):
    global sonos_devices
    sonos_devices = devices
    names = [f"{d.player_name} ({d.ip_address})" for d in devices]
    speaker_box["values"] = names
    if names:
        speaker_box.current(0)
        status_label.config(text=f"{len(names)} Sonos-speaker(s) gevonden.")
    else:
        status_label.config(
            text="Geen Sonos gevonden. Controleer of pc en Sonos op hetzelfde netwerk zitten."
        )
    play_button.config(state="normal")


def show_error(message):
    play_button.config(state="normal")
    status_label.config(text="Er is iets misgegaan.")
    messagebox.showerror("Sonos MP3 Player", message)


def selected_speaker_changed(event=None):
    index = speaker_box.current()
    if index < 0 or index >= len(sonos_devices):
        return

    status_label.config(text="Volume ophalen...")
    def worker():
        try:
            volume = sonos_devices[index].volume
            app.after(0, lambda: set_volume_slider(volume))
        except Exception as exc:
            app.after(0, lambda: status_label.config(text=f"Volume ophalen mislukt: {exc}"))

    threading.Thread(target=worker, daemon=True).start()


def set_volume_slider(volume):
    volume_slider.set(volume)
    volume_value.config(text=f"{int(float(volume))}%")


def volume_changed(value):
    volume_value.config(text=f"{int(float(value))}%")


def apply_volume(event=None):
    index = speaker_box.current()
    if index < 0 or index >= len(sonos_devices):
        return

    volume = int(float(volume_slider.get()))
    device = sonos_devices[index]
    status_label.config(text=f"Volume instellen op {volume}%...")

    def worker():
        try:
            device.volume = volume
            app.after(0, lambda: status_label.config(text=f"Volume ingesteld op {volume}% op {device.player_name}."))
        except Exception as exc:
            app.after(0, lambda: status_label.config(text=f"Volume instellen mislukt: {exc}"))

    threading.Thread(target=worker, daemon=True).start()


def play_mp3():
    if selected_file is None:
        messagebox.showinfo("Sonos MP3 Player", "Kies eerst een MP3-bestand.")
        return
    index = speaker_box.current()
    if index < 0 or index >= len(sonos_devices):
        messagebox.showinfo("Sonos MP3 Player", "Zoek eerst Sonos-speakers en selecteer er één.")
        return

    play_button.config(state="disabled")
    status_label.config(text="Afspelen starten...")

    def worker():
        try:
            start_server()
            ip = get_lan_ip()
            url = f"http://{ip}:{PORT}/audio.mp3"
            device = sonos_devices[index]
            device.play_uri(
                url,
                title=selected_file.stem,
                mime_type="audio/mpeg"
            )
            app.after(0, lambda: playback_started(device.player_name))
        except Exception as exc:
            app.after(0, lambda: show_error(
                f"Afspelen starten is mislukt:\n{exc}\n\n"
                "Controleer ook of Windows Firewall Python toegang tot het privénetwerk geeft."
            ))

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

ttk.Label(main, text="Sonos-speaker").pack(anchor="w")
speaker_row = ttk.Frame(main)
speaker_row.pack(fill="x", pady=(4, 12))
speaker_box = ttk.Combobox(speaker_row, state="readonly", width=42)
speaker_box.pack(side="left", fill="x", expand=True)
ttk.Button(speaker_row, text="Zoeken", command=find_sonos).pack(side="right", padx=(8, 0))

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

status_label = ttk.Label(main, text="Kies een MP3 en zoek je Sonos-speaker.", wraplength=500)
status_label.pack(anchor="w")

app.mainloop()

if http_server is not None:
    http_server.shutdown()
    http_server.server_close()
