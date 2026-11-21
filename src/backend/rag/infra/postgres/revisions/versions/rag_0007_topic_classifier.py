"""Topic taxonomy v2 (19 tags) and CPU topic-classifier results.

Revision ID: rag_0007_topic_classifier
Revises: rag_0006_lead_images
Create Date: 2026-11-15

* ``rag_topics`` grows from the 11 ``topic-taxonomy.v1`` codes to the 19
  ``topic-taxonomy.v2`` codes (finance, law, sports, culture, entertainment,
  education, travel, real_estate added); display order follows the labeling
  guide. Existing codes keep their meaning, so no label row changes.
* ``rag_topic_classifications``: one immutable row per revision and classifier
  identity (``model_version`` + ``input_version`` + ``decision_version``):
  the score of every taxonomy tag, the decided tags, and ``abstained`` with a
  reason when no tag passes its threshold. An abstention is never turned into
  ``other``; it leaves the revision unclassified.
* ``rag_article_labels`` accepts ``provenance = 'classifier'`` rows
  (``match_method = 'topic_classifier'``), each pointing at the classification
  it came from. They are written only for classifier versions an operator
  trusts explicitly; untrusted classifications are stored but never shown.

``downgrade`` refuses while classifier rows exist (no silent data loss).
"""

from collections.abc import Sequence

from alembic import op

from backend.rag.infra.postgres.engine import execute, scalar

revision: str = "rag_0007_topic_classifier"
down_revision: str | Sequence[str] | None = "rag_0006_lead_images"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TAXONOMY_VERSION = "topic-taxonomy.v2"
PREVIOUS_TAXONOMY_VERSION = "topic-taxonomy.v1"

# (code, Vietnamese name, English name) in display order (labeling guide).
TOPICS: tuple[tuple[str, str, str], ...] = (
    ("politics", "Chính trị", "Politics"),
    ("economy", "Kinh tế", "Economy"),
    ("business", "Kinh doanh", "Business"),
    ("finance", "Tài chính", "Finance"),
    ("technology", "Công nghệ", "Technology"),
    ("public_safety", "An ninh - trật tự", "Public safety"),
    ("law", "Pháp luật", "Law"),
    ("transportation", "Giao thông", "Transportation"),
    ("health", "Sức khỏe", "Health"),
    ("environment", "Môi trường", "Environment"),
    ("energy", "Năng lượng", "Energy"),
    ("weather", "Thời tiết", "Weather"),
    ("sports", "Thể thao", "Sports"),
    ("culture", "Văn hóa", "Culture"),
    ("entertainment", "Giải trí", "Entertainment"),
    ("education", "Giáo dục", "Education"),
    ("travel", "Du lịch", "Travel"),
    ("real_estate", "Bất động sản", "Real estate"),
    ("other", "Khác", "Other"),
)
# v1 display order, restored by downgrade.
V1_ORDER: tuple[str, ...] = (
    "politics",
    "economy",
    "business",
    "technology",
    "public_safety",
    "transportation",
    "health",
    "environment",
    "energy",
    "weather",
    "other",
)
ADDED: tuple[str, ...] = tuple(code for code, _, _ in TOPICS if code not in V1_ORDER)

