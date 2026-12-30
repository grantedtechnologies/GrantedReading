"""Slim the raw swap report for the CEO.

Drops the candidate dump, passage sentences, table source, chosen sense,
phrase status, and words that have no synonyms, neighbors, or phrases.
Keeps before/after text plus the synonym and phrase lists on swapped and
not-swapped words.
"""

from __future__ import annotations

import re
from pathlib import Path

RAW = Path("/Users/k2/Desktop/GrantedReading/.swap_report_work/swap_substitution_report.raw.txt")
OUT = Path("/Users/k2/Desktop/GrantedReading/swap_substitution_report.txt")


def split_passages(text):
    marker = "========================================================================\n"
    parts = text.split(marker)
    blocks = []
    for i in range(1, len(parts), 2):
        title = parts[i].strip()
        body = parts[i + 1] if i + 1 < len(parts) else ""
        blocks.append((title, body))
    return blocks


def section(body, start, end_markers):
    start_at = body.find(start)
    if start_at < 0:
        return ""
    rest = body[start_at + len(start) :]
    ends = [rest.find(m) for m in end_markers if rest.find(m) >= 0]
    cut = min(ends) if ends else len(rest)
    return rest[:cut].strip("\n")


def nonempty(value):
    value = (value or "").strip()
    return bool(value) and value != "(none)"


def parse_candidates(block):
    by_word = {}
    by_lemma = {}
    current = None
    for line in block.splitlines():
        if line.startswith("- ") and "lemma=" in line:
            if current:
                store_candidate(current, by_word, by_lemma)
            match = re.match(r"- (\S+)\s+lemma=(\S+)", line)
            current = {
                "word": match.group(1) if match else line[2:].split()[0],
                "lemma": match.group(2) if match else "",
                "definition": "",
                "synonyms": "",
                "neighbors": "",
                "phrases": "",
            }
            continue
        if current is None:
            continue
        if line.startswith("  definition:"):
            current["definition"] = line.split(":", 1)[1].strip()
        elif line.startswith("  synonyms:"):
            current["synonyms"] = line.split(":", 1)[1].strip()
        elif line.startswith("  neighbor synonyms:"):
            current["neighbors"] = line.split(":", 1)[1].strip()
        elif line.startswith("  phrase synonyms:"):
            current["phrases"] = line.split(":", 1)[1].strip()
    if current:
        store_candidate(current, by_word, by_lemma)
    return by_word, by_lemma


def store_candidate(item, by_word, by_lemma):
    by_word.setdefault(item["word"].lower(), []).append(item)
    if item["lemma"]:
        by_lemma.setdefault(item["lemma"].lower(), []).append(item)


def lookup(word, lemma, by_word, by_lemma, definition="", synonym=""):
    hits = []
    for key in (word, lemma):
        if not key:
            continue
        hits.extend(by_word.get(key.lower()) or [])
        hits.extend(by_lemma.get(key.lower()) or [])
    # Unique while preserving order.
    unique = []
    seen = set()
    for hit in hits:
        marker = id(hit)
        if marker in seen:
            continue
        seen.add(marker)
        unique.append(hit)
    if definition:
        matched = [hit for hit in unique if hit.get("definition") == definition]
        if matched:
            unique = matched
    if synonym:
        stem = synonym.lower().split()[0]
        with_syn = [
            hit
            for hit in unique
            if stem in (hit.get("synonyms") or "").lower()
            or stem in (hit.get("neighbors") or "").lower()
            or stem in (hit.get("phrases") or "").lower()
        ]
        if with_syn:
            unique = with_syn
    for hit in unique:
        if has_replacements(hit):
            return hit
    if unique:
        return unique[0]
    return {
        "word": word,
        "lemma": lemma or word,
        "definition": "",
        "synonyms": "",
        "neighbors": "",
        "phrases": "",
    }


def has_replacements(info):
    return nonempty(info.get("synonyms")) or nonempty(info.get("neighbors")) or nonempty(info.get("phrases"))


def parse_swapped(block):
    items = []
    current = None
    for line in block.splitlines():
        if line.startswith("- ") and " -> " in line:
            if current:
                items.append(current)
            left, right = line[2:].split(" -> ", 1)
            current = {"word": left.strip(), "synonym": right.strip(), "definition": "", "scores": ""}
        elif current is not None:
            if line.startswith("  definition:"):
                current["definition"] = line.split(":", 1)[1].strip()
            elif line.startswith("  source="):
                current["scores"] = line.strip()
    if current:
        items.append(current)
    return items


