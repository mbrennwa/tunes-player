"""Application preferences."""

from __future__ import annotations

from pathlib import Path

import threading

import gi

gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from tunes_player import __version__
from tunes_player.core.audio_labels import endpoint_dropdown_label
from tunes_player.core.folder_scan_status import (
    FOLDER_SCAN_INCOMPLETE,
    format_folder_last_scan_line,
)
from tunes_player.core.labels_sync import (
    looks_like_known_sync_folder,
    unrecognized_sync_folder_advisory,
)
from tunes_player.core.logging_config import diagnostics_log_path
from tunes_player.core.playback.mpd_client import MpdError, probe_mpd
from tunes_player.core.remote_output import DEFAULT_MPD_PORT, normalize_remote_output
from tunes_player.core.services import PlayerService
from tunes_player.ui.gtk.save_to_disk_menu import (
    choose_download_folder,
    suggested_download_folder,
)
from tunes_player.ui.gtk.util import escape_markup, open_external_uri, read_clipboard_text

_FOLDER_WATCH_LABEL = "Watch folder"
_QOBUZ_CRED_AUTOSAVE_MS = 500
_UNRECOGNIZED_SYNC_TOAST_SEC = 8
_APP_DESCRIPTION = (
    "Search, discover, and play music from local files, Qobuz, and TIDAL"
)
_PROJECT_HOMEPAGE = "https://github.com/mbrennwa/tunes-player"
_ISSUE_TRACKER_URL = "https://github.com/mbrennwa/tunes-player/issues"
_VOLUME_MODE_SUBTITLES = {
    "hardware": "Device hardware volume control",
    "software": "Software volume control in Tunes",
    "network": "Volume control on the network output",
    "fixed": "Volume fixed at 100%",
}


