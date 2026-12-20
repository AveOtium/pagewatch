"""Persistent snapshots and the index used to find the next pages to check."""

import os
from datetime import datetime, timezone

from peewee import AutoField, BooleanField, ForeignKeyField, Model, TextField
from playhouse.db_url import connect
from playhouse.postgres_ext import DateTimeTZField


def utcnow():
    return datetime.now(timezone.utc)


database = connect(os.getenv("DATABASE_URL", "postgresql://localhost/pagewatch"),
                   connect_timeout=5, options="-c timezone=UTC")


class Page(Model):
    id = AutoField()
    url = TextField(unique=True)
    base_url = TextField()
    dom = TextField()
    source_html = TextField(null=True)
    report = TextField(null=True)
    created_at = DateTimeTZField()
    last_written_at = DateTimeTZField()
    next_check_at = DateTimeTZField(index=True)
    last_attempt_at = DateTimeTZField(null=True)
    last_error = TextField(null=True)

    class Meta:
        database = database
        table_name = "pagewatch_page"


class Revision(Model):
    page = ForeignKeyField(Page, backref="revisions", on_delete="CASCADE")
    previous_at = DateTimeTZField(null=True)
    captured_at = DateTimeTZField()
    before_source = TextField(null=True)
    after_source = TextField(null=True)
    report = TextField()

    class Meta:
        database = database
        table_name = "pagewatch_revision"
        indexes = ((("page", "id"), False),)


class PageCheck(Model):
    page = ForeignKeyField(Page, backref="checks", on_delete="CASCADE")
    checked_at = DateTimeTZField()
    changed = BooleanField(null=True)
    error = TextField(null=True)
    revision = ForeignKeyField(Revision, null=True, unique=True, on_delete="CASCADE")

    class Meta:
        database = database
        table_name = "pagewatch_check"
        indexes = ((("page", "id"), False),)


def initialize():
    with database.connection_context(), database.atomic():
        database.execute_sql("SELECT pg_advisory_xact_lock(%s)", (64135210,))
        new_journal, = database.execute_sql("SELECT to_regclass('pagewatch_check') IS NULL").fetchone()
        database.create_tables([Page, Revision, PageCheck])
        present, = database.execute_sql(
            "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'pagewatch_page'::regclass "
            "AND attname = 'source_html' AND NOT attisdropped)").fetchone()
        if not present:
            database.execute_sql("ALTER TABLE pagewatch_page ADD COLUMN source_html TEXT")
            # Archive the one marked report available from the legacy schema.
            from bs4 import BeautifulSoup
            pages = Page.select(Page.id, Page.report, Page.last_written_at).where(Page.report.is_null(False))
            for page in pages.iterator():
                doc = BeautifulSoup(page.report, "html.parser")
                if doc.find(attrs={"data-pw-change": True}) or doc.find(attrs={"data-pw-word": True}):
                    Revision.create(page=page.id, captured_at=page.last_written_at, report=page.report)
        if new_journal or not present:
            # Only archived changes and the last known outcomes can be recovered.
            database.execute_sql("""
                INSERT INTO pagewatch_check (page_id, checked_at, changed, revision_id)
                SELECT page_id, captured_at, TRUE, id FROM pagewatch_revision
                ORDER BY captured_at, id ON CONFLICT (revision_id) DO NOTHING
            """)
        if new_journal:
            database.execute_sql("""
                INSERT INTO pagewatch_check (page_id, checked_at, changed)
                SELECT p.id, p.last_written_at, FALSE FROM pagewatch_page p
                WHERE p.last_attempt_at IS NOT NULL AND p.last_written_at > p.created_at
                  AND NOT EXISTS (SELECT 1 FROM pagewatch_revision r
                                  WHERE r.page_id = p.id AND r.captured_at = p.last_written_at)
            """)
            database.execute_sql("""
                INSERT INTO pagewatch_check (page_id, checked_at, changed, error)
                SELECT id, last_attempt_at, NULL, last_error FROM pagewatch_page
                WHERE last_attempt_at IS NOT NULL AND last_error IS NOT NULL
            """)


latest_changed = (PageCheck.select(PageCheck.changed).where(PageCheck.page == Page.id)
                  .order_by(PageCheck.id.desc()).limit(1).alias("changed"))
STATUS_FIELDS = (Page.id, Page.url, Page.created_at, Page.last_written_at, Page.last_attempt_at,
                 Page.next_check_at, Page.last_error, latest_changed)


def page_status(condition):
    return Page.select(*STATUS_FIELDS).where(condition).dicts().first()
