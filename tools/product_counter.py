import streamlit as st
import pandas as pd

from src.core.endpoints import build_search_url
from src.core.product_count import fetch_counts


# --- Helper ---
def find_keyword_column(df: pd.DataFrame) -> str | None:
    possible = ["keyword", "keywords"]
    for col in df.columns:
        if col.strip().lower() in possible:
            return col
    return None


# --- Render Function ---
def render_product_counter():
    """Renders the Product Count Fetcher tool."""

    st.header("📊 Product Count Fetcher")
    st.markdown("Fetch product counts for keywords from the search API. Upload a CSV or paste keywords directly.")

    # --- Sidebar Configuration ---
    with st.sidebar:
        st.markdown("---")
        st.subheader("⚙️ Product Counter Config")
        shop_id = st.text_input("Shop ID", "brooksbrothers", key="pc_shop_id")
        environment = st.radio("Environment", ["prod", "staging"], index=0, key="pc_env")
        on_sale_mode = st.toggle(
            "Count 'On Sale' Only",
            value=False,
            help="If enabled, counts only products where ON_SALE=['TRUE']. Batch size reduces to 500.",
            key="pc_on_sale",
        )

    try:
        base_url = build_search_url(environment=environment, shop_id=shop_id, secrets=st.secrets)
    except Exception as e:
        st.error(f"Endpoint configuration error: {e}")
        st.info(
            "Set Streamlit secrets [api_endpoints] search_prod_endpoint/search_staging_endpoint "
            "or env vars ADEPT_SEARCH_PROD_ENDPOINT/ADEPT_SEARCH_STAGING_ENDPOINT."
        )
        return

    tab1, tab2 = st.tabs(["📁 Upload CSV", "📋 Paste Keywords"])

    with tab1:
        st.subheader("Upload CSV to Fetch Product Counts")
        uploaded_file = st.file_uploader("Choose a CSV file", type="csv", key="pc_csv_uploader")
        if "pc_df_from_csv" not in st.session_state:
            st.session_state.pc_df_from_csv = None
        if uploaded_file:
            try:
                df = pd.read_csv(uploaded_file)
                found_col = find_keyword_column(df)
                if not df.empty and found_col:
                    st.session_state.pc_df_from_csv = (
                        df.rename(columns={found_col: "Keyword"})[["Keyword"]].copy().reset_index(drop=True)
                    )
                    st.success(
                        f"Detected '{found_col}' as keyword column. Found {len(st.session_state.pc_df_from_csv)} keywords."
                    )
                    st.dataframe(st.session_state.pc_df_from_csv.head())
                else:
                    st.error("Uploaded file is empty or could not find a 'keyword'/'keywords' column.")
            except Exception as e:
                st.error(f"Error reading CSV: {e}")

    with tab2:
        st.subheader("Paste Keywords to Fetch Product Counts")
        if "pc_df_from_paste" not in st.session_state:
            st.session_state.pc_df_from_paste = None
        keyword_text = st.text_area(
            "Keywords",
            height=250,
            placeholder="shirt\nblue pants",
            key="pc_pasted_keywords",
        )
        if keyword_text:
            keywords = [kw.strip() for kw in keyword_text.split("\n") if kw.strip()]
            if keywords:
                st.session_state.pc_df_from_paste = pd.DataFrame({"Keyword": keywords})
                st.info(f"Detected {len(st.session_state.pc_df_from_paste)} keywords.")

    csv_df = st.session_state.get("pc_df_from_csv")
    paste_df = st.session_state.get("pc_df_from_paste")
    active_df = None
    if isinstance(csv_df, pd.DataFrame) and not csv_df.empty:
        active_df = csv_df
    elif isinstance(paste_df, pd.DataFrame) and not paste_df.empty:
        active_df = paste_df

    if st.button("🚀 Fetch Product Counts", disabled=(active_df is None), key="pc_fetch_btn"):
        st.session_state["pc_errors"] = []
        mode_label = "ON SALE" if on_sale_mode else "STANDARD"
        st.subheader(f"Fetching Product Counts ({mode_label} Mode)...")
        st.markdown(f"**Settings:** Timeout: `30s`, Max Retries: `5`")
        bar = st.progress(0, text="Initializing...")
        status = st.empty()

        def _progress(done: int, total: int, text: str) -> None:
            status.text(text)
            pct = 0.0 if total == 0 else min(done / total, 1.0)
            bar.progress(pct, text=text)

        def _on_error(keyword: str, exc: Exception) -> None:
            status_code = getattr(exc, "status", None)
            msg = f"[product_counter] '{keyword}' failed: {type(exc).__name__}" + (
                f" (status={status_code})" if status_code else ""
            ) + f": {exc}"
            print(msg, flush=True)
            st.session_state.setdefault("pc_errors", []).append(msg)

        with st.spinner("Fetching counts..."):
            keywords = active_df["Keyword"].astype(str).tolist()
            results = fetch_counts(
                keywords,
                base_url,
                on_sale_mode=on_sale_mode,
                progress_cb=_progress,
                on_error=_on_error,
            )
            bar.empty()
            status.empty()

            col_name = "On Sale Count" if on_sale_mode else "Product Count"
            active_df[col_name] = results
            st.success("✅ Processing Complete!")
            df_output = pd.DataFrame(
                {
                    "Serial Number": range(1, 1 + len(active_df)),
                    "Keyword": active_df["Keyword"],
                    col_name: active_df[col_name],
                }
            )
            st.subheader("Results")
            if (df_output[col_name] == -1).sum() > 0:
                st.warning(f"Failed keywords: {(df_output[col_name] == -1).sum()} (marked as -1).")
                errors = st.session_state.get("pc_errors", [])
                if errors:
                    with st.expander(f"Show {len(errors)} error(s)"):
                        for err in errors[:200]:
                            st.code(err, language=None)
            st.dataframe(df_output)
            csv_data = df_output.to_csv(index=False).encode("utf-8")
            st.download_button(
                label="📥 Download Full Results as CSV",
                data=csv_data,
                file_name=f"{shop_id}_{environment}_{'onsale' if on_sale_mode else 'product'}_counts.csv",
                mime="text/csv",
                key="pc_download_btn",
            )
