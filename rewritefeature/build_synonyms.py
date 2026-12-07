"""Build synonyms.json from words.txt using WordNet + sense vectors.

Pipelines:
  python build_synonyms.py semcor  -> scan SemCor once, save semcor_index.json
  python build_synonyms.py         -> build synonyms.json with vectors
"""

import json
import re
import sys

import nltk
from nltk.corpus import semcor, wordnet
from nltk.tree import Tree

import torch
from transformers import AutoModel, AutoTokenizer

# Embedding model used for sense vectors (loaded once per table build).
MODEL_NAME = "distilbert-base-uncased"


def load_words(path):
    # Read one word per line: strip, lowercase, skip blanks and duplicates.
    words = []
    seen = set()
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            word = line.strip().lower()
            if not word or word in seen:
                continue
            seen.add(word)
            words.append(word)
    return words


def synonyms_for_synset(synset, input_word):
    # Collect lemma names with the filters from the spec.
    synonyms = []
    seen = set()
    for lemma in synset.lemmas():
        name = lemma.name()
        # Drop multi-word lemmas and proper nouns.
        if "_" in name or name[:1].isupper():
            continue
        name = name.lower()
        # Drop the input word itself and duplicates; keep first-seen order.
        if name == input_word or name in seen:
            continue
        seen.add(name)
        synonyms.append(name)
    return synonyms


def get_sense_sentences(synset, extra, semcor_index, max_count=20):
    """Combine your own sentences, WordNet examples, and SemCor, without duplicates."""
    candidates = (extra.get(synset.name(), [])
                  + synset.examples()
                  + semcor_index.get(synset.name(), []))
    seen, out = set(), []
    for s in candidates:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out[:max_count]


def build_semcor_index(max_per_sense=20):
    """Map each WordNet synset name to example sentences from SemCor."""
    index = {}
    for sent in semcor.tagged_sents(tag="sem"):
        words, senses = [], []
        for chunk in sent:
            if isinstance(chunk, Tree):          # a sense-tagged chunk
                words.extend(chunk.leaves())
                label = chunk.label()
                if hasattr(label, "synset"):     # some labels are plain strings, not Lemmas
                    senses.append(label.synset().name())
            else:                                # untagged words (punctuation, etc.)
                words.extend(chunk)
        text = " ".join(words)
        for name in senses:
            bucket = index.setdefault(name, [])
            if len(bucket) < max_per_sense:
                bucket.append(text)
    return index


def build_sense_vector(sentences, target_words, tokenizer, model, decimals=4):
    """Average the target word's contextual vector across a sense's sentences.
    Returns a list of floats, or None if the word wasn't found in any sentence."""
    vectors = []

    for sentence in sentences:
        # 1. Find the target word in the sentence. Tries each candidate in order
        #    and allows endings like -s / -ed / -ing ("bank" matches "banks").
        match = None
        for word in target_words:
            match = re.search(rf"\b{re.escape(word)}\w*\b", sentence, re.IGNORECASE)
            if match:
                break
        if not match:
            print(f"target not found, skipping: {sentence!r}")
            continue
        start, end = match.span()

        # 2. Run the model. offset_mapping says which characters each token covers.
        inputs = tokenizer(sentence, return_tensors="pt",
                           return_offsets_mapping=True, truncation=True)
        offsets = inputs.pop("offset_mapping")[0]
        with torch.no_grad():
            hidden = model(**inputs).last_hidden_state[0]  # (num_tokens, hidden_size)

        # 3. Keep only the tokens that overlap the target word's characters.
        #    Special tokens like [CLS]/[SEP] have offsets (0, 0), so e > s drops them.
        keep = [i for i, (s, e) in enumerate(offsets.tolist())
                if e > s and s < end and e > start]
        if not keep:
            continue

        # 4. Average the subword pieces ("enorm" + "##ous") into one word vector.
        vectors.append(hidden[keep].mean(dim=0))

    if not vectors:
        return None

    # 5. Average across sentences, normalize to length 1, and round to keep the JSON small.
    avg = torch.stack(vectors).mean(dim=0)
    avg = avg / avg.norm()
    return [round(x, decimals) for x in avg.tolist()]


