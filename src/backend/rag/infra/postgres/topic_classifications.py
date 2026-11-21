"""``TopicClassificationStore`` over ``rag_topic_classifications`` (rag_0007)."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import LiteralString
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import Engine

from backend.rag.application.use_cases.classify_topics import (
    LabelSyncReceipt,
    RevisionText,
)
from backend.rag.domain.topic_classification import (
    ClassifierIdentity,
    TopicClassification,
)
from backend.rag.infra.postgres.engine import execute, rows, transaction

_PENDING_ROWS = TypeAdapter(list[tuple[UUID, str, str, str]])

PENDING_SQL: LiteralString = """
SELECT cur.article_id, cur.content_hash, d.title, d.normalized_content
FROM rag_article_current cur
JOIN rag_article_documents d
    ON d.article_id = cur.article_id AND d.content_hash = cur.content_hash
WHERE cur.tombstoned_at IS NULL
  AND NOT EXISTS (
      SELECT 1 FROM rag_topic_classifications c
      WHERE c.article_id = cur.article_id AND c.content_hash = cur.content_hash
        AND c.model_version = %(model)s AND c.input_version = %(input)s
        AND c.decision_version = %(decision)s)
ORDER BY cur.article_id
LIMIT %(limit)s
"""

INSERT_SQL: LiteralString = """
INSERT INTO rag_topic_classifications (
    article_id, content_hash, classifier_id, model_version, input_version,
    decision_version, taxonomy_version, status, topics, scores, abstain_reason)
VALUES (%(article)s, %(hash)s, %(classifier)s, %(model)s, %(input)s,
        %(decision)s, %(taxonomy)s, %(status)s, %(topics)s, %(scores)s::jsonb,
        %(reason)s)
ON CONFLICT ON CONSTRAINT rag_topic_classifications_identity DO NOTHING
RETURNING classification_id
"""

# Current revisions' results of one identity (the only source of labels).
_CHOSEN: LiteralString = """
SELECT c.classification_id, c.article_id, c.content_hash, c.topics, c.scores,
       c.model_version
FROM rag_topic_classifications c
JOIN rag_article_current cur
    ON cur.article_id = c.article_id AND cur.content_hash = c.content_hash
WHERE cur.tombstoned_at IS NULL AND c.model_version = %(model)s
  AND c.input_version = %(input)s AND c.decision_version = %(decision)s"""

REMOVE_SQL: LiteralString = (
    "WITH chosen AS ("  # noqa: S608 - constant fragments only
    + _CHOSEN
    + """)
DELETE FROM rag_article_labels l
USING rag_article_current cur
WHERE l.provenance = 'classifier'
  AND l.article_id = cur.article_id AND l.content_hash = cur.content_hash
  AND NOT EXISTS (
      SELECT 1 FROM chosen ch
      WHERE ch.classification_id = l.classification_id
        AND l.topic_code = ANY (ch.topics))
RETURNING l.label_id"""
)

INSERT_LABELS_SQL: LiteralString = (
    "WITH chosen AS ("
    + _CHOSEN
    + """)
INSERT INTO rag_article_labels (
    article_id, content_hash, kind, topic_code, provenance, match_method,
    model_version, confidence, classification_id)
SELECT ch.article_id, ch.content_hash, 'topic', tag, 'classifier',
       'topic_classifier', ch.model_version, (ch.scores ->> tag)::float8,
       ch.classification_id
FROM chosen ch CROSS JOIN LATERAL unnest(ch.topics) AS tag
ON CONFLICT DO NOTHING
RETURNING label_id"""
)


def _identity_params(identity: ClassifierIdentity) -> dict[str, object]:
    return {
        "model": identity.model_version,
        "input": identity.input_version,
        "decision": identity.decision_version,
    }


@dataclass(frozen=True, slots=True)
class PostgresTopicClassifications:
    """Classifications, then classifier labels, in separate transactions."""

    engine: Engine

    def pending(
        self, identity: ClassifierIdentity, limit: int
    ) -> tuple[RevisionText, ...]:
        """Current, untombstoned revisions lacking this identity's result."""
        with transaction(self.engine, read_only=True) as connection:
            found = _PENDING_ROWS.validate_python(
                rows(
                    execute(
                        connection,
                        PENDING_SQL,
                        _identity_params(identity) | {"limit": limit},
                    )
                )
            )
        return tuple(RevisionText(*row) for row in found)

    def record(
        self,
        identity: ClassifierIdentity,
        results: Sequence[tuple[RevisionText, TopicClassification]],
    ) -> int:
        """Insert every result once (``ON CONFLICT DO NOTHING``)."""
        inserted = 0
        with transaction(self.engine) as connection:
            for revision, result in results:
                decision = result.decision
                params = _identity_params(identity) | {
                    "article": revision.article_id,
                    "hash": revision.content_hash,
                    "classifier": identity.classifier_id,
                    "taxonomy": identity.taxonomy_version,
                    "status": decision.status,
                    "topics": list(decision.topics),
                    "scores": json.dumps(
                        {tag: round(value, 6) for tag, value in result.scores.items()},
                        sort_keys=True,
                    ),
                    "reason": decision.abstain_reason,
                }
                inserted += len(rows(execute(connection, INSERT_SQL, params)))
        return inserted

    def sync_labels(self, identity: ClassifierIdentity) -> LabelSyncReceipt:
        """Remove labels not backed by this identity, then add the missing ones."""
        params = _identity_params(identity)
        with transaction(self.engine) as connection:
            removed = len(rows(execute(connection, REMOVE_SQL, params)))
            inserted = len(rows(execute(connection, INSERT_LABELS_SQL, params)))
        return LabelSyncReceipt(removed=removed, inserted=inserted)
