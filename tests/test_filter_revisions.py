import unittest

from comparison import compare
from fetch import preprocess
from filter_revisions import only_technical_changes


def snapshot(css=1, captcha=2, extra="", path="index.css", text="Лекция"):
    return preprocess(
        f'<link href="/css/{path}?hash={css}" rel="stylesheet">'
        f'<p>{text}</p><form><img src="/captcha/image?_={captcha}"></form>{extra}',
        "https://nekrasovka.ru/afisha/",
    )


class FilterTests(unittest.TestCase):
    def test_skip_only_recognized_replacements(self):
        for new in (snapshot(css=3), snapshot(captcha=4), snapshot(3, 4)):
            self.assertTrue(only_technical_changes(compare(snapshot(), new)))

    def test_keep_mixed_and_other_changes(self):
        for new in (snapshot(3, 4, text="Показ"), snapshot(3, 4, extra="<div>Билеты</div>"),
                    snapshot(3, 4, path="new.css"), snapshot(css="3&lang=ru"),
                    snapshot(captcha="abc")):
            self.assertFalse(only_technical_changes(compare(snapshot(), new)))

    def test_keep_added_captcha_and_replaced_photo(self):
        img = '<img src="/captcha/image?_=8">'
        self.assertFalse(only_technical_changes(compare(snapshot(), snapshot(3, 4, extra=img))))
        before = snapshot(extra='<img src="/photo.jpg?_=1">')
        after = snapshot(3, 4, extra='<img src="/photo.jpg?_=2">')
        self.assertFalse(only_technical_changes(compare(before, after)))

    def test_keep_unknown_or_incomplete_reports(self):
        self.assertFalse(only_technical_changes("<p>Без меток</p>"))
        report = compare(snapshot(), snapshot(3, 4))
        self.assertFalse(only_technical_changes(report.replace('data-pw-change="old"', "", 1)))
        self.assertFalse(only_technical_changes(report.replace('data-pw-change="new"',
                                                               'data-pw-change="moved"', 1)))
