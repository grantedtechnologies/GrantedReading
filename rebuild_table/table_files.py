"""Helpers for the local table files: synonyms.json, sense_vectors.npy, word_means.npz."""

import json

import numpy as np


def normalize_vector(v):
    # Make the vector length 1 (all-zero vectors stay zero).
    v = np.asarray(v, dtype=float)
    length = np.linalg.norm(v)
    if length == 0:
        return v
    return v / length


def save_word_means(means, path="word_means.npz"):
    # One array per word inside a single .npz file.
    np.savez(path, **{word: np.asarray(vec, dtype=np.float32) for word, vec in means.items()})


def load_word_means(path="word_means.npz"):
    # Reload the per-word means written by save_word_means.
    data = np.load(path)
    return {name: data[name] for name in data.files}


def load_vector_store(
    json_path="synonyms.json",
    matrix_path="sense_vectors.npy",
    means_path="word_means.npz",
):
    # Synonym table + centered matrix + per-word means.
    with open(json_path, encoding="utf-8") as handle:
        table = json.load(handle)
    matrix = np.load(matrix_path)
    word_means = load_word_means(means_path)
    return table, matrix, word_means


def sense_entries(word_data):
    # Word values are {"WordGrade": ..., "Senses": [...]} (or a bare list).
    if isinstance(word_data, list):
        return word_data
    if isinstance(word_data, dict):
        return word_data.get("Senses") or []
    return []


def has_synonyms(synonyms_field):
    # Synonyms is a grade -> list dict; non-empty means at least one synonym.
    if isinstance(synonyms_field, dict):
        return any(synonyms_field.values())
    return bool(synonyms_field)


def synonym_word_list(synonyms_field):
    # Flat list of synonym strings (grade order, then list order).
    if isinstance(synonyms_field, dict):
        out = []
        for grade in sorted(synonyms_field, key=lambda g: int(g)):
            out.extend(synonyms_field[grade] or [])
        return out
    return list(synonyms_field or [])
