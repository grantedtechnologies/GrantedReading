"""One-off swap-only current-state report for the CEO.

Uses the old 7-passage experiment set. Substitution only: no split, join, or
full-passage grammar rewrite. Complete Cosmos word objects are reused. Missing
words are built at runtime. Existing objects that lack phrases keep their
senses/synonyms/vectors and get Qwen phrases at runtime. Nothing is written
back to Cosmos.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import traceback
from collections import defaultdict
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path("/Users/k2/Desktop/GrantedReading")
GECTOR = Path("/Users/k2/Desktop/gector")
REBUILD = Path("/Users/k2/Desktop/rebuild_table")
PASSAGES_PATH = ROOT / "swap_passages.json"
REPORT_PATH = ROOT / "swap_substitution_report.txt"
WORK_DIR = ROOT / ".swap_report_work"

os.environ["USE_PHRASES"] = "true"
os.environ["ALLOW_UNREVIEWED_PHRASES"] = "true"

load_dotenv(REBUILD / ".env")
load_dotenv(GECTOR / ".env", override=False)

for path in (str(REBUILD), str(GECTOR), str(GECTOR / "rewritefeature")):
    if path not in sys.path:
        sys.path.insert(0, path)

PHRASE_POS = {"v", "a", "s", "r"}


def log(msg):
    print(msg, flush=True)


def target_for(start_grade):
    return max(1, int(round(float(start_grade))) - 2)


def flatten_synonyms(field):
    rows = []
    if not isinstance(field, dict):
        return rows
    for grade in sorted(field, key=lambda g: int(g)):
        for word in field[grade] or []:
            rows.append(f"{word} (grade {grade})")
    return rows


def flatten_phrases(field):
    rows = []
    if not isinstance(field, dict):
        return rows
    for grade in sorted(field, key=lambda g: int(g)):
        for item in field[grade] or []:
            if isinstance(item, dict) and item.get("phrase"):
                rows.append(f"{item['phrase']} (grade {grade})")
            elif item:
                rows.append(str(item))
    return rows


def sense_definition(sense_name):
    if not sense_name:
        return ""
    try:
        from nltk.corpus import wordnet

        first = str(sense_name).split("+")[0]
        return wordnet.synset(first).definition()
    except Exception:
        return ""


def cosmos_complete(doc):
    senses = (doc or {}).get("Senses") or []
    if not senses:
        return False
    for sense in senses:
        if sense.get("Blocked"):
            continue
        if sense.get("Vector") is None:
            return False
        if sense.get("POS") in PHRASE_POS and not sense.get("PhraseStatus"):
            return False
    return True


def cosmos_usable_word_object(doc):
    senses = (doc or {}).get("Senses") or []
    if not senses:
        return False
    return any(sense.get("Vector") is not None for sense in senses)


def needs_phrases(word_data):
    from table_files import sense_entries

    for entry in sense_entries(word_data):
        if entry.get("POS") in PHRASE_POS and not entry.get("Blocked"):
            if not entry.get("PhraseStatus"):
                return True
    return False


def snapshot_extra_sentences():
    src = REBUILD / "extra_sentences.json"
    rejected = REBUILD / "rejected_sentences.json"
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    if src.exists():
        shutil.copy2(src, WORK_DIR / "extra_sentences.json.bak")
    if rejected.exists():
        shutil.copy2(rejected, WORK_DIR / "rejected_sentences.json.bak")


def restore_extra_sentences():
    src_bak = WORK_DIR / "extra_sentences.json.bak"
    rej_bak = WORK_DIR / "rejected_sentences.json.bak"
    if src_bak.exists():
        shutil.copy2(src_bak, REBUILD / "extra_sentences.json")
    if rej_bak.exists():
        shutil.copy2(rej_bak, REBUILD / "rejected_sentences.json")


def score_passages(passages):
    import requests

    url = (os.getenv("gector_endpoint") or "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    key = (os.getenv("ADJUST_API_KEY") or "").strip()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    texts = [p["text"] for p in passages]
    resp = requests.post(url + "/score", json={"texts": texts}, headers=headers, timeout=60)
    resp.raise_for_status()
    return resp.json()["scores"]


def hard_lemmas(swap, passage, target_grade):
    from wordtable.lexicon import discover_missing_lemmas

    return discover_missing_lemmas(passage, target_grade, {}, swap.nlp, swap.freq_table)


def build_full_word(word, extra, semcor_index):
    import ensure_synonyms
    import gector_api
    import generate_sentences
    import phrases
    from build_synonyms import (
        BLOCKED_SYNSETS_FILE,
        BLOCKED_WORDS_FILE,
        MIN_SWAP_SENTENCES,
        apply_sense_blocks,
        build_entry,
        filter_synsets_for_word,
        load_line_set,
        set_can_swap,
    )
    from nltk.corpus import wordnet
    from table_files import has_synonyms, sense_entries

    synsets = filter_synsets_for_word(word, wordnet.synsets(word))
    if not synsets:
        return None, None, None
    dropped_seen = set()
    blocked_log = []
    removed_log = []
    blocked_synsets = load_line_set(BLOCKED_SYNSETS_FILE)
    blocked_words = load_line_set(BLOCKED_WORDS_FILE)
    entries = [
        build_entry(synset, word, dropped_seen, blocked_words, removed_log)
        for synset in synsets
    ]
    entries, raw_vectors, _low = ensure_synonyms._build_raw_vectors_for_word(
        word, entries, synsets, semcor_index, extra
    )
    for entry in entries:
        apply_sense_blocks(word, entry, blocked_synsets, blocked_log)
    for entry in entries:
        set_can_swap(entry, entries)
    table = {
        word: {
            "WordGrade": gector_api.grade_for_word(word),
            "Senses": entries,
        }
    }
    matrix = None
    word_means = {}
    if raw_vectors:
        import numpy as np

        matrix = np.zeros((0, len(raw_vectors[0])), dtype=np.float32)
        matrix, word_means = ensure_synonyms._append_centered_word(
            matrix, word_means, word, entries, raw_vectors
        )
    else:
        import numpy as np

        matrix = np.zeros((0, 768), dtype=np.float32)

    thin = []
    for entry in sense_entries(table[word]):
        if not has_synonyms(entry.get("Synonyms")):
            continue
        if entry.get("NumSentences", 0) >= MIN_SWAP_SENTENCES:
            continue
        if entry.get("Synset"):
            thin.append((word, entry["Synset"]))
    if thin:
        generate_sentences.generate_for_pairs(
            thin, table=table, matrix=matrix, word_means=word_means
        )
        extra_now, extra_loaded = extra, extra
        try:
            extra_loaded = json.loads((REBUILD / "extra_sentences.json").read_text())
        except Exception:
            extra_loaded = extra
        matrix, word_means = ensure_synonyms._refresh_word_in_matrix(
            table, matrix, word_means, word, semcor_index, extra_loaded
        )
        extra.update(extra_loaded)

    phrases.build_phrases_for_word(word, table[word], extra, semcor_index)
    for entry in sense_entries(table[word]):
        set_can_swap(entry, sense_entries(table[word]))
    return table[word], matrix, word_means.get(word)


def add_phrases_to_existing(word, word_data, matrix, word_mean, extra, semcor_index):
    import phrases
    from build_synonyms import set_can_swap
    from table_files import sense_entries

    phrases.build_phrases_for_word(word, word_data, extra, semcor_index)
    for entry in sense_entries(word_data):
        set_can_swap(entry, sense_entries(word_data))
    return word_data, matrix, word_mean


def document_from_built(word, word_data, matrix, word_mean):
    import cosmos_store

    means = {} if word_mean is None else {word: word_mean}
    return cosmos_store.word_to_document(word, word_data, matrix, means)


def load_word_objects(lemmas):
    import cosmos_store
    import ensure_synonyms
    import llm
    import numpy as np
    from table_files import sense_entries

    docs, missing = cosmos_store.fetch_words(lemmas)
    by_word = {doc["word"]: doc for doc in docs}
    extra_index, extra = ensure_synonyms._load_semcor_extra()
    sources = {}
    final_docs = []
    rebuilt = []
    phrased = []
    reused = []

    for lemma in lemmas:
        doc = by_word.get(lemma)
        if doc and cosmos_complete(doc):
            sources[lemma] = "cosmos"
            final_docs.append(doc)
            reused.append(lemma)
            continue
        if doc and cosmos_usable_word_object(doc):
            log(f"  reuse Cosmos object and add phrases: {lemma}")
            table, matrix, means = cosmos_store.documents_to_store([doc])
            word_data = table[lemma]
            add_phrases_to_existing(
                lemma, word_data, matrix, means.get(lemma), extra, extra_index
            )
            new_doc = document_from_built(lemma, word_data, matrix, means.get(lemma))
            sources[lemma] = "cosmos+runtime_phrases"
            final_docs.append(new_doc)
            phrased.append(lemma)
            continue
        log(f"  runtime build: {lemma}")
        built = build_full_word(lemma, extra, extra_index)
        word_data, matrix, mean = built
        if word_data is None:
            sources[lemma] = "unbuilt"
            continue
        new_doc = document_from_built(lemma, word_data, matrix, mean)
        sources[lemma] = "runtime"
        final_docs.append(new_doc)
        rebuilt.append(lemma)

    return final_docs, sources, {
        "cosmos_reused": reused,
        "cosmos_plus_runtime_phrases": phrased,
        "runtime_built": rebuilt,
        "cosmos_missing": missing,
        "qwen_calls": getattr(llm, "CALLS", 0),
    }


def install_table(swap, docs):
    from wordtable import cosmos_words

    table, matrix, word_means = cosmos_words.documents_to_store(docs)
    swap.synonym_table, swap.sense_matrix, swap.word_means = table, matrix, word_means
    return table


def candidate_table_info(table, lemma, sense_name):
    entry = table.get(lemma) or {}
    senses = entry.get("Senses") or []
    chosen = None
    if sense_name:
        for sense in senses:
            if sense.get("Synset") == sense_name or sense_name.startswith(str(sense.get("Synset") or "") + "+") or str(sense.get("Synset") or "") in str(sense_name):
                chosen = sense
                break
    if chosen is None and senses:
        chosen = senses[0]
    chosen = chosen or {}
    return {
        "definition": chosen.get("Definition") or sense_definition(sense_name),
        "synonyms": flatten_synonyms(chosen.get("Synonyms")),
        "neighbors": flatten_synonyms(chosen.get("NeighborSynonyms")),
        "phrases": flatten_phrases(chosen.get("PhraseSynonyms")),
        "phrase_status": chosen.get("PhraseStatus") or "",
        "can_swap": chosen.get("CanSwap"),
        "blocked": chosen.get("Blocked"),
        "word_grade": entry.get("WordGrade"),
    }


def write_report(passages, scores, results, object_summary):
    lines = []
    lines.append("SWAP-ONLY CURRENT STATE REPORT")
    lines.append("==============================")
    lines.append("")
    lines.append("This run lowers each passage by lexical substitution only.")
    lines.append("Sentence splitting, joining, and full-passage grammar rewrite were not used.")
    lines.append("Phrases were enabled for this diagnostic (USE_PHRASES=true, ALLOW_UNREVIEWED_PHRASES=true).")
    lines.append("Complete Cosmos word objects were reused. Missing objects were built at runtime.")
    lines.append("Existing objects without phrases kept their stored senses and received runtime Qwen phrases.")
    lines.append("Runtime objects were not written back to Cosmos.")
    lines.append("")
    lines.append(f"Passages: {len(passages)}")
    lines.append(f"Cosmos objects reused as-is: {len(object_summary['cosmos_reused'])}")
    lines.append(
        "Cosmos objects reused and given runtime phrases: "
        f"{len(object_summary['cosmos_plus_runtime_phrases'])}"
    )
    lines.append(f"Fully runtime-built objects: {len(object_summary['runtime_built'])}")
    lines.append(f"Qwen calls: {object_summary['qwen_calls']}")
    lines.append("")

    for passage, score, result in zip(passages, scores, results):
        before = result["before"]
        after = result["after"]
        table = result["table"]
        sources = result["sources"]
        applied = result["applied"]
        evaluated = result["evaluated"]
        applied_ids = {item["id"] for item in applied}
        unused = [
            item for item in evaluated
            if item.get("status") == "ok" and item["id"] not in applied_ids
        ]
        rejected = [item for item in evaluated if item.get("status") == "rejected"]

        lines.append("=" * 72)
        lines.append(f"{passage['id']}: {passage['topic']}")
        lines.append("=" * 72)
        lines.append(f"Start grade: {float(score['estimated_grade']):.2f}")
        lines.append(f"Target grade: {result['target_grade']}")
        lines.append(
            f"Before: grade {before['estimated_grade']}  "
            f"lexile {before.get('predicted_lexile')}  "
            f"mean_log_freq {before.get('mean_log_word_freq')}  "
            f"mean sentence length {before.get('mean_sentence_length')}  "
            f"in_band={before.get('in_band')}"
        )
        lines.append(
            f"After:  grade {after['estimated_grade']}  "
            f"lexile {after.get('predicted_lexile')}  "
            f"mean_log_freq {after.get('mean_log_word_freq')}  "
            f"mean sentence length {after.get('mean_sentence_length')}  "
            f"in_band={after.get('in_band')}"
        )
        lines.append(f"Grade change: {float(after['estimated_grade']) - float(before['estimated_grade']):+.2f}")
        lines.append("")
        lines.append("BEFORE")
        lines.append("------")
        lines.append(passage["text"])
        lines.append("")
        lines.append("AFTER")
        lines.append("-----")
        lines.append(result["new_passage"])
        lines.append("")

        lines.append("CANDIDATE WORDS CONSIDERED FOR SWAP")
        lines.append("-----------------------------------")
        seen = set()
        if not result["candidates"]:
            lines.append("  (none)")
        for cand in result["candidates"]:
            key = (cand["lemma"], cand["word"], cand.get("sentence"))
            if key in seen:
                continue
            seen.add(key)
            eval_match = next((item for item in evaluated if item.get("id") == cand["id"]), {})
            sense = eval_match.get("sense")
            info = candidate_table_info(table, cand["lemma"], sense)
            lines.append(
                f"- {cand['word']}  lemma={cand['lemma']}  pos={cand['pos']}  "
                f"word_grade={cand.get('word_grade')}  pass={cand.get('pass')}"
            )
            lines.append(f"  sentence: {cand.get('sentence')}")
            lines.append(f"  table source: {sources.get(cand['lemma'], 'unknown')}")
            lines.append(f"  chosen sense: {sense or '(none)'}")
            lines.append(f"  definition: {info['definition'] or '(none)'}")
            if eval_match.get("confidence") is not None:
                lines.append(f"  sense confidence: {eval_match.get('confidence')}")
            lines.append(
                "  synonyms: " + (", ".join(info["synonyms"]) if info["synonyms"] else "(none)")
            )
            lines.append(
                "  neighbor synonyms: "
                + (", ".join(info["neighbors"]) if info["neighbors"] else "(none)")
            )
            lines.append(
                "  phrase synonyms: "
                + (", ".join(info["phrases"]) if info["phrases"] else "(none)")
            )
            lines.append(
                f"  phrase status: {info['phrase_status'] or '(none)'}  "
                f"CanSwap={info['can_swap']}  Blocked={info['blocked']}"
            )
        lines.append("")

        lines.append("WORDS THAT WERE SWAPPED")
        lines.append("-----------------------")
        if not applied:
            lines.append("  (none)")
        for item in applied:
            info = candidate_table_info(table, item.get("lemma"), item.get("sense"))
            lines.append(f"- {item['word']} -> {item['synonym']}")
            lines.append(f"  sentence: {item.get('sentence')}")
            lines.append(f"  definition: {info['definition'] or sense_definition(item.get('sense'))}")
            lines.append(
                f"  source={item.get('source')}  pass={item.get('pass')}  "
                f"fit={item.get('fit')}  impact={item.get('impact')}  "
                f"syn_grade={item.get('syn_grade')}  confidence={item.get('confidence')}  "
                f"provisional={item.get('provisional')}  full_fix={item.get('full_fix')}"
            )
        lines.append("")

        lines.append("WORDS THAT WERE NOT SWAPPED")
        lines.append("---------------------------")
        not_swapped = rejected + unused
        if not not_swapped:
            lines.append("  (none)")
        for item in not_swapped:
            lemma = item.get("lemma") or item.get("word")
            info = candidate_table_info(table, lemma, item.get("sense"))
            reason = item.get("reason") or (
                "accepted_but_not_applied_band_reached_or_would_overshoot"
                if item.get("status") == "ok"
                else "unknown"
            )
            blurb = result["reason_blurb"](reason) if reason != "accepted_but_not_applied_band_reached_or_would_overshoot" else (
                "this candidate passed the swap checks, but it was not applied because the passage was already in band or the next swap would overshoot"
            )
            lines.append(f"- {item.get('word')}  lemma={lemma}")
            lines.append(f"  sentence: {item.get('sentence')}")
            lines.append(f"  definition: {info['definition'] or sense_definition(item.get('sense'))}")
            lines.append(f"  reason: {reason}")
            lines.append(f"  explanation: {blurb}")
            tried = item.get("tried") or []
            if tried:
                for row in tried:
                    lines.append(
                        f"  tried {row.get('synonym')!r} "
                        f"(grade {row.get('syn_grade')}, fit {row.get('fit')}, "
                        f"source {row.get('source')})"
                    )
            else:
                lines.append("  tried: (none)")
        lines.append("")

        misses = result.get("misses") or []
        lines.append("HARD WORDS WITH NO USABLE TABLE ENTRY AT SWAP TIME")
        lines.append("-------------------------------------------------")
        if not misses:
            lines.append("  (none)")
        for miss in misses:
            lines.append(
                f"- {miss.get('lemma')}  pos={miss.get('pos')}  reason={miss.get('reason')}"
            )
            lines.append(f"  sentence: {miss.get('sentence')}")
        lines.append("")

        domain = result.get("protected_domain_nouns") or []
        lines.append("DOMAIN NOUNS SKIPPED")
        lines.append("--------------------")
        if not domain:
            lines.append("  (none)")
        for item in domain:
            lines.append(
                f"- {item.get('word')}  lemma={item.get('lemma')}  category={item.get('category')}"
            )
        lines.append("")
        lines.append("PASS SUMMARIES")
        lines.append("--------------")
        for summary in result.get("pass_summaries") or []:
            lines.append(f"  {summary}")
        lines.append("")

    REPORT_PATH.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    log(f"wrote {REPORT_PATH}")


def main():
    import nltk

    nltk.download("wordnet", quiet=True)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    snapshot_extra_sentences()
    import cosmos_store
    import gector_api

    cosmos_store.upsert_words = lambda *args, **kwargs: 0
    gector_api.check()

    passages = json.loads(PASSAGES_PATH.read_text())["passages"]
    log(f"scoring {len(passages)} passages")
    scores = score_passages(passages)
    for passage, score in zip(passages, scores):
        start = float(score["estimated_grade"])
        log(
            f"{passage['id']} start={start:.2f} target={target_for(start)} "
            f"words={score.get('word_count')} sl={score.get('mean_sentence_length')}"
        )

    log("loading swap models")
    import swap

    swap.check_embedding_parity()

    lemmas = []
    seen = set()
    passage_targets = []
    for passage, score in zip(passages, scores):
        target = target_for(score["estimated_grade"])
        passage_targets.append(target)
        for lemma in hard_lemmas(swap, passage["text"], target):
            if lemma not in seen:
                seen.add(lemma)
                lemmas.append(lemma)
    log(f"hard lemmas across 7 passages: {len(lemmas)}")

    try:
        docs, sources, object_summary = load_word_objects(lemmas)
        table = install_table(swap, docs)
        results = []
        for passage, score, target in zip(passages, scores, passage_targets):
            log(f"swap-only {passage['id']} target={target}")
            swap.clear_misses()
            swap.reset_phrase_stats()
            swap.PROTECTED_WORDS = set()
            result = swap.lower_passage(passage["text"], target, stop_at_band=True)
            result["target_grade"] = target
            result["table"] = table
            result["sources"] = sources
            result["reason_blurb"] = swap.reason_blurb
            results.append(result)
            log(
                f"  {result['before']['estimated_grade']} -> {result['after']['estimated_grade']}  "
                f"swaps={len(result['applied'])}"
            )
        write_report(passages, scores, results, object_summary)
        (WORK_DIR / "object_summary.json").write_text(
            json.dumps(object_summary, indent=2) + "\n", encoding="utf-8"
        )
    except Exception:
        traceback.print_exc()
        raise
    finally:
        restore_extra_sentences()


if __name__ == "__main__":
    main()
