import os
import socket
import tempfile
import time
from pathlib import Path

STATE_DIRECTORY = Path(os.getenv("STATE_DIRECTORY", "."))
CACHED_COOKIES = STATE_DIRECTORY / "instagram.cookies"
LOGIN_ALERT = STATE_DIRECTORY / "instagram-login-alert"
REFRESH_SOCKET = "/run/margarine-instagram-refresh.sock"
MAX_RESPONSE_BYTES = 64 * 1024


class InstagramLoginRequired(RuntimeError):
    pass


def read_browser_session(socket_path=REFRESH_SOCKET):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(15)
        connection.connect(socket_path)
        with connection.makefile("rb") as response:
            status = response.readline(32)
            if status == b"NO_SESSION\n":
                return None
            if status != b"OK\n":
                raise RuntimeError("Служба обновления сессии браузера не смогла прочитать профиль.")
            contents = response.read(MAX_RESPONSE_BYTES + 1)
            if len(contents) > MAX_RESPONSE_BYTES or not contents.startswith(b"# Netscape HTTP Cookie File"):
                raise RuntimeError("Служба обновления сессии браузера вернула некорректные cookies.")
            return contents


def cache_cookies(contents):
    with tempfile.NamedTemporaryFile(dir=STATE_DIRECTORY, delete=False) as temp:
        path = Path(temp.name)
        try:
            temp.write(contents)
            temp.close()
            path.replace(CACHED_COOKIES)
        finally:
            path.unlink(missing_ok=True)


def export_browser_session(domain="instagram.com", login_cookie="sessionid"):
    from yt_dlp import YoutubeDL
    from yt_dlp.cookies import YoutubeDLCookieJar, load_cookies

    uid = os.getuid()
    runtime_dir = f"/run/user/{uid}"
    os.environ["XDG_RUNTIME_DIR"] = runtime_dir
    os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime_dir}/bus"
    profile = Path.home() / "snap/chromium/common/chromium/Default"
    if not (profile / "Cookies").is_file():
        return None
    with YoutubeDL({"quiet": True, "no_warnings": True, "cachedir": False}) as downloader:
        source = load_cookies(None, ("chromium", str(profile), None, None), downloader)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "browser.cookies"
        jar = YoutubeDLCookieJar(str(path))
        for cookie in source:
            cookie_domain = cookie.domain.lstrip(".").lower()
            if cookie_domain == domain or cookie_domain.endswith(f".{domain}"):
                jar.set_cookie(cookie)
        if not any(c.name == login_cookie and c.value and not c.is_expired(time.time()) for c in jar):
            return None
        jar.save(ignore_discard=True)
        return path.read_bytes()


def serve_browser_session(export_session):
    import contextlib
    import sys

    try:
        with contextlib.redirect_stdout(sys.stderr):
            contents = export_session()
    except Exception as error:
        print(f"Browser session export failed: {type(error).__name__}", file=sys.stderr)
        sys.stdout.buffer.write(b"ERROR\n")
    else:
        sys.stdout.buffer.write(b"NO_SESSION\n" if contents is None else b"OK\n" + contents)


if __name__ == "__main__":
    serve_browser_session(export_browser_session)
