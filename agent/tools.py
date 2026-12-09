"""search_docs over the index this repo already built. The retriever itself is not modified here."""

from __future__ import annotations

from agent.schemas import SearchArgs

# Chunks are already capped by the chunker. Cutting the passage again would hide the sentence the answer needs.
SEARCH_MODE = "hybrid_rerank"
SEARCH_K = 5


def search_docs(args: SearchArgs, retriever, remembered_doc_set: str | None = None, k: int = SEARCH_K) -> dict:
    """Search for k passages (default 5; block 4 reads `[agent] search_k` from config.toml and passes it). Fill doc_set from memory only when the model left it empty.

    remembered_doc_set is None until the memory step exists. The argument is here so that step can pass a value
    without changing this function. There is no memory file in this step.
    """
    from rag.search import Filters

    allowed = {"open_api", "booking_engine"}
    doc_set = args.doc_set
    if doc_set is None and remembered_doc_set in allowed:
        doc_set = remembered_doc_set
    hits = retriever.search(args.query, SEARCH_MODE, k, Filters(doc_set=doc_set))
    results = []
    for i, (chunk, _score) in enumerate(hits, start=1):
        results.append({
            "sid": f"S{i}",
            "title": chunk["title"],
            "section": chunk["section"],
            "url": chunk["url"],
            "updated_at": chunk["updated_at"],
            "passage": chunk["text"],
        })
    return {"results": results}
