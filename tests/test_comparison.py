import os
import random
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup, Comment

from comparison import compare, compare_result
from fetch import preprocess
from words import word_changes


def snapshot(html, url="https://example.org/news/"):
    return preprocess(html, url)


def document(before, after):
    return BeautifulSoup(compare(snapshot(before), snapshot(after)), "html5lib")


class ComparisonTests(unittest.TestCase):
    @patch.dict(os.environ, COMMENT_JS="false")
    def test_scripts_preserved_but_ignored_for_positions_and_words(self):
        baseline = snapshot('<script src="bad.js"></script><p>a<script>bad()</script>b</p>'
                            '<svg><script>bad()</script></svg>')
        legacy = snapshot("<p>ab</p><svg></svg>")
        self.assertIn('<script src="https://example.org/news/bad.js"></script>', baseline.html)
        self.assertFalse(compare_result(baseline, legacy).changed)
        current = compare_result(legacy, baseline)
        self.assertFalse(current.changed)
        self.assertIn("a<script>bad()</script>b", current.html)
        self.assertEqual(len(BeautifulSoup(current.html, "html5lib").find_all("script")), 3)
        self.assertNotIn("data-pw-", current.html)

    @patch.dict(os.environ, COMMENT_JS="false")
    def test_only_new_scripts_and_handlers_can_run(self):
        old = snapshot('<section onclick="old()">До<script>old()</script></section>')
        new = snapshot('<script>one()</script><script>two()</script><title>T</title>'
                       '<button onclick="show()">После</button>')
        result = compare_result(old, new)
        self.assertNotIn("old()", result.html)
        doc = BeautifulSoup(result.html, "html5lib")
        self.assertEqual([s.string for s in doc.find_all("script")], ["one()", "two()"])
        self.assertEqual(doc.button["onclick"], "show()")
        self.assertEqual(doc.button["data-pw-change"], "new")

    def test_js_comments_preserve_code_without_causing_changes(self):
        source = '<script src="file.js"></script><p>a<script>old()</script>b</p>'
        with patch.dict(os.environ):
            os.environ.pop("COMMENT_JS", None)
            plain = snapshot(source)
            self.assertEqual(plain.source, source)
            self.assertIn("<script>old()</script>", plain.html)
            os.environ["COMMENT_JS"] = "true"
            first = snapshot(source)
            second = snapshot(source.replace("old()", "updated()"))
            self.assertIn('<!-- <script src="file.js"></script> -->', first.source)
            self.assertIn('a<!-- <script>old()</script> -->b', first.source)
            legacy = snapshot("<p>ab</p>")
            for before in (legacy, plain, first, second):
                for after in (legacy, plain, first, second):
                    self.assertFalse(compare_result(before, after).changed)
            result = compare(first, snapshot(source.replace("old()", "updated()").replace("b</p>", "c</p>")))
            doc = BeautifulSoup(result, "html5lib")
            self.assertIsNone(doc.script)
            self.assertNotIn("old()", result)
            self.assertIn("updated()", doc.find(string=lambda s: isinstance(s, Comment) and "updated" in s))
            self.assertEqual(doc.p.ins.text, "ac")
            self.assertEqual(doc.p.find("del").text, "ab")

    @patch.dict(os.environ, COMMENT_JS="1")
    def test_script_comment_cannot_close_early(self):
        page = snapshot('<p>ok</p><script>let msg = "--><b>hidden</b><!--";</script>'
                        '<svg><script>svg()</script></svg><script>unfinished()')
        for html in (page.source, page.html, compare(page, page)):
            doc = BeautifulSoup(html, "html5lib")
            self.assertIsNone(doc.find(["b", "script"]))
            self.assertEqual(doc.get_text(strip=True), "ok")
            self.assertIn("svg()", html)
            self.assertIn("unfinished()", html)

    def test_four_part_identity_and_both_replacement_copies(self):
        for before, after in [
            ('<i id="a">X</i>', '<i id="b">Y</i>'),
            ('<i class="one">X</i>', '<i class="two">Y</i>'),
            ("<i>X</i>", "<b>Y</b>"),
        ]:
            with self.subTest(after=after):
                body = document(before, after).body
                self.assertEqual([(n["data-pw-change"], n.text) for n in body.find_all(recursive=False)],
                                 [("old", "X"), ("new", "Y")])
                self.assertTrue(all("yellow" in n["style"] for n in body.find_all()))
                self.assertIsNone(body.find(["del", "ins"]))
        body = document('<i id="a"></i><i id="b"></i>', '<i id="b"></i><i id="a"></i>').body
        self.assertEqual([n["id"] for n in body.find_all("i")], ["b", "a"])
        self.assertEqual(len(body.select('[data-pw-change="moved"]')), 1)
        body = document('<p class="x y" title="old">a</p>', '<p class="y x" title="new">a</p>').body
        self.assertEqual(body.p["title"], "new")
        self.assertFalse(body.select("[data-pw-change]"))

    def test_addition_deletion_text_styles_and_media(self):
        body = document("<p>один два три</p>", "<p>один новый три</p><img src='a'>").body
        self.assertEqual(body.img["data-pw-change"], "added")
        self.assertIn("lightblue", body.img["style"])
        self.assertEqual(body.p.find("del").text.strip(), "два")
        self.assertEqual(body.p.ins.text, "новый")
        added = body.select_one('ins[data-pw-word="added"]')
        removed = body.select_one('del[data-pw-word="removed"]')
        self.assertIn("color:green !important", added["style"])
        self.assertIn("text-decoration:underline", added["style"])
        self.assertIn("color:red !important", removed["style"])
        self.assertIn("text-decoration:line-through", removed["style"])
        body = document("<ul><li>one</li><li><b>two</b></li></ul>", "<ul><li>one</li></ul>").body
        self.assertEqual(body.select_one('[data-pw-change=removed] b').text, "two")
        self.assertIn("orange", body.ul.find_all("li")[1]["style"])
        self.assertIsNone(document("<svg><text>1</text></svg>", "<svg><text>2</text></svg>").find("del"))

    def test_mixed_content_compared_once_and_keeps_word_boundaries(self):
        body = document("<p>A B C</p>", "<p>A <em>extra</em> B C</p>").body
        self.assertEqual(body.em["data-pw-change"], "added")
        self.assertIsNone(body.p.find(["del", "ins"]))
        body = document("<p>до <b>раз</b> после</p>", "<p>до <b>два</b> после</p>").body
        self.assertEqual([n.parent.name for n in body.select("[data-pw-word]")], ["b", "b"])
        body = document("<div><img>старое<p>А</p></div>", "<div><img>новое<p>Б</p></div>").body
        self.assertEqual([n.parent.name for n in body.select("[data-pw-word]")], ["p", "p"])

    @patch.dict(os.environ, COMMENT_JS="true")
    def test_assets_use_each_snapshot_base_and_report_is_static(self):
        a = snapshot('<base href="/v1/"><p>X</p><img src="old.jpg">')
        b = snapshot('<base href="../v2/"><link rel="stylesheet" href="app.css">'
                     '<p onclick="bad()">X</p><video poster="p.jpg"><source src="clip.mp4"></video>'
                     '<img srcset="a.jpg 1x, b.jpg 2x">', "https://cdn.test/final/index")
        dom = BeautifulSoup(compare(a, b), "html5lib")
        self.assertEqual(dom.base["href"], "https://cdn.test/v2/")
        self.assertEqual(dom.link["href"], "https://cdn.test/v2/app.css")
        self.assertEqual(dom.video.source["src"], "https://cdn.test/v2/clip.mp4")
        self.assertEqual(dom.find("img", src=True)["src"], "https://example.org/v1/old.jpg")
        self.assertIn("https://cdn.test/v2/b.jpg 2x", dom.find("img", srcset=True)["srcset"])
        self.assertFalse(dom.find("script") or dom.select("[onclick]"))

    def test_document_shell_and_title(self):
        dom = document('<body class="old"><p>До</p>', '<body class="new"><p>После</p>')
        self.assertEqual(len(dom.find_all("body")), 1)
        self.assertEqual(dom.body["data-pw-change"], "new")
        self.assertEqual(dom.body.section.text, "До")
        dom = document("<title>Старый</title>", "<title>Новый</title>")
        self.assertEqual(dom.title.text, "Новый")
        self.assertEqual(dom.body.find("del").text, "Старый")

    def test_insertions_before_article_and_anonymous_list_items(self):
        links = '<link rel="stylesheet" href="one.css"><link rel="stylesheet" href="print.css">'
        article = '<div id="page" class="page"><p>Старое слово</p></div>'
        old = snapshot('<body><main>' + links + article)
        new = snapshot('<body><main><meta name="one"><meta name="two">' + links +
                       article.replace("Старое", "Новое"))
        result = compare_result(old, new)
        doc = BeautifulSoup(result.html, "html5lib")
        self.assertTrue(result.changed)
        self.assertEqual(len(doc.select("#page")), 1)
        box = doc.select_one("#page")
        self.assertFalse(box.has_attr("data-pw-change"))
        self.assertEqual((box["data-pw-from"], box["data-pw-to"]), ("3", "5"))
        self.assertEqual((box.find("del").text, box.ins.text), ("Старое", "Новое"))
        ls = document("<ul><li>A</li><li>B</li></ul>", "<ul><li>X</li><li>A</li><li>B</li></ul>")
        self.assertEqual([(n.text, n.get("data-pw-change")) for n in ls.select("li")],
                         [("X", "added"), ("A", None), ("B", None)])

    @patch.dict(os.environ, COMMENT_JS="false")
    def test_change_signal_and_original_source(self):
        clean = "<!DOCTYPE html>\r\n<!-- keep --> <P CLASS='a'>До</P>"
        a = snapshot(clean + "<ScRiPt src='x'>xx()</sCRipt>")
        self.assertEqual(a.source, clean + "<ScRiPt src='x'>xx()</sCRipt>")
        self.assertFalse(compare_result(a, snapshot(clean + "<script>other()</script>")).changed)
        self.assertFalse(compare_result(snapshot("<p>a b"), snapshot("<p>a   b")).changed)
        self.assertTrue(compare_result(a, snapshot(clean.replace("До", "После"))).changed)
        self.assertEqual(snapshot('<textarea>&lt;script>literal</textarea><script>1').source,
                         '<textarea>&lt;script>literal</textarea><script>1')

    def test_dom_fill_on_opaque_child_and_plain_word_marks(self):
        body = document("<main></main>", '<main><div><b style="background:white!important">A</b></div></main>').body
        self.assertIn("border:2px solid", body.main.div["style"])
        self.assertIn("background-color:var(--pw-fill) !important", body.b["style"])
        p = document("<p>A B</p>", "<p>A C</p>").p
        self.assertNotIn("style", p.attrs)
        self.assertFalse(p.select("[data-pw-change]"))
        self.assertTrue(all("border:" not in n["style"] for n in p.select("[data-pw-word]")))

    def test_shortest_word_script_against_independent_distance(self):
        rng = random.Random(42)
        for _ in range(200):
            a, b = ([rng.choice("abcd") for _ in range(rng.randrange(14))] for _ in range(2))
            distance = list(range(len(b) + 1))
            for i, word in enumerate(a, 1):
                prev, distance = distance, [i]
                for j, other in enumerate(b, 1):
                    distance.append(prev[j-1] if word == other else min(prev[j], distance[-1]) + 1)
            chunks, = word_changes([" ".join(a)], [" ".join(b)])
            cost = sum(len(s.split()) for op, s in chunks if op)
            self.assertEqual(cost, distance[-1])
            self.assertEqual("".join(s for op, s in chunks if op >= 0), " ".join(b))
