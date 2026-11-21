"""Lead image URL per upstream source version (handoff ``-v2``).

Revision ID: rag_0006_lead_images
Revises: rag_0005_review_remediation
Create Date: 2026-11-15

Adds ``rag_source_version_images``: at most one immutable row per upstream
``article_version_id``, holding the publisher's lead image URL (HTTPS only; the
image itself is never stored). The image belongs to the upstream version, never
to the article: a new revision shows only the image of its own upstream
version, so an old image is never attached to new text.

A separate table instead of a column because ``rag_source_versions`` rows are
immutable: a v1 import of a version records no image (v1 cannot declare one),
and a later v2 import of the same version adds the image row without updating
the provenance row. Rows are immutable like the provenance they extend.

Additive only. ``downgrade`` drops the table only while it is empty.
"""

from collections.abc import Sequence

from alembic import op

from backend.rag.infra.postgres.engine import execute, scalar

revision: str = "rag_0006_lead_images"
down_revision: str | Sequence[str] | None = "rag_0005_review_remediation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_DDL: tuple[str, ...] = (
    """CREATE TABLE rag_source_version_images (
    article_version_id uuid PRIMARY KEY
        REFERENCES rag_source_versions (article_version_id),
    lead_image_url text NOT NULL,
    export_id text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT rag_source_version_images_url_ck CHECK (
        lead_image_url ~ '^https://[^[:space:]]+$'
        AND char_length(lead_image_url) <= 2048),
    CONSTRAINT rag_source_version_images_export_ck CHECK (export_id <> '')
)""",
    """CREATE TRIGGER rag_source_version_image_immutable BEFORE UPDATE OR DELETE
ON rag_source_version_images FOR EACH ROW
EXECUTE FUNCTION rag_immutable_revision()""",
)


def upgrade() -> None:
    """Create the lead image table and its immutability trigger."""
    connection = op.get_bind()
    for statement in UPGRADE_DDL:
        _ = execute(connection, statement)


def downgrade() -> None:
    """Drop the table only when no image URL would be lost."""
    connection = op.get_bind()
    if scalar(
        execute(connection, "SELECT EXISTS (SELECT FROM rag_source_version_images)")
    ):
        msg = "rag_source_version_images holds data; restore from backup instead"
        raise RuntimeError(msg)
    _ = execute(connection, "DROP TABLE rag_source_version_images")
