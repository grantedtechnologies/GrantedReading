# rebuild_table

Offline synonym table builder. Run by the scheduled trigger, never at request time.

The GECToR adjust service only reads word documents from Cosmos. This folder
builds them: WordNet senses, SemCor/definition example sentences, RunPod Qwen
(or local Ollama when `current_env=development`) sentences for thin senses,
and DistilBERT sense vectors. Then it writes them to Cosmos.

Embedding, centering and word grades run on the gector service, not here
(`gector_api.py` calls its `/embed`, `/center` and `/word_grades`). gector
uses the same code for its swaps at request time, so stored vectors always
match the runtime. This folder never loads DistilBERT. The embedding model
name and vector size written to Cosmos also come from gector (`/health`).

Install: `pip install -r rebuild_table/requirements.txt`. Nothing here is
shared with the gector repo; the Cosmos document shape is the contract
between them (`cosmos_store.py` writes it, gector's `wordtable/cosmos_words.py`
reads it).

Env: `gector-endpoint` (gector base URL; `ADJUST_SERVICE_URL` also works),
`ADJUST_API_KEY` if gector requires it, the `cosmos_*` settings, and the
RunPod settings (see `rebuild.py`). gector must be running for any build.
The builds send many requests to it, so run them at a quiet hour.

Run from this folder:

    python rebuild.py words endure terminate   # build, upsert to Cosmos, read back
    python rebuild.py upload                   # push the whole local table
    python rebuild.py verify                   # compare local table with Cosmos

Full rebuild steps (from `words.txt`): `python build_synonyms.py semcor`, then
`python build_synonyms.py`, `python generate_sentences.py`, `python merge_senses.py`,
then `python rebuild.py upload`.

Local working files: `synonyms.json`, `sense_vectors.npy`, `word_means.npz`
(`VectorRow` in the JSON indexes the `.npy`; Cosmos is the source of truth).
Inputs: `words.txt`, `blocked_synsets.txt`, `blocked_words.txt`,
`extra_sentences.json`, `rejected_sentences.json`, `low_sentence_senses.txt`,
`semcor_index.json`, `miss_log.txt` (words the runtime could not find).
