"""Pluralized Keyword Creator.

Takes a CSV of (current_keyword, pluralized_keyword) pairs and:
1. Fetches RE pinned product IDs for each current_keyword
2. Writes those same IDs as a new RE entry for each pluralized_keyword
3. Verifies the new RE entries were pinned correctly
4. Fetches the DLP page for each current_keyword from chatdlp (by query field)
5. Clones it with all text occurrences of current_keyword replaced by pluralized_keyword
6. Uploads the new rows to staging

Steps 1-3 require Tailscale. Steps 4-6 always work.
"""
from __future__ import annotations

import csv
import io
import json
import re
import time
from typing import Dict, List, Tuple

import pandas as pd
import requests
import streamlit as st
from requests.adapters import HTTPAdapter
from tenacity import retry, stop_after_attempt, wait_exponential
from urllib3.util.retry import Retry


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

RE_BASE = "http://your-result-editor-service.internal"  # set to your internal RE service URL
CHATDLP_BASE = "https://api.your-chatdlp-service.com"    # set to your ChatDLP API base URL
CHATDLP_API_KEY = "YOUR_CHATDLP_API_KEY"                 # set via env var or st.secrets
USER_EMAIL = "your-email@example.com"                    # your service account email
MAX_TO_PIN = 800
MAX_CSV_BYTES = 9 * 1024 * 1024  # 9 MB per upload

RE_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/51.0.2704.103 Safari/537.36"
    ),
}

SUPPORTED_COLUMNS = [
    "description", "meta_description", "product_titles_used", "keyword_volume",
    "keyword_difficulty", "locale", "title", "is_rejected", "client_qa_pass",
    "sensical_qa_pass", "assortment_qa_pass", "relevance_qa_pass", "duplicate_qa_pass",
    "final_qa_pass", "comment", "is_protected", "is_protected_content",
    "nearest_category_keyword", "nearest_category_keyword_score", "score",
    "query_filters", "is_top_ranking_search_keyword", "keyword", "is_active",
    "environment", "suffix_id", "tranche_id", "client_id", "name", "query",
    "slug", "do_index", "is_preview", "is_sitemap_disabled", "secondary_description",
    "faqs", "shopify_collection_id", "meta_keywords", "n_relaunches", "body_html",
    "alternate_template", "alternate_product_card_count", "locale_keywords",
    "metadata", "custom_path",
]

JSON_ARRAY_COLS = {"query_filters", "faqs"}
JSON_OBJECT_COLS = {"metadata", "locale_keywords"}
NUMBER_COLS = {"alternate_product_card_count", "keyword_volume", "n_relaunches", "tranche_id"}

# All string fields that may contain keyword text and should be replaced
TEXT_REPLACE_FIELDS = {
    "description", "meta_description", "title", "secondary_description",
    "body_html", "meta_keywords", "product_titles_used", "comment",
    "nearest_category_keyword", "name", "slug", "custom_path", "keyword",
    "query", "suffix_id",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _chunks(data: List, size: int):
    for i in range(0, len(data), size):
        yield data[i: i + size]


def _make_chatdlp_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"x-api-key": CHATDLP_API_KEY})
    retries = Retry(total=5, backoff_factor=1, status_forcelist=[500, 502, 503, 504])
    session.mount("https://", HTTPAdapter(max_retries=retries))
    return session


def check_tailscale() -> bool:
    try:
        requests.get(RE_BASE, timeout=3)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# RE functions
# ---------------------------------------------------------------------------

@retry(wait=wait_exponential(multiplier=1, min=2, max=10), stop=stop_after_attempt(5))
def _re_batch_search(body: dict) -> list:
    url = f"{RE_BASE}/batch-search"
    resp = requests.post(url, json=body, headers=RE_HEADERS, timeout=60)
    if resp.status_code != 200:
        raise RuntimeError(resp.text)
    return resp.json()


