from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest

from bson import ObjectId
from flask import Flask, jsonify, request
from pymongo import MongoClient


ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT_DIR / ".env"
OPENAI_EMBEDDING_URL = "https://api.openai.com/v1/embeddings"


def load_env_file() -> None:
    if not ENV_PATH.exists():
        return

    for raw_line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if (
            (value.startswith('"') and value.endswith('"'))
            or (value.startswith("'") and value.endswith("'"))
        ):
            value = value[1:-1]

        os.environ.setdefault(key, value)


load_env_file()

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False

MONGODB_URI = os.getenv("MONGODB_URI", "mongodb://127.0.0.1:27017")
MONGODB_DB = os.getenv("MONGODB_DB", "pitchroom")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_EMBEDDING_MODEL = os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
MONGODB_VECTOR_INDEX = os.getenv("MONGODB_VECTOR_INDEX", "scripts_embedding_idx")

mongo_client: MongoClient | None = None


def get_db():
    global mongo_client
    if mongo_client is None:
        mongo_client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=15000)
    return mongo_client[MONGODB_DB]


def normalize_value(value: Any) -> Any:
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list):
        return [normalize_value(item) for item in value]
    if isinstance(value, dict):
        normalized = {key: normalize_value(item) for key, item in value.items()}
        if "_id" in normalized:
            normalized["id"] = normalized["_id"]
        return normalized
    return value


def parse_positive_int(raw_value: str | None, default: int, *, minimum: int = 1, maximum: int = 50) -> int:
    try:
        value = int(raw_value or default)
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def embed_text(input_text: str) -> list[float]:
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY is required for embedding generation")

    normalized_input = input_text.strip()
    if not normalized_input:
        raise RuntimeError("Cannot generate embedding for empty text")

    db = get_db()
    text_hash = hashlib.sha256(f"{OPENAI_EMBEDDING_MODEL}:{normalized_input}".encode("utf-8")).hexdigest()
    cache_collection = db["embedding_cache"]
    existing = cache_collection.find_one({"hash": text_hash, "model": OPENAI_EMBEDDING_MODEL})
    if existing and isinstance(existing.get("embedding"), list) and existing["embedding"]:
        return [float(item) for item in existing["embedding"]]

    payload = json.dumps({
        "model": OPENAI_EMBEDDING_MODEL,
        "input": normalized_input,
    }).encode("utf-8")
    req = urlrequest.Request(
        OPENAI_EMBEDDING_URL,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {OPENAI_API_KEY}",
        },
    )

    try:
        with urlrequest.urlopen(req, timeout=30) as response:
            body = response.read().decode("utf-8")
    except urlerror.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Embedding request failed ({exc.code}): {detail}") from exc
    except urlerror.URLError as exc:
        raise RuntimeError(f"Embedding request failed: {exc.reason}") from exc

    parsed = json.loads(body)
    embedding = parsed.get("data", [{}])[0].get("embedding")
    if not isinstance(embedding, list) or not embedding:
        raise RuntimeError("Embedding response did not include a valid vector")

    cache_collection.update_one(
        {"hash": text_hash, "model": OPENAI_EMBEDDING_MODEL},
        {
            "$set": {
                "hash": text_hash,
                "model": OPENAI_EMBEDDING_MODEL,
                "embedding": embedding,
                "textPreview": normalized_input[:200],
                "updatedAt": datetime.utcnow(),
            },
            "$setOnInsert": {
                "createdAt": datetime.utcnow(),
            },
        },
        upsert=True,
    )

    return [float(item) for item in embedding]


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = request.headers.get("Origin", "*")
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    return response


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "service": "pitchroom-flask-vector"})


@app.route("/api/search/vector", methods=["GET", "OPTIONS"])
def search_vector():
    if request.method == "OPTIONS":
        return ("", 204)

    query = str(request.args.get("query", "")).strip()
    if not query:
        return jsonify({"data": None, "error": "query is required"}), 400

    page = parse_positive_int(request.args.get("page"), 1)
    page_size = parse_positive_int(request.args.get("pageSize"), 10)
    candidate_limit = parse_positive_int(request.args.get("candidateLimit"), 80, maximum=200)

    try:
        db = get_db()
        embedding = embed_text(query)
        docs = list(
            db["scripts"].aggregate(
                [
                    {
                        "$vectorSearch": {
                            "index": MONGODB_VECTOR_INDEX,
                            "path": "embedding",
                            "queryVector": embedding,
                            "numCandidates": max(candidate_limit * 2, 120),
                            "limit": candidate_limit,
                        }
                    },
                    {
                        "$match": {
                            "visibility": "public",
                        }
                    },
                    {
                        "$project": {
                            "title": 1,
                            "logline": {"$ifNull": ["$logline", "$description"]},
                            "genre": 1,
                            "tags": 1,
                            "authorId": {"$ifNull": ["$userId", "$authorId"]},
                            "createdAt": {"$ifNull": ["$createdAt", "$created_at"]},
                            "summary": 1,
                            "metrics": 1,
                            "visibility": 1,
                            "vectorScore": {"$meta": "vectorSearchScore"},
                        }
                    },
                ]
            )
        )
    except Exception as exc:
        message = (
            f"Vector search failed. Ensure Atlas vector index '{MONGODB_VECTOR_INDEX}' "
            f"exists on scripts.embedding. {exc}"
        )
        return jsonify({"data": None, "error": message}), 500

    skip = (page - 1) * page_size
    page_items = docs[skip: skip + page_size]

    return jsonify(
        {
            "data": normalize_value(page_items),
            "meta": {
                "total": len(docs),
                "page": page,
                "pageSize": page_size,
            },
            "error": None,
        }
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("FLASK_PORT", "5000")), debug=False)
