"""``POST /conversations`` Idempotency-Key on real PostgreSQL (rag_0005).

Policy (docs/news-backend.md, "Creating a conversation"): the key is scoped
to the session owner and bound to the canonical scope + title. Same key and
body → the same conversation (``Idempotent-Replayed: true``); another body →
``409 idempotency_key_reused``; a key whose conversation was deleted →
``404 conversation_not_found`` and nothing is recreated; a new session is a
new owner, so the old key does not reach the old session's conversation.
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import cast
from uuid import UUID, uuid4

import httpx2
import psycopg
import pytest

from backend.rag.api_main import create_app
from backend.rag.application.ports.conversations import CreationKey
from backend.rag.composition import FIXTURES, news_runtime, runtime_from_environment
from backend.rag.domain.conversation import IdempotencyConflictError
from backend.rag.infra.postgres.conversations import PostgresConversations
from backend.rag.infra.postgres.engine import rag_engine
from backend.rag.infra.postgres.store import PostgresRagStore
from backend.rag.infra.retrieval.memory_retrieval import load_fixture_articles
from briefing_support import revise

pytestmark = pytest.mark.anyio
Json = dict[str, object]
ALL: Json = {"type": "all"}


@pytest.fixture
def chat_url(retrieval_url: str) -> str:
    store = PostgresRagStore(rag_engine(retrieval_url))
    for document in load_fixture_articles(FIXTURES):
        store.persist_article(document)
    return retrieval_url


def _client(url: str) -> httpx2.AsyncClient:
    env = {
        "EVENTLENS_API_RAG_DATABASE_URL": url,
        "EVENTLENS_RAG_ANSWER_PROVIDER": "fixture",
        "EVENTLENS_RAG_INTERNAL_SERVICE_TOKEN": "t" * 40,
    }
    runtime = runtime_from_environment(env)
    app = create_app(runtime, news_runtime(env, runtime))
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
    )


async def _session(client: httpx2.AsyncClient) -> dict[str, str]:
    response = await client.post("/api/v1/sessions")
    assert response.status_code == 201, response.text
    token = cast("str", cast("Json", response.json())["session_token"])
    return {"Authorization": f"Bearer {token}"}


async def _create(
    client: httpx2.AsyncClient,
    owner: dict[str, str],
    key: str | None,
    body: Json | None = None,
) -> httpx2.Response:
    headers = owner | ({} if key is None else {"Idempotency-Key": key})
    return await client.post(
        "/api/v1/conversations",
        json=body if body is not None else {"scope": ALL, "title": "Cầu Rồng"},
        headers=headers,
    )


def _id(response: httpx2.Response) -> str:
    assert response.status_code == 201, response.text
    return cast("str", cast("Json", response.json())["conversation_id"])


def _error(response: httpx2.Response) -> tuple[str, object]:
    error = cast("Json", cast("Json", response.json())["error"])
    return cast("str", error["code"]), error.get("reason")


def _count(url: str) -> int:
    with psycopg.connect(url) as connection:
        row = connection.execute("SELECT count(*) FROM rag_conversations").fetchone()
    assert row is not None
    return cast("int", row[0])


async def test_replay_returns_the_same_conversation(chat_url: str) -> None:
    async with _client(chat_url) as client:
        owner = await _session(client)
        first = await _create(client, owner, "create-1")
        again = await _create(client, owner, "create-1")
    assert _id(first) == _id(again)
    assert "Idempotent-Replayed" not in first.headers
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json() == first.json()
    assert _count(chat_url) == 1


async def test_lost_response_then_retry_creates_nothing_new(chat_url: str) -> None:
    async with _client(chat_url) as client:
        owner = await _session(client)
        _ = await _create(client, owner, "lost-1")  # response "lost"
        retried = await _create(client, owner, "lost-1")
        listed = await client.get("/api/v1/conversations", headers=owner)
    items = cast("list[Json]", cast("Json", listed.json())["items"])
    assert [item["conversation_id"] for item in items] == [_id(retried)]
    assert retried.headers["Idempotent-Replayed"] == "true"


async def test_same_key_with_another_body_is_a_typed_conflict(chat_url: str) -> None:
    async with _client(chat_url) as client:
        owner = await _session(client)
        _ = _id(await _create(client, owner, "k-1"))
        other_title = await _create(
            client, owner, "k-1", {"scope": ALL, "title": "Khác"}
        )
        other_scope = await _create(
            client,
            owner,
            "k-1",
            {
                "scope": {"type": "filtered", "filters": {"q": "cầu"}},
                "title": "Cầu Rồng",
            },
        )
    assert other_title.status_code == other_scope.status_code == 409
    assert _error(other_title)[0] == "idempotency_key_reused"
    assert _count(chat_url) == 1


async def test_two_owners_with_one_key_never_share_a_conversation(
    chat_url: str,
) -> None:
    async with _client(chat_url) as client:
        alice, bob = await _session(client), await _session(client)
        a = _id(await _create(client, alice, "shared-key"))
        b = await _create(client, bob, "shared-key")
        seen_by_bob = await client.get(
            f"/api/v1/conversations/{a}/messages", headers=bob
        )
    assert _id(b) != a
    assert "Idempotent-Replayed" not in b.headers
    assert seen_by_bob.status_code == 404
    assert _count(chat_url) == 2


async def test_deleted_conversation_is_not_recreated_by_its_key(chat_url: str) -> None:
    async with _client(chat_url) as client:
        owner = await _session(client)
        created = _id(await _create(client, owner, "del-1"))
        deleted = await client.delete(f"/api/v1/conversations/{created}", headers=owner)
        replay = await _create(client, owner, "del-1")
        fresh = await _create(client, owner, "del-2")
    assert deleted.status_code == 204
    assert replay.status_code == 404
    assert _error(replay) == (
        "conversation_not_found",
        "idempotency_key_conversation_deleted",
    )
    assert _id(fresh) != created
    assert _count(chat_url) == 2


async def test_new_session_does_not_reach_the_old_sessions_key(chat_url: str) -> None:
    async with _client(chat_url) as client:
        old = await _session(client)
        before = _id(await _create(client, old, "session-key"))
        revoked = await client.delete("/api/v1/sessions/current", headers=old)
        expired = await _create(client, old, "session-key")
        new = await _session(client)
        after = await _create(client, new, "session-key")
        listed = await client.get("/api/v1/conversations", headers=new)
    assert revoked.status_code == 204
    assert expired.status_code == 401
    assert _id(after) != before
    items = cast("list[Json]", cast("Json", listed.json())["items"])
    assert [item["conversation_id"] for item in items] == [_id(after)]


async def test_without_a_key_every_post_creates(chat_url: str) -> None:
    async with _client(chat_url) as client:
        owner = await _session(client)
        one, two = (
            await _create(client, owner, None),
            await _create(client, owner, None),
        )
    assert _id(one) != _id(two)


@pytest.mark.parametrize("key", ["", "has space", "x" * 201])
async def test_malformed_keys_are_refused(chat_url: str, key: str) -> None:
    async with _client(chat_url) as client:
        owner = await _session(client)
        response = await _create(client, owner, key)
    assert response.status_code == 400
    assert _count(chat_url) == 0


async def test_replay_does_not_revalidate_an_outdated_pin(chat_url: str) -> None:
    """The first request succeeded; its retry answers the same, even if the
    pinned version stopped being current in between."""
    document = load_fixture_articles(FIXTURES)[0]
    body: Json = {
        "scope": {
            "type": "articles",
            "articles": [
                {
                    "article_id": str(document.article_id),
                    "article_version_id": document.content_hash,
                }
            ],
        }
    }
    async with _client(chat_url) as client:
        owner = await _session(client)
        first = _id(await _create(client, owner, "pin-1", body))
        PostgresRagStore(rag_engine(chat_url)).persist_article(revise(document))
        again = await _create(client, owner, "pin-1", body)
        unkeyed = await _create(client, owner, None, body)
    assert _id(again) == first
    assert unkeyed.status_code == 400  # a new request is validated: scope_stale
    assert _error(unkeyed) == ("invalid_scope", "scope_stale")


def _owner(url: str) -> UUID:
    with psycopg.connect(url) as connection:
        row = connection.execute("SELECT owner_id FROM rag_sessions LIMIT 1").fetchone()
    assert row is not None
    return cast("UUID", row[0])


async def test_concurrent_duplicates_create_exactly_one(chat_url: str) -> None:
    async with _client(chat_url) as client:
        _ = await _session(client)
    owner = _owner(chat_url)
    store = PostgresConversations(rag_engine(chat_url))
    key = CreationKey("race-1", "a" * 64)
    barrier = Barrier(8)

    def create(_: int) -> str:
        _ = barrier.wait()
        result = store.create(owner, uuid4(), "t", {"type": "all"}, "0" * 64, key)
        return f"{result.created}:{result.conversation.conversation_id}"

    with ThreadPoolExecutor(8) as pool:
        outcomes = list(pool.map(create, range(8)))
    created = [o for o in outcomes if o.startswith("True")]
    ids = {o.split(":")[1] for o in outcomes}
    assert len(created) == 1
    assert len(ids) == 1
    assert _count(chat_url) == 1
    with pytest.raises(IdempotencyConflictError):
        _ = store.create(
            owner,
            uuid4(),
            "t",
            {"type": "all"},
            "0" * 64,
            CreationKey("race-1", "b" * 64),
        )


def test_database_binds_a_key_to_its_owners_conversation(chat_url: str) -> None:
    """The composite foreign key refuses a key row pointing at another
    owner's conversation, so no code path can replay across owners."""
    with psycopg.connect(chat_url) as connection:
        conversation = uuid4()
        _ = connection.execute(
            """INSERT INTO rag_conversations (conversation_id, owner_id, title,
                scope, scope_sha256) VALUES (%s, %s, 't', '{"type": "all"}', %s)""",
            (conversation, uuid4(), "0" * 64),
        )
        _ = connection.execute(
            """INSERT INTO rag_conversation_creations (owner_id,
                idempotency_key, request_sha256, conversation_id)
            VALUES (%s, 'k', %s, %s)""",
            (uuid4(), "a" * 64, conversation),
        )
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            connection.commit()  # deferred: checked at commit
