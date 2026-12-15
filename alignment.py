"""Align siblings by local unique IDs, followed by ordered structural matches."""

from bisect import bisect_left
from collections import Counter
from difflib import SequenceMatcher
from itertools import zip_longest


def identity(node):
    classes = node.get("class", [])
    if isinstance(classes, str):
        classes = classes.split()
    key = (node.namespace, node.name, node.get("id"), frozenset(classes))
    if node.name == "link":
        return key + (frozenset(node.get("rel", [])), node.get("href"))
    if node.name in {"img", "source"}:
        return key + (node.get("src"), node.get("srcset"))
    if node.name == "meta":
        return key + tuple(node.get(k) for k in ("name", "property", "http-equiv", "itemprop", "charset"))
    return key


def unique_ids(nodes):
    ids = [node.get("id") for node in nodes]
    counts = Counter(ids)
    return {key: i for i, key in enumerate(ids) if key and counts[key] == 1}


def ordered_anchors(pairs):
    """Longest increasing subsequence of old indices, in new document order."""
    ends, indices, parent = [], [], []
    for k, (old, _) in enumerate(pairs):
        rank = bisect_left(ends, old)
        parent.append(indices[rank - 1] if rank else -1)
        if rank == len(ends):
            ends.append(old)
            indices.append(k)
        else:
            ends[rank], indices[rank] = old, k
    result = []
    k = indices[-1] if indices else -1
    while k >= 0:
        result.append(pairs[k])
        k = parent[k]
    return result[::-1]


def align_gap(left, right, old, new, old_keys, new_keys):
    # Text breaks ties between repeated structures, such as adjacent list items.
    counts_old = Counter(old_keys[i] for i in left)
    counts_new = Counter(new_keys[j] for j in right)
    duplicates = {k for counts in (counts_old, counts_new) for k, n in counts.items() if n > 1}

    def key(i, nodes, keys):
        k = keys[i]
        return k, nodes[i].get_text(" ", strip=True) if k in duplicates else None

    exact = SequenceMatcher(None, [key(i, old, old_keys) for i in left],
                            [key(j, new, new_keys) for j in right], autojunk=False)
    for op, a, b, c, d in exact.get_opcodes():
        before, after = left[a:b], right[c:d]
        if op != "replace":
            yield from zip_longest(before, after)
            continue
        structural = SequenceMatcher(None, [old_keys[i] for i in before],
                                     [new_keys[j] for j in after], autojunk=False)
        for _, i, k, j, m in structural.get_opcodes():
            yield from zip_longest(before[i:k], after[j:m])


def aligned_children(old, new):
    """Yield (old index, new index, explicitly reordered) in report order."""
    old_ids, new_ids = unique_ids(old), unique_ids(new)
    pairs = [(old_ids[key], j) for key, j in new_ids.items() if key in old_ids]
    anchors = ordered_anchors(pairs)
    reserved_old = {i for i, _ in pairs}
    by_new = {j: i for i, j in pairs}
    old_keys, new_keys = list(map(identity, old)), list(map(identity, new))
    start_old = start_new = 0
    for end_old, end_new in [*anchors, (len(old), len(new))]:
        left = [i for i in range(start_old, end_old) if i not in reserved_old]
        right = [j for j in range(start_new, end_new) if j not in by_new]
        cursor = start_new
        for i, j in align_gap(left, right, old, new, old_keys, new_keys):
            if j is not None:
                while cursor < j:
                    yield by_new[cursor], cursor, True
                    cursor += 1
                cursor = j + 1
            yield i, j, False
        while cursor < end_new:
            yield by_new[cursor], cursor, True
            cursor += 1
        if end_new < len(new):
            yield end_old, end_new, False
        start_old, start_new = end_old + 1, end_new + 1
