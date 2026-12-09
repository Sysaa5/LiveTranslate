import json
from unittest.mock import patch
from urllib.request import urlopen

from obs_subtitles import ObsSubtitleServer


def read_caption(url):
    with urlopen(f"{url}caption", timeout=2) as response:
        assert response.headers["Cache-Control"] == "no-store"
        return json.load(response)


def test_browser_source_shows_latest_caption_until_timeout():
    source = ObsSubtitleServer(port=0)
    url = source.start()
    try:
        with urlopen(url, timeout=2) as response:
            assert response.headers.get_content_type() == "text/html"

        with patch("obs_subtitles.monotonic", return_value=10) as now:
            source.publish(2, "おはよう", "早上好")
            source.publish(1, "前の字幕", "上一句")
            assert read_caption(url) == {"original": "おはよう", "translation": "早上好"}
            source.configure(show_original=False, hide_after=5)
            assert read_caption(url) == {"original": "", "translation": "早上好"}
            now.return_value = 15
            assert read_caption(url) == {"original": "", "translation": ""}
    finally:
        source.stop()


def test_reenabled_browser_source_ignores_pre_enable_results():
    source = ObsSubtitleServer(port=0)
    source.start()
    source.publish(1, "古い字幕", "旧字幕")
    source.stop()

    url = source.start(after_msg_id=2)
    try:
        source.publish(2, "処理中の字幕", "处理中的字幕")
        assert read_caption(url) == {"original": "", "translation": ""}
        source.publish(3, "こんにちは", "こんにちは")
        assert read_caption(url) == {"original": "", "translation": "こんにちは"}
    finally:
        source.stop()
