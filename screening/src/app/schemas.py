from datetime import datetime

from pydantic import BaseModel


class BlobInfo(BaseModel):
    name: str
    size: int | None
    content_type: str | None
    last_modified: datetime | None


class BlobPage(BaseModel):
    items: list[BlobInfo]
    next_token: str | None


class Column(BaseModel):
    name: str
    type: str


class TableInfo(BaseModel):
    schema_name: str
    table: str
    columns: list[Column]


class TablePage(BaseModel):
    items: list[TableInfo]
    total: int
    limit: int
    offset: int


class Health(BaseModel):
    sql: str
    blob: str
