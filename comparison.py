"""Build an HTML report by comparing matching positions in two DOMs."""

from dataclasses import dataclass
from itertools import groupby

from bs4 import BeautifulSoup, Comment, Tag

from alignment import aligned_children, identity
from fetch import Snapshot, comment_js
from words import word_changes


COLORS = {"added": "lightblue", "removed": "orange", "old": "yellow", "new": "yellow", "moved": "yellow"}
COMMON_CSP = ("object-src 'none'; form-action 'none'; connect-src 'none'; worker-src 'none'; "
              "frame-src http: https:; base-uri http: https:")
STATIC_CSP = "script-src 'none'; " + COMMON_CSP
INTERACTIVE_CSP = "script-src 'unsafe-inline' http: https:; " + COMMON_CSP
INTERACTIVE_PREFIX = "<!doctype html>\n<!-- pagewatch: interactive -->\n"
OPAQUE_TEXT = {"style", "svg", "math", "video", "audio", "canvas", "object", "iframe",
               "picture", "embed", "template", "noscript", "noembed", "noframes", "xmp", "plaintext"}
PLAIN_TEXT = {"title", "textarea", "option"}
MEDIA = {"img", "svg", "math", "audio", "video", "canvas", "picture", "iframe", "embed", "object"}
LABELS = {"added": "Добавлен", "removed": "Удалён", "old": "До замены", "new": "После замены"}


def split_content(node):
    children, gaps = [], [""]
    for item in node.contents:
        if isinstance(item, Tag):
            children.append(item)
            gaps.append("")
        else:
            gaps[-1] += str(item)
    return children, gaps


def highlight(node, action):
    color = COLORS[action]
    node["data-pw-change"] = action
    node["style"] = (node.get("style", "") + f";background-color:{color} !important;"
                     f"--pw-fill:{color};background-blend-mode:multiply !important;"
                     "border:2px solid #72541e !important;box-sizing:border-box !important;"
                     "box-decoration-break:clone;-webkit-box-decoration-break:clone")
    # Opaque child backgrounds must not cover the parent fill.
    for child in node.find_all(True):
        if not child.has_attr("data-pw-change"):
            child["style"] = (child.get("style", "") + ";background-color:var(--pw-fill) !important;"
                              "background-blend-mode:multiply !important")
    return node


