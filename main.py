"""FastAPI entry point: python -m uvicorn main:app."""

from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, HttpUrl

from comparison import CSP
from monitor import Monitor
from storage import Page, database, page_status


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

    @api.get("/pages/{page_id}/report", response_class=HTMLResponse)
    def report(page_id: int):
        with database.connection_context():
            page = Page.select(Page.report).where(Page.id == page_id).first()
        if page is None:
            raise HTTPException(404, "Страница не зарегистрирована")
        if page.report is None:
            raise HTTPException(409, "Первое сравнение ещё не выполнено")
        return HTMLResponse(page.report, headers={"Content-Security-Policy": "sandbox; " + CSP,
                                                  "X-Content-Type-Options": "nosniff"})

    return api


app = create_app()
