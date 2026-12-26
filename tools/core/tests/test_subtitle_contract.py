"""字幕极致零标点契约（SubtitleContract）单元测试。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools.core.subtitle_contract import (
    assert_no_subtitle_punctuation,
    find_forbidden_subtitle_chars,
    has_forbidden_subtitle_punctuation,
    sanitize_ass_content,
    sanitize_srt_content,
    sanitize_subtitle_line,
    sanitize_subtitle_text,
    sanitize_vtt_content,
    validate_ass_content,
    validate_srt_content,
    validate_subtitle_file,
)


class TestSubtitleContract(unittest.TestCase):
    def test_chinese_strict_zero_punctuation(self) -> None:
        self.assertEqual(sanitize_subtitle_line("你好，世界！"), "你好 世界")
        self.assertEqual(sanitize_subtitle_line("“舍生取义，儿所愿也。”"), "舍生取义 儿所愿也")
        self.assertEqual(sanitize_subtitle_line("《示例历史剧 1937》正式开播！"), "示例历史剧 1937正式开播")
        self.assertEqual(sanitize_subtitle_line("快撤！日军上来了！"), "快撤 日军上来了")
        self.assertEqual(sanitize_subtitle_line("一、二、三；四：五……"), "一 二 三 四 五")
        self.assertEqual(sanitize_subtitle_line("你好，世界！", compact_cjk=True), "你好世界")

    def test_extreme_mode_removes_decimal_and_apostrophe_and_symbols(self) -> None:
        self.assertEqual(sanitize_subtitle_line("温度达到37.5℃，继续观察。"), "温度达到375 继续观察")
        self.assertEqual(sanitize_subtitle_line("Don't stop, keep running!"), "Dont stop keep running")
        self.assertEqual(sanitize_subtitle_line("Wait... what?! 100% real!"), "Wait what 100 real")
        self.assertEqual(sanitize_subtitle_line("1937年10月28日"), "1937年10月28日")

    def test_multiline_preserves_lines_and_drops_punct_only_lines(self) -> None:
        raw = "第一行，结束。\n……\n第二行：开始！"
        cleaned = sanitize_subtitle_text(raw)
        self.assertEqual(cleaned, "第一行 结束\n第二行 开始")
        self.assertFalse(has_forbidden_subtitle_punctuation(cleaned))

    def test_assert_and_find_forbidden(self) -> None:
        self.assertEqual(find_forbidden_subtitle_chars("纯汉字 123 ABC"), [])
        self.assertEqual(find_forbidden_subtitle_chars("有问题？3.5"), ["？", "."])
        with self.assertRaises(ValueError):
            assert_no_subtitle_punctuation("不能有句号。", context="unit_test")
        self.assertEqual(assert_no_subtitle_punctuation("完全干净 无标点"), "完全干净 无标点")

    def test_srt_sanitize_and_validate_preserves_timecodes(self) -> None:
        raw_srt = (
            "1\n"
            "00:00:01,200 --> 00:00:03,500\n"
            "快撤！日军上来了！\n\n"
            "2\n"
            "00:00:04,000 --> 00:00:06,250\n"
            "Don't move, stay at 3.5m!\n"
        )
        self.assertFalse(validate_srt_content(raw_srt)["passed"])
        cleaned = sanitize_srt_content(raw_srt)
        self.assertIn("00:00:01,200 --> 00:00:03,500", cleaned)
        self.assertIn("快撤 日军上来了", cleaned)
        self.assertIn("Dont move stay at 35m", cleaned)
        res = validate_srt_content(cleaned)
        self.assertTrue(res["passed"])
        self.assertEqual(res["cue_count"], 2)

    def test_vtt_sanitize_preserves_header_and_timecodes(self) -> None:
        raw_vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:02.500\n你好，世界！\n"
        cleaned = sanitize_vtt_content(raw_vtt)
        self.assertTrue(cleaned.startswith("WEBVTT\n\n"))
        self.assertIn("00:00:01.000 --> 00:00:02.500", cleaned)
        self.assertIn("你好 世界", cleaned)

    def test_ass_sanitize_and_validate_preserves_tags_and_newlines(self) -> None:
        raw_ass = (
            "[Script Info]\nTitle: Test, v1.0\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            r"Dialogue: 0,0:00:01.00,0:00:03.50,Default,,0,0,0,,{\pos(540,1600)\fad(100,100)}快撤！\N日军上来了！"
            "\n"
        )
        self.assertFalse(validate_ass_content(raw_ass)["passed"])
        cleaned = sanitize_ass_content(raw_ass)
        self.assertIn("Title: Test, v1.0", cleaned)
        self.assertIn(r"{\pos(540,1600)\fad(100,100)}快撤\N日军上来了", cleaned)
        res = validate_ass_content(cleaned)
        self.assertTrue(res["passed"])
        self.assertEqual(res["cue_count"], 1)

    def test_validate_subtitle_file_formats(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            srt_p = Path(td) / "clean.srt"
            srt_p.write_text("1\n00:00:00,000 --> 00:00:01,000\n干净字幕 无标点\n", encoding="utf-8")
            self.assertTrue(validate_subtitle_file(srt_p)["passed"])
            dirty_p = Path(td) / "dirty.srt"
            dirty_p.write_text("1\n00:00:00,000 --> 00:00:01,000\n脏字幕！\n", encoding="utf-8")
            self.assertFalse(validate_subtitle_file(dirty_p)["passed"])


if __name__ == "__main__":
    unittest.main()