def parse_not_swapped(block):
    items = []
    current = None
    for line in block.splitlines():
        if line.startswith("- "):
            if current:
                items.append(current)
            match = re.match(r"- (\S+)\s+lemma=(\S+)", line)
            current = {
                "word": match.group(1) if match else line[2:].split()[0],
                "lemma": match.group(2) if match else "",
                "definition": "",
                "reason": "",
                "explanation": "",
                "tried": [],
            }
        elif current is not None:
            if line.startswith("  definition:"):
                current["definition"] = line.split(":", 1)[1].strip()
            elif line.startswith("  reason:"):
                current["reason"] = line.split(":", 1)[1].strip()
            elif line.startswith("  explanation:"):
                current["explanation"] = line.split(":", 1)[1].strip()
            elif line.startswith("  tried "):
                current["tried"].append(line.strip())
    if current:
        items.append(current)
    unique = []
    seen = set()
    for item in items:
        key = (item["word"].lower(), item["lemma"].lower(), item["reason"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def add_table_lists(lines, info):
    if nonempty(info.get("synonyms")):
        lines.append(f"  synonyms: {info['synonyms']}")
    if nonempty(info.get("neighbors")):
        lines.append(f"  neighbors: {info['neighbors']}")
    if nonempty(info.get("phrases")):
        lines.append(f"  phrases: {info['phrases']}")


def main():
    raw = RAW.read_text(encoding="utf-8")
    blocks = split_passages(raw)
    out = []
    out.append("SWAP-ONLY CURRENT STATE REPORT")
    out.append("==============================")
    out.append("")
    out.append("Substitution only. No sentence split, join, or full-passage grammar rewrite.")
    out.append("Phrases were enabled. Complete Cosmos objects were reused; missing words were built at runtime.")
    out.append("Runtime objects were not written back to Cosmos.")
    out.append("Words with no synonyms, neighbors, or phrases are omitted.")
    out.append("")

    kept_swaps = 0
    kept_skips = 0
    dropped_skips = 0

    for title, body in blocks:
        before_text = section(body, "BEFORE\n------\n", ["AFTER"])
        after_text = section(body, "AFTER\n-----\n", ["CANDIDATE WORDS CONSIDERED FOR SWAP"])
        candidates = section(
            body,
            "CANDIDATE WORDS CONSIDERED FOR SWAP\n-----------------------------------\n",
            ["WORDS THAT WERE SWAPPED"],
        )
        swapped_raw = section(
            body,
            "WORDS THAT WERE SWAPPED\n-----------------------\n",
            ["WORDS THAT WERE NOT SWAPPED"],
        )
        not_swapped_raw = section(
            body,
            "WORDS THAT WERE NOT SWAPPED\n---------------------------\n",
            ["HARD WORDS WITH NO USABLE TABLE ENTRY AT SWAP TIME"],
        )
        by_word, by_lemma = parse_candidates(candidates)
        swapped = parse_swapped(swapped_raw)
        not_swapped = parse_not_swapped(not_swapped_raw)

        meta = []
        for line in body.splitlines():
            if line.startswith("BEFORE"):
                break
            if line.strip() and not line.startswith("="):
                meta.append(line)

        out.append("=" * 72)
        out.append(title)
        out.append("=" * 72)
        out.extend(meta)
        out.append("")
        out.append("BEFORE")
        out.append("------")
        out.append(before_text)
        out.append("")
        out.append("AFTER")
        out.append("-----")
        out.append(after_text)
        out.append("")
        out.append("WORDS THAT WERE SWAPPED")
        out.append("-----------------------")
        shown_swaps = 0
        for item in swapped:
            info = lookup(
                item["word"],
                item["word"],
                by_word,
                by_lemma,
                definition=item["definition"],
                synonym=item["synonym"],
            )
            definition = item["definition"] or info.get("definition") or ""
            out.append(f"- {item['word']} -> {item['synonym']}")
            if definition:
                out.append(f"  definition: {definition}")
            add_table_lists(out, info)
            if item["scores"]:
                out.append(f"  {item['scores']}")
            shown_swaps += 1
            kept_swaps += 1
        if not shown_swaps:
            out.append("  (none)")
        out.append("")
        out.append("WORDS THAT WERE NOT SWAPPED")
        out.append("---------------------------")
        shown_skips = 0
        for item in not_swapped:
            info = lookup(
                item["word"],
                item["lemma"],
                by_word,
                by_lemma,
                definition=item["definition"],
            )
            if not has_replacements(info):
                dropped_skips += 1
                continue
            definition = item["definition"] or info.get("definition") or ""
            out.append(f"- {item['word']}")
            if definition:
                out.append(f"  definition: {definition}")
            add_table_lists(out, info)
            if item["reason"]:
                out.append(f"  reason: {item['reason']}")
            if item["explanation"] and item["explanation"] != item["reason"]:
                out.append(f"  explanation: {item['explanation']}")
            for tried in item["tried"]:
                out.append(f"  {tried}")
            shown_skips += 1
            kept_skips += 1
        if not shown_skips:
            out.append("  (none)")
        out.append("")

    OUT.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes, {OUT.read_text().count(chr(10))+1} lines)")
    print(f"kept swaps={kept_swaps} kept skips={kept_skips} dropped skips with no replacements={dropped_skips}")


if __name__ == "__main__":
    main()
