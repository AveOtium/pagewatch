"""Compare all direct words of one element while retaining their DOM slots."""

import re

from diff_match_patch import diff_match_patch


def words(slots):
    tokens = []
    for slot, text in enumerate(slots):
        end = 0
        for match in re.finditer(r"\S+", text):
            tokens.append((slot, text[end:match.start()], match[0]))
            end = match.end()
    return tokens


def word_changes(before, after, old_slots=None):
    """Return ordered (operation, text) fragments for each child boundary."""
    old, new = words(before), words(after)
    alphabet = {}

    def encode(tokens):
        return "".join(chr(alphabet.setdefault(word, len(alphabet))) for _, _, word in tokens)

    engine = diff_match_patch()
    engine.Diff_Timeout = 0  # Disable deadlines and heuristic half-matches.
    edits = engine.diff_main(encode(old), encode(new), checklines=False)
    result = [[] for _ in range(max(len(before), len(after)))]
    i = j = 0
    for op, symbols in edits:
        for _ in symbols:
            if op == engine.DIFF_DELETE:
                slot, gap, word = old[i]
                # Anchor deletions between the surrounding words in the new DOM.
                if old_slots is not None:
                    slot = old_slots[slot]
                lower = new[j - 1][0] if j else 0
                upper = new[j][0] if j < len(new) else len(result) - 1
                result[min(max(slot, lower), upper)].append((-1, gap + word))
            else:
                slot, gap, word = new[j]
                if gap:
                    result[slot].append((0, gap))
                result[slot].append((op, word))
            if op != engine.DIFF_INSERT:
                i += 1
            if op != engine.DIFF_DELETE:
                j += 1
    for index, text in enumerate(after):
        trailing = text[len(text.rstrip()):]
        if trailing:
            result[index].append((0, trailing))
    return result
