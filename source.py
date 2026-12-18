"""Filter script ranges without reserializing the original HTML."""

import re
from html.parser import HTMLParser


def script_comment(markup):
    # Prevent embedded HTML comment delimiters from terminating the outer comment.
    return " " + re.sub(r"-(?=-)", "&#45;", markup) + " "


class ScriptFilter(HTMLParser):
    CDATA_CONTENT_ELEMENTS = ("script", "style", "title", "textarea", "iframe", "xmp",
                              "noembed", "noframes", "plaintext")

    def __init__(self, source, comment_scripts):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.comment_scripts = comment_scripts
        self.lines = [0] + [i + 1 for i, c in enumerate(source) if c == "\n"]
        self.parts = []
        self.cursor = 0
        self.script_start = None
        self.foreign = 0

    def source_offset(self):
        line, column = self.getpos()
        return self.lines[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag in {"svg", "math"}:
            self.foreign += 1
        if tag == "script":
            self.script_start = self.source_offset()
            self.parts.append(self.source[self.cursor:self.script_start])

    def finish_script(self, end):
        if self.comment_scripts:
            markup = self.source[self.script_start:end]
            self.parts.append(f"<!--{script_comment(markup)}-->")
        self.cursor = end
        self.script_start = None

    def handle_endtag(self, tag):
        if tag in {"svg", "math"}:
            self.foreign = max(0, self.foreign - 1)
        if tag == "script" and self.script_start is not None:
            self.finish_script(self.source.index(">", self.source_offset()) + 1)

    def handle_startendtag(self, tag, attrs):
        if tag == "script":
            self.handle_starttag(tag, attrs)
            if self.foreign:
                self.finish_script(self.source_offset() + len(self.get_starttag_text()))
            else:
                self.set_cdata_mode(tag)


def without_scripts(source, *, comment_scripts=False):
    parser = ScriptFilter(source, comment_scripts)
    parser.feed(source)
    parser.close()
    if parser.script_start is not None:
        parser.finish_script(len(source))
    parser.parts.append(source[parser.cursor:])
    return "".join(parser.parts)
