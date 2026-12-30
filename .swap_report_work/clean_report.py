"""Rewrite the raw swap report into a CEO-readable current-state file."""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, "/Users/k2/Desktop/gector")

import nltk
import spacy
from nltk.corpus import wordnet
from reading_level.word_frequency import grade_for_word, get_default_table

RAW = Path("/Users/k2/Desktop/GrantedReading/.swap_report_work/swap_substitution_report.raw.txt")
OUT = Path("/Users/k2/Desktop/GrantedReading/swap_substitution_report.txt")
PASSAGES = Path("/Users/k2/Desktop/GrantedReading/swap_passages.json")
SUMMARY = Path("/Users/k2/Desktop/GrantedReading/.swap_report_work/object_summary.json")

nltk.download("wordnet", quiet=True)
NLP = spacy.load("en_core_web_sm")
FREQ = get_default_table()
POS = {"NOUN", "VERB", "ADJ", "ADV"}


def split_passages(text):
    marker = "========================================================================\n"
    parts = text.split(marker)
    header = parts[0]
    blocks = []
    for i in range(1, len(parts), 2):
        title = parts[i].strip()
        body = parts[i + 1] if i + 1 < len(parts) else ""
        # body still starts with the topic line and closing marker remnant
        blocks.append((title, body))
    return header, blocks


def section(body, start, end_markers):
    start_at = body.find(start)
    if start_at < 0:
        return ""
    rest = body[start_at + len(start) :]
    ends = [rest.find(m) for m in end_markers if rest.find(m) >= 0]
    cut = min(ends) if ends else len(rest)
    return rest[:cut].strip("\n")


def parse_not_swapped(block):
    entries = []
    current = None
    for line in block.splitlines():
        if line.startswith("- "):
            if current:
                entries.append(current)
            current = {"head": line, "lines": [line]}
        elif current is not None:
            current["lines"].append(line)
    if current:
        entries.append(current)
    return entries


def unique_not_swapped(entries):
    seen = {}
    order = []
    for entry in entries:
        key = (entry["head"], next((ln for ln in entry["lines"] if ln.startswith("  sentence:")), ""), next((ln for ln in entry["lines"] if ln.startswith("  reason:")), ""))
        if key in seen:
            seen[key]["repeats"] += 1
            continue
        item = dict(entry)
        item["repeats"] = 1
        seen[key] = item
        order.append(key)
    return [seen[k] for k in order]


def parse_misses(block):
    misses = []
    current = None
    for line in block.splitlines():
        if line.startswith("- "):
            if current:
                misses.append(current)
            # "- join  pos=VERB  reason=not_in_table"
            lemma = line[2:].split("  pos=", 1)[0].strip()
            current = {"lemma": lemma, "lines": [line]}
        elif current is not None:
            current["lines"].append(line)
    if current:
        misses.append(current)
    return misses


def field(body, prefix):
    for line in body.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return ""


def skipped_hard_words(text, target):
    rows = []
    seen = set()
    for tok in NLP(text):
        if tok.pos_ not in POS or tok.pos_ == "PROPN":
            continue
        surface = tok.text.lower()
        lemma = tok.lemma_.lower()
        key = (surface, lemma, tok.pos_)
        if key in seen:
            continue
        lemma_grade = grade_for_word(lemma, FREQ)
        surface_grade = grade_for_word(surface, FREQ)
        surface_hard = surface_grade is not None and surface_grade > target
        lemma_hard = lemma_grade is not None and lemma_grade > target
        if lemma_grade is None and (surface_hard or wordnet.synsets(surface)):
            if surface_hard or (surface_grade is None and wordnet.synsets(lemma)):
                if surface_hard or lemma != surface:
                    seen.add(key)
                    rows.append(
                        {
                            "word": tok.text,
                            "lemma": lemma,
                            "pos": tok.pos_,
                            "lemma_grade": lemma_grade,
                            "surface_grade": surface_grade,
                            "sentence": tok.sent.text,
                            "why": (
                                "lemma grade is unknown, so find_candidates skipped the token"
                                if lemma_grade is None
                                else "lemma grade is at or below target even though the surface form is harder"
                            ),
                        }
                    )
        elif surface_hard and not lemma_hard:
            seen.add(key)
            rows.append(
                {
                    "word": tok.text,
                    "lemma": lemma,
                    "pos": tok.pos_,
                    "lemma_grade": lemma_grade,
                    "surface_grade": surface_grade,
                    "sentence": tok.sent.text,
                    "why": "surface form is harder than the target, but the lemma grade is not",
                }
            )
    return rows


