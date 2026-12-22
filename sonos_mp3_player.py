import socket
import threading
import tkinter as tk
from uuid import uuid4
from tkinter import filedialog, messagebox, ttk
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mutagen import File as MutagenFile
from soco import discover


PORT = 8765
selected_files = ()
served_files = {}
http_server = None
sonos_targets = []
playlist_files = ()
playlist_index = -1
playlist_target = None
playback_generation = 0
playback_active = False
track_was_playing = False
selected_metadata = []
playlist_metadata = []
member_volume_controls = {}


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
        populate_playlist(selected_files)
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
    populate_playlist(selected_files)
    status_label.config(text=f"{len(files)} MP3-bestand(en) geselecteerd, op bestandsnaam gesorteerd.")


def get_track_metadata(audio_file):
    try:
        audio = MutagenFile(str(audio_file), easy=True)
        tags = audio.tags if audio is not None else None
    except Exception:
        tags = None

    artist = (tags.get("artist", ["Onbekende artiest"])[0] if tags else "Onbekende artiest")
    title = (tags.get("title", [audio_file.stem])[0] if tags else audio_file.stem)
    return str(artist).strip() or "Onbekende artiest", str(title).strip() or audio_file.stem


def populate_playlist(files):
    global selected_metadata
    selected_metadata = [get_track_metadata(audio_file) for audio_file in files]
    for item in playlist_view.get_children():
        playlist_view.delete(item)
    for index, (artist, title) in enumerate(selected_metadata):
        playlist_view.insert("", "end", iid=str(index), values=(artist, title))


def mark_current_track(index):
    for item in playlist_view.get_children():
        playlist_view.item(item, tags=())
    item = str(index)
    if playlist_view.exists(item):
        playlist_view.item(item, tags=("current",))
        playlist_view.see(item)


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
        if not device.is_visible:
            continue
        targets.append({
            "name": f"Speaker: {device.player_name} ({device.ip_address})",
            "device": device,
            "group_id": None,
        })
        group = device.group
        if group is not None and len(visible_group_members(group)) > 1:
            groups[group.uid] = group

    for group in groups.values():
        names = [member.player_name for member in visible_group_members(group)]
        targets.append({
            "name": f"Groep: {' + '.join(names)}",
            "device": group.coordinator,
            "group_id": group.uid,
            "members": frozenset(member.ip_address for member in group.members),
        })
    return sorted(targets, key=lambda target: target["name"].lower())


def visible_group_members(group):
    """Return rooms, excluding the hidden partner of a bonded stereo pair."""
    return sorted(
        (member for member in group.members if member.is_visible),
        key=lambda member: (member.player_name.casefold(), member.ip_address),
    )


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
    play_button.config(state="disabled" if playback_active else "normal")
    search_button.config(state="normal")


def show_error(message):
    play_button.config(state="disabled" if playback_active else "normal")
    search_button.config(state="normal")
    status_label.config(text="Er is iets misgegaan.")
    messagebox.showerror("Sonos MP3 Player", message)


def selected_speaker_changed(event=None):
    index = speaker_box.current()
    if index < 0 or index >= len(sonos_targets):
        return

    target = sonos_targets[index]
    member_volume_area.pack_forget()
    member_volume_controls.clear()
    status_label.config(text="Volume ophalen...")

    def worker():
        try:
            if target["group_id"] is not None:
                group = resolve_group(target)
                volume = group.volume
                member_volumes = [(member, member.volume)
                                  for member in visible_group_members(group)]
            else:
                volume = target["device"].volume
                member_volumes = []
            app.after(0, lambda: update_volume_controls(volume, target, member_volumes))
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


def update_volume_controls(volume, target, member_volumes):
    if not target_is_selected(target):
        return
    set_volume_slider(volume, target)
    for child in member_volume_rows.winfo_children():
        child.destroy()
    member_volume_controls.clear()

    if not member_volumes:
        member_volume_area.pack_forget()
        return

    for member, member_volume in member_volumes:
        ip_address = member.ip_address
        row = ttk.Frame(member_volume_rows)
        row.pack(fill="x", pady=2)
        ttk.Label(row, text=member.player_name, width=20).pack(side="left", anchor="w")
        value_label = ttk.Label(row, text=f"{int(member_volume)}%", width=5, anchor="e")
        slider = ttk.Scale(
            row, from_=0, to=100, orient="horizontal",
            command=lambda value, ip=ip_address: member_volume_changed(ip, value),
        )
        slider.set(member_volume)
        slider.pack(side="left", fill="x", expand=True, padx=8)
        value_label.pack(side="right")
        slider.bind(
            "<ButtonRelease-1>",
            lambda event, ip=ip_address: apply_member_volume(ip),
        )
        member_volume_controls[ip_address] = (slider, value_label)

    member_volume_area.pack(fill="x", pady=(0, 10), before=play_button)


def member_volume_changed(ip_address, value):
    controls = member_volume_controls.get(ip_address)
    if controls is not None:
        controls[1].config(text=f"{int(float(value))}%")