class Report:
    def __init__(self, soup):
        self.soup = soup
        self.notes = soup.new_tag("aside")
        self.changed = False

    def fragments(self, target, chunks):
        for op, group in groupby(chunks, key=lambda item: item[0]):
            value = "".join(text for _, text in group)
            if op:
                self.changed = True
                mark = self.soup.new_tag("del" if op < 0 else "ins")
                mark["data-pw-word"] = "removed" if op < 0 else "added"
                color, line = ("red", "line-through") if op < 0 else ("green", "underline")
                mark["style"] = f"color:{color} !important;text-decoration:{line} !important"
                mark.string = value
                target.append(mark)
            elif value:
                target.append(value)

    def note_node(self, node, action):
        # A removed stylesheet or base must not affect the current document.
        entry = self.soup.new_tag("pre")
        entry.string = f"{LABELS[action]}: {node}"
        self.notes.append(highlight(entry, action))
        if action in {"old", "removed"}:
            archive = self.soup.new_tag("template")
            archive.append(highlight(node.extract(), action))
            self.notes.append(archive)

    def pair(self, parent, old, new, in_head, text_enabled, moved):
        if old is not None and new is not None and identity(old) == identity(new):
            self.merge(old, new, in_head, text_enabled)
            if moved:
                self.changed = True
                highlight(new, "moved")
            parent.append(new)
            return
        self.changed = True
        if old is not None:
            action = "removed" if new is None else "old"
            if in_head or old.name in {"head", "meta", "base", "link", "style", "title"}:
                self.note_node(old, action)
            else:
                if old.name == "body":
                    old.name = "section"
                parent.append(highlight(old, action))
        if new is not None:
            action = "added" if old is None else "new"
            if in_head or new.name in {"head", "meta", "base", "link", "style", "title"}:
                self.note_node(new, action)
            parent.append(highlight(new, action))

    def merge(self, old, new, in_head=False, text_enabled=True):
        in_head = in_head or new.name == "head"
        text_enabled = text_enabled and new.name not in OPAQUE_TEXT
        left, before = split_content(old)
        right, after = split_content(new)
        if not left and not right and (not text_enabled or before == after):
            return
        has_media = any(child.name in MEDIA for children in (left, right) for child in children)
        pairs = list(aligned_children(left, right))
        old_slots = [0] * len(before)
        aligned_after = [after[0]]
        for slot, (i, j, _) in enumerate(pairs, 1):
            if i is not None:
                old_slots[i + 1] = slot
            aligned_after.append(after[j + 1] if j is not None else "")
        if text_enabled and not has_media and before != after:
            slots = word_changes(before, aligned_after, old_slots)
        else:
            slots = [[(0, value)] for value in aligned_after]
        if new.name in PLAIN_TEXT:
            if any(op for chunks in slots for op, _ in chunks):
                entry = self.soup.new_tag("p")
                entry.append(f"{new.name}: ")
                self.fragments(entry, slots[0])
                self.notes.append(entry)
            return
        new.clear()
        self.fragments(new, slots[0])
        for idx, (i, j, moved) in enumerate(pairs, 1):
            prior = left[i] if i is not None else None
            current = right[j] if j is not None else None
            if prior is not None and current is not None and i != j and identity(prior) == identity(current):
                current["data-pw-from"], current["data-pw-to"] = str(i + 1), str(j + 1)
            self.pair(new, prior, current, in_head, text_enabled, moved)
            self.fragments(new, slots[idx])

    def render(self, old, base_url, ignored):
        root = self.soup.html
        if identity(old.html) != identity(root):
            self.changed = True
            prior = old.body.extract()
            prior.name = "section"
            root.body.insert(0, highlight(prior, "old"))
            self.note_node(old.head, "old")
            highlight(root, "new")
        else:
            self.merge(old.html, root)
        # A replaced body must live inside the one valid body of the report.
        for section in root.find_all("section", recursive=False):
            root.body.insert(0, section.extract())
        head = root.head
        for base in head.find_all("base"):
            base.decompose()
        head.insert(0, self.soup.new_tag("base", href=base_url))
        interactive = not comment_js()
        policy = INTERACTIVE_CSP if interactive else STATIC_CSP
        meta = self.soup.new_tag("meta", attrs={"http-equiv": "Content-Security-Policy", "content": policy})
        head.insert(0, meta)
        head.insert(0, self.soup.new_tag("meta", charset="utf-8"))
        for parent, sibling, following, node in ignored:
            if sibling is not None and sibling.parent is parent:
                following = sibling
            if following is not None and following.parent is parent:
                following.insert_before(node)
            else:
                parent.append(node)
        if self.notes.contents:
            title = self.soup.new_tag("h2")
            title.string = "Изменения служебных элементов и текстовых полей"
            self.notes.insert(0, title)
            root.body.append(self.notes)
        prefix = INTERACTIVE_PREFIX if interactive else "<!doctype html>\n"
        return prefix + str(root)


@dataclass(frozen=True)
class Comparison:
    html: str
    changed: bool


def detach_ignored(soup, *, previous=False):
    # Removed blocks are included in the report, but must never run old handlers.
    if previous:
        for tag in soup.find_all(True):
            for name in list(tag.attrs):
                if name.lower().startswith("on"):
                    del tag[name]
    # Work backwards so adjacent scripts share a stable anchor after extraction.
    nodes = [node for node in soup.descendants
             if isinstance(node, Comment) or node.name == "script"]
    ignored = []
    for node in reversed(nodes):
        if not previous:
            ignored.append((node.parent, node.next_sibling, node.find_next_sibling(True), node))
        node.extract()
    return reversed(ignored)


def compare_result(old: Snapshot, new: Snapshot):
    previous = BeautifulSoup(old.html, "html5lib")
    current = BeautifulSoup(new.html, "html5lib")
    detach_ignored(previous, previous=True)
    ignored = detach_ignored(current)
    report = Report(current)
    html = report.render(previous, new.base_url, ignored)
    return Comparison(html, report.changed)


def compare(old: Snapshot, new: Snapshot):
    return compare_result(old, new).html
