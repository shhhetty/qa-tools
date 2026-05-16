"""
Final Sheet Validator.

Takes the QA final sheet CSV (columns: Keyword, SV, PC-*, CR, title, name, URL),
runs seven checks, and produces a single annotated CSV output with a
"Flag Reason" column describing every issue found per row. QA fixes
flagged rows in the Google Sheet directly.

Checks:
1. Pluralization done         — tools.title_validator.pluralize_keyword_details
2. No spelling errors         — src.core.spell_check.check_spelling
3. No special characters      — tools.keyword_validator.is_valid_keyword
4. URL matches page name/query — slug + path containment + title similarity
5. No redirecting pages       — src.core.redirect_check.check_urls
6. Product count >= 3         — src.core.product_count.fetch_counts
7. URL ends with _staging     — str.endswith
8. Exact duplicates           — keyword / name / URL exact-match within sheet
9. Semantic duplicates        — fastembed BAAI/bge-small-en-v1.5 cosine similarity
"""
from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import pandas as pd
import streamlit as st

from src.core.endpoints import build_search_url
from src.core.semantic import get_embedding_model
from src.core.product_count import fetch_counts
from src.core.redirect_check import check_urls
from src.core.snowflake_regeneration import check_not_regenerated_pages
from src.core.spell_check import check_spelling, suggest
from tools.keyword_validator import is_valid_keyword
from tools.title_validator import pluralize_keyword_details


REQUIRED_COLS = ["Keyword", "title", "name", "URL"]
FLAG_COL = "Flag Reason"
PC_MIN = 3  # inclusive lower bound; flag if product count is less than this

# Accepted variants for each canonical column name (all lowercased for matching).
_COL_VARIANTS: dict[str, list[str]] = {
    "Keyword": ["keyword", "keywords", "key word", "key words"],
    "title":   ["title", "titles"],
    "name":    ["name", "names", "pagename", "page_name", "page name"],
    "URL":     ["url", "urls"],
}


def _normalize_columns(df: "pd.DataFrame") -> "pd.DataFrame":
    """Rename incoming columns to canonical names using case-insensitive variant matching."""
    rename = {}
    lower_to_canonical = {v: canon for canon, variants in _COL_VARIANTS.items() for v in variants}
    for col in df.columns:
        canonical = lower_to_canonical.get(col.strip().lower())
        if canonical and col != canonical:
            rename[col] = canonical
    return df.rename(columns=rename) if rename else df


# --------------------------------------------------------------------------
# Individual checks (pure functions — return (is_ok, message))
# --------------------------------------------------------------------------

def _slugify(text: str) -> str:
    s = (text or "").strip().lower()
    s = s.replace("'", "").replace("’", "")
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")


_STOPWORDS = {"for", "with", "and", "the", "a", "an", "of", "in", "on", "to"}


def _tokens(text: str) -> set[str]:
    return {
        t for t in re.split(r"[^a-z0-9]+", (text or "").lower())
        if t and t not in _STOPWORDS
    }


def check_pluralization(keyword: str) -> tuple[bool, str]:
    try:
        details = pluralize_keyword_details(keyword)
    except Exception:
        return True, ""
    if details.get("changed"):
        return False, f"pluralization: should be '{details['pluralized_keyword']}'"
    return True, ""


def check_spell(keyword: str) -> tuple[bool, str]:
    ok, misspelled = check_spelling(keyword)
    if ok:
        return True, ""
    hints = []
    for w in misspelled[:3]:
        s = suggest(w)
        hints.append(f"{w}→{','.join(s) if s else '?'}")
    return False, "spelling: " + "; ".join(hints)


def check_special_chars(keyword: str) -> tuple[bool, str]:
    if is_valid_keyword(keyword):
        return True, ""
    bad = sorted({c for c in keyword if not c.isascii() or (not c.isalnum() and c not in " '-\"")})
    return False, "special chars: " + " ".join(bad)


def check_url_match(keyword: str, title: str, name: str, url: str) -> tuple[bool, str]:
    problems = []
    expected_slug = _slugify(keyword)
    name_clean = (name or "").strip().lower()
    if expected_slug and name_clean and name_clean != expected_slug:
        problems.append(f"name '{name_clean}' != slug '{expected_slug}'")

    if url and name_clean:
        parsed = urlparse(url)
        path = parsed.path.lower()
        if name_clean not in path:
            problems.append(f"name '{name_clean}' not in URL path")

    if title and keyword:
        kw_tokens = _tokens(keyword)
        title_tokens = _tokens(title)
        missing = kw_tokens - title_tokens
        if missing and len(missing) / max(len(kw_tokens), 1) > 0.34:
            problems.append(f"title missing tokens: {', '.join(sorted(missing))}")

    if problems:
        return False, "url-match: " + "; ".join(problems)
    return True, ""


