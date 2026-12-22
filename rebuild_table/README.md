# rebuild_table

Offline synonym table builder. Run by the scheduled trigger, never at request time.

The GECToR adjust service only reads word documents from Cosmos. This folder
builds them: WordNet senses, SemCor/definition example sentences, RunPod Qwen
(or local Ollama when `current_env=development`) sentences for thin senses,
and DistilBERT sense vectors. Then it writes them to Cosmos.

Needs the shared package (`pip install -e /path/to/granted-shared`), which
holds the embedding code (`granted_shared.vectors`) the runtime also uses.
The two sides must embed the same way, or sense matching breaks.

Run from this folder:

    python rebuild.py words endure terminate   # build, upsert to Cosmos, read back
    python rebuild.py upload                   # push the whole local table
    python rebuild.py verify                   # compare local table with Cosmos

Full rebuild steps (from `words.txt`): `python build_synonyms.py semcor`, then
`python build_synonyms.py`, `python generate_sentences.py`, `python merge_senses.py`,
then `python rebuild.py upload`.

Local working files: `synonyms.json`, `sense_vectors.npy`, `word_means.npz`
(the binaries are gitignored; Cosmos is the source of truth).
Inputs: `words.txt`, `blocked_synsets.txt`, `blocked_words.txt`,
`extra_sentences.json`, `rejected_sentences.json`, `low_sentence_senses.txt`,
`semcor_index.json`, `miss_log.txt` (words the runtime could not find).
