"""Build the dated annotation data + session pool for the assignment-based full-scale round.

    python build_assignment_data.py PATH/TO/annotation_tool.db [--batch 20261228] [--per-region 15] [--seed 20261228]

Writes (nothing existing is modified):
  data/annotation_data/qwen3_<batch>_annotation_data.json    Qwen3 (best by WER), all 120 sessions
  data/annotation_data/gemma3n_<batch>_annotation_data.json  Gemma 3n (worst of the annotated models), all 120 sessions
  data/assignment_pool_<batch>.json                          which sessions are released to be assigned

Every error_id is regenerated (uuid5 of batch/model/old id): an annotation is upserted by (annotator, error_id), so reusing the
old ids would overwrite ratings saved under the old model names. Sessions that any real annotator (not the ANN001 test
account) already rated are never released. Released sessions are a seeded random draw, per region.
"""
import argparse, json, random, sqlite3, uuid
from pathlib import Path
import pandas as pd

HERE = Path(__file__).resolve().parent
REGION = {"UK-Dataset": "UK", "us_medical": "US", "med-convo-nig": "Africa", "afrispeech_medical": "Africa"}
SOURCES = {"qwen3": "qwen3_fixed", "gemma3n": "gemma3n"}          # new model -> existing data file


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("db"); ap.add_argument("--batch", default="20261228")
    ap.add_argument("--per-region", type=int, default=15); ap.add_argument("--seed", type=int, default=20261228)
    a = ap.parse_args()
    meta = pd.read_csv(HERE.parent / "data" / "final_120_sampled_medical_datasets.csv").set_index("utterance_id")
    rated = {r[0] for r in sqlite3.connect(a.db).execute("select distinct utterance_id from annotations where annotator_id != 'ANN001'")}
    region = {u: REGION[s] for u, s in meta.source.items()}
    pool, rng = [], random.Random(a.seed)
    for reg in ("UK", "US", "Africa"):
        ids = sorted(u for u in meta.index if region[u] == reg)
        cand = [u for u in ids if u not in rated]
        chosen = set(rng.sample(cand, a.per_region))
        for u in ids:
            pool.append({"utterance_id": u, "region": reg, "source": meta.loc[u].source, "released": u in chosen,
                         "reason": "released" if u in chosen else "already rated in an earlier round" if u in rated else "held back"})
    (HERE / "data" / f"assignment_pool_{a.batch}.json").write_text(json.dumps({"batch": a.batch, "seed": a.seed, "sessions": pool}, indent=1))
    for model, src in SOURCES.items():
        new = f"{model}_{a.batch}"
        items = json.loads((HERE / "data/annotation_data" / f"{src}_annotation_data.json").read_text())
        for it in items:
            it["model"] = new; it["region"] = region[it["utterance_id"]]
            for e in it["errors"]:
                e["error_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{new}/{it['utterance_id']}/{e['error_id']}"))
        (HERE / "data/annotation_data" / f"{new}_annotation_data.json").write_text(json.dumps(items))
        print(new, len(items), "sessions")
    df = pd.DataFrame(pool)
    print(df.groupby("region").released.agg(["size", "sum"]).rename(columns={"size": "sessions", "sum": "released"}))
    print("held back for earlier rating:", (df.reason == "already rated in an earlier round").sum())


if __name__ == "__main__":
    main()