def check_staging_suffix(url: str) -> tuple[bool, str]:
    if (url or "").strip().endswith("_staging"):
        return True, ""
    return False, "staging-suffix: URL does not end with '_staging'"


def check_duplicates_in_df(df: pd.DataFrame) -> list[str]:
    """Flag rows where Keyword, name, or URL is an exact duplicate of another row."""
    kw_counts = df["Keyword"].astype(str).str.strip().str.lower().value_counts()
    name_counts = df["name"].astype(str).str.strip().str.lower().value_counts()
    url_counts = df["URL"].astype(str).str.strip().str.lower().value_counts()

    msgs: list[str] = []
    for _, row in df.iterrows():
        parts: list[str] = []
        kw = str(row["Keyword"]).strip().lower()
        name = str(row.get("name", "")).strip().lower()
        url = str(row.get("URL", "")).strip().lower()
        if kw and kw_counts.get(kw, 0) > 1:
            parts.append(f"duplicate-keyword: '{str(row['Keyword']).strip()}'")
        if name and name_counts.get(name, 0) > 1:
            parts.append(f"duplicate-name: '{str(row.get('name', '')).strip()}'")
        if url and url_counts.get(url, 0) > 1:
            parts.append(f"duplicate-url: '{str(row.get('URL', '')).strip()}'")
        msgs.append(" | ".join(parts))
    return msgs


# --------------------------------------------------------------------------
# Semantic duplicate check (fastembed — lazy import, model cached per session)
# --------------------------------------------------------------------------

def check_semantic_duplicates(keywords: list[str], threshold: float = 0.82) -> list[str]:
    """
    Returns one flag string per keyword (empty = no semantic duplicate found).
    Pairs with cosine similarity >= threshold are flagged on both rows.
    """
    # pyrefly: ignore [missing-import]
    import numpy as np

    cleaned = [str(k).strip() for k in keywords]
    n = len(cleaned)
    msgs = [""] * n
    if n < 2:
        return msgs

    model = get_embedding_model()
    vecs = np.array(list(model.embed(cleaned)), dtype=np.float32)
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    vecs /= norms
    sim = vecs @ vecs.T  # (n, n) cosine similarity

    matches: dict[int, list[tuple[int, float]]] = {i: [] for i in range(n)}
    for i in range(n):
        for j in range(i + 1, n):
            s = float(sim[i, j])
            if s >= threshold:
                matches[i].append((j, s))
                matches[j].append((i, s))

    for i, hits in matches.items():
        if hits:
            hits.sort(key=lambda x: -x[1])
            parts = [f"'{cleaned[j]}' ({s:.2f})" for j, s in hits[:3]]
            msgs[i] = "semantic-duplicate: similar to " + ", ".join(parts)

    return msgs


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------

def _run_local_checks(df: pd.DataFrame, enabled: dict[str, bool]) -> list[list[str]]:
    """Run the CPU-only checks in a thread pool. Returns list-of-reasons per row."""
    n = len(df)
    reasons: list[list[str]] = [[] for _ in range(n)]

    # Duplicate check operates on the whole DataFrame at once
    dup_msgs: list[str] = check_duplicates_in_df(df) if enabled.get("duplicates") else [""] * n

    def _worker(i: int) -> tuple[int, list[str]]:
        row = df.iloc[i]
        kw = str(row["Keyword"])
        title = str(row.get("title", ""))
        name = str(row.get("name", ""))
        url = str(row.get("URL", ""))
        out: list[str] = []
        if enabled["plural"]:
            ok, msg = check_pluralization(kw)
            if not ok:
                out.append(msg)
        if enabled["spelling"]:
            ok, msg = check_spell(kw)
            if not ok:
                out.append(msg)
        if enabled["special"]:
            ok, msg = check_special_chars(kw)
            if not ok:
                out.append(msg)
        if enabled["url_match"]:
            ok, msg = check_url_match(kw, title, name, url)
            if not ok:
                out.append(msg)
        if enabled["staging"]:
            ok, msg = check_staging_suffix(url)
            if not ok:
                out.append(msg)
        if dup_msgs[i]:
            out.append(dup_msgs[i])
        return i, out

    with ThreadPoolExecutor(max_workers=8) as ex:
        for idx, out in ex.map(_worker, range(n)):
            reasons[idx] = out
    return reasons


class _Stopped(Exception):
    pass


