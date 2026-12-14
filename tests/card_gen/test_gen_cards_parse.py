import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from gen_cards import parse_cards


class ParseCardsTest(unittest.TestCase):
    def test_empty_share_with_markdown_linebreak_stays_empty(self):
        text = (
            "turns:23-35  \n"
            "headline: 亲吻变得更亲密。  \n"
            "share:  \n"
            "private: 只该在 private 里的正文。  \n"
            "tags:后颈/亲吻"
        )

        cards = parse_cards(text)

        self.assertEqual(cards[0]["share"], "")
        self.assertEqual(cards[0]["private"], "只该在 private 里的正文。")
        self.assertEqual(cards[0]["tags"], ["后颈", "亲吻"])

    def test_empty_private_with_markdown_linebreak_does_not_capture_tags(self):
        text = (
            "turns:12-14  \n"
            "headline: Amy 打了一会儿 FF14。  \n"
            "share: 普通事实。  \n"
            "private:  \n"
            "tags:FF14/休息"
        )

        cards = parse_cards(text)

        self.assertEqual(cards[0]["share"], "普通事实。")
        self.assertEqual(cards[0]["private"], "")
        self.assertEqual(cards[0]["tags"], ["FF14", "休息"])

    def test_parses_strict_json_array_and_fenced_json(self):
        text = """```json
[
  {
    "turns": "13-20",
    "headline": "一句话总结。",
    "share": "",
    "private": "私密正文。",
    "tags": "词语/测试/标签"
  },
  {
    "turns": "21",
    "headline": "第二张卡。",
    "share": "公开部分。",
    "private": "",
    "tags": ["数组标签", "兼容"]
  }
]
```"""
        cards = parse_cards(text)

        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0]["turns"], [13, 20])
        self.assertEqual(cards[0]["headline"], "一句话总结。")
        self.assertEqual(cards[0]["share"], "")
        self.assertEqual(cards[0]["private"], "私密正文。")
        self.assertEqual(cards[0]["tags"], ["词语", "测试", "标签"])
        self.assertEqual(cards[1]["turns"], [21, 21])
        self.assertEqual(cards[1]["tags"], ["数组标签", "兼容"])

    def test_parses_markdown_decorated_card_headers(self):
        text = (
            "## 卡片 1\n\n"
            "**turns: 1-2**\n"
            "**headline:** 她学会了怎么翻旧账。\n"
            "**share:** \n"
            "- **private:** 只写进 private。\n"
            "**tags:** 翻旧账/日常"
        )

        cards = parse_cards(text)

        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["turns"], [1, 2])
        self.assertEqual(cards[0]["headline"], "她学会了怎么翻旧账。")
        self.assertEqual(cards[0]["share"], "")
        self.assertEqual(cards[0]["private"], "只写进 private。")
        self.assertEqual(cards[0]["tags"], ["翻旧账", "日常"])

    def test_string_tags_preserve_spaces_inside_phrases(self):
        text = (
            '[{"turns": "1-3", "headline": "玩 Big Walk。", '
            '"share": "测试。", "private": "", '
            '"tags": "Big Walk / Model Welfare、Claude Code，晕3D"}]'
        )

        cards = parse_cards(text)

        self.assertEqual(
            cards[0]["tags"],
            ["Big Walk", "Model Welfare", "Claude Code", "晕3D"],
        )


if __name__ == "__main__":
    unittest.main()
