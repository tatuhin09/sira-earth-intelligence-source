# Research context

Generate a JSON evidence packet from SIRA's indexed library and verified memory:

```bash
python sira.py research-context "SQLite indexing and database query performance"
```

With an [initialized local library](LOCAL_LIBRARY.md), the full question and up
to two short subqueries retrieve trusted excerpts through SQLite FTS5/BM25.
The existing memory resolver contributes only fresh claims that meet independent
provenance checks. Each item has a citation ID, verification status and source
provenance. A missing library is reported in the source status.

To include public reference or scholarly metadata, explicitly opt in to those
searches:

```bash
python sira.py research-context "SQLite indexing" --public-reference --public-papers --limit 8
```

These flags send only the original question to the corresponding public
providers through SIRA's existing capability broker and request limits.
Local excerpts and memory are not included in provider requests. Public
results are leads and may contain unverified descriptions. Citation IDs
identify evidence in this packet and do not certify a claim. The command
does not generate an answer or write results to verified memory.

Reciprocal rank fusion is adapted from the
[LlamaIndex query fusion retriever](https://github.com/run-llama/llama_index/blob/abf5e30743f8c2c46fce69c9a935091e10423fb9/llama-index-core/llama_index/core/retrievers/fusion_retriever.py)
under the [MIT license](third-party/llamaindex-mit.txt). Haystack's
[DocumentJoiner](https://docs.haystack.deepset.ai/docs/documentjoiner)
provides a reference for composing independent retrieval branches.
