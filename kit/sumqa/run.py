"""Generate SPARQL for every question of a benchmark with one context setting, run it, save it.

Examples
  # baselines (every team runs these first)
  python -m sumqa.run --bench data/benchmarks/sciqa_test.gold.jsonl --kg orkg2023 \
      --context ontology --budget 1000 --model ollama:qwen2.5-coder:7b --team B1
  python -m sumqa.run ... --context retrieval --budget 1000 ...
  # a summary (B1, B2)
  python -m sumqa.run ... --context summary --summary runs/B1/strong_orkg.json --variant strong
  # question-specific lines (B3)
  python -m sumqa.run ... --context lines --lines runs/B3/slices_sciqa_1000.jsonl --variant slice

Output: runs/<team>/<bench>__<variant>__<budget>__<model>.jsonl, one record per question.
Score it with sumqa.score.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import time
import requests

from .cache import DiskCache
from .common import prefix_block, read_jsonl, sha, write_jsonl
from .context import BM25, load_schema, ontology_context, retrieval_context, summary_context
from .llm import LLM, BudgetExceeded, compatible_completion, extract_sparql
from .sparql import SparqlClient
from .tokens import COUNTER, count_tokens

KG_INFO = {
    "orkg2023": {"name": "the Open Research Knowledge Graph (ORKG), dump of 14 February 2023",
                 "prefixes": ["orkgr", "orkgc", "orkgp", "rdf", "rdfs", "xsd"], "endpoint_env": "ORKG_ENDPOINT",
                 "schema": "data/kg/orkg2023/schema_elements.jsonl", "shots": "data/benchmarks/sciqa_train.jsonl"},
    "dblp2022": {"name": "the dblp computer science bibliography KG (2022-08 release)",
                 "prefixes": ["dblp", "rdf", "rdfs", "xsd"], "endpoint_env": "DBLP_ENDPOINT",
                 "schema": "data/kg/dblp2022/schema_elements.jsonl", "shots": "data/benchmarks/dblpquad_train.jsonl"},
    "toy": {"name": "a toy KG about people, cities and films", "prefixes": ["ex", "exr", "rdf", "rdfs", "xsd"],
            "endpoint_env": "TOY_ENDPOINT", "schema": "data/toy/schema_elements.jsonl", "shots": None},
}

SYSTEM = ("You translate questions into SPARQL queries over {kg}. "
          "Use only classes and properties that appear in the schema information. "
          "Answer with a single SPARQL query in a ```sparql code block and nothing else.")

USER = """Prefixes you can use:
{prefixes}