class PreferencesWindow(Adw.PreferencesWindow):
    def __init__(self, *, parent: Adw.ApplicationWindow, service: PlayerService) -> None:
        super().__init__()
        self._service = service
        self._parent = parent
        self._dynamic_rows: list[Adw.ActionRow] = []
        self._folder_rows: dict[str, Adw.ActionRow] = {}
        self._folder_monitor_switches: dict[str, Gtk.Switch] = {}
        self._updating_monitor_switches = False
        self.set_transient_for(parent)
        self.set_modal(True)
        self.set_title("Settings")

        self._folders_group = Adw.PreferencesGroup(title="Local files")

        self._add_row = Adw.ActionRow(title="Add folder…")
        add_button = Gtk.Button(icon_name="list-add-symbolic")
        add_button.set_valign(Gtk.Align.CENTER)
        add_button.connect("clicked", self._on_add_folder_clicked)
        self._add_row.add_suffix(add_button)
        self._add_row.set_activatable_widget(add_button)
        self._folders_group.add(self._add_row)

        self._diagnostics_log_path = diagnostics_log_path(service.config.state_dir)

        sources_page = Adw.PreferencesPage(title="Sources", icon_name="folder-music-symbolic")
        sources_page.add(self._folders_group)

        audio = Adw.PreferencesGroup(title="Audio")
        self._audio_group = audio
        self._apply_audio_group_description()

        self._output_row = Adw.ActionRow(title="Output device")
        self._output_dropdown = Gtk.DropDown(model=Gtk.StringList.new([]))
        self._output_dropdown.set_halign(Gtk.Align.END)
        self._output_dropdown.set_size_request(260, -1)
        self._output_dropdown.set_valign(Gtk.Align.CENTER)
        self._output_dropdown.connect("notify::selected", self._on_output_changed)
        self._output_row.add_suffix(self._output_dropdown)
        self._output_row.set_activatable_widget(self._output_dropdown)
        audio.add(self._output_row)

        self._exclusive_row = Adw.SwitchRow(
            title="Exclusive device access",
            subtitle=(
                "Other apps can share the device; may prevent bit-perfect playback."
            ),
            active=service.config.config.exclusive_device_access,
        )
        self._exclusive_row.connect(
            "notify::active", self._on_exclusive_device_access_changed
        )
        audio.add(self._exclusive_row)

        self._volume_control_row = Adw.SwitchRow(
            title="Volume control",
            subtitle=_VOLUME_MODE_SUBTITLES["hardware"],
            active=service.volume_control_enabled(),
        )
        self._volume_control_row.connect(
            "notify::active", self._on_volume_control_changed
        )
        audio.add(self._volume_control_row)

        self._network_group = Adw.PreferencesGroup(
            title="Network outputs",
            description=(
                "Play to an MPD server on your network. The server decodes and "
                "outputs the audio. Tunes controls its volume when MPD has a mixer."
            ),
        )
        self._network_rows: list[Adw.ActionRow] = []
        self._network_add_row = Adw.ActionRow(title="Add network MPD output…")
        add_network_button = Gtk.Button(icon_name="list-add-symbolic")
        add_network_button.set_valign(Gtk.Align.CENTER)
        add_network_button.connect("clicked", self._on_add_network_output_clicked)
        self._network_add_row.add_suffix(add_network_button)
        self._network_add_row.set_activatable_widget(add_network_button)
        self._network_group.add(self._network_add_row)
        self._reload_network_outputs()
        self._reload_output_sinks()

        audio_page = Adw.PreferencesPage(title="Audio", icon_name="audio-speakers-symbolic")
        audio_page.add(audio)
        audio_page.add(self._network_group)

        application_group = Adw.PreferencesGroup(title="New Releases")
        days = service.config.config.new_music_within_days
        self._new_music_days_adj = Gtk.Adjustment.new(
            days,
            1,
            365,
            1,
            7,
            0,
        )
        self._new_music_days_row = Adw.SpinRow(
            title="Cutoff Days",
            subtitle="How far back to include releases in the New Releases search",
            adjustment=self._new_music_days_adj,
        )
        self._new_music_days_adj.connect("value-changed", self._on_new_music_within_days_changed)
        application_group.add(self._new_music_days_row)

        downloads_group = Adw.PreferencesGroup(title="Downloads")
        self._download_folder_row = Adw.ActionRow(title="Downloads folder")
        self._download_folder_btn = Gtk.Button(label="Choose…")
        self._download_folder_btn.set_valign(Gtk.Align.CENTER)
        self._download_folder_btn.connect("clicked", self._on_download_folder_clicked)
        self._download_folder_row.add_suffix(self._download_folder_btn)
        self._download_folder_row.set_activatable_widget(self._download_folder_btn)
        downloads_group.add(self._download_folder_row)

        labels_group = Adw.PreferencesGroup(
            title="Labels",
            description=(
                "Share release labels across machines via a folder kept in sync "
                "(Syncthing, Nextcloud, Drive desktop, etc.)."
            ),
        )
        self._labels_sync_enabled_row = Adw.SwitchRow(
            title="Sync labels to folder",
            active=service.config.config.labels_sync_enabled,
        )
        self._labels_sync_enabled_row.connect(
            "notify::active",
            self._on_labels_sync_enabled_changed,
        )
        labels_group.add(self._labels_sync_enabled_row)

        self._labels_sync_folder_row = Adw.ActionRow(title="Sync folder")
        self._labels_sync_folder_btn = Gtk.Button(label="Choose…")
        self._labels_sync_folder_btn.set_valign(Gtk.Align.CENTER)
        self._labels_sync_folder_btn.connect(
            "clicked",
            self._on_labels_sync_folder_clicked,
        )
        self._labels_sync_folder_row.add_suffix(self._labels_sync_folder_btn)
        self._labels_sync_folder_row.set_activatable_widget(self._labels_sync_folder_btn)
        labels_group.add(self._labels_sync_folder_row)

        self._labels_sync_status_row = Adw.ActionRow(title="Status")
        labels_group.add(self._labels_sync_status_row)

        export_import_row = Adw.ActionRow(title="Manual transfer")
        export_btn = Gtk.Button(label="Export…")
        export_btn.set_valign(Gtk.Align.CENTER)
        export_btn.connect("clicked", self._on_labels_export_clicked)
        import_btn = Gtk.Button(label="Import…")
        import_btn.set_valign(Gtk.Align.CENTER)
        import_btn.connect("clicked", self._on_labels_import_clicked)
        transfer_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        transfer_box.append(export_btn)
        transfer_box.append(import_btn)
        transfer_box.set_valign(Gtk.Align.CENTER)
        export_import_row.add_suffix(transfer_box)
        labels_group.add(export_import_row)

        application_page = Adw.PreferencesPage(
            title="Application",
            icon_name="applications-system-symbolic",
        )
        application_page.add(application_group)
        application_page.add(downloads_group)
        application_page.add(labels_group)

        about_page = self._build_about_page()

        self._tidal_status_row = Adw.ActionRow(title="")
        self._tidal_sign_in_btn = Gtk.Button(label="Sign in")
        self._tidal_sign_in_btn.connect("clicked", self._on_tidal_sign_in_clicked)
        self._tidal_sign_out_btn = Gtk.Button(label="Sign out")
        self._tidal_sign_out_btn.connect("clicked", self._on_tidal_sign_out_clicked)
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_box.append(self._tidal_sign_in_btn)
        btn_box.append(self._tidal_sign_out_btn)
        btn_box.set_valign(Gtk.Align.CENTER)
        self._tidal_status_row.add_suffix(btn_box)
        tidal_group = Adw.PreferencesGroup(title="TIDAL")
        tidal_group.add(self._tidal_status_row)

        qobuz_group = Adw.PreferencesGroup(title="Qobuz")
        cfg = service.config.config
        self._qobuz_app_id_row = Adw.EntryRow(title="App ID")
        if cfg.qobuz_app_id:
            self._qobuz_app_id_row.set_text(cfg.qobuz_app_id)
        qobuz_group.add(self._qobuz_app_id_row)

        self._qobuz_app_secret_row = Adw.PasswordEntryRow(title="App Secret")
        if cfg.qobuz_app_secret:
            self._qobuz_app_secret_row.set_text(cfg.qobuz_app_secret)
        qobuz_group.add(self._qobuz_app_secret_row)

        self._qobuz_status_row = Adw.ActionRow(title="")
        self._qobuz_sign_in_btn = Gtk.Button(label="Sign in")
        self._qobuz_sign_in_btn.connect("clicked", self._on_qobuz_sign_in_clicked)
        self._qobuz_sign_out_btn = Gtk.Button(label="Sign out")
        self._qobuz_sign_out_btn.connect("clicked", self._on_qobuz_sign_out_clicked)
        qobuz_btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        qobuz_btn_box.append(self._qobuz_sign_in_btn)
        qobuz_btn_box.append(self._qobuz_sign_out_btn)
        qobuz_btn_box.set_valign(Gtk.Align.CENTER)
        self._qobuz_status_row.add_suffix(qobuz_btn_box)
        qobuz_group.add(self._qobuz_status_row)
        sources_page.add(qobuz_group)
        sources_page.add(tidal_group)

        self._qobuz_autosave_id: int = 0
        self._qobuz_sign_in_dialog: Adw.Dialog | None = None
        self._qobuz_app_id_row.connect("changed", self._on_qobuz_credentials_changed)
        self._qobuz_app_secret_row.connect("changed", self._on_qobuz_credentials_changed)

        self.add(sources_page)
        self.add(audio_page)
        self.add(application_page)
        self.add(about_page)

        self._tidal_pkce_dialog: Adw.Dialog | None = None
        self._updating_output_dropdown = False
        self._updating_volume_control = False
        self._reload_folders()
        self._reload_download_folder()
        self._reload_labels_sync()
        self._reload_tidal_status()
        self._reload_qobuz_status()
        service.subscribe(lambda event: GLib.idle_add(self._on_service_event, event))
        self.connect("map", self._on_preferences_map)

    def _on_preferences_map(self, *_args: object) -> None:
        self._apply_audio_group_description()
        self._reload_output_sinks()
        self._service.refresh_output_volume_detection()
        self._sync_volume_control_row()
        self._sync_scan_ui()
        self._reload_labels_sync()

    def _build_about_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title="About", icon_name="help-about-symbolic")

        info_group = Adw.PreferencesGroup()
        app_row = Adw.ActionRow(title="Tunes", subtitle=_APP_DESCRIPTION)
        info_group.add(app_row)

        version_row = Adw.ActionRow(title="Version", subtitle=__version__)
        info_group.add(version_row)

        license_row = Adw.ActionRow(title="License", subtitle="GPL-3.0-or-later")
        info_group.add(license_row)

        website_row = Adw.ActionRow(
            title="Website",
            subtitle="github.com/mbrennwa/tunes-player",
        )
        website_row.set_activatable(True)
        website_row.connect(
            "activated",
            lambda *_args: open_external_uri(_PROJECT_HOMEPAGE),
        )
        info_group.add(website_row)
        page.add(info_group)

        bugs_group = Adw.PreferencesGroup(title="Report Bugs")
        issues_row = Adw.ActionRow(
            title="Issue Tracker",
            subtitle=(
                "Report bugs on GitHub. Include the Tunes version, your OS or distro, "
                "steps to reproduce, and attach tunes-player.log when relevant. "
                "Screenshots help too."
            ),
        )
        issues_row.set_activatable(True)
        issues_row.connect(
            "activated",
            lambda *_args: open_external_uri(_ISSUE_TRACKER_URL),
        )
        bugs_group.add(issues_row)

        log_row = Adw.ActionRow(
            title="Open Log File",
            subtitle=str(self._diagnostics_log_path),
        )
        log_row.set_activatable(True)
        log_row.connect("activated", lambda *_args: self._open_log_file())
        bugs_group.add(log_row)
        page.add(bugs_group)
        return page

    def _open_log_file(self) -> None:
        path = self._diagnostics_log_path
        try:
            if path.is_file():
                uri = path.resolve().as_uri()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                uri = path.parent.resolve().as_uri()
        except OSError:
            return
        open_external_uri(uri)

    @staticmethod
    def _folder_key(folder: str) -> str:
        return str(Path(folder).expanduser().resolve())

    def _reload_download_folder(self) -> None:
        raw = self._service.config.config.download_folder
        if raw:
            self._download_folder_row.set_subtitle(escape_markup(raw))
            self._download_folder_btn.set_label("Change…")
        else:
            self._download_folder_row.set_subtitle(
                "Not set — chosen on first Save to disk"
            )
            self._download_folder_btn.set_label("Choose…")

    def _on_download_folder_clicked(self, *_args: object) -> None:
        choose_download_folder(
            parent_window=self,
            initial=suggested_download_folder(self._service),
            on_chosen=self._on_download_folder_chosen,
        )

    def _on_download_folder_chosen(self, path: Path) -> None:
        self._service.set_download_folder(str(path))
        self._reload_download_folder()

    def _reload_labels_sync(self) -> None:
        status = self._service.labels_sync_status()
        self._labels_sync_enabled_row.set_active(status.enabled)
        if status.folder:
            self._labels_sync_folder_row.set_subtitle(escape_markup(status.folder))
            self._labels_sync_folder_btn.set_label("Change…")
        else:
            self._labels_sync_folder_row.set_subtitle("Not set")
            self._labels_sync_folder_btn.set_label("Choose…")
        parts: list[str] = []
        if status.syncing:
            parts.append("Syncing…")
        elif status.pending_dirty:
            parts.append("Pending upload")
        else:
            parts.append("Idle")
        if status.last_success_at:
            from datetime import datetime

            stamp = datetime.fromtimestamp(status.last_success_at).strftime(
                "%Y-%m-%d %H:%M:%S",
            )
            parts.append(f"Last success: {stamp}")
        if status.last_error:
            parts.append("Error: " + status.last_error)
        if (
            status.enabled
            and status.folder
            and not looks_like_known_sync_folder(status.folder)
        ):
            parts.append(unrecognized_sync_folder_advisory())
        self._labels_sync_status_row.set_subtitle(escape_markup(" · ".join(parts)))

    def _maybe_toast_unrecognized_sync_folder(self) -> None:
        status = self._service.labels_sync_status()
        if not (
            status.enabled
            and status.folder
            and not looks_like_known_sync_folder(status.folder)
        ):
            return
        toast = Adw.Toast.new(unrecognized_sync_folder_advisory())
        toast.set_timeout(_UNRECOGNIZED_SYNC_TOAST_SEC)
        self.add_toast(toast)

    def _on_labels_sync_enabled_changed(self, *_args: object) -> None:
        enabled = bool(self._labels_sync_enabled_row.get_active())
        if enabled == self._service.config.config.labels_sync_enabled:
            return
        self._service.set_labels_sync_enabled(enabled)
        self._reload_labels_sync()
        if enabled:
            self._maybe_toast_unrecognized_sync_folder()

    def _on_labels_sync_folder_clicked(self, *_args: object) -> None:
        dialog = Gtk.FileDialog(title="Choose Labels Sync Folder")
        initial = self._service.config.config.labels_sync_folder
        if initial:
            try:
                dialog.set_initial_folder(Gio.File.new_for_path(initial))
            except GLib.Error:
                pass
        dialog.select_folder(self, None, self._on_labels_sync_folder_selected)

    def _on_labels_sync_folder_selected(
        self,
        dialog: Gtk.FileDialog,
        result: Gio.AsyncResult,
    ) -> None:
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        path = folder.get_path()
        if path is None:
            return
        self._service.set_labels_sync_folder(path)
        self._reload_labels_sync()
        self._maybe_toast_unrecognized_sync_folder()

    def _on_labels_export_clicked(self, *_args: object) -> None:
        dialog = Gtk.FileDialog(title="Export Labels")
        dialog.set_initial_name("tunes-labels.json")
        dialog.save(self, None, self._on_labels_export_selected)

    def _on_labels_export_selected(
        self,
        dialog: Gtk.FileDialog,
        result: Gio.AsyncResult,
    ) -> None:
        try:
            file = dialog.save_finish(result)
        except GLib.Error:
            return
        path = file.get_path()
        if path is None:
            return
        try:
            self._service.export_labels(path)
        except OSError as exc:
            self._show_labels_transfer_error("Export failed", str(exc))

    def _on_labels_import_clicked(self, *_args: object) -> None:
        dialog = Gtk.FileDialog(title="Import Labels")
        dialog.open(self, None, self._on_labels_import_selected)

    def _on_labels_import_selected(
        self,
        dialog: Gtk.FileDialog,
        result: Gio.AsyncResult,
    ) -> None:
        try:
            file = dialog.open_finish(result)
        except GLib.Error:
            return
        path = file.get_path()
        if path is None:
            return
        try:
            self._service.import_labels(path)
            self._reload_labels_sync()
        except (OSError, ValueError) as exc:
            self._show_labels_transfer_error("Import failed", str(exc))

    def _show_labels_transfer_error(self, heading: str, body: str) -> None:
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("ok", "OK")
        dialog.set_default_response("ok")
        dialog.set_close_response("ok")
        dialog.present(self)

    def _reload_folders(self) -> None:
        for row in self._dynamic_rows:
            self._folders_group.remove(row)
        self._dynamic_rows.clear()
        self._folder_rows.clear()
        self._folder_monitor_switches.clear()

        folders = self._service.config.config.music_folders
        if not folders:
            empty = Adw.ActionRow(
                title="No folders configured",
                subtitle="Add a folder containing your music files",
            )
            empty.set_sensitive(False)
            self._folders_group.add(empty)
            self._dynamic_rows.append(empty)
        else:
            for folder in folders:
                folder_key = self._folder_key(folder)
                row = Adw.ActionRow(
                    title=escape_markup(folder),
                    subtitle=self._folder_row_subtitle(folder_key),
                )
                row.add_css_class("music-folder-row")
                row.set_subtitle_lines(1)
                row.set_tooltip_text(self._folder_scan_error_tooltip(folder_key))
                monitor_switch = Gtk.Switch()
                monitor_switch.set_valign(Gtk.Align.CENTER)
                monitor_switch.set_tooltip_text(
                    "Scan this folder and keep it updated in the background",
                )
                monitor_switch.set_active(self._service.folder_auto_monitor_enabled(folder_key))
                monitor_switch.connect(
                    "notify::active",
                    self._on_monitor_toggled,
                    folder_key,
                )
                monitor_label = Gtk.Label(label=_FOLDER_WATCH_LABEL)
                monitor_label.add_css_class("dim-label")
                monitor_label.set_mnemonic_widget(monitor_switch)
                monitor_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                monitor_box.set_valign(Gtk.Align.CENTER)
                monitor_box.append(monitor_label)
                monitor_box.append(monitor_switch)
                remove_button = Gtk.Button(icon_name="user-trash-symbolic")
                remove_button.set_valign(Gtk.Align.CENTER)
                remove_button.set_tooltip_text("Remove folder")
                remove_button.connect("clicked", lambda _btn, path=folder_key: self._remove_folder(path))
                controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
                controls.set_valign(Gtk.Align.CENTER)
                controls.append(monitor_box)
                controls.append(remove_button)
                row.add_suffix(controls)
                self._folders_group.add(row)
                self._dynamic_rows.append(row)
                self._folder_rows[folder_key] = row
                self._folder_monitor_switches[folder_key] = monitor_switch

        self._sync_scan_ui()

    def _on_add_folder_clicked(self, *_args: object) -> None:
        dialog = Gtk.FileDialog(title="Choose Music Folder")
        dialog.select_folder(self, None, self._on_folder_selected)

    def _on_folder_selected(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        path = folder.get_path()
        if path is None:
            return
        self._prompt_auto_monitor(path)

    def _prompt_auto_monitor(self, path: str) -> None:
        dialog = Adw.AlertDialog(
            heading="Watch this folder?",
            body=(
                "Tunes can scan this folder now and keep it updated in the "
                "background when files are added, removed, or changed."
            ),
        )
        dialog.add_response("no", "Not now")
        dialog.add_response("yes", "Watch folder")
        dialog.set_default_response("yes")
        dialog.set_close_response("no")
        dialog.connect("response", self._on_auto_monitor_response, path)
        dialog.present(self)

    def _on_auto_monitor_response(
        self,
        _dialog: Adw.AlertDialog,
        response: str,
        path: str,
    ) -> None:
        auto_monitor = response == "yes"
        self._service.add_music_folder(path, auto_monitor=auto_monitor)
        self._reload_folders()

    def _folder_last_scan_line(self, folder: str) -> str:
        config = self._service.config
        return format_folder_last_scan_line(
            scanned_at=config.folder_last_scan_at(folder),
            errors=config.folder_last_scan_errors(folder),
            indexed_files=self._service.count_indexed_files(folder),
            catalog_total=config.folder_catalog_total(folder),
            last_scan_kind=config.folder_last_scan_kind(folder),
        )

    def _folder_scan_error_tooltip(self, folder: str) -> str | None:
        errors = self._service.config.folder_last_scan_errors(folder)
        if errors is None or errors == 0 or errors == FOLDER_SCAN_INCOMPLETE:
            return None
        return (
            f"Scan error details are in the diagnostics log:\n"
            f"{self._diagnostics_log_path}"
        )

    def _format_scan_progress(self, current: int, total: int, path: str) -> str:
        if total == 0:
            text = path or "Discovering files…"
        elif current == 0:
            text = path or f"Preparing to scan {total:,} files…"
        elif not path:
            text = f"Scanning {current:,}/{total:,} files…"
        else:
            name = path.rsplit("/", 1)[-1]
            text = f"Scanning {current:,}/{total:,}: {name}"
        return escape_markup(text)

    def _folder_row_subtitle(self, folder: str) -> str:
        if (
            self._service.is_scanning()
            and self._service.scanning_folder == folder
        ):
            progress = self._service.scan_progress
            if progress is not None:
                return self._format_scan_progress(*progress)
            return "Starting scan…"
        return self._folder_last_scan_line(folder)

    def _on_monitor_toggled(
        self,
        switch: Gtk.Switch,
        _pspec: object,
        folder_key: str,
    ) -> None:
        if self._updating_monitor_switches:
            return
        enabled = switch.get_active()
        self._service.set_folder_auto_monitor(folder_key, enabled)
        if self._service.folder_auto_monitor_enabled(folder_key) != enabled:
            self._updating_monitor_switches = True
            try:
                switch.set_active(not enabled)
            finally:
                self._updating_monitor_switches = False
            return
        self._sync_scan_ui()

    def _remove_folder(self, folder: str) -> None:
        self._service.remove_music_folder(folder)
        self._reload_folders()

    def _on_volume_control_changed(self, row: Adw.SwitchRow, *_args: object) -> None:
        if self._updating_volume_control:
            return
        self._service.refresh_output_volume_detection()
        self._service.set_volume_control_enabled(row.get_active())

    def _on_new_music_within_days_changed(self, adjustment: Gtk.Adjustment) -> None:
        days = int(adjustment.get_value())
        if days == self._service.config.config.new_music_within_days:
            return
        self._service.config.set_new_music_within_days(days)
        self._service.notify_sources_changed()

    def _apply_audio_group_description(self) -> None:
        stack = self._service.get_linux_audio_stack_info()
        if stack is None:
            self._audio_group.set_description(
                "Output applies to Tunes only (not the system default sink)."
            )
            return
        hint = stack.settings_hint.strip()
        if hint:
            self._audio_group.set_description(hint)
        else:
            self._audio_group.set_description(None)

    def _output_row_subtitle(self) -> str:
        remote = self._service.active_remote_output()
        if remote is not None:
            return f"Playing on {remote.name} ({remote.address})"
        state = self._service.get_playback_state()
        if state.output_using_fallback:
            return "Saved device unavailable — using fallback"
        return ""

    def _sync_volume_control_row(self) -> None:
        row = getattr(self, "_volume_control_row", None)
        if row is None:
            return
        state = self._service.get_playback_state()
        remote = self._service.remote_output_active()
        row.set_sensitive(not remote)
        if remote:
            row.set_subtitle(
                _VOLUME_MODE_SUBTITLES["network"]
                if state.volume_mode == "network"
                else "No volume control available from the network output"
            )
        else:
            row.set_subtitle(_VOLUME_MODE_SUBTITLES[state.volume_mode])
        self._updating_volume_control = True
        try:
            row.handler_block_by_func(self._on_volume_control_changed)
            row.set_active(state.volume_mode != "fixed")
        finally:
            row.handler_unblock_by_func(self._on_volume_control_changed)
            self._updating_volume_control = False

    def _sync_exclusive_row(self) -> None:
        row = getattr(self, "_exclusive_row", None)
        if row is None:
            return
        if self._service.remote_output_active():
            # Keep the saved setting: it applies again on local outputs.
            row.set_sensitive(False)
            row.set_subtitle("Not used with a network output")
            return
        supported = self._service.exclusive_access_supported()
        row.set_sensitive(supported)
        row.handler_block_by_func(self._on_exclusive_device_access_changed)
        if supported:
            active = self._service.config.config.exclusive_device_access
            row.set_active(active)
            if active:
                row.set_subtitle("Other apps are paused while Tunes is playing.")
            else:
                row.set_subtitle(
                    "Other apps can share the device; may prevent bit-perfect playback."
                )
        else:
            row.set_active(False)
            row.set_subtitle("Exclusive access not supported on this device")
            if self._service.config.config.exclusive_device_access:
                self._service.set_exclusive_device_access(False)
        row.handler_unblock_by_func(self._on_exclusive_device_access_changed)

    def _on_exclusive_device_access_changed(self, row: Adw.SwitchRow, *_args: object) -> None:
        self._service.set_exclusive_device_access(row.get_active())
        self._sync_exclusive_row()

    def _reload_output_sinks(self) -> None:
        self._updating_output_dropdown = True
        try:
            self._output_dropdown.handler_block_by_func(self._on_output_changed)
            endpoints = self._service.list_output_sinks()
            if not endpoints:
                self._output_row.set_sensitive(False)
                self._output_row.set_subtitle("No controllable sinks found")
                self._output_dropdown.set_model(Gtk.StringList.new([]))
                self._sync_volume_control_row()
                self._sync_exclusive_row()
                return

            self._output_row.set_sensitive(True)
            names = [endpoint_dropdown_label(endpoint) for endpoint in endpoints]
            self._output_dropdown.set_model(Gtk.StringList.new(names))

            active_id = self._service.active_output_id()
            selected = 0
            for index, endpoint in enumerate(endpoints):
                if endpoint.id == active_id or (
                    active_id is None and endpoint.is_default
                ):
                    selected = index
                    break
            self._output_dropdown.set_selected(selected)
            self._output_row.set_subtitle(self._output_row_subtitle())
            self._sync_volume_control_row()
            self._sync_exclusive_row()
        finally:
            self._output_dropdown.handler_unblock_by_func(self._on_output_changed)
            self._updating_output_dropdown = False

    def _reload_network_outputs(self) -> None:
        for row in self._network_rows:
            self._network_group.remove(row)
        self._network_rows.clear()
        for output in self._service.config.config.remote_outputs:
            row = Adw.ActionRow(
                title=escape_markup(output.name),
                subtitle=escape_markup(output.address),
            )
            remove = Gtk.Button(icon_name="user-trash-symbolic")
            remove.set_valign(Gtk.Align.CENTER)
            remove.add_css_class("flat")
            remove.set_tooltip_text("Remove this network output")
            remove.connect("clicked", self._on_remove_network_output_clicked, output.id)
            row.add_suffix(remove)
            self._network_group.add(row)
            self._network_rows.append(row)

    def _on_remove_network_output_clicked(self, _button: Gtk.Button, output_id: str) -> None:
        self._service.remove_remote_output(output_id)
        self._reload_network_outputs()
        self._reload_output_sinks()

    def _on_add_network_output_clicked(self, *_args: object) -> None:
        dialog = Adw.AlertDialog(
            heading="Add network MPD output",
            body=(
                "Enter the address of an MPD server. It must be able to reach this "
                "computer over the network to play your local files."
            ),
        )
        name_row = Adw.EntryRow(title="Name")
        host_row = Adw.EntryRow(title="Host")
        port_row = Adw.EntryRow(title="Port")
        port_row.set_text(str(DEFAULT_MPD_PORT))
        entries = Gtk.ListBox()
        entries.set_selection_mode(Gtk.SelectionMode.NONE)
        entries.add_css_class("boxed-list")
        for row in (name_row, host_row, port_row):
            entries.append(row)
        test_button = Gtk.Button(label="Test connection")
        test_button.set_halign(Gtk.Align.START)
        status = Gtk.Label(xalign=0, wrap=True)
        status.add_css_class("dim-label")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.append(entries)
        box.append(test_button)
        box.append(status)
        dialog.set_extra_child(box)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("add", "Add")
        dialog.set_response_appearance("add", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_response_enabled("add", False)
        dialog.set_default_response("add")
        dialog.set_close_response("cancel")

        def parsed():
            return normalize_remote_output(
                name_row.get_text(), host_row.get_text(), port_row.get_text()
            )

        def on_changed(*_a: object) -> None:
            valid = parsed() is not None
            dialog.set_response_enabled("add", valid)
            test_button.set_sensitive(valid)
            status.set_text("")

        test_button.set_sensitive(False)
        for row in (name_row, host_row, port_row):
            row.connect("changed", on_changed)

        def on_test(*_a: object) -> None:
            output = parsed()
            if output is None:
                return
            status.set_text("Testing…")
            test_button.set_sensitive(False)

            def worker() -> None:
                try:
                    version, volume = probe_mpd(output.host, output.port)
                    message = f"Connected (MPD {version}). " + (
                        "Tunes can control its volume."
                        if volume
                        else "Its volume is fixed."
                    )
                except MpdError as exc:
                    message = str(exc)

                def done() -> bool:
                    status.set_text(message)
                    test_button.set_sensitive(True)
                    return False

                GLib.idle_add(done)

            threading.Thread(target=worker, name="tunes-mpd-probe", daemon=True).start()

        test_button.connect("clicked", on_test)

        def on_response(_dialog: Adw.AlertDialog, response: str) -> None:
            if response != "add":
                return
            output = self._service.add_remote_output(
                name_row.get_text(), host_row.get_text(), port_row.get_text()
            )
            if output is None:
                return
            self._reload_network_outputs()
            self._reload_output_sinks()
            self.add_toast(
                Adw.Toast.new(f"Added {output.name}. Choose it under Output device.")
            )

        dialog.connect("response", on_response)
        dialog.present(self)

    def _on_output_changed(self, dropdown: Gtk.DropDown, *_args: object) -> None:
        if self._updating_output_dropdown:
            return
        endpoints = self._service.list_output_sinks()
        index = dropdown.get_selected()
        if index < 0 or index >= len(endpoints):
            return
        endpoint = endpoints[index]
        if endpoint.id == self._service.active_output_id():
            return
        self._service.set_output_sink(endpoint.id)
        self._output_row.set_subtitle(self._output_row_subtitle())
        self._service.refresh_output_volume_detection()
        self._sync_volume_control_row()
        self._sync_exclusive_row()

    def _sync_scan_ui(self) -> None:
        for folder_key, row in self._folder_rows.items():
            monitor_switch = self._folder_monitor_switches.get(folder_key)
            if monitor_switch is None:
                continue

            self._updating_monitor_switches = True
            try:
                monitor_switch.set_active(
                    self._service.folder_auto_monitor_enabled(folder_key)
                )
            finally:
                self._updating_monitor_switches = False
            subtitle = self._folder_row_subtitle(folder_key)
            row.set_subtitle(subtitle)
            if (
                self._service.is_scanning()
                and self._service.scanning_folder == folder_key
            ):
                row.set_tooltip_text(None)
            else:
                row.set_tooltip_text(self._folder_scan_error_tooltip(folder_key))

    def _on_service_event(self, event: str) -> bool:
        if event == "sources_changed":
            self._reload_tidal_status()
            self._reload_qobuz_status()
        elif event in ("playback_changed", "volume_changed"):
            self._sync_volume_control_row()
            self._sync_exclusive_row()
        elif event in ("scan_started", "scan_progress", "scan_finished", "scan_error"):
            self._sync_scan_ui()
        elif event in ("labels_sync_changed", "flags_changed"):
            self._reload_labels_sync()
        return False

    def _reload_tidal_status(self) -> None:
        service = self._service
        if not service.tidal_available():
            self._tidal_status_row.set_title(
                "TIDAL unavailable (tidalapi could not be loaded)"
            )
            self._tidal_sign_in_btn.set_sensitive(False)
            self._tidal_sign_out_btn.set_sensitive(False)
            return

        if service.tidal_is_logged_in():
            label = service.tidal_account_label()
            base = f"Connected as {label}" if label else "Connected"
            if service.tidal_needs_lossless_relogin():
                self._tidal_status_row.set_title(
                    f"{base} — sign out and sign in again for lossless (CD) quality"
                )
            else:
                self._tidal_status_row.set_title(base)
            self._tidal_sign_in_btn.set_sensitive(False)
            self._tidal_sign_out_btn.set_sensitive(True)
        else:
            self._tidal_status_row.set_title("Not connected")
            self._tidal_sign_in_btn.set_sensitive(True)
            self._tidal_sign_out_btn.set_sensitive(False)

    def _on_tidal_sign_in_clicked(self, *_args: object) -> None:
        try:
            login_url = self._service.tidal_begin_pkce_login()
        except Exception as exc:
            self._tidal_status_row.set_title(f"Sign-in failed: {exc}")
            return
        self._tidal_status_row.set_title("Finish sign-in in the dialog…")
        self._present_tidal_pkce_sign_in(login_url)

    def _present_tidal_pkce_sign_in(self, login_url: str) -> None:
        dialog = Adw.Dialog()
        dialog.set_title("Connect TIDAL")
        dialog.set_content_width(480)
        dialog.set_content_height(440)
        dialog.add_css_class("tidal-pkce-signin")
        self._tidal_pkce_dialog = dialog

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_start_title_buttons(False)
        toolbar.add_top_bar(header)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        content.set_margin_top(8)
        content.set_margin_bottom(8)
        content.set_margin_start(12)
        content.set_margin_end(12)

        intro = Gtk.Label(
            label="Sign in on TIDAL’s website, then paste the browser address here.",
            wrap=True,
            xalign=0,
        )
        intro.add_css_class("title-4")
        content.append(intro)

        steps = Gtk.ListBox()
        steps.add_css_class("boxed-list")
        steps.add_css_class("tidal-pkce-steps")
        steps.set_selection_mode(Gtk.SelectionMode.NONE)

        step1 = Adw.ActionRow(
            title="1. Sign in",
            subtitle="Your browser opens the TIDAL login page.",
        )
        open_again = Gtk.Button(label="Open again")
        open_again.add_css_class("flat")
        open_again.set_valign(Gtk.Align.CENTER)
        step1.add_suffix(open_again)
        steps.append(step1)

        step2 = Adw.ActionRow(
            title="2. Copy the address bar",
            subtitle=(
                "After sign-in, TIDAL shows “Page not found”—that is normal. "
                "Copy the full URL (it must contain code=)."
            ),
        )
        steps.append(step2)

        step3 = Adw.ActionRow(
            title="3. Paste below and connect",
            subtitle="Use the field under these steps.",
        )
        steps.append(step3)
        content.append(steps)

        url_label = Gtk.Label(
            label="Address from your browser",
            xalign=0,
        )
        url_label.add_css_class("heading")
        content.append(url_label)

        url_entry = Gtk.Entry()
        url_entry.set_placeholder_text("https://…?code=…")
        url_entry.set_hexpand(True)
        url_entry.add_css_class("tidal-pkce-url-entry")
        paste_btn = Gtk.Button(icon_name="edit-paste-symbolic")
        paste_btn.set_tooltip_text("Paste from clipboard")
        paste_btn.set_valign(Gtk.Align.CENTER)
        entry_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            margin_top=8,
            margin_bottom=8,
            margin_start=12,
            margin_end=12,
        )
        entry_row.append(url_entry)
        entry_row.append(paste_btn)
        url_list = Gtk.ListBox()
        url_list.add_css_class("boxed-list")
        url_list.set_selection_mode(Gtk.SelectionMode.NONE)
        url_list_row = Gtk.ListBoxRow()
        url_list_row.set_child(entry_row)
        url_list.append(url_list_row)
        content.append(url_list)

        toolbar.set_content(content)

        bottom = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=8,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        connect_btn = Gtk.Button(label="Connect")
        connect_btn.add_css_class("suggested-action")
        connect_btn.add_css_class("pill")
        connect_btn.set_halign(Gtk.Align.FILL)
        connect_btn.set_hexpand(True)
        bottom.append(connect_btn)
        toolbar.add_bottom_bar(bottom)

        dialog.set_child(toolbar)

        def close_dialog() -> None:
            if self._tidal_pkce_dialog is dialog:
                self._tidal_pkce_dialog = None
            dialog.close()

        def on_open(*_args: object) -> None:
            ok, err = open_external_uri(login_url)
            if not ok:
                self._tidal_status_row.set_title(
                    err or "Could not open browser"
                )

        def on_paste(*_args: object) -> None:
            def apply_text(text: str | None) -> None:
                if text:
                    url_entry.set_text(text)
                    url_entry.grab_focus()

            read_clipboard_text(apply_text)

        def on_connect(*_args: object) -> None:
            redirect_url = url_entry.get_text().strip()
            if not redirect_url:
                url_entry.grab_focus()
                self._tidal_status_row.set_title(
                    "Paste the address from your browser’s location bar."
                )
                return
            try:
                self._service.tidal_complete_pkce_login(redirect_url)
            except Exception as exc:
                self._tidal_status_row.set_title(f"Sign-in failed: {exc}")
                return
            close_dialog()
            self._reload_tidal_status()
            self._service.notify_sources_changed()

        def on_closed(*_args: object) -> None:
            if self._tidal_pkce_dialog is dialog:
                self._tidal_pkce_dialog = None
            self._reload_tidal_status()

        open_again.connect("clicked", on_open)
        paste_btn.connect("clicked", on_paste)
        connect_btn.connect("clicked", on_connect)
        url_entry.connect("activate", on_connect)
        dialog.connect("closed", on_closed)
        dialog.present(self)

        def open_browser_and_focus_entry() -> bool:
            on_open()
            url_entry.grab_focus()
            return False

        GLib.idle_add(open_browser_and_focus_entry)

    def _on_tidal_sign_out_clicked(self, *_args: object) -> None:
        self._service.tidal_logout()
        self._reload_tidal_status()

    def _reload_qobuz_status(self) -> None:
        if self._qobuz_sign_in_dialog is not None:
            return
        service = self._service
        creds_ok = service.qobuz_configured()
        if service.qobuz_is_logged_in():
            label = service.qobuz_account_label()
            self._qobuz_status_row.set_title(
                f"Connected as {label}" if label else "Connected"
            )
            self._qobuz_sign_in_btn.set_sensitive(False)
            self._qobuz_sign_out_btn.set_sensitive(True)
        else:
            if not creds_ok:
                self._qobuz_status_row.set_title("Enter App ID and App Secret")
            else:
                self._qobuz_status_row.set_title("Not connected")
            self._qobuz_sign_in_btn.set_sensitive(creds_ok)
            self._qobuz_sign_out_btn.set_sensitive(False)

    def _on_qobuz_credentials_changed(self, *_args: object) -> None:
        if self._qobuz_sign_in_dialog is not None:
            return
        if self._qobuz_autosave_id:
            GLib.source_remove(self._qobuz_autosave_id)
        self._qobuz_autosave_id = GLib.timeout_add(
            _QOBUZ_CRED_AUTOSAVE_MS,
            self._autosave_qobuz_credentials,
        )

    def _autosave_qobuz_credentials(self) -> bool:
        self._qobuz_autosave_id = 0
        app_id = self._qobuz_app_id_row.get_text().strip()
        app_secret = self._qobuz_app_secret_row.get_text()
        if not app_id or not app_secret:
            self._reload_qobuz_status()
            return False
        try:
            self._service.qobuz_set_credentials(app_id, app_secret)
        except Exception as exc:
            self._qobuz_status_row.set_title(f"Save failed: {exc}")
            return False
        self._reload_qobuz_status()
        return False

    def _on_qobuz_sign_in_clicked(self, *_args: object) -> None:
        if not self._service.qobuz_configured():
            self._qobuz_status_row.set_title("Enter App ID and App Secret")
            return
        self._present_qobuz_sign_in()

    def _present_qobuz_sign_in(self) -> None:
        dialog = Adw.Dialog()
        dialog.set_title("Connect Qobuz")
        dialog.set_content_width(420)
        self._qobuz_sign_in_dialog = dialog

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_start_title_buttons(False)
        toolbar.add_top_bar(header)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content.set_margin_top(8)
        content.set_margin_bottom(8)
        content.set_margin_start(12)
        content.set_margin_end(12)

        error_label = Gtk.Label(label="", xalign=0, wrap=True)
        error_label.add_css_class("dim-label")
        error_label.set_visible(False)
        content.append(error_label)

        email_label = Gtk.Label(label="Email", xalign=0)
        email_label.add_css_class("heading")
        content.append(email_label)

        email_entry = Gtk.Entry()
        email_entry.set_hexpand(True)
        email_entry.set_input_purpose(Gtk.InputPurpose.EMAIL)
        content.append(email_entry)

        password_label = Gtk.Label(label="Password", xalign=0)
        password_label.add_css_class("heading")
        content.append(password_label)

        password_entry = Gtk.Entry()
        password_entry.set_hexpand(True)
        password_entry.set_visibility(False)
        password_entry.set_input_purpose(Gtk.InputPurpose.PASSWORD)
        content.append(password_entry)

        toolbar.set_content(content)

        bottom = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=8,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        sign_in_btn = Gtk.Button(label="Sign in")
        sign_in_btn.add_css_class("suggested-action")
        sign_in_btn.add_css_class("pill")
        sign_in_btn.set_halign(Gtk.Align.FILL)
        sign_in_btn.set_hexpand(True)
        bottom.append(sign_in_btn)
        toolbar.add_bottom_bar(bottom)

        dialog.set_child(toolbar)

        def show_error(message: str) -> None:
            error_label.set_label(message)
            error_label.set_visible(bool(message))

        def close_dialog() -> None:
            if self._qobuz_sign_in_dialog is dialog:
                self._qobuz_sign_in_dialog = None
            dialog.close()

        def on_sign_in(*_args: object) -> None:
            email = email_entry.get_text().strip()
            password = password_entry.get_text()
            if not email or not password:
                show_error("Email and password are required")
                return
            try:
                self._service.qobuz_login(email, password)
            except Exception as exc:
                show_error(f"Sign-in failed: {exc}")
                return
            password_entry.set_text("")
            close_dialog()
            self._reload_qobuz_status()
            self._service.notify_sources_changed()

        def on_closed(*_args: object) -> None:
            if self._qobuz_sign_in_dialog is dialog:
                self._qobuz_sign_in_dialog = None
            self._reload_qobuz_status()

        sign_in_btn.connect("clicked", on_sign_in)
        email_entry.connect("activate", on_sign_in)
        password_entry.connect("activate", on_sign_in)
        dialog.connect("closed", on_closed)
        dialog.present(self)

        def focus_email() -> bool:
            email_entry.grab_focus()
            return False

        GLib.idle_add(focus_email)

    def _on_qobuz_sign_out_clicked(self, *_args: object) -> None:
        self._service.qobuz_logout()
        self._reload_qobuz_status()
