"""Offline synonym table builder: build words, then write them to Cosmos.

Run from this folder (build_synonyms.py and merge_senses.py use relative paths):
  python rebuild.py words endure terminate   # build these words, upsert, read back
  python rebuild.py words endure --no-llm    # skip RunPod/Ollama sentence generation
  python rebuild.py upload                   # push every local word to Cosmos
  python rebuild.py verify                   # compare every local word with Cosmos

Credentials come only from the environment (the repo's .env):
  gector-endpoint (+ ADJUST_API_KEY) for embedding, centering and word grades
  cosmos_uri, cosmos_key, cosmos_database_name, cosmos_container_name
  runpods_llm_endpoint, runpods_llm_api_key (or runpod-api-key) for RunPod Qwen
current_env=development uses local Ollama instead, one request at a time.
"""

import argparse
import os
import sys
import time

from dotenv import load_dotenv

HERE = os.path.dirname(os.path.abspath(__file__))
# Load .env before importing the builder: runpod_llm reads its keys at import time.
load_dotenv(os.path.join(os.path.dirname(HERE), ".env"))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import numpy as np  # noqa: E402

import ensure_synonyms  # noqa: E402
import cosmos_store  # noqa: E402
import gector_api  # noqa: E402
from table_files import load_vector_store, sense_entries  # noqa: E402


def _load_local():
    return load_vector_store(
        ensure_synonyms.SYNONYMS_FILE, ensure_synonyms.VECTORS_FILE, ensure_synonyms.MEANS_FILE
    )


def _describe(doc):
    """One line per Cosmos doc: senses, how many carry a full vector, and the word mean."""
    senses = doc.get("Senses") or []
    vectors = [s["Vector"] for s in senses if s.get("Vector") is not None]
    full = all(len(v) == gector_api.vector_dim() for v in vectors)
    mean = doc.get("WordMean")
    return (
        f"{doc['word']}: grade {doc.get('WordGrade')}, {len(senses)} sense(s), "
        f"{len(vectors)} with {gector_api.vector_dim()}-d vectors (all full length: {full}), "
        f"word mean: {'yes' if mean and len(mean) == gector_api.vector_dim() else 'no'}, "
        f"model: {doc.get('EmbeddingModel')}"
    )


def build_words(words, use_llm=True):
    """Build words into the local table, upsert them to Cosmos, then read them back."""
    words = [w.lower().strip() for w in words if w.strip()]
    table, _matrix, _means = _load_local()
    already = [w for w in words if w in table]
    if already:
        print(f"already in the local table (re-uploading as is): {', '.join(already)}")
    ensure_synonyms.add_words(words, use_ollama=use_llm)

    table, matrix, word_means = _load_local()
    built = [w for w in words if w in table]
    started = time.perf_counter()
    cosmos_store.upsert_words(table, matrix, word_means, words=built)
    print(f"upserted {len(built)} word(s) to Cosmos in {time.perf_counter() - started:.1f}s")

    docs, missing = cosmos_store.fetch_words(built)
    for doc in docs:
        print("  " + _describe(doc))
    not_built = [w for w in words if w not in built]
    if not_built or missing:
        print(f"not built: {not_built or 'none'}; missing after upsert: {missing or 'none'}")
    return docs


def upload():
    table, matrix, word_means = _load_local()
    started = time.perf_counter()
    count = cosmos_store.upsert_words(table, matrix, word_means)
    print(f"Uploaded {count} word(s) in {time.perf_counter() - started:.1f}s")


def verify():
    """Read every local word back from Cosmos and compare vectors, sense counts, grades."""
    table, matrix, word_means = _load_local()
    documents, missing = cosmos_store.fetch_words(list(table))
    print(f"Fetched {len(documents)} word(s); missing: {missing or 'none'}")
    problems = 0
    for doc in documents:
        word = doc["word"]
        expected = cosmos_store.word_to_document(word, table[word], matrix, word_means)
        for local_sense, remote_sense in zip(expected["Senses"], doc["Senses"]):
            a, b = local_sense.get("Vector"), remote_sense.get("Vector")
            if (a is None) != (b is None) or (
                a is not None and not np.array_equal(np.float32(a), np.float32(b))
            ):
                problems += 1
                print(f"  vector mismatch: {word} {local_sense.get('Synset')}")
        if len(expected["Senses"]) != len(doc["Senses"]):
            problems += 1
            print(f"  sense count mismatch: {word}")
        if expected["WordGrade"] != doc.get("WordGrade"):
            problems += 1
            print(f"  WordGrade mismatch: {word}")
    vectors = sum(1 for w in table for e in sense_entries(table[w]) if e.get("VectorRow") is not None)
    print(f"local: {len(table)} words, {vectors} vectors, {len(word_means)} means")
    print("OK: Cosmos matches local" if problems == 0 and not missing else f"{problems} problem(s)")


def main():
    parser = argparse.ArgumentParser(description="Offline synonym table builder")
    sub = parser.add_subparsers(dest="command", required=True)
    words = sub.add_parser("words", help="build these words and write them to Cosmos")
    words.add_argument("words", nargs="+")
    words.add_argument("--no-llm", action="store_true", help="skip RunPod/Ollama sentence generation")
    sub.add_parser("upload", help="push every local word to Cosmos")
    sub.add_parser("verify", help="compare every local word with Cosmos")
    args = parser.parse_args()

    if args.command == "words":
        build_words(args.words, use_llm=not args.no_llm)
    elif args.command == "upload":
        upload()
    else:
        verify()


if __name__ == "__main__":
    main()
