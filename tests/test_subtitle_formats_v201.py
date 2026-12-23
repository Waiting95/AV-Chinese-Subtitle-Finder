"""Regression tests for real-world alternate payloads behind .srt URLs.

Subtitle Cat sometimes returns an SSA/ASS script from its -zh-CN.srt /
-zh-TW.srt download links.  v2.0.0 rejected that as invalid SRT.  The download
path now accepts genuine ASS dialogue, converts it to real SRT timing and
saves it under the exact same-name .srt destination.  It must still reject
HTML/error pages and must still preserve raw SRT bytes unchanged.
"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import subtitle_finder as app


LOCALIZED_ASS = """[脚本信息]
;这是一个 Advanced Sub Station Alpha v4 脚本。
标题： test
脚本类型：v4.00

[V4风格]
格式：名称、字体名称、字体大小、主要颜色、次要颜色、轮廓颜色、背景颜色
Style: Default,微软雅黑,40,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,0,2,30,30,30,1

[活动]
格式：图层、开始、结束、样式、名称、MarginL、MarginR、MarginV、效果、文本
Dialogue: 0,0:00:00.27,0:00:05.71,Default,,0,0,0,,{\\an8}第一行，含逗号\\N第二行
Dialogue: 0,0:00:05.79,0:00:13.02,Default,,0,0,0,,{\\i1}斜体{\\i0}也保留\\h空格
Comment: 0,0:00:13.10,0:00:14.00,Default,,0,0,0,,备注不应成为字幕
Dialogue: 0,0:00:20.00,0:00:20.00,Default,,0,0,0,,零时长事件应跳过
Dialogue: 0,0:00:21.00,0:00:22.50,Default,,0,0,0,,{\\p1}m 0 0 l 100 0 100 100{\\p0}
Dialogue: 0,1:02:03.40,1:02:05.50,Default,,0,0,0,,跨小时保留
"""


class AlternateSubtitlePayloadTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.item = app.Item(self.folder / "DEMO-112-U.mp4", "DEMO-112")
        self.item.video.write_bytes(b"video")
        self.candidate = app.Candidate("DEMO-112", "https://example.invalid/p", zh_url="https://example.invalid/a.srt")
        self.target = self.item.video.with_suffix(".srt")

    def test_single_digit_hour(self):
        data = b"1\r\n0:00:04,791 --> 0:00:06,707\r\nA\r\n"
        self.assertTrue(app.srt_looks_valid(data.replace(b"--> 0:", b"--> 00:")))
        path = app.download(self.item, self.candidate, fetcher=lambda _: data)
        self.assertEqual(path.read_bytes(), data)

    def test_html_gone_even_with_preview(self):
        for status in (404, 410):
            data = f"<html><head><title>{status} 未找到</title></head>\n00:00:00,000 --> 00:00:01,000\n</html>".encode()
            self.assertFalse(app.srt_looks_valid(data))
            with self.assertRaises(app.ResourceGoneError) as caught:
                app.download(self.item, self.candidate, fetcher=lambda _: data)
            self.assertEqual(caught.exception.status, status)
            self.assertIsInstance(caught.exception, app.ErrorPageSubtitle)
            self.assertIn(f"{len(data)} 字节", str(caught.exception))
            self.assertIn(f"{status} 错误页", str(caught.exception))
            self.assertFalse(self.item.video.with_suffix(".srt").exists())

    def test_ass_payload_is_converted_to_valid_same_name_srt(self):
        raw = LOCALIZED_ASS.encode("utf-8-sig")
        self.assertFalse(app.srt_looks_valid(raw))
        downloaded = app.download(self.item, self.candidate, fetcher=lambda url: raw)
        self.assertEqual(downloaded, self.target)
        saved = self.target.read_bytes()
        self.assertTrue(app.srt_looks_valid(saved))
        text = saved.decode("utf-8")
        self.assertIn("00:00:00,270 --> 00:00:05,710", text)
        self.assertIn("00:00:05,790 --> 00:00:13,020", text)
        self.assertIn("第一行，含逗号\n第二行", text)
        self.assertIn("斜体也保留 空格", text)
        self.assertIn("01:02:03,400 --> 01:02:05,500", text)
        self.assertNotIn("备注不应成为字幕", text)
        self.assertNotIn("零时长", text)
        self.assertNotIn("m 0 0 l 100", text)
        self.assertNotIn("\\N", text)
        self.assertNotIn("{\\an8}", text)
        self.assertEqual(saved.count(b" --> "), 3)
        self.assertEqual(list(self.folder.glob("*.part")), [])
        self.assertEqual(self.item.video.read_bytes(), b"video")

    def test_valid_srt_bytes_are_saved_unchanged(self):
        data = b"1\r\n00:00:01,000 --> 00:00:02,000\r\nhello\r\n"
        app.download(self.item, self.candidate, fetcher=lambda url: data)
        self.assertEqual(self.target.read_bytes(), data)

    def test_utf16_srt_is_valid_and_saved_unchanged(self):
        text = "1\r\n00:00:01,000 --> 00:00:02,000\r\n中文字幕\r\n"
        data = text.encode("utf-16")
        self.assertTrue(app.srt_looks_valid(data))
        app.download(self.item, self.candidate, fetcher=lambda url: data)
        self.assertEqual(self.target.read_bytes(), data)

    def test_html_or_garbage_is_still_rejected_without_partial_file(self):
        for payload in (b"<html><body>not a subtitle</body></html>", b"Dialogue: broken", b"\x00\x01\x02"):
            with self.subTest(payload=payload[:20]):
                self.target.unlink(missing_ok=True)
                with self.assertRaises(RuntimeError) as caught:
                    app.download(self.item, self.candidate, fetcher=lambda url, p=payload: p)
                self.assertIn("不是有效的 SRT", str(caught.exception))
                self.assertFalse(self.target.exists())
                self.assertEqual(list(self.folder.glob("*.part")), [])
                self.assertEqual(list(self.folder.glob("*.srt")), [])

    def test_existing_srt_is_never_overwritten_by_ass_conversion(self):
        self.target.write_bytes(b"keep me")
        with self.assertRaises(FileExistsError):
            app.download(self.item, self.candidate, fetcher=lambda url: LOCALIZED_ASS.encode("utf-8-sig"))
        self.assertEqual(self.target.read_bytes(), b"keep me")

    def test_ass_convert_returns_none_for_non_ass(self):
        self.assertIsNone(app.convert_ass_to_srt(b"<html>not ass</html>"))
        self.assertIsNone(app.convert_ass_to_srt(b""))
        self.assertIsNone(app.convert_ass_to_srt(b"Dialogue: 0,not-time,0:00:02.00,Default,,0,0,0,,x"))


if __name__ == "__main__":
    unittest.main()
