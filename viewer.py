"""Server-rendered page list, check history and version preview."""

from datetime import timezone
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse

from fetch import comment_js
from storage import Page, PageCheck, Revision, STATUS_FIELDS, database, page_status

router = APIRouter()
PAGE_SIZE = 30


def timestamp(value):
    if value is None:
        return "—"
    utc = value.astimezone(timezone.utc)
    return f'<time datetime="{utc.isoformat()}">{utc:%d.%m.%Y · %H:%M:%S}</time>'


def badge(changed, error=None):
    if error is not None:
        kind, text = "error", "Ошибка проверки"
    elif changed is None:
        kind, text = "pending", "Ожидает проверки"
    elif changed:
        kind, text = "changed", "Изменилась"
    else:
        kind, text = "same", "Без изменений"
    return f'<span class="badge {kind}" data-status="{kind}">{text}</span>'


def screen(title, content):
    return HTMLResponse(f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · Pagewatch</title><link rel="stylesheet" href="/viewer.css"></head>
<body><header><nav aria-label="Основная навигация"><a class="brand" href="/">Pagewatch</a>
<a href="/">Страницы</a><a href="/docs">API</a></nav></header><main>{content}</main></body></html>""")


@router.get("/viewer.css", include_in_schema=False)
def stylesheet():
    return FileResponse(Path(__file__).with_name("viewer.css"), media_type="text/css")


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def index(before: int | None = Query(None, ge=1)):
    with database.connection_context():
        query = Page.select(*STATUS_FIELDS).order_by(Page.id.desc())
        if before is not None:
            query = query.where(Page.id < before)
        pages = list(query.limit(PAGE_SIZE + 1).dicts())
    rows = []
    for page in pages[:PAGE_SIZE]:
        url = page["url"]
        rows.append(f"""<tr><td><a class="url" href="/viewer/{page['id']}">
<strong>{escape(urlsplit(url).netloc)}</strong><small>{escape(url)}</small></a></td>
<td>{badge(page['changed'], page['last_error'])}</td><td>{timestamp(page['last_attempt_at'])}</td></tr>""")
    table = (f'<div class="scroll"><table><thead><tr><th>Страница</th><th>Последняя проверка</th>'
             f'<th>Время, UTC</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>')
    if not rows:
        table = ('<p class="empty">Список пуст. Добавить URL можно через '
                 '<a href="/docs">POST /pages</a>.</p>')
    more = f'<a class="action" href="/?before={pages[PAGE_SIZE-1]["id"]}">Следующие страницы →</a>' if len(pages) > PAGE_SIZE else ""
    return screen("Страницы", f'<h1>Отслеживаемые страницы</h1>{table}{more}')


@router.get("/viewer/{page_id}", response_class=HTMLResponse, include_in_schema=False)
def history(page_id: int, version: int | None = Query(None, ge=1), before: int | None = Query(None, ge=1)):
    with database.connection_context():
        page = page_status(Page.id == page_id)
        if page is None:
            raise HTTPException(404, "Страница не зарегистрирована")
        versions = Revision.select(Revision.id, Revision.captured_at).where(Revision.page == page_id)
        if version is not None:
            versions = versions.where(Revision.id == version)
        selected = versions.order_by(Revision.id.desc()).first()
        if version is not None and selected is None:
            raise HTTPException(404, "Версия не найдена")
        checks = PageCheck.select().where(PageCheck.page == page_id).order_by(PageCheck.id.desc())
        if before is not None:
            checks = checks.where(PageCheck.id < before)
        entries = list(checks.limit(PAGE_SIZE + 1))

    url = page["url"]
    path = f"/viewer/{page_id}"
    rows = []
    for check in entries[:PAGE_SIZE]:
        label = timestamp(check.checked_at)
        active = ""
        if check.revision_id is not None:
            href = f"{path}?version={check.revision_id}" + (f"&amp;before={before}" if before else "")
            if selected and selected.id == check.revision_id:
                active = ' aria-current="true"'
            label = f'<a href="{href}"{active}>{label} ↗</a>'
        detail = f'<small>{escape(check.error)}</small>' if check.error else ""
        rows.append(f'<li>{label}{badge(check.changed, check.error)}{detail}</li>')
    journal = '<ol class="checks">' + "".join(rows) + '</ol>' if rows else '<p>Проверок пока нет.</p>'
    if len(entries) > PAGE_SIZE:
        keep = f"&amp;version={selected.id}" if selected else ""
        journal += f'<a class="action" href="{path}?before={entries[PAGE_SIZE-1].id}{keep}">Более ранние проверки →</a>'
    if selected:
        report_url = f"/pages/{page_id}/versions/{selected.id}/report"
        sandbox = "" if comment_js() else "allow-scripts"
        preview = f"""<div class="report-head"><div><h2>Версия №{selected.id}</h2>
<small>{timestamp(selected.captured_at)} UTC</small></div>
<a class="action" href="{report_url}" target="_blank" rel="noopener">Открыть отдельно ↗</a></div>
<iframe src="{report_url}" sandbox="{sandbox}" referrerpolicy="no-referrer" title="Отчёт версии {selected.id}"></iframe>"""
    else:
        preview = '<h2>Отчёт</h2><p class="empty">Первая версия отчёта появится при обнаружении изменений.</p>'
    return screen(urlsplit(url).netloc, f"""<a class="back" href="/">← Все страницы</a>
<h1>{escape(urlsplit(url).netloc)}</h1><p class="address">{escape(url)}</p>
<div class="summary">{badge(page['changed'], page['last_error'])}
<span>Последняя проверка · {timestamp(page['last_attempt_at'])} UTC</span></div>
<div class="workspace"><section class="panel"><h2>История проверок</h2><small>Время в UTC</small>
{journal}</section><section class="panel preview">{preview}</section></div>""")