def apply_member_volume(ip_address):
    controls = member_volume_controls.get(ip_address)
    index = speaker_box.current()
    if controls is None or index < 0 or index >= len(sonos_targets):
        return

    target = sonos_targets[index]
    volume = int(float(controls[0].get()))
    status_label.config(text=f"Volume van speaker instellen op {volume}%...")

    def worker():
        try:
            group = resolve_group(target)
            member = next(
                member for member in visible_group_members(group)
                if member.ip_address == ip_address
            )
            member.volume = volume
            message = f"Volume van {member.player_name} ingesteld op {volume}%."
        except Exception as exc:
            message = f"Volume instellen mislukt: {exc}"
        app.after(0, lambda: set_target_status(target, message))

    threading.Thread(target=worker, daemon=True).start()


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


def get_target_device(target):
    return resolve_group(target).coordinator


def update_player_status(message):
    if playlist_target is not None:
        status_label.config(text=message)


def play_playlist_track(index, generation):
    global playlist_index, track_was_playing
    if generation != playback_generation or not playback_active:
        return
    if index < 0 or index >= len(playlist_files):
        finish_playlist("Afspeellijst afgelopen.")
        return

    playlist_index = index
    track_was_playing = False
    mark_current_track(index)
    audio_file = playlist_files[index]
    target = playlist_target
    previous_button.config(state="disabled")
    pause_button.config(state="disabled")
    next_button.config(state="disabled")
    stop_button.config(state="disabled")
    status_label.config(text=f"Nummer {index + 1}/{len(playlist_files)} starten: {audio_file.name}")

    def worker():
        try:
            start_server()
            ip = get_lan_ip()
            device = get_target_device(target)
            path = f"/audio/{uuid4().hex}.mp3"
            served_files.clear()
            served_files[path] = audio_file
            device.play_uri(
                f"http://{ip}:{PORT}{path}",
                title=audio_file.stem,
                mime_type="audio/mpeg",
            )
            app.after(0, lambda: track_started(index, generation, audio_file))
        except Exception as exc:
            message = f"Afspelen van {audio_file.name} is mislukt: {exc}"
            app.after(0, lambda: playback_error(generation, message))

    threading.Thread(target=worker, daemon=True).start()


def track_started(index, generation, audio_file):
    if generation != playback_generation or not playback_active:
        return
    status_label.config(
        text=(f"Speelt nu: {playlist_metadata[index][0]} — {playlist_metadata[index][1]} "
              f"({index + 1}/{len(playlist_files)}) — {playlist_target['name']}")
    )
    previous_button.config(state="normal")
    pause_button.config(state="normal")
    next_button.config(state="normal")
    stop_button.config(state="normal")
    app.after(1500, lambda: poll_playback(generation))


def poll_playback(generation):
    if generation != playback_generation or not playback_active:
        return

    target = playlist_target

    def worker():
        try:
            state = get_target_device(target).get_current_transport_info()["current_transport_state"]
            app.after(0, lambda: handle_playback_state(generation, state))
        except Exception:
            app.after(0, lambda: schedule_playback_poll(generation))

    threading.Thread(target=worker, daemon=True).start()


def schedule_playback_poll(generation):
    if generation == playback_generation and playback_active:
        app.after(2000, lambda: poll_playback(generation))


def handle_playback_state(generation, state):
    global track_was_playing, playlist_index
    if generation != playback_generation or not playback_active:
        return

    if state == "PLAYING":
        track_was_playing = True
    elif state == "STOPPED" and track_was_playing:
        if playlist_index + 1 < len(playlist_files):
            play_playlist_track(playlist_index + 1, generation)
            return
        finish_playlist("Afspeellijst afgelopen.")
        return
    schedule_playback_poll(generation)


def playback_error(generation, message):
    if generation != playback_generation:
        return
    finish_playlist(message)


def finish_playlist(message):
    global playback_active, playback_generation
    playback_active = False
    playback_generation += 1
    pause_button.config(text="Pauze")
    set_playback_controls(False)
    file_button.config(state="normal")
    folder_button.config(state="normal")
    play_button.config(state="normal")
    status_label.config(text=message)


def set_playback_controls(enabled):
    state = "normal" if enabled else "disabled"
    previous_button.config(state=state)
    pause_button.config(state=state)
    next_button.config(state=state)
    stop_button.config(state=state)
    play_button.config(state="disabled" if enabled else "normal")


def change_track(direction):
    if not playback_active:
        return
    destination = playlist_index + direction
    if destination < 0:
        destination = 0
    if destination >= len(playlist_files):
        status_label.config(text="Dit is het laatste nummer.")
        return
    play_playlist_track(destination, playback_generation)


def toggle_pause():
    if not playback_active:
        return
    target = playlist_target
    should_pause = pause_button.cget("text") == "Pauze"
    pause_button.config(state="disabled")

    def worker():
        try:
            device = get_target_device(target)
            if should_pause:
                device.pause()
                message = "Afspelen gepauzeerd."
            else:
                device.play()
                message = "Afspelen hervat."
            app.after(0, lambda: pause_changed(message, should_pause))
        except Exception as exc:
            message = f"Pauzeren/hervatten mislukt: {exc}"
            app.after(0, lambda: pause_failed(message))

    threading.Thread(target=worker, daemon=True).start()


