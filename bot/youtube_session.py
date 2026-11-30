from bot.instagram_session import export_browser_session, read_browser_session, serve_browser_session


REFRESH_SOCKET = "/run/margarine-youtube-refresh.sock"


class YouTubeLoginRequired(RuntimeError):
    pass


def read_youtube_session():
    return read_browser_session(REFRESH_SOCKET)


if __name__ == "__main__":
    serve_browser_session(
        lambda: export_browser_session("youtube.com", "LOGIN_INFO"),
    )
