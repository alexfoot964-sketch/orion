#!/usr/bin/env python3
"""Orion — application native (WebKit2GTK, sans navigateur)."""
import os, sys, subprocess, time

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gtk, WebKit2, GLib

# --- Config ---
ORION_KEY = os.environ.get("ORION_KEY", "")
if not ORION_KEY:
    # Lire depuis .env si absent de l'environnement
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("ORION_KEY="):
                    ORION_KEY = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break

URL = "http://127.0.0.1:8000/app"


def _inject_key(view, key):
    """Injecte la clé Orion dans localStorage pour éviter le prompt."""
    if not key:
        return
    js = f"localStorage.setItem('orion_key', '{key}');"
    view.evaluate_javascript(js, -1, None, None, None, None, None)


def _wait_for_orion():
    """Vérifie qu'Orion tourne, le démarre si nécessaire."""
    import urllib.request, urllib.error
    subprocess.run(["systemctl", "--user", "start", "orion.service"],
                   capture_output=True)
    for _ in range(20):
        try:
            urllib.request.urlopen(URL, timeout=1)
            return True
        except Exception:
            pass
        time.sleep(1)
    return False


class OrionApp(Gtk.Window):
    def __init__(self):
        super().__init__(title="Orion")
        self.set_default_size(1100, 750)
        self.set_position(Gtk.WindowPosition.CENTER)

        # Icône fenêtre
        self.set_icon_name("utilities-terminal")

        # WebView
        ctx = WebKit2.WebContext.get_default()
        ctx.set_cache_model(WebKit2.CacheModel.DOCUMENT_BROWSER)

        settings = WebKit2.Settings()
        settings.set_enable_javascript(True)
        settings.set_enable_developer_extras(False)
        settings.set_javascript_can_open_windows_automatically(False)
        settings.set_enable_media(True)
        settings.set_enable_html5_local_storage(True)
        settings.set_allow_file_access_from_file_urls(False)
        settings.set_enable_page_cache(False)
        # Bloquer notifications push
        try:
            settings.set_enable_notifications(False)
        except Exception:
            pass
        # User-agent Chrome pour éviter les blocages YouTube/Google
        settings.set_user_agent(
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        )

        self.webview = WebKit2.WebView()
        self.webview.set_settings(settings)

        # Injecter la clé à chaque chargement de page
        self.webview.connect("load-changed", self._on_load_changed)
        self.webview.connect("decide-policy", self._on_decide_policy)
        self.webview.connect("create", self._on_create)
        self.webview.connect("permission-request", self._on_permission)

        self.add(self.webview)
        self.connect("destroy", Gtk.main_quit)
        self.show_all()

        self.webview.load_uri(URL)

    def _on_load_changed(self, view, event):
        if event == WebKit2.LoadEvent.FINISHED:
            _inject_key(view, ORION_KEY)

    def _on_decide_policy(self, view, decision, decision_type):
        # Garder toute navigation dans la même fenêtre (pas d'ouverture externe)
        if decision_type == WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
            nav = decision.get_navigation_action()
            uri = nav.get_request().get_uri()
            if uri.startswith("http://127.0.0.1:8000") or uri.startswith("http://localhost:8000"):
                decision.use()
            else:
                decision.ignore()
                subprocess.Popen(["xdg-open", uri])
            return True
        # Bloquer les popups / new windows
        if decision_type == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
            decision.ignore()
            return True
        return False

    def _on_create(self, view, nav_action):
        """Bloque toute création de nouvelle fenêtre WebKit."""
        return None

    def _on_permission(self, view, request):
        """Refuse toutes les permissions (notifications, géoloc, etc.)."""
        request.deny()
        return True


def main():
    if not _wait_for_orion():
        dialog = Gtk.MessageDialog(
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.OK,
            text="Impossible de démarrer Orion.\nVérifiez le service avec : systemctl --user status orion.service"
        )
        dialog.run()
        dialog.destroy()
        sys.exit(1)

    app = OrionApp()
    Gtk.main()


if __name__ == "__main__":
    main()
