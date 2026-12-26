"""Вывести ID версий, в которых есть изменения помимо hash CSS и номера CAPTCHA."""

import argparse
import csv
import re
import sys
from collections import Counter
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from storage import database


def resource(tag):
    """Ключ ресурса без одного служебного числа и само число."""
    if tag.name == "link" and tag.get("rel") == ["stylesheet"]:
        url = tag.get("href", "")
        pattern = r'([^?#]+\.css)\?hash=([0-9]+)'
    elif tag.name == "img":
        url = tag.get("src", "")
        pattern = r'([^?#]*/captcha/image)\?_=([0-9]+)'
    else:
        return None
    match = re.fullmatch(pattern, url)
    if not match:
        return None
    key = (tag.name, match[1], tag.get("id"), tuple(sorted(tag.get("class", []))))
    return key, match[2]


def only_technical_changes(report):
    """Пропускаем только полностью распознанные пары замен без других правок."""
    if not report or "data-pw-word=" in report or "data-pw-change=" not in report:
        return False
    doc = BeautifulSoup(report, "html.parser")
    marks = doc.find_all(attrs={"data-pw-change": True})
    if not marks or doc.find(attrs={"data-pw-word": True}):
        return False

    links, notes = Counter(), Counter()
    pending_image = None
    for tag in marks:
        side = tag["data-pw-change"]
        if side not in ("old", "new"):
            return False
        if tag.name == "pre" and tag.parent.name == "aside":
            # Pagewatch дублирует замену link в текстовых пояснениях отчёта.
            label = "До замены: " if side == "old" else "После замены: "
            text = tag.get_text().strip()
            if not text.startswith(label):
                return False
            snippet = BeautifulSoup(text[len(label):], "html.parser")
            if len(snippet.contents) != 1 or snippet.link is None:
                return False
            item = resource(snippet.link)
            if not item:
                return False
            notes[side, item] += 1
            continue

        item = resource(tag)
        if not item:
            return False
        key, value = item
        if tag.name == "link":
            links[side, item] += 1
        elif side == "old":
            if pending_image is not None:
                return False
            pending_image = (tag, key, value)
        else:
            if pending_image is None:
                return False
            old, old_key, old_value = pending_image
            if old.find_next_sibling(True) is not tag or key != old_key or value == old_value:
                return False
            pending_image = None

    if pending_image is not None or notes != links:
        return False
    # В head находятся новые link, а старые сохраняются внутри template.
    old_keys, new_keys = Counter(), Counter()
    for (side, (key, value)), count in links.items():
        if side == "old" and ("new", (key, value)) in links:
            return False
        target = old_keys if side == "old" else new_keys
        target[key] += count
    return old_keys == new_keys


def matching_revisions(domain=None):
    """Серверный курсор читает отчёты порциями в одной транзакции только для чтения."""
    sql = """
        SELECT p.id, r.id, r.report
        FROM pagewatch_revision AS r
        JOIN pagewatch_page AS p ON p.id = r.page_id
    """
    params = ()
    if domain:
        sql += " WHERE lower(split_part(split_part(p.url, '/', 3), ':', 1)) = %s"
        params = (domain.lower(),)
    sql += " ORDER BY r.page_id, r.id"
    with database.connection_context():
        conn = database.connection()
        conn.set_session(readonly=True, autocommit=False)
        with conn, conn.cursor(name="pagewatch_filter") as cursor:
            cursor.itersize = 8
            cursor.execute(sql, params)
            for page_id, revision_id, report in cursor:
                if not only_technical_changes(report):
                    yield page_id, revision_id


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--domain", help="Один домен, например nekrasovka.ru")
    parser.add_argument("--output", help="Файл CSV. По умолчанию результат выводится в консоль")
    args = parser.parse_args()
    domain = None
    if args.domain:
        domain = urlsplit(args.domain if "://" in args.domain else "//" + args.domain).hostname
        if not domain:
            parser.error("Укажите домен или URL")
    stream = open(args.output, "w", encoding="utf-8", newline="") if args.output else sys.stdout
    try:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(["page_id", "revision_id"])
        writer.writerows(matching_revisions(domain))
    finally:
        if args.output:
            stream.close()


if __name__ == "__main__":
    main()
