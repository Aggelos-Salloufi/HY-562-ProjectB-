"""B1 data-then-type quotient summaries over the kit's full Parquet graph."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import platform
import time

from .context import cut_to_budget, summary_lines
from .tokens import COUNTER, count_tokens

RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"


class Components:
    """Union-find with a stable lexicographic representative."""
    def __init__(self):
        self.parent = {}

    def root(self, x):
        parent = self.parent
        parent.setdefault(x, x)
        while x != parent[x]:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def unite(self, a, b):
        a, b = sorted((self.root(a), self.root(b)))
        self.parent[b] = a


def weak_groups(signatures):
    components = Components()
    for outgoing, incoming, singleton in signatures:
        if outgoing and incoming and not singleton:
            components.unite(("out", outgoing), ("in", incoming))
    groups = []
    for outgoing, incoming, singleton in signatures:
        if singleton:
            key = ("vocabulary", singleton)
        elif outgoing or incoming:
            key = components.root(("out", outgoing) if outgoing else ("in", incoming))
        else:
            key = ("isolated", "")
        groups.append(key)
    return groups


def collapse(strong, parent):
    sizes, classes, props = Counter(), defaultdict(set), defaultdict(set)
    edges, attributes = Counter(), Counter()
    for n in strong["nodes"]:
        i = parent[n["id"]]
        sizes[i] += n["size"]
        classes[i].update(n["classes"])
        props[i].update(n["properties"])
    for e in strong["edges"]:
        edges[parent[e["source"]], e["property"], parent[e["target"]]] += e["count"]
    for a in strong["attributes"]:
        attributes[parent[a["node"]], a["property"], a["datatype"]] += a["count"]
    return {"kg": strong["kg"], "team": "B1", "kind": "weak",
            "nodes": [{"id": i, "classes": sorted(classes[i]), "properties": sorted(props[i]),
                       "size": sizes[i]} for i in sorted(sizes)],
            "edges": [{"source": s, "property": p, "target": t, "count": n}
                      for (s, p, t), n in sorted(edges.items())],
            "attributes": [{"node": i, "property": p, "datatype": dt, "count": n}
                           for (i, p, dt), n in sorted(attributes.items())]}


def build(spark, triples, kg):
    from pyspark import StorageLevel
    from pyspark.sql import functions as F
    # A graph is a set of triples; language/datatype distinguish equal lexical values.
    t = triples.select("s", "p", "o", "okind", "dt", "lang").distinct().persist(StorageLevel.DISK_ONLY)
    data = t.filter(F.col("p") != RDF_TYPE)
    links = data.filter(F.col("okind") != "literal")
    types = t.filter((F.col("p") == RDF_TYPE) & (F.col("okind") != "literal"))
    vocab = (t.select(F.col("p").alias("entity")).union(types.select(F.col("o").alias("entity")))
             .distinct().withColumn("vocab", F.lit(True)))
    # Connect properties co-occurring at a resource using a star rather than
    # all O(d^2) pairs. Outgoing and incoming property vocabularies are distinct.
    outgoing = data.select(F.col("s").alias("entity"), "p", F.lit("out").alias("side"))
    incoming = links.select(F.col("o").alias("entity"), "p", F.lit("in").alias("side"))
    isolated = types.select(F.col("s").alias("entity"), F.lit(None).cast("string").alias("p"),
                            F.lit("type").alias("side"))
    roles = (outgoing.union(incoming).union(isolated).groupBy("entity")
             .agg(*[F.sort_array(F.collect_set(F.when(F.col("side") == s, F.col("p")))).alias(s)
                    for s in ("out", "in")]).persist(StorageLevel.DISK_ONLY))
    sig = roles
    for side in ("out", "in"):
        pairs = roles.select(F.get(side, 0).alias("anchor"), F.explode(side).alias("p")).distinct()
        cc = Components()
        for row in pairs.toLocalIterator():
            cc.unite(row.anchor, row.p)
        lookup = spark.createDataFrame([(p, cc.root(p)) for p in cc.parent], f"anchor string, {side}Key string")
        sig = (sig.withColumn("anchor", F.get(side, 0)).join(F.broadcast(lookup), "anchor", "left")
               .drop("anchor", side))
    keys = ["outKey", "inKey", "vocabKey"]
    sig = (sig.join(F.broadcast(vocab), "entity", "left")
           .withColumn("vocabKey", F.when(F.col("vocab"), F.col("entity")))
           .fillna("", subset=keys).select("entity", *keys).persist(StorageLevel.DISK_ONLY))
    signatures = sorted(tuple(r) for r in sig.select(*keys).distinct().collect())
    ids = [f"n{i}" for i in range(1, len(signatures) + 1)]
    lookup = spark.createDataFrame([(*k, i) for k, i in zip(signatures, ids)],
                                   "outKey string, inKey string, vocabKey string, id string")
    members = sig.join(F.broadcast(lookup), keys).select("entity", "id").persist(StorageLevel.DISK_ONLY)
    nodes = {r.id: {"id": r.id, "size": r["count"], "classes": [], "properties": []}
             for r in members.groupBy("id").count().collect()}
    source = members.select(F.col("entity").alias("s"), F.col("id").alias("source"))
    target = members.select(F.col("entity").alias("o"), F.col("id").alias("target"))
    for r in types.join(source, "s").select("source", "o").distinct().toLocalIterator():
        nodes[r.source]["classes"].append(r.o)
    edge_counts = (links.select("s", "p", "o").join(source, "s").join(target, "o")
                   .groupBy("source", "p", "target").count())
    edges = [{"source": r.source, "property": r.p, "target": r.target, "count": r["count"]}
             for r in edge_counts.toLocalIterator()]
    attr_counts = (data.filter(F.col("okind") == "literal").select("s", "p", "dt").join(source, "s")
                   .groupBy("source", "p", "dt").count())
    attrs = [{"node": r.source, "property": r.p, "datatype": r.dt, "count": r["count"]}
             for r in attr_counts.toLocalIterator()]
    for e in edges:
        nodes[e["source"]]["properties"].append(e["property"])
    for a in attrs:
        nodes[a["node"]]["properties"].append(a["property"])
    for n in nodes.values():
        n["properties"] = sorted(set(n["properties"]))
        n["classes"].sort()
    strong = {"kg": kg, "team": "B1", "kind": "strong", "nodes": [nodes[i] for i in ids],
              "edges": sorted(edges, key=lambda e: (e["source"], e["property"], e["target"])),
              "attributes": sorted(attrs, key=lambda a: (a["node"], a["property"], a["datatype"]))}
    for frame in (members, sig, roles, t):
        frame.unpersist()
    return strong, signatures, ids


def export(path, summary):
    path.write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    lines = summary_lines(summary)
    metrics = {"nodes": len(summary["nodes"]), "edges": len(summary["edges"]),
               "attributes": len(summary["attributes"]), "bytes": path.stat().st_size,
               "tokens": count_tokens("\n".join(lines)), "budgets": {}}
    for budget in (500, 1000, 2000):
        prefix = cut_to_budget(lines, budget)
        nodes = sum(" = [" in line for line in prefix)
        metrics["budgets"][budget] = {"nodes": nodes, "edges": len(prefix) - nodes,
                                      "tokens": count_tokens("\n".join(prefix))}
    return metrics


def main():
    from pyspark.sql import SparkSession
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kg", choices=["orkg2023", "dblp2022", "toy"], required=True)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    out = args.out or Path("results/B1") / args.kg
    out.mkdir(parents=True, exist_ok=True)
    spark = (SparkSession.builder.appName("B1 quotient summaries")
             .config("spark.sql.shuffle.partitions", {"toy": "4", "orkg2023": "32", "dblp2022": "256"}[args.kg])
             .getOrCreate())
    spark.sparkContext.setLogLevel("WARN")
    try:
        start = time.monotonic()
        if args.kg == "toy":
            from .kgstats import load_triples
            triples = load_triples(spark, ["data/toy/kg.nt"])
        else:
            triples = spark.read.parquet(f"data/kg/{args.kg}/parquet")
        strong, signatures, ids = build(spark, triples, args.kg)
        metrics = {"spark": spark.version, "master": spark.sparkContext.master,
                   "driver_memory": spark.sparkContext.getConf().get("spark.driver.memory", "default"),
                   "shuffle_partitions": spark.conf.get("spark.sql.shuffle.partitions"),
                   "platform": platform.platform(), "token_counter": COUNTER, "summaries": {}}
        metrics["summaries"]["strong"] = export(out / "strong.json", strong)
        metrics["strong_seconds"] = time.monotonic() - start
        groups = weak_groups(signatures)
        labels = {k: f"n{i}" for i, k in enumerate(sorted(set(groups)), 1)}
        weak = collapse(strong, {i: labels[k] for i, k in zip(ids, groups)})
        metrics["summaries"]["weak"] = export(out / "weak.json", weak)
        metrics["seconds"] = time.monotonic() - start
        metrics["weak_additional_seconds"] = metrics["seconds"] - metrics["strong_seconds"]
        (out / "metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
        manifest = {v: ["--context", "summary", "--summary", (out / (v + ".json")).as_posix()]
                    for v in ("weak", "strong")}
        (out / "variants.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        print(json.dumps(metrics, indent=2))
    finally:
        spark.stop()


if __name__ == "__main__":
    main()
