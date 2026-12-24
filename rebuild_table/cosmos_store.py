"""Write the synonym table to Cosmos DB (one document per word) and read it back.

gector's adjust service reads these documents at request time
(gector wordtable/cosmos_words.py); if the shape below changes, change both.

Document shape (container partition key: /word, id == word):
  {
    "id": "endure", "word": "endure",
    "WordGrade": 7,
    "EmbeddingModel": "distilbert-base-uncased",
    "WordMean": [768 floats] | null,
    "Senses": [ {...same fields as synonyms.json, but "Vector": [768 floats] | null
                 instead of the global "VectorRow" index...} ]
  }

Env: cosmos_uri, cosmos_key, cosmos_database_name, cosmos_container_name
(hyphenated and UPPER_CASE spellings also work). Callers load their .env first.
"""

import os

import numpy as np

import gector_api
from table_files import sense_entries

_container = None


def _env(name):
    # .env underscore names first, then the old hyphen names and UPPER_CASE.
    return (
        os.getenv(name) or os.getenv(name.replace("_", "-")) or os.getenv(name.upper()) or ""
    ).strip()


def get_container():
    """Connect once and reuse the container client."""
    global _container
    if _container is None:
        from azure.cosmos import CosmosClient

        uri, key = _env("cosmos_uri"), _env("cosmos_key")
        database, container = _env("cosmos_database_name"), _env("cosmos_container_name")
        if not (uri and key and database and container):
            raise RuntimeError(
                "cosmos_uri, cosmos_key, cosmos_database_name and "
                "cosmos_container_name must be set in the environment"
            )
        client = CosmosClient(uri, credential=key)
        _container = client.get_database_client(database).get_container_client(container)
    return _container


def word_to_document(word, word_data, matrix, word_means):
    """Turn one synonyms.json entry into a self-contained Cosmos document."""
    senses = []
    for entry in sense_entries(word_data):
        sense = {k: v for k, v in entry.items() if k != "VectorRow"}
        row = entry.get("VectorRow")
        sense["Vector"] = None if row is None else np.asarray(matrix[int(row)]).tolist()
        senses.append(sense)
    mean = word_means.get(word)
    return {
        "id": word,
        "word": word,
        "WordGrade": word_data.get("WordGrade"),
        "EmbeddingModel": gector_api.embedding_model(),
        "WordMean": None if mean is None else np.asarray(mean, dtype=np.float32).tolist(),
        "Senses": senses,
    }


def upsert_words(table, matrix, word_means, words=None):
    """Upsert the given words (default: all); returns how many were written."""
    container = get_container()
    words = list(table) if words is None else words
    for word in words:
        container.upsert_item(word_to_document(word, table[word], matrix, word_means))
    return len(words)


def fetch_words(words):
    """Point-read the requested words. Returns (found_documents, missing_words)."""
    words = list(dict.fromkeys(w.lower().strip() for w in words if w))
    if not words:
        return [], []
    container = get_container()
    found = container.read_items(items=[(w, w) for w in words])
    found_words = {doc["word"] for doc in found}
    missing = [w for w in words if w not in found_words]
    return list(found), missing
