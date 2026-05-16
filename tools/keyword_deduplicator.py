"""
Keyword Deduplicator.

Accepts a pasted keyword list (one per line, optionally "keyword,sv") and
groups semantically or exactly duplicate keywords into clusters. Outputs a
two-column CSV:
  - primary_keyword  : the best keyword in each cluster (highest SV, or
                       first in the pasted list when SV is not supplied)
  - duplicates       : comma-separated list of the other keywords in the cluster
"""
from __future__ import annotations

import re
import streamlit as st
import pandas as pd

from src.core.semantic import get_embedding_model


# ---------------------------------------------------------------------------
# Input parsing
# ---------------------------------------------------------------------------

def _parse_input(text: str) -> tuple[list[str], list[float | None]]:
    """
    Parses a multiline string of keywords with optional search volume.

    Accepted formats per line:
      keyword
      keyword, 5000
      keyword\t5000
    """
    keywords: list[str] = []
    svs: list[float | None] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        # Try tab-separated first, then trailing comma+number
        for sep in ("\t", ","):
            parts = line.rsplit(sep, 1)
            if len(parts) == 2:
                candidate_sv = parts[1].strip().replace(",", "")
                try:
                    sv = float(candidate_sv)
                    keywords.append(parts[0].strip())
                    svs.append(sv)
                    break
                except ValueError:
                    pass
        else:
            keywords.append(line)
            svs.append(None)

    return keywords, svs


# ---------------------------------------------------------------------------
# Clustering
# ---------------------------------------------------------------------------

def _complete_linkage_clusters(sim: list, threshold: float, n: int) -> list[list[int]]:
    """
    Complete-linkage clustering: two groups only merge when EVERY cross-pair
    meets the threshold. Prevents the 'chaining' problem of single-linkage where
    A≈B and B≈C forces A and C into one cluster even if they aren't similar.
    """
    # Process pairs highest-similarity first; merge only when the minimum
    # similarity across ALL members of the two candidate clusters is >= threshold.
    cluster_of: list[int] = list(range(n))
    clusters: dict[int, list[int]] = {i: [i] for i in range(n)}

    pairs = sorted(
        ((float(sim[i, j]), i, j) for i in range(n) for j in range(i + 1, n)),
        reverse=True,
    )

    for sim_val, i, j in pairs:
        if sim_val < threshold:
            break
        ci, cj = cluster_of[i], cluster_of[j]
        if ci == cj:
            continue
        members_i, members_j = clusters[ci], clusters[cj]
        # Only merge if all cross-pairs also meet the threshold
        if all(float(sim[a, b]) >= threshold for a in members_i for b in members_j):
            for k in members_j:
                cluster_of[k] = ci
            clusters[ci] = members_i + members_j
            del clusters[cj]

    return [m for m in clusters.values() if len(m) >= 2]


def _build_clusters(
    keywords: list[str],
    svs: list[float | None],
    check_exact: bool,
    check_semantic: bool,
    threshold: float,
) -> list[dict]:
    """
    Returns one dict per cluster that has 2+ members:
      {primary_keyword, duplicates: list[str]}
    Primary is chosen by: highest SV → earliest position as tiebreaker.
    Uses complete-linkage to avoid chaining.
    """
    import numpy as np

    n = len(keywords)
    normalized = [re.sub(r"\s+", " ", k.strip().lower()) for k in keywords]

    # Build similarity matrix (identity if semantic check is off)
    sim: np.ndarray = np.eye(n, dtype=np.float32)
    if check_semantic and n >= 2:
        model = get_embedding_model()
        vecs = np.array(list(model.embed([k.strip() for k in keywords])), dtype=np.float32)
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        vecs /= norms
        sim = vecs @ vecs.T

    # Force similarity = 1.0 for exact duplicates so they always cluster
    if check_exact:
        seen: dict[str, int] = {}
        for i, norm in enumerate(normalized):
            if norm in seen:
                sim[seen[norm], i] = sim[i, seen[norm]] = 1.0
            else:
                seen[norm] = i

    grouped = _complete_linkage_clusters(sim, threshold, n)

    clusters = []
    for members in grouped:
        if len(members) < 2:
            continue
        # Sort: highest SV first, then earliest index
        members.sort(key=lambda i: (-(svs[i] or 0), i))
        primary_idx = members[0]
        dup_indices = members[1:]
        clusters.append({
            "primary_keyword": keywords[primary_idx],
            "duplicates": [keywords[i] for i in dup_indices],
        })

    # Sort clusters by primary keyword alphabetically for a stable output
    clusters.sort(key=lambda c: c["primary_keyword"].lower())
    return clusters


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------

