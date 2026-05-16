#!/usr/bin/env python3
"""Scalable local keyword deduplicator.

Reads keywords from a CSV/TXT file and outputs duplicate clusters as CSV:
  - primary_keyword
  - duplicates (comma-separated)

This script is designed for large keyword lists (for example, 40k+ rows)
without building a full NxN similarity matrix.
"""
from __future__ import annotations

import argparse
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import pandas as pd


CANDIDATE_KW_COLUMNS = [
    "keyword",
    "keywords",
    "query",
    "queries",
    "term",
    "search_term",
    "searchterm",
    "kw",
]
CANDIDATE_SV_COLUMNS = [
    "sv",
    "search_volume",
    "searchvolume",
    "volume",
    "msv",
]


@dataclass
class Row:
    keyword: str
    sv: float | None
    original_index: int


class DSU:
    def __init__(self, n: int):
        self.parent = list(range(n))
        self.rank = [0] * n

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        if self.rank[ra] < self.rank[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        if self.rank[ra] == self.rank[rb]:
            self.rank[ra] += 1
        return True


def _log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}")


def normalize_kw(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def choose_column(columns: Iterable[str], candidates: list[str]) -> str | None:
    by_lower = {c.strip().lower(): c for c in columns}
    for c in candidates:
        if c in by_lower:
            return by_lower[c]
    return None


def load_rows(input_path: Path, keyword_col: str | None, sv_col: str | None, no_header: bool) -> list[Row]:
    if input_path.suffix.lower() in {".txt", ".list"}:
        lines = input_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        rows = [Row(keyword=line.strip(), sv=None, original_index=i) for i, line in enumerate(lines) if line.strip()]
        if not rows:
            raise ValueError("No keywords found in TXT input.")
        return rows

    read_kwargs = {"dtype": str, "keep_default_na": False}
    if no_header:
        df = pd.read_csv(input_path, header=None, **read_kwargs)
        if df.empty:
            raise ValueError("Input CSV is empty.")
        kw_series = df.iloc[:, 0]
        sv_series = df.iloc[:, 1] if df.shape[1] > 1 else None
    else:
        df = pd.read_csv(input_path, **read_kwargs)
        if df.empty:
            raise ValueError("Input CSV is empty.")

        resolved_kw_col = keyword_col or choose_column(df.columns, CANDIDATE_KW_COLUMNS)
        if not resolved_kw_col:
            resolved_kw_col = df.columns[0]

        resolved_sv_col = sv_col or choose_column(df.columns, CANDIDATE_SV_COLUMNS)

        kw_series = df[resolved_kw_col]
        sv_series = df[resolved_sv_col] if resolved_sv_col else None

    rows: list[Row] = []
    for i, kw in enumerate(kw_series):
        kw_clean = str(kw).strip()
        if not kw_clean:
            continue

        sv_val: float | None = None
        if sv_series is not None:
            raw_sv = str(sv_series.iloc[i]).strip().replace(",", "")
            if raw_sv:
                try:
                    sv_val = float(raw_sv)
                except ValueError:
                    sv_val = None

        rows.append(Row(keyword=kw_clean, sv=sv_val, original_index=i))

    if not rows:
        raise ValueError("No non-empty keywords found in input.")

    return rows


def apply_exact_dedupe(rows: list[Row], dsu: DSU) -> int:
    seen: dict[str, int] = {}
    merges = 0
    for i, r in enumerate(rows):
        norm = normalize_kw(r.keyword)
        if norm in seen:
            if dsu.union(i, seen[norm]):
                merges += 1
        else:
            seen[norm] = i
    return merges


def normalize_vectors(vectors: np.ndarray) -> np.ndarray:
    import numpy as np

    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return vectors / norms


def lsh_candidate_pairs(
    vecs: np.ndarray,
    num_tables: int,
    bits_per_table: int,
    max_bucket: int,
    seed: int,
) -> Iterable[tuple[int, int]]:
    import numpy as np

    n, dim = vecs.shape
    if n < 2:
        return

    bit_weights = (1 << np.arange(bits_per_table, dtype=np.uint64))
    seen_pairs: set[int] = set()

    for t in range(num_tables):
        rng = np.random.default_rng(seed + t)
        proj = rng.standard_normal((dim, bits_per_table), dtype=np.float32)
        signs = (vecs @ proj) >= 0
        codes = np.sum(signs.astype(np.uint64) * bit_weights, axis=1)

        order = np.argsort(codes, kind="mergesort")
        sorted_codes = codes[order]

        start = 0
        while start < n:
            end = start + 1
            code = sorted_codes[start]
            while end < n and sorted_codes[end] == code:
                end += 1

            bucket = order[start:end]
            bucket_size = len(bucket)
            if 2 <= bucket_size <= max_bucket:
                for i_pos in range(bucket_size - 1):
                    i = int(bucket[i_pos])
                    for j_pos in range(i_pos + 1, bucket_size):
                        j = int(bucket[j_pos])
                        a, b = (i, j) if i < j else (j, i)
                        key = a * n + b
                        if key in seen_pairs:
                            continue
                        seen_pairs.add(key)
                        yield a, b

            start = end


def apply_semantic_dedupe(
    rows: list[Row],
    dsu: DSU,
    threshold: float,
    model_name: str,
    num_tables: int,
    bits_per_table: int,
    max_bucket: int,
    seed: int,
) -> tuple[int, int]:
    try:
        import numpy as np
        from fastembed import TextEmbedding
    except ModuleNotFoundError as e:
        raise RuntimeError(
            "Semantic dedupe requires numpy + fastembed. Install with: pip install -r requirements.txt"
        ) from e

    texts = [r.keyword.strip() for r in rows]
    _log(f"Loading embedding model: {model_name}")
    model = TextEmbedding(model_name=model_name)

    _log(f"Embedding {len(texts)} keywords...")
    vecs = np.array(list(model.embed(texts)), dtype=np.float32)
    vecs = normalize_vectors(vecs)

    _log("Generating LSH candidate pairs...")
    pairs_scored = 0
    merges = 0

    for i, j in lsh_candidate_pairs(
        vecs=vecs,
        num_tables=num_tables,
        bits_per_table=bits_per_table,
        max_bucket=max_bucket,
        seed=seed,
    ):
        pairs_scored += 1
        sim = float(np.dot(vecs[i], vecs[j]))
        if sim >= threshold and dsu.union(i, j):
            merges += 1

    return pairs_scored, merges


def build_cluster_rows(rows: list[Row], dsu: DSU) -> list[dict[str, str]]:
    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(len(rows)):
        groups[dsu.find(i)].append(i)

    out: list[dict[str, str]] = []
    for members in groups.values():
        if len(members) < 2:
            continue

        members.sort(key=lambda i: (-(rows[i].sv or 0.0), rows[i].original_index))
        primary = rows[members[0]].keyword
        duplicates = [rows[i].keyword for i in members[1:]]
        out.append({"primary_keyword": primary, "duplicates": ", ".join(duplicates)})

    out.sort(key=lambda r: r["primary_keyword"].lower())
    return out


def build_mapping_rows(rows: list[Row], dsu: DSU) -> list[dict[str, str]]:
    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(len(rows)):
        groups[dsu.find(i)].append(i)

    out: list[dict[str, str]] = []
    for members in groups.values():
        members.sort(key=lambda i: (-(rows[i].sv or 0.0), rows[i].original_index))
        primary = rows[members[0]].keyword
        for i in members:
            out.append({
                "keyword": rows[i].keyword,
                "primary_keyword": primary,
                "is_primary": str(i == members[0]).lower(),
            })

    out.sort(key=lambda r: (r["primary_keyword"].lower(), r["is_primary"], r["keyword"].lower()))
    return out


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Scalable keyword deduplicator CLI")
    p.add_argument("--input", required=True, help="Input CSV or TXT path")
    p.add_argument("--output", default="keyword_duplicates.csv", help="Output CSV path")
    p.add_argument("--output-mapping", default="", help="Optional keyword->primary mapping CSV path")

    p.add_argument("--keyword-col", default="", help="Keyword column name (CSV)")
    p.add_argument("--sv-col", default="", help="Search volume column name (CSV)")
    p.add_argument("--no-header", action="store_true", help="Treat CSV as headerless")

    p.add_argument("--exact", action="store_true", default=True, help="Enable exact duplicate clustering")
    p.add_argument("--no-exact", action="store_true", help="Disable exact duplicate clustering")

    p.add_argument("--semantic", action="store_true", default=True, help="Enable semantic duplicate clustering")
    p.add_argument("--no-semantic", action="store_true", help="Disable semantic duplicate clustering")
    p.add_argument("--threshold", type=float, default=0.82, help="Cosine similarity threshold")

    p.add_argument("--model", default="BAAI/bge-small-en-v1.5", help="fastembed model name")
    p.add_argument("--lsh-tables", type=int, default=12, help="Number of LSH tables")
    p.add_argument("--lsh-bits", type=int, default=14, help="Bits per LSH table")
    p.add_argument("--max-bucket", type=int, default=220, help="Skip LSH buckets larger than this")
    p.add_argument("--seed", type=int, default=42, help="RNG seed for LSH projections")

    return p.parse_args()


def main() -> int:
    args = parse_args()
    input_path = Path(args.input)
    output_path = Path(args.output)

    check_exact = args.exact and not args.no_exact
    check_semantic = args.semantic and not args.no_semantic
    if not check_exact and not check_semantic:
        raise SystemExit("Enable at least one method: exact or semantic.")

    t0 = time.time()
    rows = load_rows(
        input_path=input_path,
        keyword_col=args.keyword_col or None,
        sv_col=args.sv_col or None,
        no_header=args.no_header,
    )
    _log(f"Loaded {len(rows)} keywords")

    dsu = DSU(len(rows))

    if check_exact:
        merges = apply_exact_dedupe(rows, dsu)
        _log(f"Exact dedupe merges: {merges}")

    if check_semantic and len(rows) >= 2:
        pairs_scored, merges = apply_semantic_dedupe(
            rows=rows,
            dsu=dsu,
            threshold=args.threshold,
            model_name=args.model,
            num_tables=args.lsh_tables,
            bits_per_table=args.lsh_bits,
            max_bucket=args.max_bucket,
            seed=args.seed,
        )
        _log(f"Semantic candidate pairs scored: {pairs_scored}")
        _log(f"Semantic merges: {merges}")

    cluster_rows = build_cluster_rows(rows, dsu)
    out_df = pd.DataFrame(cluster_rows, columns=["primary_keyword", "duplicates"])
    out_df.to_csv(output_path, index=False)

    total_dupes = 0 if out_df.empty else int(out_df["duplicates"].fillna("").map(lambda x: 0 if not x else len([p for p in x.split(",") if p.strip()])).sum())
    _log(f"Wrote {len(out_df)} clusters to {output_path}")
    _log(f"Keywords flagged as duplicates: {total_dupes}")

    if args.output_mapping:
        mapping_rows = build_mapping_rows(rows, dsu)
        map_df = pd.DataFrame(mapping_rows, columns=["keyword", "primary_keyword", "is_primary"])
        map_path = Path(args.output_mapping)
        map_df.to_csv(map_path, index=False)
        _log(f"Wrote keyword mapping to {map_path}")

    _log(f"Done in {time.time() - t0:.2f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
