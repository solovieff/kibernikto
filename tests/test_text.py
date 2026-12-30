import unittest

from kibernikto.utils.text import split_text_by_sentences


class SplitTextTests(unittest.TestCase):
    def test_reply_at_telegram_limit(self) -> None:
        text = 'x' * 4096
        self.assertEqual(split_text_by_sentences(text, 4096), [text])

    def test_unbroken_reply_spans_multiple_messages(self) -> None:
        text = '文' * 8193
        chunks = split_text_by_sentences(text, 4096)
        self.assertEqual(list(map(len, chunks)), [4096, 4096, 1])
        self.assertEqual(''.join(chunks), text)

    def test_prefer_sentence_then_word_boundaries(self) -> None:
        self.assertEqual(split_text_by_sentences('Done. Read the report.', 10), ['Done.', 'Read the', 'report.'])

    def test_skip_blank_messages(self) -> None:
        self.assertEqual(split_text_by_sentences('   \n\n   ', 4), [])
        self.assertEqual(split_text_by_sentences('First\n\n\n\n\n\nSecond', 6), ['First', 'Second'])

    def test_invalid_limit(self) -> None:
        with self.assertRaises(ValueError):
            split_text_by_sentences('hello', 0)