def swaps_in(body):
    block = section(body, "WORDS THAT WERE SWAPPED\n-----------------------\n", ["WORDS THAT WERE NOT SWAPPED"])
    rows = []
    for line in block.splitlines():
        if line.startswith("- ") and " -> " in line:
            rows.append(line[2:])
    return rows


def main():
    raw = RAW.read_text(encoding="utf-8")
    _, blocks = split_passages(raw)
    passages = {p["id"]: p for p in json.loads(PASSAGES.read_text())["passages"]}
    objects = json.loads(SUMMARY.read_text())

    passage_summaries = []
    rebuilt_blocks = []
    all_reasons = Counter()
    total_swaps = 0

    for title, body in blocks:
        pid = title.split(":", 1)[0].strip()
        passage = passages[pid]
        target = int(field(body, "Target grade:"))
        before = field(body, "Before:")
        after = field(body, "After:")
        change = field(body, "Grade change:")
        before_text = section(body, "BEFORE\n------\n", ["AFTER"])
        after_text = section(body, "AFTER\n-----\n", ["CANDIDATE WORDS CONSIDERED FOR SWAP"])
        candidates = section(
            body,
            "CANDIDATE WORDS CONSIDERED FOR SWAP\n-----------------------------------\n",
            ["WORDS THAT WERE SWAPPED"],
        )
        not_swapped_raw = section(
            body,
            "WORDS THAT WERE NOT SWAPPED\n---------------------------\n",
            ["HARD WORDS WITH NO USABLE TABLE ENTRY AT SWAP TIME"],
        )
        misses_raw = section(
            body,
            "HARD WORDS WITH NO USABLE TABLE ENTRY AT SWAP TIME\n-------------------------------------------------\n",
            ["DOMAIN NOUNS SKIPPED"],
        )
        domain = section(body, "DOMAIN NOUNS SKIPPED\n--------------------\n", ["PASS SUMMARIES"])
        passes = section(body, "PASS SUMMARIES\n--------------\n", ["========================================================================"])
        swapped = swaps_in(body)
        total_swaps += len(swapped)

        unique = unique_not_swapped(parse_not_swapped(not_swapped_raw))
        reasons = Counter()
        for entry in unique:
            reason_line = next((ln for ln in entry["lines"] if ln.startswith("  reason:")), "  reason: unknown")
            reasons[reason_line.split(": ", 1)[1]] += 1
            all_reasons[reason_line.split(": ", 1)[1]] += 1

        misses = parse_misses(misses_raw) if misses_raw.strip() != "(none)" else []
        hard_misses = []
        pass2_misses = []
        unknown_misses = []
        for miss in misses:
            grade = grade_for_word(miss["lemma"], FREQ)
            miss["grade"] = grade
            if grade is None:
                unknown_misses.append(miss)
            elif grade > target:
                hard_misses.append(miss)
            else:
                pass2_misses.append(miss)

        skipped = skipped_hard_words(passage["text"], target)
        passage_summaries.append(
            {
                "id": pid,
                "topic": title.split(":", 1)[1].strip() if ":" in title else "",
                "target": target,
                "before": before,
                "after": after,
                "change": change,
                "swaps": swapped,
                "reasons": reasons,
                "hard_misses": hard_misses,
                "pass2_misses": pass2_misses,
                "skipped": skipped,
            }
        )

        lines = []
        lines.append(title)
        # keep original metadata lines through Grade change
        meta = []
        for line in body.splitlines():
            if line.startswith("BEFORE"):
                break
            if line.strip() and not line.startswith("="):
                meta.append(line)
        lines.extend(meta)
        lines.append("")
        lines.append("BEFORE")
        lines.append("------")
        lines.append(before_text)
        lines.append("")
        lines.append("AFTER")
        lines.append("-----")
        lines.append(after_text)
        lines.append("")
        lines.append("CANDIDATE WORDS CONSIDERED FOR SWAP")
        lines.append("-----------------------------------")
        lines.append(candidates)
        lines.append("")
        lines.append("WORDS THAT WERE SWAPPED")
        lines.append("-----------------------")
        swap_block = section(body, "WORDS THAT WERE SWAPPED\n-----------------------\n", ["WORDS THAT WERE NOT SWAPPED"])
        lines.append(swap_block if swap_block.strip() else "  (none)")
        lines.append("")
        lines.append("WORDS THAT WERE NOT SWAPPED")
        lines.append("---------------------------")
        lines.append("Pass 3 rechecks remaining hard words, so the raw log repeated some of these.")
        lines.append("Each candidate is listed once below.")
        lines.append("")
        if not unique:
            lines.append("  (none)")
        for entry in unique:
            lines.extend(entry["lines"])
            if entry["repeats"] > 1:
                lines.append(f"  later-pass rechecks: {entry['repeats'] - 1}")
        lines.append("")
        lines.append("SKIP REASON COUNTS FOR THIS PASSAGE")
        lines.append("-----------------------------------")
        if not reasons:
            lines.append("  (none)")
        for reason, count in reasons.most_common():
            lines.append(f"  {reason}: {count}")
        lines.append("")
        lines.append("HARD WORDS NEVER CONSIDERED")
        lines.append("---------------------------")
        lines.append("find_candidates grades the spaCy lemma. If that lemma has no frequency grade,")
        lines.append("the token is skipped and does not appear in the candidate list.")
        if not skipped:
            lines.append("  (none)")
        for row in skipped:
            lines.append(
                f"- {row['word']}  lemma={row['lemma']}  pos={row['pos']}  "
                f"lemma_grade={row['lemma_grade']}  surface_grade={row['surface_grade']}"
            )
            lines.append(f"  sentence: {row['sentence']}")
            lines.append(f"  why: {row['why']}")
        lines.append("")
        lines.append("HARD WORDS WITH NO USABLE TABLE ENTRY AT SWAP TIME")
        lines.append("-------------------------------------------------")
        lines.append("Only above-target lemmas were loaded into the table, matching production prefetch.")
        if not hard_misses:
            lines.append("  (none)")
        for miss in hard_misses:
            lines.extend(miss["lines"])
            lines.append(f"  lemma grade: {miss['grade']}")
        lines.append("")
        lines.append("PASS-2 WORDS AT OR BELOW TARGET THAT WERE NOT IN THE LOADED TABLE")
        lines.append("----------------------------------------------------------------")
        lines.append("Pass 2 looks at words whose grade is already at or below the target.")
        lines.append("Those lemmas were not prefetched, so swap recorded them as not_in_table.")
        lines.append("Production does the same: it only fetches above-target hard words.")
        if not pass2_misses and not unknown_misses:
            lines.append("  (none)")
        for miss in pass2_misses:
            lines.append(f"- {miss['lemma']}  grade={miss['grade']}")
            sent = next((ln for ln in miss["lines"] if ln.startswith("  sentence:")), "")
            if sent:
                lines.append(sent)
        for miss in unknown_misses:
            lines.append(f"- {miss['lemma']}  grade=unknown")
            sent = next((ln for ln in miss["lines"] if ln.startswith("  sentence:")), "")
            if sent:
                lines.append(sent)
        lines.append("")
        lines.append("DOMAIN NOUNS SKIPPED")
        lines.append("--------------------")
        lines.append(domain if domain.strip() else "  (none)")
        lines.append("")
        lines.append("PASS SUMMARIES")
        lines.append("--------------")
        lines.append(passes.strip())
        lines.append("")
        rebuilt_blocks.append("\n".join(lines).rstrip() + "\n")

    out = []
    out.append("SWAP-ONLY CURRENT STATE REPORT")
    out.append("==============================")
    out.append("")
    out.append("This run lowers each passage by lexical substitution only.")
    out.append("Sentence splitting, joining, and full-passage grammar rewrite were not used.")
    out.append("Phrases were enabled for this diagnostic (USE_PHRASES=true, ALLOW_UNREVIEWED_PHRASES=true).")
    out.append("Complete Cosmos word objects were reused. Missing objects were built at runtime.")
    out.append("Existing objects without phrases kept their stored senses and received runtime Qwen phrases.")
    out.append("Runtime objects were not written back to Cosmos.")
    out.append("The table for this run was the union of hard lemmas across the 7 passages.")
    out.append("Production loads only the current passage's above-target lemmas.")
    out.append("")
    out.append(f"Passages: 7")
    out.append(f"Cosmos objects reused as-is: {len(objects['cosmos_reused'])}")
    out.append(f"Cosmos objects reused and given runtime phrases: {len(objects['cosmos_plus_runtime_phrases'])}")
    out.append(f"Fully runtime-built objects: {len(objects['runtime_built'])}")
    out.append(f"Qwen calls: {objects['qwen_calls']}")
    out.append(f"Applied swaps across 7 passages: {total_swaps}")
    out.append("")
    out.append("EXECUTIVE SUMMARY")
    out.append("-----------------")
    out.append("Substitution alone did not bring any of the five story passages or the hard")
    out.append("business control into the target band. The easy primary control stayed in band")
    out.append("and was left unchanged. Most hard words were rejected before a replacement was")
    out.append("applied: missing usable synonyms, too few sense sentences, or low sense confidence.")
    out.append("A few accepted swaps changed meaning, including dish -> bag and spiraled -> turned.")
    out.append("Gray-zone fits were reverted because grammar repair currently returns the sentence unchanged.")
    out.append("")
    out.append("Passage results")
    out.append("---------------")
    for row in passage_summaries:
        out.append(f"{row['id']}: target {row['target']}")
        out.append(f"  {row['before']}")
        out.append(f"  {row['after']}")
        out.append(f"  grade change: {row['change']}")
        out.append("  swaps: " + (", ".join(row["swaps"]) if row["swaps"] else "(none)"))
        if row["skipped"]:
            skipped_words = ", ".join(f"{item['word']} (lemma {item['lemma']})" for item in row["skipped"])
            out.append(f"  hard words never considered: {skipped_words}")
        out.append("")
    out.append("Skip reasons after collapsing later-pass repeats")
    out.append("------------------------------------------------")
    for reason, count in all_reasons.most_common():
        out.append(f"  {reason}: {count}")
    out.append("")
    out.append("Word-object sources")
    out.append("-------------------")
    out.append("Reused from Cosmos: " + ", ".join(objects["cosmos_reused"]))
    out.append("Cosmos objects given runtime phrases: " + ", ".join(objects["cosmos_plus_runtime_phrases"]))
    out.append("Built at runtime: " + ", ".join(objects["runtime_built"]))
    out.append("")
    out.append("Notes")
    out.append("-----")
    out.append("- batch4-4 uses the recovered road-trip text (about 171 words). The original experiment text was 190 words.")
    out.append("- Start grade in each passage header is the pre-run /score result. Before/after grades are the swapper's own scores.")
    out.append("- Candidate POS comes from spaCy. Example: thrilling was tagged NOUN, so no adjective sense could be used.")
    out.append("- daunting was lemmatized to daunt, whose frequency grade is unknown, so it was never a candidate.")
    out.append("- protracted was lemmatized to protract and skipped the same way.")
    out.append("- dish -> bag used the uncommon sense 'an activity that you like'.")
    out.append("")

    for block in rebuilt_blocks:
        out.append("=" * 72)
        out.append(block.rstrip())
        out.append("")

    OUT.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")
    print("passages", len(rebuilt_blocks), "swaps", total_swaps)
    print("reasons", dict(all_reasons))


if __name__ == "__main__":
    main()