def pause_changed(message, is_paused):
    if not playback_active:
        return
    pause_button.config(text="Hervatten" if is_paused else "Pauze", state="normal")
    status_label.config(text=message)


def pause_failed(message):
    if playback_active:
        pause_button.config(state="normal")
        status_label.config(text=message)


def stop_playback():
    global playback_active, playback_generation
    if not playback_active:
        return
    target = playlist_target
    playback_active = False
    playback_generation += 1
    set_playback_controls(False)
    play_button.config(state="disabled")
    pause_button.config(text="Pauze")
    status_label.config(text="Afspelen stoppen...")

    def worker():
        try:
            get_target_device(target).stop()
            message = "Afspelen gestopt."
        except Exception as exc:
            message = f"Stoppen mislukt: {exc}"
        app.after(0, lambda: stop_finished(message))

    threading.Thread(target=worker, daemon=True).start()


def stop_finished(message):
    play_button.config(state="normal")
    file_button.config(state="normal")
    folder_button.config(state="normal")
    status_label.config(text=message)


def play_mp3():
    if not selected_files:
        messagebox.showinfo("Sonos MP3 Player", "Kies eerst een MP3-bestand of een map.")
        return
    index = speaker_box.current()
    if index < 0 or index >= len(sonos_targets):
        messagebox.showinfo("Sonos MP3 Player", "Zoek eerst Sonos-speakers en selecteer een speaker of groep.")
        return

    global playlist_files, playlist_metadata, playlist_index, playlist_target, playback_generation, playback_active
    playlist_files = selected_files
    playlist_metadata = list(selected_metadata)
    playlist_index = -1
    playlist_target = sonos_targets[index]
    playback_generation += 1
    playback_active = True
    file_button.config(state="disabled")
    folder_button.config(state="disabled")
    set_playback_controls(True)
    play_playlist_track(0, playback_generation)


app = tk.Tk()
app.title("Sonos MP3 Player")
app.resizable(True, True)
app.geometry("640x600")
app.minsize(540, 460)

main = ttk.Frame(app, padding=16)
main.pack(fill="both", expand=True)

ttk.Label(main, text="MP3-bestand of map").pack(anchor="w")
file_row = ttk.Frame(main)
file_row.pack(fill="x", pady=(4, 4))
file_button = ttk.Button(file_row, text="Kies MP3...", command=choose_file)
file_button.pack(side="left")
folder_button = ttk.Button(file_row, text="Kies map...", command=choose_folder)
folder_button.pack(side="left", padx=(8, 0))
file_label = ttk.Label(main, text="Nog geen bestand of map gekozen", width=65)
file_label.pack(fill="x", pady=(0, 12))

ttk.Label(main, text="Afspeellijst").pack(anchor="w")
playlist_frame = ttk.Frame(main)
playlist_frame.pack(fill="both", expand=True, pady=(4, 12))
playlist_view = ttk.Treeview(
    playlist_frame, columns=("artist", "title"), show="headings", height=8
)
playlist_view.heading("artist", text="Artiest")
playlist_view.heading("title", text="Titel")
playlist_view.column("artist", width=210, anchor="w")
playlist_view.column("title", width=340, anchor="w")
playlist_scrollbar = ttk.Scrollbar(
    playlist_frame, orient="vertical", command=playlist_view.yview
)
playlist_view.configure(yscrollcommand=playlist_scrollbar.set)
playlist_view.tag_configure("current", background="#d9edf7")
playlist_view.pack(side="left", fill="both", expand=True)
playlist_scrollbar.pack(side="right", fill="y")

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

member_volume_area = ttk.LabelFrame(main, text="Volume per kamer / stereopaar", padding=8)
member_volume_rows = ttk.Frame(member_volume_area)
member_volume_rows.pack(fill="x")

play_button = ttk.Button(main, text="Afspelen", command=play_mp3)
play_button.pack(anchor="w", pady=(2, 12))

skip_row = ttk.Frame(main)
skip_row.pack(anchor="w", pady=(0, 8))
previous_button = ttk.Button(
    skip_row, text="Vorig nummer", command=lambda: change_track(-1), state="disabled"
)
previous_button.pack(side="left")
pause_button = ttk.Button(
    skip_row, text="Pauze", command=toggle_pause, state="disabled"
)
pause_button.pack(side="left", padx=(8, 0))
next_button = ttk.Button(
    skip_row, text="Volgend nummer", command=lambda: change_track(1), state="disabled"
)
next_button.pack(side="left", padx=(8, 0))
stop_button = ttk.Button(
    skip_row, text="Stop", command=stop_playback, state="disabled"
)
stop_button.pack(side="left", padx=(8, 0))

status_label = ttk.Label(main, text="Kies een MP3 of map en zoek je Sonos-speaker of groep.", wraplength=500)
status_label.pack(anchor="w")

app.mainloop()

if http_server is not None:
    http_server.shutdown()
    http_server.server_close()