def render_keyword_deduplicator() -> None:
    st.header("🔍 Keyword Deduplicator")
    st.markdown(
        "Paste a list of keywords (one per line). The tool groups exact and semantic "
        "duplicates into clusters and identifies the **primary** keyword for each cluster "
        "(highest search volume, or first in your list). "
        "Download the result as a two-column CSV ready to paste into a sheet."
    )

    # --- Sidebar ---
    with st.sidebar:
        st.markdown("---")
        st.subheader("⚙️ Keyword Deduplicator")
        st.caption("Toggle checks")
        check_exact = st.checkbox("Exact duplicates", value=True, key="kd_exact")
        check_semantic = st.checkbox("Semantic duplicates (fastembed)", value=True, key="kd_semantic")
        semantic_threshold = 0.82
        if check_semantic:
            semantic_threshold = st.slider(
                "Similarity threshold",
                min_value=0.60,
                max_value=0.98,
                value=0.82,
                step=0.01,
                key="kd_thresh",
                help="Cosine similarity cutoff. Higher = stricter (fewer flags). 0.82 is a good default.",
            )
            st.caption("First run downloads a ~24 MB model and takes ~5 s.")

    # --- Input ---
    st.markdown("**Paste keywords** — one per line. Optionally add search volume: `keyword, 5000`")
    raw_input = st.text_area(
        "Keywords",
        height=300,
        placeholder="women's bra\nbra, 12000\nathletic clothing, 3000\nactivewear, 8000\nrunning shoes for men\nmen's running shoes, 5000",
        key="kd_input",
        label_visibility="collapsed",
    )

    if not raw_input.strip():
        st.info("Paste your keywords above, then click **Run**.")
        return

    keywords, svs = _parse_input(raw_input)
    has_sv = any(v is not None for v in svs)

    st.caption(
        f"Parsed **{len(keywords)}** keywords"
        + (f" — SV detected on {sum(v is not None for v in svs)} rows." if has_sv else ".")
    )

    if not check_exact and not check_semantic:
        st.warning("Enable at least one check in the sidebar.")
        return

    run = st.button("▶️ Find Duplicates", key="kd_run")
    if not run:
        return

    if len(keywords) < 2:
        st.warning("Need at least 2 keywords to detect duplicates.")
        return

    with st.spinner("Computing duplicate clusters (semantic: first run downloads ~24 MB model)..."):
        try:
            clusters = _build_clusters(
                keywords, svs,
                check_exact=check_exact,
                check_semantic=check_semantic,
                threshold=semantic_threshold,
            )
        except Exception as e:
            st.error(f"Clustering failed: {type(e).__name__}: {e}")
            return

    st.markdown("---")

    if not clusters:
        st.success("No duplicate clusters found.")
        return

    total_dupes = sum(len(c["duplicates"]) for c in clusters)
    col1, col2, col3 = st.columns(3)
    col1.metric("Total keywords", len(keywords))
    col2.metric("Duplicate clusters", len(clusters))
    col3.metric("Keywords flagged as duplicates", total_dupes)

    # --- Preview ---
    st.markdown("**Clusters preview**")
    rows = [
        {
            "primary_keyword": c["primary_keyword"],
            "duplicates": ", ".join(c["duplicates"]),
        }
        for c in clusters
    ]
    preview_df = pd.DataFrame(rows)
    st.dataframe(preview_df, use_container_width=True, hide_index=True)

    # --- Download ---
    csv_bytes = preview_df.to_csv(index=False).encode("utf-8")
    st.download_button(
        label="📥 Download CSV",
        data=csv_bytes,
        file_name="keyword_duplicates.csv",
        mime="text/csv",
        key="kd_download",
    )