def build_entry(synset, input_word):
    # One object per synset. Vector starts as None; filled later when needed.
    return {
        "Vector": None,
        "Synset": synset.name(),
        "POS": synset.pos(),
        "Definition": synset.definition(),
        "Synonyms": synonyms_for_synset(synset, input_word),
    }


def build_semcor_cache():
    # Pipeline 1: scan SemCor once and save the index for later builds.

    # Step 1: make sure SemCor and WordNet data are available.
    nltk.download("semcor", quiet=True)
    nltk.download("wordnet", quiet=True)

    # Step 2: build the synset -> sentences map.
    index = build_semcor_index()

    # Step 3: save it so pipeline 2 can load it without rescanning.
    with open("semcor_index.json", "w", encoding="utf-8") as handle:
        json.dump(index, handle, indent=2)
        handle.write("\n")

    # Step 4: report how many synsets got at least one sentence.
    with_sentences = sum(1 for sentences in index.values() if sentences)
    print(f"semcor cache: {with_sentences} synsets with at least one sentence")


def build_table():
    # Pipeline 2: build synonyms.json with synonyms and sense vectors.

    # Step 1: make sure WordNet data is available.
    nltk.download("wordnet", quiet=True)

    # Step 2: load the word list.
    words = load_words("words.txt")

    # Step 3: load the SemCor cache (must run pipeline 1 first).
    try:
        with open("semcor_index.json", encoding="utf-8") as handle:
            semcor_index = json.load(handle)
    except FileNotFoundError:
        print("semcor_index.json not found. Run: python build_synonyms.py semcor")
        return

    # Step 4: load optional extra sentences, or start empty.
    try:
        with open("extra_sentences.json", encoding="utf-8") as handle:
            extra = json.load(handle)
    except FileNotFoundError:
        extra = {}

    # Step 5: load the embedding model once, before the word loop.
    tokenizer = AutoTokenizer.from_pretrained(MODEL_NAME)
    model = AutoModel.from_pretrained(MODEL_NAME)
    model.eval()

    result = {}
    skipped = 0
    total_synsets = 0
    words_with_vectors = 0
    low_sentence_senses = []

    # Step 6: build entries (and vectors when a word is ambiguous).
    for word in words:
        # 6a. Look up WordNet senses for this word.
        synsets = wordnet.synsets(word)
        if not synsets:
            print(f"no synsets: {word}")
            skipped += 1
            continue

        # 6b. One entry per synset.
        entries = [build_entry(synset, word) for synset in synsets]
        total_synsets += len(entries)

        # 6c. Only compute vectors when the word is ambiguous and has synonyms.
        needs_vectors = (
            len(synsets) > 1
            and any(entry["Synonyms"] for entry in entries)
        )

        # 6d. Fill Vector for every entry of this word when needed.
        if needs_vectors:
            words_with_vectors += 1
            for synset, entry in zip(synsets, entries):
                sentences = get_sense_sentences(synset, extra, semcor_index)
                target_words = [word] + entry["Synonyms"]
                entry["Vector"] = build_sense_vector(
                    sentences, target_words, tokenizer, model
                )
                if len(sentences) < 5:
                    low_sentence_senses.append(synset.name())

        result[word] = entries

    # Step 7: write the synonym table.
    with open("synonyms.json", "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2)
        handle.write("\n")

    # Step 8: write senses that need more example sentences later.
    with open("low_sentence_senses.txt", "w", encoding="utf-8") as handle:
        for name in low_sentence_senses:
            handle.write(name + "\n")

    # Step 9: short summary.
    print(
        f"processed {len(words)} words, "
        f"skipped {skipped}, "
        f"wrote {total_synsets} synsets, "
        f"vectored {words_with_vectors} words, "
        f"low-sentence senses {len(low_sentence_senses)}, "
        f"model {MODEL_NAME}"
    )


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "semcor":
        build_semcor_cache()
    else:
        build_table()
