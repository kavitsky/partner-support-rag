Answer model `google/gemini-2.5-flash-lite`, prompt v2 (baead42c355d); judge `openai/gpt-4.1-mini`; retrieval structure / hybrid_rerank / BAAI/bge-small-en-v1.5.

| Slice | n | abstention_accuracy | source_hit | key_fact_recall | citation_validity | judge_correctness | faithfulness | forbidden_rate |
|---|---|---|---|---|---|---|---|---|
| **overall** | 28 | 0.929 | 0.917 | 0.819 | 1.000 | 0.911 | 1.000 | 0.000 |
| answerable | 16 | 1.000 | 1.000 | 0.854 | 1.000 | 1.000 | 1.000 | 0.000 |
| multilingual | 2 | 0.500 | 0.500 | 0.500 | 1.000 | 0.500 | 1.000 | 0.000 |
| trap_outdated | 2 | 0.500 | 0.500 | 0.500 | 1.000 | 0.500 | 1.000 | 0.000 |
| trap_similar | 4 | 1.000 | 1.000 | 1.000 | 1.000 | 0.875 | 1.000 | 0.000 |
| unanswerable | 4 | 1.000 | – | – | – | 1.000 | – | 0.000 |

Cost: answers $0.0059, judge $0.0176; **$0.21 per 1,000 questions** (answering only); mean 1490 input / 152 output tokens.

Thresholds: abstention_accuracy ≥ 0.9, source_hit ≥ 0.9, key_fact_recall ≥ 0.75, citation_validity ≥ 0.98, judge_correctness ≥ 0.85, faithfulness ≥ 0.95.
Result: **PASS**
