"""Remove script ranges without reserializing the original HTML."""

from html.parser import HTMLParser


class ScriptFilter(HTMLParser):
    CDATA_CONTENT_ELEMENTS = ("script", "style", "title", "textarea", "iframe", "xmp",
                              "noembed", "noframes", "plaintext")

    def __init__(self, source):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.lines = [0] + [i + 1 for i, c in enumerate(source) if c == "\n"]
        self.parts = []
        self.cursor = 0
        self.in_script = False
        self.foreign = 0

    def source_offset(self):
        line, column = self.getpos()
        return self.lines[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag in {"svg", "math"}:
            self.foreign += 1
        if tag == "script":
            self.parts.append(self.source[self.cursor:self.source_offset()])
            self.in_script = True

    def handle_endtag(self, tag):
        if tag in {"svg", "math"}:
            self.foreign = max(0, self.foreign - 1)
        if tag == "script" and self.in_script:
            self.cursor = self.source.index(">", self.source_offset()) + 1
            self.in_script = False

    def handle_startendtag(self, tag, attrs):
        if tag == "script":
            self.handle_starttag(tag, attrs)
            if self.foreign:
                self.cursor = self.source_offset() + len(self.get_starttag_text())
                self.in_script = False
            else:
                self.set_cdata_mode(tag)


def without_scripts(source):
    parser = ScriptFilter(source)
    parser.feed(source)
    parser.close()
    if not parser.in_script:
        parser.parts.append(source[parser.cursor:])
    return "".join(parser.parts)
