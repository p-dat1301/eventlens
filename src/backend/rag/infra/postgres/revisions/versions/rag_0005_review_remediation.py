"""Review remediation: summary usage/provenance, conversation idempotency.

Revision ID: rag_0005_review_remediation
Revises: rag_0004_news_backend
Create Date: 2026-11-04

Additive only (docs/review-repo-20261104.md R3/R4 and the conversation
idempotency gap); no existing row is rewritten.

* ``rag_article_summaries`` gains ``usage_status``, ``reported_model`` and
  ``model_match``. Rows published before this revision keep ``NULL`` in all
  three: "not recorded" (their ``usage`` was not validated and the provider's
  model string was not captured). They are never backfilled. New rows record
  both: ``usage`` holds numbers only when ``usage_status = 'reported'`` (strict
  non-negative integers), and ``reported_model`` is ``NULL`` exactly when
  ``model_match = 'not_reported'``. ``model_id``/``model_version`` stay the
  requested model and the operator-declared deployment revision.
* ``rag_conversation_creations``: one row per ``(owner_id, Idempotency-Key)``
  of ``POST /conversations``, bound to the canonical request hash and to the
  conversation it created. The composite foreign key on
  ``(conversation_id, owner_id)`` makes a replay unable to return another
  owner's conversation; the primary key serializes concurrent duplicates.
"""

from collections.abc import Sequence

from alembic import op

from backend.rag.infra.postgres.engine import execute

revision: str = "rag_0005_review_remediation"
down_revision: str | Sequence[str] | None = "rag_0004_news_backend"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COUNT = (
    "CASE WHEN jsonb_typeof(usage -> '{key}') = 'number' "
    "THEN (usage ->> '{key}')::numeric >= 0 "
    "AND (usage ->> '{key}')::numeric = trunc((usage ->> '{key}')::numeric) "
    "ELSE false END"
)
_REPORTED_USAGE = (
    "CASE WHEN jsonb_typeof(usage) = 'object' "
    "AND usage - 'input_tokens' - 'output_tokens' = '{}'::jsonb "
    f"THEN ({_COUNT.format(key='input_tokens')}) "
    f"AND ({_COUNT.format(key='output_tokens')}) "
    "ELSE false END"
)

UPGRADE_DDL: tuple[str, ...] = (
    """ALTER TABLE rag_article_summaries
    ADD COLUMN usage_status text,
    ADD COLUMN reported_model text,
    ADD COLUMN model_match text""",
    """ALTER TABLE rag_article_summaries
    ADD CONSTRAINT rag_article_summaries_usage_status_ck CHECK (
        usage_status IS NULL
        OR usage_status IN ('reported', 'missing', 'invalid', 'not_called')),
    ADD CONSTRAINT rag_article_summaries_model_match_ck CHECK (
        model_match IS NULL OR model_match IN ('exact', 'alias', 'not_reported')),
    ADD CONSTRAINT rag_article_summaries_provenance_ck CHECK (
        (usage_status IS NULL) = (model_match IS NULL)),
    ADD CONSTRAINT rag_article_summaries_reported_model_ck CHECK (
        (reported_model IS NULL OR char_length(reported_model) BETWEEN 1 AND 200)
        AND (model_match IS NULL
             OR (model_match = 'not_reported') = (reported_model IS NULL))),
    ADD CONSTRAINT rag_article_summaries_usage_ck CHECK (
        CASE WHEN usage_status IS NULL THEN true
             WHEN usage_status = 'reported' THEN """
    + _REPORTED_USAGE
    + """
             ELSE usage IS NULL END)""",
    """ALTER TABLE rag_conversations
    ADD CONSTRAINT rag_conversations_owner_key UNIQUE (conversation_id, owner_id)""",
    """CREATE TABLE rag_conversation_creations (
    owner_id uuid NOT NULL,
    idempotency_key text NOT NULL CHECK (idempotency_key ~ '^[!-~]{1,200}$'),
    request_sha256 text NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
    conversation_id uuid NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (owner_id, idempotency_key),
    FOREIGN KEY (conversation_id, owner_id)
        REFERENCES rag_conversations (conversation_id, owner_id)
        ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
)""",
)

DOWNGRADE_DDL: tuple[str, ...] = (
    "DROP TABLE rag_conversation_creations",
    "ALTER TABLE rag_conversations DROP CONSTRAINT rag_conversations_owner_key",
    """ALTER TABLE rag_article_summaries
    DROP CONSTRAINT rag_article_summaries_usage_ck,
    DROP CONSTRAINT rag_article_summaries_reported_model_ck,
    DROP CONSTRAINT rag_article_summaries_provenance_ck,
    DROP CONSTRAINT rag_article_summaries_model_match_ck,
    DROP CONSTRAINT rag_article_summaries_usage_status_ck,
    DROP COLUMN model_match,
    DROP COLUMN reported_model,
    DROP COLUMN usage_status""",
)


def upgrade() -> None:
    """Add the remediation columns, constraints and table."""
    connection = op.get_bind()
    for statement in UPGRADE_DDL:
        _ = execute(connection, statement)


def downgrade() -> None:
    """Drop only what this revision added."""
    connection = op.get_bind()
    for statement in DOWNGRADE_DDL:
        _ = execute(connection, statement)
