"""Run as a module in a fresh interpreter. Never use deployment DB, storage or credentials."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import resource
import secrets
import sys
from time import perf_counter
from unittest.mock import patch

from .corpus import BOOKS, CASES, HOLDOUT, generate


def isolated(root):
    root.mkdir(parents=True, exist_ok=False)
    for name in list(os.environ):
        if name.startswith("SMARTAI_"):
            del os.environ[name]
    users = [dict(username=f"reader{i}", password=secrets.token_hex(12)) for i in range(2)]
    os.environ.update(SMARTAI_RUNTIME_ENVIRONMENT="test", SMARTAI_DATABASE_AUTO_CREATE="true",
        SMARTAI_DATABASE_URL=f"sqlite:///{root}/test.db", SMARTAI_STORAGE_BACKEND="local",
        SMARTAI_STORAGE_ROOT=str(root / "storage"), SMARTAI_JWT_SECRET=secrets.token_hex(32),
        SMARTAI_PROVIDER_ENCRYPTION_KEY=secrets.token_hex(32), SMARTAI_SHARED_POOL_ENABLED="false",
        SMARTAI_SEED_TEST_USERS="true", SMARTAI_TEST_USERS_JSON=json.dumps(dict(users=users)))
    return users


@asynccontextmanager
async def local_engine(*, owner_id, route, registry):
    if route is None:
        yield None
        return
    from backend.knowledge.ingestion import stage_provider_configuration_fingerprint
    from backend.recognition.models import RecognitionCandidateV1
    from backend.recognition.planner import EngineCapabilitiesV1

    class Tesseract:
        capabilities = EngineCapabilitiesV1(route_id=route.route_id,
            fingerprint=stage_provider_configuration_fingerprint(owner_id=owner_id, route=route, registry=registry),
            visual_inputs=["page_image"], region_reads=False, candidate_kind="ocr",
            max_document_pages=1, bounded_output_tokens=False)

        async def recognize(self, request):
            async def read():
                p = await asyncio.create_subprocess_exec("tesseract", "stdin", "stdout", "-l", "eng",
                    stdin=-1, stdout=-1, stderr=-1)
                stdout, _ = await p.communicate(request.payload)
                assert p.returncode == 0
                text = stdout.decode()
                return RecognitionCandidateV1(kind="ocr", status="ok" if text.strip() else "empty",
                    text=text, provider_route_id=route.route_id)
            return await read()
    yield Tesseract()


def ok(response):
    assert response.is_success, (response.url, response.status_code, response.text[:300])
    return response.json()


def normalized(text):
    return " ".join(text.split())


def inspect_book(client, key, data, root):
    from backend.db.knowledge_repository import list_chunks
    from backend.knowledge.ingestion import KnowledgeIngestionWorker
    path = root / "originals" / key
    original = path.read_bytes()
    start = perf_counter()
    item = ok(client.post("/course-materials/", files={"file": (path.name, original)}, data=data))
    base = "/knowledge/documents/" + item["document_id"]
    doc = ok(client.get(base))
    initial = doc["status"]
    worker = KnowledgeIngestionWorker()
    for _ in range(8):
        if doc["ingestion"]["status"] not in {"queued", "processing"}:
            break
        assert asyncio.run(worker.run_once(doc["ingestion"]["id"]))
        doc = ok(client.get(base))
    elapsed = perf_counter() - start
    assert client.get(base + "/download").content == original
    texts = {}
    for chunk in list_chunks([doc["id"]]):
        meta = chunk.chunk_metadata
        page = meta["page_number"]
        text = texts.get(page, "")
        assert meta["start"] <= len(text) and meta["end"] == meta["start"] + len(chunk.content)
        assert text[meta["start"]:] == chunk.content[:len(text)-meta["start"]]
        texts[page] = text + chunk.content[len(text)-meta["start"]:]
    actual = [texts.get(i + 1, "") for i in range(len(BOOKS[key]))]
    if key == "long.txt":
        actual = ["".join(texts[i] for i in sorted(texts))]
    report = dict(sha256=hashlib.sha256(original).hexdigest(), initial=initial, elapsed=elapsed,
        summary=doc["ingestion"], coverage=ok(client.get(base + "/coverage"))["pages"],
        pages=[dict(exact=normalized(expected) == normalized(got), text=got if key != "long.txt" else len(got))
               for i, expected in enumerate(BOOKS[key]) for got in [actual[i] if i < len(actual) else ""]])
    return doc, report, texts, item


def search(client, case, docs, originals, pages):
    from backend.knowledge.index import INDEX_CACHE
    kind, query, scope, expected, context = case
    payload = dict(query=query, document_ids=[docs[b]["id"] for b in scope], limit=5)
    found, cold = [], []
    for _ in range(2):
        start = perf_counter()
        builds = INDEX_CACHE.builds
        answer = ok(client.post("/knowledge/search", json=payload))
        found.append(perf_counter() - start)
        cold.append(INDEX_CACHE.builds != builds)
        assert answer["provider_calls"] == 0
    results = []
    for match in answer["matches"]:
        c = match["citation"]
        book = next(b for b in scope if docs[b]["id"] == c["document_id"])
        base = f"/knowledge/documents/{c['document_id']}/citations/{c['chunk_id']}"
        origin = ok(client.get(base))
        text = pages[book][c["page_number"]][c["start"]:c["end"]]
        page = c["page_number"]
        # One location per identical page in the same original. Long text
        # sections have their own worker numbers, not printed page numbers.
        if c["unit"] == "page" and page <= len(BOOKS[book]):
            page = BOOKS[book].index(BOOKS[book][page - 1]) + 1
        location = f"{book}:{page}"
        results.append(dict(location=location, page=c["page_number"], excerpt=text[:180],
            offsets=[c["start"], c["end"]], warnings=c["warning_codes"],
            correct=location in expected, citation=text == origin["content"] == match["content"]
                and origin["content_version"] == docs[book]["content_version"] == c["content_version"]
                and origin["source_sha256"] == c["source_sha256"] == docs[book]["sha256"],
            original=client.get(base + "/download").content == (originals / book).read_bytes()))
    return dict(kind=kind, query=query, expected=expected, matches=results, times=found, builds=cold,
        context=context in "\n".join(m["content"] for m in answer["matches"]))


def run(root):
    start = perf_counter()
    users = isolated(root)
    from fastapi.testclient import TestClient
    from backend.main import app
    from backend.db.session import create_schema
    from backend.auth.seed import seed_test_users
    from backend.tests.test_library_image_ingestion import Registry
    from backend.services import task_facade
    from backend.knowledge import ingestion
    create_schema()
    seed_test_users()
    generate(root / "originals")
    docs, reports, pages, items = {}, {}, {}, {}
    client = TestClient(app)  # Drive the real worker deterministically, without a competing polling loop.
    auth = [dict(Authorization="Bearer " + ok(client.post("/auth/login", json=user))["token"]) for user in users]
    client.headers.update(auth[0])
    assert not ok(client.get("/course-materials/"))["items"]
    with patch.object(task_facade, "_registry_for_owner", lambda _: Registry(name="local-tesseract")), \
            patch.object(ingestion, "recognition_engine", local_engine):
        for key in BOOKS:
            mode = dict(recognition_route_id="local-tesseract") if key in {
                "camera.jpg", "scan.pdf", "mixed.pdf", "columns.pdf", "raised.pdf"} else dict(native_only="true")
            docs[key], reports[key], pages[key], items[key] = inspect_book(client, key, mode, root)
            (root / "pages.json").write_text(json.dumps(reports, ensure_ascii=False, indent=2))
    assert not ok(client.get("/course-materials/", headers=auth[1]))["items"]
    for key, doc in docs.items():
        assert client.get("/knowledge/documents/" + doc["id"] + "/download", headers=auth[1]).status_code == 404
    for name, cases in [("development", CASES), ("reserve", HOLDOUT)]:
        rows = [search(client, c, docs, root / "originals", pages) for c in cases]
        (root / f"{name}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2))
    client.close()
    usage = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    metrics = dict(elapsed=perf_counter() - start, cpu_s=usage.ru_utime + usage.ru_stime,
                   child_cpu_s=children.ru_utime + children.ru_stime, maxrss=usage.ru_maxrss,
                   child_maxrss=children.ru_maxrss, platform=sys.platform)
    (root / "resources.json").write_text(json.dumps(metrics, indent=2))
    print(metrics)


if __name__ == "__main__":
    run(Path(sys.argv[1]).resolve())
