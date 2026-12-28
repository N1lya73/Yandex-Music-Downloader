from config import setup_logging
from ui import MusicDownloaderApp


def main() -> None:
    """Точка входа приложения Yandex Music Downloader."""
    setup_logging()
    app = MusicDownloaderApp()
    app.run()


if __name__ == "__main__":
    main()
