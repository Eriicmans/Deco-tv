#!/usr/bin/env python3
"""Ventana kiosco nativa GTK3 + WebKit2GTK 4.1 para la pantalla minimalista de TV."""

import os
import signal
import sys

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gdk, GLib, Gtk, WebKit2  # noqa: E402

TV_URL = os.environ.get("IPTV_TV_URL", "http://127.0.0.1:8080/tv")


class TVWindow(Gtk.Window):
    def __init__(self) -> None:
        super().__init__(title="Mi Deco IPTV")
        self.set_decorated(False)
        self.set_default_size(1920, 1080)

        # Fondo negro puro para evitar destellos blancos al arrancar
        css = Gtk.CssProvider()
        css.load_from_data(b"window { background-color: #050507; }")
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        settings = WebKit2.Settings()
        settings.set_enable_javascript(True)
        settings.set_enable_smooth_scrolling(True)
        settings.set_enable_developer_extras(False)
        settings.set_enable_write_console_messages_to_stdout(False)
        settings.set_hardware_acceleration_policy(WebKit2.HardwareAccelerationPolicy.ON_DEMAND)

        # Usar contexto efímero para no escribir cachés en el disco duro HDD
        context = WebKit2.WebContext.new_ephemeral()
        self.webview = WebKit2.WebView.new_with_context(context)
        self.webview.set_settings(settings)
        self.webview.set_background_color(Gdk.RGBA(0.02, 0.02, 0.03, 1.0))

        # Deshabilitar menú contextual del botón derecho
        self.webview.connect("context-menu", lambda *_: True)
        self.webview.connect("load-failed", self._on_load_failed)

        self.add(self.webview)
        self.connect("destroy", Gtk.main_quit)
        self.connect("key-press-event", self._on_key_press)
        self.connect("realize", self._hide_cursor)

        self.show_all()
        self._fit_primary_monitor()
        screen = self.get_screen()
        if screen:
            screen.connect("monitors-changed", lambda *_: GLib.timeout_add(250, self._fit_primary_monitor))
            screen.connect("size-changed", lambda *_: GLib.timeout_add(250, self._fit_primary_monitor))
        GLib.timeout_add(400, self._fit_primary_monitor)
        self.webview.load_uri(TV_URL)

    def _fit_primary_monitor(self) -> bool:
        display = Gdk.Display.get_default()
        screen = self.get_screen()
        if display and screen:
            primary = display.get_primary_monitor() or display.get_monitor(0)
            if primary:
                geo = primary.get_geometry()
                self.move(geo.x, geo.y)
                self.resize(geo.width, geo.height)
                # Buscar índice del monitor principal para fullscreen_on_monitor
                for i in range(display.get_n_monitors()):
                    if display.get_monitor(i) == primary:
                        self.fullscreen_on_monitor(screen, i)
                        return False
        self.fullscreen()
        return False

    def _hide_cursor(self, *_args) -> None:
        win = self.get_window()
        if win:
            blank = Gdk.Cursor.new_for_display(Gdk.Display.get_default(), Gdk.CursorType.BLANK_CURSOR)
            win.set_cursor(blank)

    def _on_load_failed(self, _webview, _event, _uri, _error) -> bool:
        GLib.timeout_add_seconds(2, self._reload)
        return True

    def _reload(self) -> bool:
        self.webview.load_uri(TV_URL)
        return False

    def _on_key_press(self, _widget, event) -> bool:
        # Alt+F4 o Ctrl+Q para salir limpiamente al escritorio si se conecta teclado
        state = event.state & Gtk.accelerator_get_default_mod_mask()
        if (state == Gdk.ModifierType.CONTROL_MASK and event.keyval == Gdk.KEY_q) or (
            state == Gdk.ModifierType.MOD1_MASK and event.keyval == Gdk.KEY_F4
        ):
            Gtk.main_quit()
            return True
        if event.keyval == Gdk.KEY_F5:
            self.webview.reload_bypass_cache()
            return True
        return False


def main() -> None:
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, Gtk.main_quit)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, Gtk.main_quit)
    TVWindow()
    Gtk.main()


if __name__ == "__main__":
    main()
