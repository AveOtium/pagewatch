"""Persistent snapshots and the index used to find the next pages to check."""

import os
from datetime import datetime, timezone

from peewee import AutoField, Model, TextField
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
    report = TextField(null=True)
    created_at = DateTimeTZField()
    last_written_at = DateTimeTZField()
    next_check_at = DateTimeTZField(index=True)
    last_attempt_at = DateTimeTZField(null=True)
    last_error = TextField(null=True)

    class Meta:
        database = database
        table_name = "pagewatch_page"


def initialize():
    with database.connection_context(), database.atomic():
        database.execute_sql("SELECT pg_advisory_xact_lock(%s)", (64135210,))
        database.create_tables([Page])


STATUS_FIELDS = (Page.id, Page.url, Page.created_at, Page.last_written_at, Page.last_attempt_at,
                 Page.next_check_at, Page.last_error)


def page_status(condition):
    return Page.select(*STATUS_FIELDS).where(condition).dicts().first()
