import unittest
from pathlib import Path
from PIL import Image, ImageChops, ImageDraw, ImageFont
from scripts import build_x_card as card


class EmojiRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.primary = card.font(29)
        self.fallback_path = Path('C:/Windows/Fonts/seguiemj.ttf')
        if not self.fallback_path.exists():
            self.skipTest('Windows real-machine emoji font required')
        self.fallback = ImageFont.truetype(str(self.fallback_path), 29)

    def test_default_draw_is_pixel_identical_with_kerning(self):
        lines = ['AVATAR classic whistle. 🐦', 'Curiosity 🐒🧩']
        expected = Image.new('RGB', (600, 140), card.CREAM)
        actual = expected.copy()
        draw = ImageDraw.Draw(expected)
        for index, line in enumerate(lines):
            draw.text((12, 10 + index * 42), line, font=self.primary, fill=card.NAVY)
        card.draw_lines(ImageDraw.Draw(actual), 12, 10, lines, self.primary, card.NAVY, 42)
        self.assertIsNone(ImageChops.difference(expected, actual).getbbox())

    def test_only_three_emoji_cells_change_and_all_latin_pixels_stay(self):
        line = 'AVATAR classic whistle. 🐦 🐒🧩'
        original = Image.new('RGB', (600, 100), card.CREAM)
        ImageDraw.Draw(original).text((12, 10), line, font=self.primary, fill=card.NAVY)
        fixed = original.copy()
        boxes = card.draw_recovery_emoji(ImageDraw.Draw(fixed), 12, 10, line,
                                         self.primary, self.fallback, card.NAVY)
        self.assertEqual(len(boxes), 3)
        difference = ImageChops.difference(original, fixed)
        self.assertIsNotNone(difference.getbbox())
        for left, top, right, bottom in boxes:
            self.assertIsNotNone(ImageChops.difference(original.crop((left, top, right, bottom)),
                                                       fixed.crop((left, top, right, bottom))).getbbox())
            ImageDraw.Draw(difference).rectangle((left, top, right-1, bottom-1), fill='black')
        self.assertIsNone(difference.getbbox())

    def test_unsupported_font_fails_instead_of_drawing_tofu(self):
        image = Image.new('RGB', (300, 100), card.CREAM)
        with self.assertRaisesRegex(ValueError, 'does not support'):
            card.draw_recovery_emoji(ImageDraw.Draw(image), 12, 10, '🐦', self.primary,
                                     self.primary, card.NAVY)

    def test_unrelated_characters_are_not_replaced(self):
        image = Image.new('RGB', (300, 100), card.CREAM)
        self.assertEqual(card.draw_recovery_emoji(ImageDraw.Draw(image), 12, 10, 'English & text',
                                                 self.primary, self.fallback, card.NAVY), [])


if __name__ == '__main__':
    unittest.main()
