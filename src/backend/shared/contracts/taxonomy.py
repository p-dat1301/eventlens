"""Controlled taxonomy shared by RAG contract boundaries (``topic-taxonomy.v2``).

Nineteen codes in labeling-guide order. ``other`` means "no specific tag fits";
it is never a stand-in for an abstention (an unclassified revision has no tag).
"""

from typing import Final, Literal, get_args

TAXONOMY_VERSION: Final = "topic-taxonomy.v2"

TopicTag = Literal[
    "politics",
    "economy",
    "business",
    "finance",
    "technology",
    "public_safety",
    "law",
    "transportation",
    "health",
    "environment",
    "energy",
    "weather",
    "sports",
    "culture",
    "entertainment",
    "education",
    "travel",
    "real_estate",
    "other",
]

TOPIC_TAGS: Final[tuple[TopicTag, ...]] = get_args(TopicTag)