def _run_redirect_check(urls: list[str], mode: str, progress_cb, stop_event: threading.Event) -> list[str]:
    """Returns one message per URL (empty string = OK). Raises _Stopped if stop_event is set."""
    def _guarded_progress(*args):
        if stop_event.is_set():
            raise _Stopped()
        progress_cb(*args)

    results = check_urls(urls, mode=mode, progress_cb=_guarded_progress)
    msgs: list[str] = []
    for r in results:
        if r["is_ok"]:
            msgs.append("")
        elif r["redirected"]:
            final_url = str(r.get("final_url") or "")
            if "cookiefailure.do" in final_url.lower():
                msgs.append(f"url-blocked: cookie-gate -> {final_url} (status {r['http_status']})")
                continue
            rtype = f" [{r['redirect_type']}]" if r.get("redirect_type") else ""
            msgs.append(f"redirect:{rtype} → {final_url} (status {r['http_status']})")
        elif r["error_message"]:
            msgs.append(f"url-error: {r['error_message']}")
        else:
            msgs.append(f"url-status: {r['http_status']}")
    return msgs


def _run_snowflake_regeneration_check(
    page_names: list[str],
    customer: str,
    region: str,
    locale: str,
    lookback_hours: int,
    logs_table: str,
    secrets,
) -> list[str]:
    results = check_not_regenerated_pages(
        page_names=page_names,
        customer=customer,
        region=region,
        locale=locale,
        lookback_hours=lookback_hours,
        logs_table=logs_table or None,
        secrets=secrets,
    )
    msgs: list[str] = []
    for row in results:
        page_name = str(row.get("page_name", "") or "")
        if row.get("error_message"):
            msgs.append(f"snowflake-check-error: {row['error_message']}")
        elif row.get("not_regenerated"):
            msgs.append(f"not-regenerated (snowflake): {page_name}")
        else:
            msgs.append("")
    return msgs


def _run_product_count_check(keywords: list[str], base_url: str, progress_cb, on_error) -> tuple[list[str], list[int]]:
    counts = fetch_counts(
        keywords,
        base_url,
        on_sale_mode=False,
        progress_cb=progress_cb,
        on_error=on_error,
        inter_chunk_sleep=False,
    )
    msgs: list[str] = []
    for c in counts:
        if c == -1:
            msgs.append("product-count: fetch failed")
        elif c < PC_MIN:
            msgs.append(f"product-count: only {c} (need >= {PC_MIN})")
        else:
            msgs.append("")
    return msgs, list(counts)


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------

def _validate_columns(df: pd.DataFrame) -> list[str]:
    return [c for c in REQUIRED_COLS if c not in df.columns]