UPGRADE_DDL: tuple[str, ...] = (
    """CREATE TABLE rag_topic_classifications (
    classification_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    article_id uuid NOT NULL,
    content_hash text NOT NULL,
    classifier_id text NOT NULL CHECK (classifier_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
    model_version text NOT NULL CHECK (char_length(model_version) BETWEEN 1 AND 200),
    input_version text NOT NULL CHECK (char_length(input_version) BETWEEN 1 AND 200),
    decision_version text NOT NULL
        CHECK (char_length(decision_version) BETWEEN 1 AND 200),
    taxonomy_version text NOT NULL,
    status text NOT NULL CHECK (status IN ('labeled', 'abstained')),
    topics text[] NOT NULL,
    scores jsonb NOT NULL CHECK (jsonb_typeof(scores) = 'object'),
    abstain_reason text CHECK (abstain_reason IN ('below_threshold', 'empty_input')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (article_id, content_hash)
        REFERENCES rag_article_documents (article_id, content_hash),
    CONSTRAINT rag_topic_classifications_identity UNIQUE
        (article_id, content_hash, model_version, input_version, decision_version),
    CONSTRAINT rag_topic_classifications_abstain_ck CHECK (
        (status = 'abstained') = (abstain_reason IS NOT NULL)
        AND (status = 'abstained') = (cardinality(topics) = 0))
)""",
    """CREATE INDEX rag_topic_classifications_model_idx
    ON rag_topic_classifications (model_version, input_version, decision_version)""",
    """CREATE TRIGGER rag_topic_classification_immutable BEFORE UPDATE OR DELETE
ON rag_topic_classifications FOR EACH ROW
EXECUTE FUNCTION rag_immutable_revision()""",
    """ALTER TABLE rag_article_labels
    ADD COLUMN classification_id bigint
        REFERENCES rag_topic_classifications (classification_id),
    DROP CONSTRAINT rag_article_labels_provenance_check,
    DROP CONSTRAINT rag_article_labels_match_method_check,
    ADD CONSTRAINT rag_article_labels_provenance_check CHECK
        (provenance IN ('enrichment', 'manual', 'classifier')),
    ADD CONSTRAINT rag_article_labels_match_method_check CHECK (match_method IN
        ('enrichment_topic', 'gazetteer_alias', 'manual', 'topic_classifier')),
    ADD CONSTRAINT rag_article_labels_classifier_ck CHECK (
        (provenance = 'classifier') = (classification_id IS NOT NULL)
        AND (provenance = 'classifier') = (match_method = 'topic_classifier')
        AND (provenance <> 'classifier' OR kind = 'topic'))""",
)

DOWNGRADE_DDL: tuple[str, ...] = (
    """ALTER TABLE rag_article_labels
    DROP CONSTRAINT rag_article_labels_classifier_ck,
    DROP CONSTRAINT rag_article_labels_match_method_check,
    DROP CONSTRAINT rag_article_labels_provenance_check,
    ADD CONSTRAINT rag_article_labels_provenance_check CHECK
        (provenance IN ('enrichment', 'manual')),
    ADD CONSTRAINT rag_article_labels_match_method_check CHECK
        (match_method IN ('enrichment_topic', 'gazetteer_alias', 'manual')),
    DROP COLUMN classification_id""",
    "DROP TABLE rag_topic_classifications",
)


def upgrade() -> None:
    """Grow the taxonomy, add classifications and classifier label provenance."""
    connection = op.get_bind()
    _ = execute(connection, "UPDATE rag_topics SET sort_order = sort_order + 1000")
    for order, (code, name_vi, name_en) in enumerate(TOPICS, start=1):
        _ = execute(
            connection,
            """INSERT INTO rag_topics VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (topic_code) DO UPDATE SET sort_order = EXCLUDED.sort_order,
                taxonomy_version = EXCLUDED.taxonomy_version""",
            (code, name_vi, name_en, order, TAXONOMY_VERSION),
        )
    for statement in UPGRADE_DDL:
        _ = execute(connection, statement)


def downgrade() -> None:
    """Undo only when no classifier result or v2-only label would be lost."""
    connection = op.get_bind()
    if scalar(
        execute(connection, "SELECT EXISTS (SELECT FROM rag_topic_classifications)")
    ):
        msg = "rag_topic_classifications holds data; restore from backup instead"
        raise RuntimeError(msg)
    for statement in DOWNGRADE_DDL:
        _ = execute(connection, statement)
    _ = execute(
        connection,
        "DELETE FROM rag_topics WHERE topic_code = ANY(%s)",
        (list(ADDED),),
    )
    _ = execute(connection, "UPDATE rag_topics SET sort_order = sort_order + 1000")
    for order, code in enumerate(V1_ORDER, start=1):
        _ = execute(
            connection,
            """UPDATE rag_topics SET sort_order = %s, taxonomy_version = %s
            WHERE topic_code = %s""",
            (order, PREVIOUS_TAXONOMY_VERSION, code),
        )
