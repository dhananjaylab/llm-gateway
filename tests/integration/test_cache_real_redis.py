"""
test_cache_real_redis.py

Phase 9b close-out: the semantic/exact cache layers run against a REAL
Redis 8 server and, where the model is reachable, the REAL FastEmbed model.

Why this file exists: every Phase 9b unit test uses fakeredis. fakeredis
emulates VADD/VSIM/VSETATTR/VCARD/VREM and per-hash-field HEXPIRE, but it is
an emulation -- a real server is the only thing that can confirm the
commands, the WITHSCORES reply shape, and the real HEXPIRE timing behave the
way the unit suite assumes. This is the integration half of that contract.

Unlike test_full_stack_integration.py, these tests do NOT need the whole
docker-compose stack -- only a Redis 8 server reachable at REDIS_URL
(default redis://localhost:6379/0, which `docker compose up -d redis` also
exposes). Every test is SKIPPED, not failed, when no server is reachable or
the server is older than Redis 8, so ci.yml's unit job stays green.

Each test uses a unique scope prefix and cleans up after itself, so it is
safe to point at a shared Redis (it never touches keys it did not create).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import uuid

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from app.caching.embedding import FastEmbedProvider
from app.caching.exact_cache import ExactMatchCache
from app.caching.semantic_cache import SemanticCache
from app.core.schema import ChatMessage, UnifiedChatRequest

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")


def _redis8_available() -> bool:
    """Synchronous capability probe at collection time (mirrors conftest's
    `_reachable`). Asks the server for the two Redis 8 features this phase
    depends on -- VADD and per-field HEXPIRE -- on a throwaway key, rather
    than parsing a version string: a capability check is what the code
    actually needs, and it can't be fooled by a fork's version number."""

    async def _probe() -> bool:
        client = Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=1.0)
        probe_key = f"itest-probe-{uuid.uuid4().hex[:8]}"
        try:
            await client.vset().vadd(f"{probe_key}:v", [1.0, 0.0], "e")
            await client.hset(f"{probe_key}:h", "f", "v")
            await client.hexpire(f"{probe_key}:h", 5, "f")
            return True
        except Exception:
            return False
        finally:
            with contextlib.suppress(Exception):
                await client.delete(f"{probe_key}:v", f"{probe_key}:h")
            await client.aclose()

    return asyncio.run(_probe())


# CI sets REQUIRE_REAL_REDIS=1 so a Redis outage there FAILS these tests
# instead of silently skipping them -- a green run must mean they executed.
requires_redis8 = pytest.mark.skipif(
    not os.environ.get("REQUIRE_REAL_REDIS") and not _redis8_available(),
    reason=(
        f"no server at {REDIS_URL} that supports VADD + HEXPIRE (Redis 8 features). "
        "Run `docker compose up -d redis` (the compose file pins redis:8-alpine) or set REDIS_URL."
    ),
)

pytestmark = requires_redis8


@pytest_asyncio.fixture
async def redis_client():
    client = Redis.from_url(REDIS_URL, decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
def scope() -> str:
    return f"itest-{uuid.uuid4().hex[:12]}"


@pytest_asyncio.fixture
async def cleanup(redis_client, scope):
    yield
    keys = [k async for k in redis_client.scan_iter(match=f"cache:*:{scope}*")]
    if keys:
        await redis_client.delete(*keys)


def _semantic(redis_client, **overrides) -> SemanticCache:
    cfg = {"ttl_seconds": 3600, "similarity_threshold": 0.97, "max_entries_per_scope": 5000}
    cfg.update(overrides)
    return SemanticCache(redis_client, **cfg)


def _payload(answer: str = "42") -> dict:
    return {"answer": answer, "created_at": 1000.0, "max_tokens": 256}


def _req(text: str = "hi") -> UnifiedChatRequest:
    return UnifiedChatRequest(model="openai:gpt-5.4", messages=[ChatMessage(role="user", content=text)])


async def test_server_speaks_vector_sets(redis_client, cleanup, scope):
    # A real VADD/VCARD round trip proves the commands exist on this server.
    await redis_client.vset().vadd(f"cache:sem:{scope}", [1.0, 0.0, 0.0, 0.0], "e1")
    assert await redis_client.vset().vcard(f"cache:sem:{scope}") == 1


async def test_empty_scope_is_a_normal_miss_not_an_error(redis_client, cleanup, scope):
    """The VCARD guard in SemanticCache.get() exists because redis-py's
    WITHSCORES parser raises on an empty reply. Confirm against the real
    server that a never-written scope is a clean miss."""
    assert await _semantic(redis_client).get(scope=scope, vector=[1.0, 0.0, 0.0, 0.0]) is None


async def test_semantic_hit_above_threshold_and_miss_below(redis_client, cleanup, scope):
    cache = _semantic(redis_client)
    await cache.set(scope=scope, vector=[1.0, 0.0, 0.0, 0.0], payload=_payload())

    hit = await cache.get(scope=scope, vector=[1.0, 0.0, 0.0, 0.0])
    assert hit is not None
    got_payload, score = hit
    assert got_payload == _payload()
    # Q8 quantization (Redis's default) makes the score ~1.0, not exactly 1.0.
    assert score == pytest.approx(1.0, abs=1e-2)

    assert await cache.get(scope=scope, vector=[0.0, 1.0, 0.0, 0.0]) is None


async def test_scopes_are_physically_isolated(redis_client, cleanup, scope):
    cache = _semantic(redis_client)
    await cache.set(scope=f"{scope}-a", vector=[1.0, 0.0, 0.0, 0.0], payload=_payload("from-a"))
    assert await cache.get(scope=f"{scope}-b", vector=[1.0, 0.0, 0.0, 0.0]) is None
    await cache.purge_scope(scope=f"{scope}-a")
    assert await cache.get(scope=f"{scope}-a", vector=[1.0, 0.0, 0.0, 0.0]) is None


async def test_real_hexpire_ages_out_an_exact_cache_field_independently(redis_client, cleanup, scope):
    """Per-hash-field TTL: the short-lived field disappears while its
    sibling in the same HASH survives -- the property a whole-key EXPIRE
    cannot give, and the reason this layer uses HEXPIRE."""
    short = ExactMatchCache(redis_client, ttl_seconds=1)
    long = ExactMatchCache(redis_client, ttl_seconds=3600)
    await short.set(scope=scope, request=_req("short-lived"), payload={"answer": "s"})
    await long.set(scope=scope, request=_req("long-lived"), payload={"answer": "l"})

    assert await short.get(scope=scope, request=_req("short-lived")) == {"answer": "s"}
    await asyncio.sleep(2.2)
    assert await short.get(scope=scope, request=_req("short-lived")) is None
    assert await long.get(scope=scope, request=_req("long-lived")) == {"answer": "l"}


async def test_real_meta_expiry_is_a_miss_and_self_heals(redis_client, cleanup, scope):
    """Vector sets have no per-member TTL, so liveness lives in the meta
    HASH. After the meta field HEXPIREs, VSIM still returns the vector --
    the cache must report a miss and VREM the dead element."""
    cache = _semantic(redis_client)
    await cache.set(scope=scope, vector=[1.0, 0.0, 0.0, 0.0], payload=_payload())
    assert await cache.get(scope=scope, vector=[1.0, 0.0, 0.0, 0.0]) is not None

    meta_key = f"cache:sem:{scope}:meta"
    element_ids = await redis_client.hkeys(meta_key)
    assert len(element_ids) == 1
    await redis_client.hexpire(meta_key, 1, element_ids[0])

    await asyncio.sleep(2.2)
    assert await cache.get(scope=scope, vector=[1.0, 0.0, 0.0, 0.0]) is None
    assert await redis_client.vset().vcard(f"cache:sem:{scope}") == 0


async def test_write_time_cap_refuses_rather_than_evicts(redis_client, cleanup, scope):
    cache = _semantic(redis_client, max_entries_per_scope=2)
    vectors = ([1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0])
    for i, vec in enumerate(vectors):
        await cache.set(scope=scope, vector=vec, payload=_payload(str(i)))
    assert await redis_client.vset().vcard(f"cache:sem:{scope}") == 2
    # The first two survive untouched; the third was refused.
    assert await cache.get(scope=scope, vector=vectors[0]) is not None
    assert await cache.get(scope=scope, vector=vectors[2]) is None


def _fastembed_reachable() -> bool:
    try:
        from fastembed import TextEmbedding

        TextEmbedding(model_name="BAAI/bge-small-en-v1.5")
        return True
    except Exception:
        return False


@pytest.mark.skipif(not _fastembed_reachable(), reason="FastEmbed model weights unreachable (Hugging Face)")
async def test_real_model_through_real_redis_end_to_end(redis_client, cleanup, scope):
    """Real 384-dim embeddings stored and searched in real Redis 8: the same
    text is a hit; an unrelated question is a miss at the production
    threshold. (Paraphrase hits are deliberately NOT asserted -- whether a
    paraphrase clears 0.97 is exactly what gen_ai_cache_similarity is for
    tuning on real traffic, not something to hard-code in a test.)"""
    provider = FastEmbedProvider(model_name="BAAI/bge-small-en-v1.5", dimension=384)
    cache = _semantic(redis_client)

    question = "What is a token bucket rate limiter?"
    await cache.set(scope=scope, vector=await provider.embed(question), payload=_payload("answer"))

    hit = await cache.get(scope=scope, vector=await provider.embed(question))
    assert hit is not None
    assert hit[1] >= 0.97

    unrelated = await provider.embed("Give me a recipe for banana bread")
    assert await cache.get(scope=scope, vector=unrelated) is None


async def test_redis_similarity_score_is_the_zero_to_one_cosine_scale_the_cache_audit_assumes(
    redis_client, cleanup, scope
):
    """Phase 11c-2: evals.cache_audit's default `--scale redis` assumes the VSIM score is
    (1 + cosine) / 2, so a threshold it proposes means the same thing in the live cache. Two
    unit vectors with cosine 0.6 must therefore score about 0.8 (not 0.6). If this fails, the
    audit's default scale is wrong: fix `to_scale` in evals/cache_audit.py before trusting a proposal."""
    from evals.cache_audit import cosine, to_scale

    stored, query = [1.0, 0.0, 0.0, 0.0], [0.6, 0.8, 0.0, 0.0]
    cache = _semantic(redis_client, similarity_threshold=0.0)
    await cache.set(scope=scope, vector=stored, payload=_payload())
    hit = await cache.get(scope=scope, vector=query)
    assert hit is not None
    _, score = hit
    assert score == pytest.approx(to_scale(cosine(stored, query), "redis"), abs=2e-2)  # Q8 quantisation


@pytest.mark.skipif(not _fastembed_reachable(), reason="FastEmbed model weights unreachable (Hugging Face)")
async def test_cache_audit_with_the_real_embedder_separates_paraphrases_from_hard_negatives(capsys):
    """Phase 11c-2: runs evals.cache_audit's pipeline on the synthetic seed pairs with the REAL
    embedder. It does not assert a threshold (that is data-dependent); it asserts the embedder
    ranks paraphrases above look-alike negatives on average, and prints the report (`-s`)."""
    from pathlib import Path

    from evals import cache_audit as ca

    pairs = ca.load_pairs(Path(__file__).resolve().parents[2] / "evals" / "data" / "cache_pairs_seed.jsonl")
    sims = await ca.similarities(pairs, ca.make_embedder("fastembed"), scale="redis")
    same = [s for p, s in zip(pairs, sims, strict=True) if p["same"]]
    diff = [s for p, s in zip(pairs, sims, strict=True) if not p["same"]]
    assert sum(same) / len(same) > sum(diff) / len(diff)
    report = ca.analyze(pairs, sims)
    with capsys.disabled():
        print("\n" + ca.render(report, embedder="fastembed", scale="redis"))