Schema information:
{context}
{shots}
Question: {question}
Entities mentioned in the question: {entities}
SPARQL:"""


def few_shots(path: str | None, k: int) -> str:
    if not path or k == 0 or not os.path.exists(path):
        return ""
    rows = list(read_jsonl(path))
    ex = random.Random(562).sample(rows, min(k, len(rows)))
    parts = [f"Question: {r['question']}\nSPARQL:\n```sparql\n{r['sparql']}\n```" for r in ex]
    return "\nExamples (from other questions):\n" + "\n\n".join(parts) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bench", required=True, help="a *.gold.jsonl file")
    ap.add_argument("--kg", required=True, choices=sorted(KG_INFO))
    ap.add_argument("--context", required=True, choices=["none", "ontology", "retrieval", "summary", "lines"])
    ap.add_argument("--summary")
    ap.add_argument("--lines")
    ap.add_argument("--schema", help="schema_elements.jsonl (default per KG)")
    ap.add_argument("--budget", type=int, default=1000, help="context tokens; 0 = no limit")
    ap.add_argument("--model", required=True)
    ap.add_argument("--shots", type=int, default=3)
    ap.add_argument("--team", default="BASE")
    ap.add_argument("--variant", default=None, help="name of the setting in the results (default: --context)")
    ap.add_argument("--endpoint", default=None)
    ap.add_argument("--limit", type=int, default=0, help="only the first N questions (for tests)")
    ap.add_argument("--price-in", type=float, default=0.0)
    ap.add_argument("--price-out", type=float, default=0.0)
    ap.add_argument("--out", default=None)
    ap.add_argument("--resume", action="store_true", help="save and reuse each completed prediction")
    ap.add_argument("--cache-only", action="store_true", help="recover matching predictions from local caches only")
    a = ap.parse_args()

    info = KG_INFO[a.kg]
    budget = a.budget or None
    variant = a.variant or a.context
    endpoint = a.endpoint or os.environ.get(info["endpoint_env"])
    if not endpoint:
        raise SystemExit(f"set --endpoint or ${info['endpoint_env']}")
    qs = list(read_jsonl(a.bench))[: a.limit or None]

    schema = index = fixed = per_q = None
    if a.context in ("ontology", "retrieval"):
        schema = load_schema(a.schema or info["schema"])
        if a.context == "ontology":
            fixed = ontology_context(schema, budget)
        else:
            index = BM25([e["text"] for e in schema])
    elif a.context == "summary":
        fixed = summary_context(a.summary, budget)
    elif a.context == "lines":
        from .context import cut_to_budget
        per_q = {r["id"]: cut_to_budget(r["lines"], budget) for r in read_jsonl(a.lines)}
    elif a.context == "none":
        fixed = []

    llm = LLM(a.model, price_in=a.price_in, price_out=a.price_out)
    kg = SparqlClient(endpoint)
    shots = few_shots(info["shots"], a.shots)
    bench = os.path.basename(a.bench).split(".")[0]
    model_tag = re.sub(r"[^A-Za-z0-9.]+", "-", a.model)
    out = a.out or f"runs/{a.team}/{bench}__{variant}__{a.budget}__{model_tag}.jsonl"
    progress = (DiskCache(f"cache/progress/{sha(os.path.abspath(out))}.sqlite")
                if a.resume or a.cache_only else None)
    system = SYSTEM.format(kg=info["name"])
    rows = []
    restored = 0
    pending = []
    consecutive_timeouts = 0
    t_start = time.time()
    for i, q in enumerate(qs):
        if fixed is not None:
            lines = fixed
        elif per_q is not None:
            lines = per_q.get(q["id"], [])
        else:
            words = q["question"] + " " + " ".join(e.rsplit("/", 1)[-1].replace("_", " ") for e in q["entities"])
            lines = retrieval_context(schema, index, words, budget)
        context = "\n".join(lines) if lines else "(none)"
        user = USER.format(prefixes=prefix_block(info["prefixes"]), context=context, shots=shots,
                           question=q["question"], entities=", ".join(f"<{e}>" for e in q["entities"]) or "(none)")
        if progress:
            key = sha(json.dumps([a.model, system, user, endpoint, q, a.team, variant, a.kg, bench,
                                  a.budget, a.context, a.shots, COUNTER], sort_keys=True))
            saved = progress.get(key)
            if saved is not None and (llm.kind != "ollama" or compatible_completion(saved)):
                rows.append(saved)
                restored += 1
                if (i + 1) % 25 == 0 and not a.cache_only:
                    print(f"{i+1}/{len(qs)} questions, {restored} restored from disk", flush=True)
                continue
        try:
            gen = llm.cached(system, user) if a.cache_only else llm.generate(system, user, record=q)
            if gen is None:
                continue
            consecutive_timeouts = 0
        except requests.ReadTimeout as error:
            if not a.resume or llm.kind != "ollama":
                raise
            pending.append(q["id"])
            consecutive_timeouts += 1
            print(f"Deferring {q['id']} after Ollama timed out. Its prediction is still pending.", flush=True)
            if consecutive_timeouts >= 2:
                raise SystemExit("Two successive generation requests timed out. Check Ollama and resume this stage.") from error
            continue
        except requests.RequestException as error:
            raise SystemExit(f"Generation stopped at question {i+1}/{len(qs)} ({q['id']}): {error}") from error
        except BudgetExceeded as e:
            if progress:
                raise SystemExit(f"Run paused: {e}") from e
            print(f"stopped: {e}")
            break
        sparql = extract_sparql(gen["text"])
        if sparql:
            res = kg.cached(sparql) if a.cache_only else kg.query(sparql)
            if res is None:
                continue
        else:
            res = {"ok": False, "answers": [], "error": "no query in the answer"}
        rows.append({
            "id": q["id"], "question": q["question"], "team": a.team, "variant": variant, "context": a.context,
            "budget": a.budget, "model": a.model, "shots": a.shots, "kg": a.kg, "benchmark": bench,
            "context_lines": len(lines), "context_tokens": count_tokens(context), "token_counter": COUNTER,
            "prompt_tokens": gen.get("prompt_tokens"), "completion_tokens": gen.get("completion_tokens"),
            "done_reason": gen.get("done_reason"), "max_output_tokens": gen.get("max_output_tokens"),
            "llm_seconds": gen.get("seconds"), "cached": gen.get("cached"),
            "pred_sparql": sparql, "raw": gen["text"][:4000],
            "ok": res["ok"], "error": res["error"], "answers": res["answers"][:2000],
            "gold_sparql": q["sparql"], "gold_answers": q["gold_answers"],
        })
        if progress:
            progress.put(key, rows[-1])
        if (i + 1) % 25 == 0 and not a.cache_only:
            print(f"{i+1}/{len(qs)} questions, {restored} restored from disk, {time.time() - t_start:.0f}s", flush=True)
    if progress:
        progress.close()
    llm.close()
    kg.close()
    if a.cache_only:
        print(f"{len(rows)}/{len(qs)} completed predictions available for resume.")
        return
    if pending:
        print(f"{len(rows)}/{len(qs)} saved; resume to retry: {', '.join(pending)}", flush=True)
        raise SystemExit(75)
    write_jsonl(out + ".tmp", rows)
    with open(out + ".context.json.tmp", "w") as f:
        json.dump({"lines": fixed} if fixed is not None else {"per_question": a.context}, f)
    os.replace(out + ".context.json.tmp", out + ".context.json")
    os.replace(out + ".tmp", out)
    print(f"{len(rows)} predictions -> {out}")


if __name__ == "__main__":
    main()