def render_final_sheet_validator() -> None:
    st.header("🧪 Final Sheet Validator")
    st.markdown(
        "Upload the QA final sheet CSV. All seven checks run, and you download an "
        "annotated CSV with a **Flag Reason** column describing every issue per row. "
        "Empty `Flag Reason` means the row passed all checks."
    )

    # --- Sidebar ---
    with st.sidebar:
        st.markdown("---")
        st.subheader("⚙️ Final Sheet Validator")
        shop_id = st.text_input("Shop ID", value="", key="fsv_shop_id", placeholder="e.g. dillards")
        environment = st.radio("Environment", ["prod", "staging"], index=0, key="fsv_env")
        st.caption("Toggle checks")
        enabled = {
            "plural": st.checkbox("Pluralization", True, key="fsv_en_plural"),
            "spelling": st.checkbox("Spelling", True, key="fsv_en_spelling"),
            "special": st.checkbox("Special characters", True, key="fsv_en_special"),
            "url_match": st.checkbox("URL matches page name/title", True, key="fsv_en_urlmatch"),
            "redirect": st.checkbox("Redirecting pages", True, key="fsv_en_redirect"),
            "pc": st.checkbox(f"Product count >= {PC_MIN}", True, key="fsv_en_pc"),
            "staging": st.checkbox("URL ends with _staging", True, key="fsv_en_staging"),
            "duplicates": st.checkbox("Duplicate keyword / name / URL", True, key="fsv_en_duplicates"),
            "semantic": st.checkbox("Semantic duplicates (fastembed)", True, key="fsv_en_semantic"),
        }
        semantic_threshold = 0.82
        if enabled["semantic"]:
            semantic_threshold = st.slider(
                "Similarity threshold",
                min_value=0.60,
                max_value=0.98,
                value=0.82,
                step=0.01,
                key="fsv_semantic_thresh",
                help="Cosine similarity cutoff. Higher = fewer (stricter) flags. 0.82 is a good starting point.",
            )
            st.caption("First run downloads a ~24 MB model and takes ~5 s.")
        redirect_mode = "quick"
        sf_customer = shop_id.strip()
        sf_region = ""
        sf_locale = ""
        sf_lookback_hours = 24
        sf_logs_table = ""
        if enabled["redirect"]:
            st.caption("Redirect-check engine")
            engine = st.radio(
                "Engine",
                ["Quick urllib", "Snowflake regeneration check"],
                index=0,
                key="fsv_redirect_engine",
                label_visibility="collapsed",
            )
            redirect_mode = "snowflake" if engine.startswith("Snowflake") else "quick"
            if redirect_mode == "quick":
                st.caption("Quick urllib checks HTTP redirects/final URL.")
            else:
                sf_customer = st.text_input(
                    "Customer (Snowflake)",
                    value=shop_id.strip(),
                    key="fsv_sf_customer",
                    help="Usually the same as Shop ID.",
                ).strip()
                sf_region = st.text_input("Region (Snowflake)", value="", key="fsv_sf_region").strip()
                sf_locale = st.text_input("Locale (Snowflake)", value="", key="fsv_sf_locale").strip()
                sf_lookback_hours = int(
                    st.number_input(
                        "Lookback Hours (Snowflake)",
                        min_value=1,
                        max_value=168,
                        value=24,
                        step=1,
                        key="fsv_sf_lookback",
                    )
                )
                sf_logs_table = st.text_input(
                    "Logs Table (Snowflake)",
                    value="",
                    key="fsv_sf_logs_table",
                    placeholder="e.g. DB.SCHEMA.TABLE",
                    help="Fully-qualified Snowflake table for DLP page generation logs. Falls back to SNOWFLAKE_LOGS_TABLE secret if left blank.",
                ).strip()

    uploaded = st.file_uploader("Upload final sheet CSV", type="csv", key="fsv_upload")
    if uploaded is None:
        return

    try:
        df = pd.read_csv(uploaded)
    except Exception as e:
        st.error(f"Could not parse CSV: {e}")
        return

    df = _normalize_columns(df)
    missing = _validate_columns(df)
    if missing:
        st.error(f"Missing required columns: {', '.join(missing)}. Expected: {', '.join(REQUIRED_COLS)}.")
        return

    st.success(f"Loaded {len(df)} rows.")
    st.dataframe(df.head(), use_container_width=True)

    if enabled["pc"] and not shop_id.strip():
        st.warning("Enter Shop ID in the sidebar to enable the Product Count check, or disable it.")
        return
    if enabled["redirect"] and redirect_mode == "snowflake" and not sf_customer:
        st.warning("Enter `Customer (Snowflake)` for Snowflake regeneration checks.")
        return

    col_run, col_stop = st.columns([3, 1])
    run_clicked = col_run.button("▶️ Run Validation", key="fsv_run")
    stop_clicked = col_stop.button("⏹ Stop", key="fsv_stop", type="secondary")

    if "fsv_stop_event" not in st.session_state:
        st.session_state["fsv_stop_event"] = threading.Event()
    stop_event: threading.Event = st.session_state["fsv_stop_event"]

    if stop_clicked:
        stop_event.set()
        st.warning("Stop requested — validation will halt after the current phase.")
        st.stop()

    if not run_clicked:
        return

    stop_event.clear()

    base_url = None
    if enabled["pc"]:
        try:
            base_url = build_search_url(environment=environment, shop_id=shop_id, secrets=st.secrets)
        except Exception as e:
            st.error(f"Endpoint configuration error: {e}")
            return

    working = df.copy().reset_index(drop=True)
    pc_errors: list[str] = []

    with st.spinner("Running local checks (plural / spelling / chars / url-match / staging)..."):
        local_reasons = _run_local_checks(working, enabled)

    redirect_reasons: list[str] = [""] * len(working)
    if enabled["redirect"] and not stop_event.is_set():
        if redirect_mode == "quick":
            r_bar = st.progress(0.0, text="Checking URLs for redirects...")

            def _rprog(done, total):
                r_bar.progress(done / max(total, 1), text=f"Redirect check: {done}/{total}")

            try:
                redirect_reasons = _run_redirect_check(
                    working["URL"].astype(str).tolist(),
                    redirect_mode,
                    _rprog,
                    stop_event,
                )
            except _Stopped:
                st.warning("Redirect check stopped by user.")
            except Exception as e:
                st.error(f"Redirect check failed in '{redirect_mode}' mode: {type(e).__name__}: {e}")
                redirect_reasons = [f"redirect-check-failed: {type(e).__name__}"] * len(working)
            r_bar.empty()
        else:
            with st.spinner("Checking Snowflake regeneration status..."):
                try:
                    redirect_reasons = _run_snowflake_regeneration_check(
                        working["name"].astype(str).tolist(),
                        customer=sf_customer,
                        region=sf_region,
                        locale=sf_locale,
                        lookback_hours=sf_lookback_hours,
                        logs_table=sf_logs_table,
                        secrets=st.secrets,
                    )
                except Exception as e:
                    st.error(f"Snowflake check failed: {type(e).__name__}: {e}")
                    redirect_reasons = [f"snowflake-check-failed: {type(e).__name__}"] * len(working)

    semantic_reasons: list[str] = [""] * len(working)
    if enabled["semantic"] and not stop_event.is_set():
        with st.spinner("Computing semantic similarity (first run downloads ~24 MB model)..."):
            try:
                semantic_reasons = check_semantic_duplicates(
                    working["Keyword"].astype(str).tolist(),
                    threshold=semantic_threshold,
                )
            except Exception as e:
                st.error(f"Semantic duplicate check failed: {type(e).__name__}: {e}")

    pc_reasons: list[str] = [""] * len(working)
    pc_counts: list[int] | None = None
    if enabled["pc"] and base_url and not stop_event.is_set():
        p_bar = st.progress(0.0, text="Fetching product counts...")
        def _pprog(done, total, text):
            p_bar.progress(done / max(total, 1), text=text)
        def _perror(kw, exc):
            pc_errors.append(f"'{kw}': {type(exc).__name__}: {exc}")
        pc_reasons, pc_counts = _run_product_count_check(
            working["Keyword"].astype(str).tolist(), base_url, _pprog, _perror
        )
        p_bar.empty()

    # Compose Flag Reason column
    all_reasons: list[str] = []
    for i in range(len(working)):
        parts = list(local_reasons[i])
        if redirect_reasons[i]:
            parts.append(redirect_reasons[i])
        if pc_reasons[i]:
            parts.append(pc_reasons[i])
        if semantic_reasons[i]:
            parts.append(semantic_reasons[i])
        all_reasons.append(" | ".join(parts))

    output = working.copy()
    if pc_counts is not None:
        output["Product Count"] = pc_counts
    output[FLAG_COL] = all_reasons

    # --- Summary metrics ---
    total = len(output)
    flagged_mask = output[FLAG_COL] != ""
    flagged = int(flagged_mask.sum())

    st.markdown("---")
    st.subheader("Summary")
    c1, c2, c3 = st.columns(3)
    c1.metric("Total rows", total)
    c2.metric("Flagged", flagged)
    c3.metric("Passed", total - flagged)

    # Per-check breakdown
    check_labels = {
        "pluralization": "Pluralization",
        "spelling": "Spelling",
        "special chars": "Special chars",
        "url-match": "URL match",
        "redirect": "Redirects",
        "url-error": "URL errors",
        "url-status": "Bad HTTP status",
        "product-count": "Product count",
        "staging-suffix": "Staging suffix",
        "duplicate-keyword": "Duplicate keyword",
        "duplicate-name": "Duplicate name",
        "duplicate-url": "Duplicate URL",
        "semantic-duplicate": "Semantic duplicates",
    }
    counts_per_check = {label: 0 for label in check_labels.values()}
    for r in all_reasons:
        if not r:
            continue
        for key, label in check_labels.items():
            if key + ":" in r:
                counts_per_check[label] += 1
    breakdown_df = pd.DataFrame(
        [{"Check": k, "Flagged rows": v} for k, v in counts_per_check.items() if v > 0]
    )
    if not breakdown_df.empty:
        st.markdown("**Breakdown by check**")
        st.dataframe(breakdown_df, use_container_width=True, hide_index=True)

    if pc_errors:
        with st.expander(f"Product count fetch errors ({len(pc_errors)})"):
            for e in pc_errors[:200]:
                st.code(e, language=None)

    # --- Preview flagged rows (read-only, just a peek) ---
    if flagged:
        st.markdown("**Flagged rows preview (first 50)**")
        preview_cols = [c for c in ["Keyword", "title", "name", "URL", FLAG_COL] if c in output.columns]
        st.dataframe(output[flagged_mask][preview_cols].head(50), use_container_width=True)

    # --- Download ---
    csv_bytes = output.to_csv(index=False).encode("utf-8")
    st.download_button(
        label="📥 Download annotated CSV",
        data=csv_bytes,
        file_name="final_sheet_validated.csv",
        mime="text/csv",
        key="fsv_download",
    )
