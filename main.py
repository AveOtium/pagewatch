"""FastAPI entry point: python -m uvicorn main:app."""

from contextlib import asynccontextmanager
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, HttpUrl

from comparison import INTERACTIVE_CSP, INTERACTIVE_PREFIX, STATIC_CSP, compare
from fetch import Snapshot, comment_js
from monitor import Monitor
from storage import Page, Revision, database, page_status
from viewer import router as viewer_router


class Registration(BaseModel):
    url: HttpUrl


def create_app(monitor=None):
    monitor = monitor or Monitor()

    @asynccontextmanager
    async def lifespan(_app):
        monitor.start()
        try:
            yield
        finally:
            monitor.stop()

    api = FastAPI(title="Pagewatch", lifespan=lifespan)
    api.include_router(viewer_router)

    @api.post("/scans/all", status_code=202, summary="Запустить проверку всех страниц")
    def scan_all():
        """Проверка идёт в фоне. newly_scheduled учитывает только перенесённые проверки."""
        with database.connection_context():
            now = monitor.clock()
            count = (Page.update(next_check_at=now)
                     .where(Page.next_check_at > now).execute())
        return {"newly_scheduled": count}

    @api.post("/pages", status_code=201)
    def register(body: Registration):
        if body.url.username or body.url.password:
            raise HTTPException(422, "Используйте URL без логина и пароля")
        try:
            return monitor.register(str(body.url))
        except (httpx.HTTPError, ValueError) as error:
            raise HTTPException(502, f"Не удалось получить HTML: {error}") from error

    @api.get("/pages/{page_id}")
    def details(page_id: int):
        with database.connection_context():
            result = page_status(Page.id == page_id)
        if result is None:
            raise HTTPException(404, "Страница не зарегистрирована")
        return result

    def html_response(content):
        # Older reports have no interactive policy. Never upgrade them on read.
        interactive = not comment_js() and content.startswith(INTERACTIVE_PREFIX)
        policy = "sandbox allow-scripts; " + INTERACTIVE_CSP if interactive else "sandbox; " + STATIC_CSP
        return HTMLResponse(content, headers={"Content-Security-Policy": policy,
                                              "Referrer-Policy": "no-referrer",
                                              "X-Content-Type-Options": "nosniff"})

    def source_response(content):
        if content is None:
            raise HTTPException(404, "Исходник этой загрузки не сохранён")
        return PlainTextResponse(content, headers={"X-Content-Type-Options": "nosniff"})

    @api.get("/pages/{page_id}/source", response_class=PlainTextResponse)
    def latest_source(page_id: int):
        with database.connection_context():
            row = Page.select(Page.source_html).where(Page.id == page_id).first()
            if row is None:
                raise HTTPException(404, "Страница не зарегистрирована")
            return source_response(row.source_html)

    @api.get("/pages/{page_id}/versions")
    def versions(page_id: int, limit: int = Query(50, ge=1, le=200), before: int | None = None):
        with database.connection_context():
            if not Page.select().where(Page.id == page_id).exists():
                raise HTTPException(404, "Страница не зарегистрирована")
            query = Revision.select(Revision.id, Revision.previous_at, Revision.captured_at).where(
                Revision.page == page_id)
            if before is not None:
                query = query.where(Revision.id < before)
            return list(query.order_by(Revision.id.desc()).limit(limit).dicts())

    def revision_field(page_id, version_id, field):
        with database.connection_context():
            row = Revision.select(field).where(Revision.page == page_id, Revision.id == version_id).first()
            if row is None:
                raise HTTPException(404, "Версия не найдена")
            return getattr(row, field.name)

    @api.get("/pages/{page_id}/versions/{version_id}/source", response_class=PlainTextResponse)
    def version_source(page_id: int, version_id: int, side: Literal["before", "after"] = "after"):
        field = Revision.before_source if side == "before" else Revision.after_source
        return source_response(revision_field(page_id, version_id, field))

    @api.get("/pages/{page_id}/versions/{version_id}/report", response_class=HTMLResponse)
    def version_report(page_id: int, version_id: int):
        return html_response(revision_field(page_id, version_id, Revision.report))

    @api.get("/pages/{page_id}/report", response_class=HTMLResponse)
    def report(page_id: int):
        with database.connection_context():
            latest = (Revision.select(Revision.report).where(Revision.page == page_id)
                      .order_by(Revision.id.desc()).first())
            if latest is not None:
                return html_response(latest.report)
            page = Page.get_or_none(Page.id == page_id)
        if page is None:
            raise HTTPException(404, "Страница не зарегистрирована")
        if page.report is not None:
            return html_response(page.report)
        if page.last_written_at == page.created_at:
            raise HTTPException(409, "Первое сравнение ещё не выполнено")
        snapshot = Snapshot(page.dom, page.base_url)
        return html_response(compare(snapshot, snapshot))

    return api


app = create_app()
