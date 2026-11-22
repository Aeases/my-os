import glob
import hashlib
import os

from gi.repository import Gio, GLib, GObject, Nautilus

THUMBNAILER = "/usr/bin/appimage-thumbnailer"
MIME_TYPES = {"application/vnd.appimage", "application/x-iso9660-appimage", "application/x-appimage"}
KEY = "metadata::custom-icon"
CACHE = os.path.join(GLib.get_user_cache_dir(), "appimage-icons")
CACHE_URI = Gio.File.new_for_path(CACHE).get_uri() + "/"


class AppImageIcons(GObject.GObject, Nautilus.InfoProvider):
    def __init__(self):
        super().__init__()
        self.pending = set()

    def update_file_info(self, file):
        if file.get_uri_scheme() != "file" or file.get_mime_type() not in MIME_TYPES:
            return
        location = file.get_location()
        path = location.get_path()
        if path is None or path in self.pending or not os.path.exists(THUMBNAILER):
            return
        try:
            st = os.stat(path)
            current = location.query_info(KEY, Gio.FileQueryInfoFlags.NONE).get_attribute_string(KEY)
        except (OSError, GLib.Error):
            return
        if current and not current.startswith(CACHE_URI):
            return  # an icon the user picked
        key = hashlib.sha256(path.encode()).hexdigest()
        icon = os.path.join(CACHE, f"{key}-{st.st_mtime_ns}.png")
        if current == Gio.File.new_for_path(icon).get_uri() and os.path.exists(icon):
            return
        os.makedirs(CACHE, exist_ok=True)
        self.pending.add(path)
        proc = Gio.Subprocess.new([THUMBNAILER, path, icon, "256"], Gio.SubprocessFlags.STDERR_SILENCE)
        proc.wait_check_async(None, self._done, (file, location, path, key, icon))

    def _done(self, proc, result, data):
        file, location, path, key, icon = data
        self.pending.discard(path)
        try:
            proc.wait_check_finish(result)
            location.set_attribute_string(KEY, Gio.File.new_for_path(icon).get_uri(), Gio.FileQueryInfoFlags.NONE)
            for old in glob.glob(os.path.join(CACHE, f"{key}-*.png")):
                if old != icon:
                    os.remove(old)
            # Nautilus does not watch metadata; rewriting the same times
            # raises an attribute-changed event so it re-reads the file.
            st = os.stat(path)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        except (OSError, GLib.Error):
            return
        file.invalidate_extension_info()