def fetch_re_product_ids(
    keywords: List[str],
    project_id: str,
    progress_cb=None,
) -> Dict[str, List[str]]:
    """Return {keyword: [pinned_product_id, ...]} for each keyword that has a RE entry."""
    to_search = [{"query": kw} for kw in keywords]
    keyword_to_ids: Dict[str, List[str]] = {}
    total_batches = max(1, len(to_search) // 32)

    for i, batch in enumerate(_chunks(to_search, 32)):
        body = {"project_id": project_id, "queries": batch, "published": True}
        results = _re_batch_search(body)
        for edit in results:
            if edit and edit.get("query_name"):
                ids = [
                    str(p["id"])
                    for p in edit.get("pinned_positions", [])
                    if p.get("id") is not None
                ]
                keyword_to_ids[edit["query_name"]] = ids
        if progress_cb:
            progress_cb(min((i + 1) / total_batches, 1.0))
        time.sleep(0.1)

    return keyword_to_ids


def _build_re_entry(query: str, product_ids: List[str], project_id: str) -> dict:
    product_ids = list(dict.fromkeys(product_ids))
    return {
        "project_id": project_id,
        "query_group": [{
            "base_query_string": query,
            "stopwords_ignored": False,
            "synonyms": {},
            "orders_ignored": False,
            "punctuations_ignored": False,
        }],
        "query_name": query,
        "manipulations": [{
            "operation": "CONSTRAIN",
            "matcher": {
                "operator": "IN",
                "field": "CATEGORY",
                "value": ["NICK"],
                "inverted": False,
            },
        }],
        "pinned_positions": [
            {"position": i, "id": pid}
            for i, pid in enumerate(product_ids[:MAX_TO_PIN])
        ],
        "published": True,
        "overwrite": True,
    }


def write_re_entries(
    keyword_to_ids: Dict[str, List[str]],
    project_id: str,
    progress_cb=None,
) -> Dict[str, bool]:
    """Write RE entries for the given keywords. Returns {keyword: success}.

    Mirrors productre.py: batch POST first, then retry each failed entry
    individually so one bad keyword doesn't silently kill its batch-mates.
    """
    url = f"{RE_BASE}/query"
    entries = [_build_re_entry(kw, ids, project_id) for kw, ids in keyword_to_ids.items()]
    results: Dict[str, bool] = {}
    failed_entries: List[dict] = []
    total_batches = max(1, len(entries) // 8)

    for i, batch in enumerate(_chunks(entries, 8)):
        try:
            resp = requests.post(url, headers=RE_HEADERS, json=batch, timeout=60)
            if resp.status_code < 300:
                for entry in batch:
                    results[entry["query_name"]] = True
            else:
                failed_entries.extend(batch)
        except Exception:
            failed_entries.extend(batch)
        if progress_cb:
            progress_cb(min((i + 1) / total_batches, 1.0))
        time.sleep(0.5)

    # Retry each failed entry individually (mirrors productre.py retry loop)
    for entry in failed_entries:
        kw = entry["query_name"]
        try:
            resp = requests.post(url, headers=RE_HEADERS, json=[entry], timeout=60)
            results[kw] = resp.status_code < 300
        except Exception:
            results[kw] = False
        time.sleep(0.5)

    return results


def verify_re_entries(keywords: List[str], project_id: str) -> Dict[str, bool]:
    """Re-fetch RE and confirm each keyword has at least one pinned product."""
    to_search = [{"query": kw} for kw in keywords]
    verified: Dict[str, bool] = {kw: False for kw in keywords}

    for batch in _chunks(to_search, 32):
        body = {"project_id": project_id, "queries": batch, "published": True}
        try:
            results = _re_batch_search(body)
            for edit in results:
                if edit and edit.get("query_name"):
                    has_pins = len(edit.get("pinned_positions", [])) > 0
                    if edit["query_name"] in verified:
                        verified[edit["query_name"]] = has_pins
        except Exception:
            pass
        time.sleep(0.1)

    return verified


# ---------------------------------------------------------------------------
# Dashboard functions
# ---------------------------------------------------------------------------

def search_chatdlp_by_query(
    session: requests.Session,
    client_id: str,
    query_value: str,
) -> dict | None:
    """Search chatdlp for a DLP page whose `query` field exactly matches query_value."""
    url = f"{CHATDLP_BASE}/pages/dlp/search"
    payload = {
        "client_id": client_id,
        "environment": "staging",
        "filters": {"query": {"kind": "text_equals", "value": query_value}},
        "limit": 1,
        "exact_match_only": True,
    }
    resp = session.post(url, json=payload, timeout=15)
    resp.raise_for_status()
    pages = resp.json().get("pages", [])
    return pages[0] if pages else None


def clone_page_for_plural(
    page_data: dict,
    current_kw: str,
    pluralized_kw: str,
) -> dict:
    """Clone a page and replace all text occurrences of current_kw with pluralized_kw."""
    cloned = dict(page_data)

    # Strip fields that must not be set on a new page
    for field in ("id", "created_at", "updated_at", "is_deleted"):
        cloned.pop(field, None)

    # suffix_id must be unique per page — clear it so the API generates a new one
    cloned["suffix_id"] = ""

    cloned["environment"] = "staging"

    # Build a negative-lookahead so we don't double-replace text that's already
    # been pluralized (e.g. "nail polish" inside "nail polishes" must not become
    # "nail polisheses"). The lookahead blocks the match when the singular is
    # immediately followed by the extra suffix that makes it the plural form.
    plural_suffix = ""
    if pluralized_kw.lower().startswith(current_kw.lower()):
        plural_suffix = pluralized_kw[len(current_kw):]

    if plural_suffix:
        space_pattern = re.compile(
            re.escape(current_kw) + r"(?!" + re.escape(plural_suffix) + r")",
            re.IGNORECASE,
        )
    else:
        space_pattern = re.compile(re.escape(current_kw), re.IGNORECASE)

    # For slug/name fields the keyword appears hyphenated — handle separately
    current_slug = current_kw.replace(" ", "-")
    pluralized_slug = pluralized_kw.replace(" ", "-")
    plural_slug_suffix = ""
    if pluralized_slug.lower().startswith(current_slug.lower()):
        plural_slug_suffix = pluralized_slug[len(current_slug):]

    if plural_slug_suffix:
        slug_pattern = re.compile(
            re.escape(current_slug) + r"(?!" + re.escape(plural_slug_suffix) + r")",
            re.IGNORECASE,
        )
    else:
        slug_pattern = re.compile(re.escape(current_slug), re.IGNORECASE)

    slug_fields = {"name", "slug", "custom_path"}

    for field in TEXT_REPLACE_FIELDS:
        val = cloned.get(field)
        if not isinstance(val, str) or not val:
            continue
        if field in slug_fields:
            # Replace hyphenated form first, then spaced form
            val = slug_pattern.sub(pluralized_slug, val)
            val = space_pattern.sub(pluralized_kw, val)
        else:
            val = space_pattern.sub(pluralized_kw, val)
        cloned[field] = val

    # Ensure keyword is always set (source pages sometimes leave it blank)
    if not cloned.get("keyword"):
        cloned["keyword"] = pluralized_kw

    # Ensure slug is always set — derive from query if missing
    if not cloned.get("slug"):
        cloned["slug"] = pluralized_kw.lower().replace(" ", "-")

    # Ensure name (page identifier slug) is always set
    if not cloned.get("name"):
        cloned["name"] = pluralized_kw.lower().replace(" ", "-")

    return cloned


def sanitize_for_csv(page_data: dict) -> dict:
    """Produce a CSV-safe row dict with exactly SUPPORTED_COLUMNS keys."""
    row = {}
    for col in SUPPORTED_COLUMNS:
        if col == "environment":
            row[col] = "staging"
            continue

        val = page_data.get(col)
        str_val = str(val).strip() if val is not None else ""

        if val is None or str_val == "":
            if col in JSON_ARRAY_COLS:
                row[col] = "[]"
            elif col in JSON_OBJECT_COLS:
                row[col] = "{}"
            else:
                row[col] = ""
        elif str_val.lower() == "true":
            row[col] = 1 if col in NUMBER_COLS else "TRUE"
        elif str_val.lower() == "false":
            row[col] = 0 if col in NUMBER_COLS else "FALSE"
        elif isinstance(val, (dict, list)):
            row[col] = json.dumps(val, ensure_ascii=False)
        else:
            row[col] = str_val

    return row


def _build_csv_bytes(rows: List[dict]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=SUPPORTED_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


def upload_to_staging(session: requests.Session, rows: List[dict]) -> List[dict]:
    """Upload rows to staging, auto-splitting at 9 MB. Returns list of per-chunk results."""
    url = f"{CHATDLP_BASE}/pages/dlp"
    all_results = []

    # Build full CSV first, then split if needed
    chunks_to_upload: List[List[dict]] = []
    current_chunk: List[dict] = []
    current_size = 0

    header_row = ",".join(SUPPORTED_COLUMNS) + "\n"
    header_size = len(header_row.encode("utf-8"))

    for row in rows:
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=SUPPORTED_COLUMNS, extrasaction="ignore")
        writer.writerow(row)
        row_size = len(buf.getvalue().encode("utf-8"))

        if current_chunk and (current_size + header_size + row_size > MAX_CSV_BYTES):
            chunks_to_upload.append(current_chunk)
            current_chunk = [row]
            current_size = row_size
        else:
            current_chunk.append(row)
            current_size += row_size

    if current_chunk:
        chunks_to_upload.append(current_chunk)

    for idx, chunk in enumerate(chunks_to_upload, 1):
        csv_bytes = _build_csv_bytes(chunk)
        files = {"file": (f"pluralized_staging_pt{idx}.csv", csv_bytes, "text/csv")}
        try:
            resp = session.post(
                url,
                params={"user": USER_EMAIL, "overwrite": "true"},
                files=files,
                timeout=300,
            )
            all_results.append({
                "chunk": idx,
                "rows": len(chunk),
                "ok": resp.status_code in (200, 202),
                "status_code": resp.status_code,
                "response": resp.text[:300],
            })
        except Exception as e:
            all_results.append({
                "chunk": idx,
                "rows": len(chunk),
                "ok": False,
                "status_code": None,
                "response": str(e),
            })

    return all_results


# ---------------------------------------------------------------------------
# Streamlit UI
# ---------------------------------------------------------------------------

def render_pluralized_keyword_creator():
    st.title("🔤 Pluralized Keyword Creator")
    st.markdown(
        "Upload a CSV with `current_keyword` and `pluralized_keyword` columns. "
        "The tool fetches RE pinned products from the singular, writes them for the plural, "
        "then clones the DLP staging page with all keyword text replaced."
    )

    # --- Inputs ---
    col1, col2 = st.columns(2)
    with col1:
        shop_id = st.text_input("Shop / Client ID", placeholder="e.g. davidjones-au")
    with col2:
        uploaded = st.file_uploader("Keyword pair CSV", type=["csv"])

    if not shop_id or not uploaded:
        st.info("Enter a Shop ID and upload your keyword CSV to begin.")
        return

    try:
        df = pd.read_csv(uploaded)
    except Exception as e:
        st.error(f"Could not read CSV: {e}")
        return

    if "current_keyword" not in df.columns or "pluralized_keyword" not in df.columns:
        st.error("CSV must contain `current_keyword` and `pluralized_keyword` columns.")
        return

    df = df.dropna(subset=["current_keyword", "pluralized_keyword"]).copy()
    df["current_keyword"] = df["current_keyword"].str.strip()
    df["pluralized_keyword"] = df["pluralized_keyword"].str.strip()
    pairs: List[Tuple[str, str]] = list(zip(df["current_keyword"], df["pluralized_keyword"]))

    st.success(f"Loaded **{len(pairs)}** keyword pairs.")
    st.dataframe(df[["current_keyword", "pluralized_keyword"]].reset_index(drop=True), use_container_width=True)

    # --- Tailscale status ---
    ts_checked = st.session_state.get("ts_checked", False)
    tailscale_ok = st.session_state.get("tailscale_ok", False)

    if not ts_checked:
        with st.spinner("Checking Tailscale connectivity..."):
            tailscale_ok = check_tailscale()
        st.session_state["ts_checked"] = True
        st.session_state["tailscale_ok"] = tailscale_ok

    if tailscale_ok:
        st.success("Tailscale: Connected — RE steps available")
    else:
        st.warning("Tailscale: Not detected — RE steps disabled. Dashboard steps still available.")

    st.divider()

    # -----------------------------------------------------------------------
    # Step 1-3: RE Phase
    # -----------------------------------------------------------------------
    with st.expander("Steps 1–3: Fetch & Write Result Editor (Tailscale required)", expanded=tailscale_ok):
        if not tailscale_ok:
            st.warning("Connect Tailscale and reload the page to enable RE steps.")
        else:
            current_kws = [p[0] for p in pairs]
            plural_kws = [p[1] for p in pairs]

            if st.button("Run: Fetch RE → Write Plurals → Verify", type="primary"):
                # Step 1: fetch source IDs
                st.markdown("**Step 1:** Fetching RE product IDs for current keywords...")
                prog1 = st.progress(0.0)
                try:
                    keyword_to_ids = fetch_re_product_ids(current_kws, shop_id, lambda p: prog1.progress(p))
                except Exception as e:
                    st.error(f"RE fetch failed: {e}")
                    st.stop()

                # Map plural → ids; track which source kws had no RE entry
                plural_to_ids: Dict[str, List[str]] = {}
                no_source_ids: List[str] = []
                for cur, plur in pairs:
                    if cur in keyword_to_ids and keyword_to_ids[cur]:
                        plural_to_ids[plur] = keyword_to_ids[cur]
                    else:
                        no_source_ids.append(cur)

                # Step 2: write
                st.markdown("**Step 2:** Writing RE entries for pluralized keywords (with per-entry retry)...")
                prog2 = st.progress(0.0)
                try:
                    write_results = write_re_entries(plural_to_ids, shop_id, lambda p: prog2.progress(p))
                except Exception as e:
                    st.error(f"RE write failed: {e}")
                    st.stop()

                # Step 3: verify
                st.markdown("**Step 3:** Verifying pinned entries...")
                time.sleep(1.5)
                try:
                    re_verified = verify_re_entries(list(plural_to_ids.keys()), shop_id)
                except Exception as e:
                    st.error(f"RE verification failed: {e}")
                    re_verified = {}

                st.session_state["re_write_results"] = write_results
                st.session_state["re_verified"] = re_verified
                st.session_state["re_no_source"] = no_source_ids
                st.session_state["re_plural_to_ids"] = plural_to_ids

            # Per-keyword results table
            re_verified = st.session_state.get("re_verified", {})
            re_no_source = st.session_state.get("re_no_source", [])
            plural_to_ids = st.session_state.get("re_plural_to_ids", {})

            if re_verified or re_no_source:
                # Build a unified status table for all pairs
                status_rows = []
                plur_lookup = dict(pairs)  # current → plural
                cur_lookup = {v: k for k, v in plur_lookup.items()}  # plural → current

                for cur, plur in pairs:
                    if cur in re_no_source:
                        status_rows.append({
                            "current_keyword": cur,
                            "pluralized_keyword": plur,
                            "source IDs": "❌ none in RE",
                            "write": "—",
                            "verified": "—",
                        })
                    else:
                        wrote_ok = st.session_state.get("re_write_results", {}).get(plur, None)
                        verified_ok = re_verified.get(plur, None)
                        status_rows.append({
                            "current_keyword": cur,
                            "pluralized_keyword": plur,
                            "source IDs": f"✅ {len(plural_to_ids.get(plur, []))} pinned" if plur in plural_to_ids else "—",
                            "write": "✅" if wrote_ok else ("❌" if wrote_ok is False else "—"),
                            "verified": "✅" if verified_ok else ("❌" if verified_ok is False else "—"),
                        })

                st.dataframe(pd.DataFrame(status_rows), use_container_width=True)

                n_verified = sum(1 for r in status_rows if r["verified"] == "✅")
                n_no_source = len(re_no_source)
                if n_no_source:
                    st.warning(
                        f"{n_no_source} keyword(s) had no existing RE entry — "
                        "their plurals were skipped. Handle these manually via productre.py."
                    )
                st.write(f"**{n_verified}/{len(pairs)}** plural RE entries verified.")

    st.divider()

    # -----------------------------------------------------------------------
    # Step 4: Fetch dashboard data & preview
    # -----------------------------------------------------------------------
    with st.expander("Step 4: Fetch Dashboard Data & Preview", expanded=True):
        if st.button("Fetch from ChatDLP → Preview", type="primary"):
            session = _make_chatdlp_session()
            cloned_rows: List[dict] = []
            fetch_errors: List[str] = []

            prog = st.progress(0.0)
            for i, (cur, plur) in enumerate(pairs):
                try:
                    page = search_chatdlp_by_query(session, shop_id, cur)
                    if page:
                        cloned = clone_page_for_plural(page, cur, plur)
                        cloned_rows.append(sanitize_for_csv(cloned))
                    else:
                        fetch_errors.append(f"'{cur}' — not found in staging")
                except Exception as e:
                    fetch_errors.append(f"'{cur}' — {e}")
                prog.progress((i + 1) / len(pairs))

            st.session_state["cloned_rows"] = cloned_rows

            if fetch_errors:
                with st.expander(f"⚠️ {len(fetch_errors)} keywords not found or errored"):
                    for err in fetch_errors:
                        st.write(f"- {err}")

            if cloned_rows:
                st.success(f"Prepared **{len(cloned_rows)}** rows for staging upload.")

        cloned_rows: List[dict] = st.session_state.get("cloned_rows", [])
        if cloned_rows:
            preview_cols = ["query", "title", "description", "meta_description", "slug", "environment"]
            st.dataframe(
                pd.DataFrame(cloned_rows)[preview_cols],
                use_container_width=True,
            )
            csv_preview = _build_csv_bytes(cloned_rows)
            st.download_button(
                "Download full CSV preview",
                csv_preview,
                "pluralized_staging_preview.csv",
                "text/csv",
            )

    st.divider()

    # -----------------------------------------------------------------------
    # Step 5: Upload to staging
    # -----------------------------------------------------------------------
    cloned_rows = st.session_state.get("cloned_rows", [])
    with st.expander("Step 5: Upload to Staging", expanded=bool(cloned_rows)):
        if not cloned_rows:
            st.info("Run Step 4 first to prepare rows.")
        else:
            st.write(f"Ready to upload **{len(cloned_rows)} rows** to staging.")
            if st.button("Upload to Staging", type="primary"):
                session = _make_chatdlp_session()
                with st.spinner("Uploading..."):
                    upload_results = upload_to_staging(session, cloned_rows)

                all_ok = all(r["ok"] for r in upload_results)
                for r in upload_results:
                    icon = "✅" if r["ok"] else "❌"
                    st.write(f"{icon} Chunk {r['chunk']} ({r['rows']} rows) — HTTP {r['status_code']}: {r['response']}")

                if all_ok:
                    st.success("All chunks uploaded successfully!")
                    st.session_state["cloned_rows"] = []
                else:
                    st.error("Some chunks failed. Check errors above.")
