from unittest import TestCase

from services.nlp_text import contains_sensitive_nlp_text, minimize_nlp_text


class AddressFilteringTest(TestCase):
    def test_road_closures_without_addresses_are_kept(self):
        for text in ("Улица перекрыта.", "Шоссе перекрыто.", "Подъезд затруднён, улица перекрыта."):
            with self.subTest(text=text):
                self.assertEqual(minimize_nlp_text(text), text)
                self.assertFalse(contains_sensitive_nlp_text(text))

    def test_street_labels_still_match_actual_addresses(self):
        for text in ("улица Перекрыта, 12", "шоссе Перекрыто, 7", "ул. Учебная, 12", "Адрес: улица перекрыта."):
            with self.subTest(text=text):
                self.assertEqual(minimize_nlp_text(text), "[СКРЫТО]")
                self.assertTrue(contains_sensitive_nlp_text(text))
