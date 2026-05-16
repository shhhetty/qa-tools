import streamlit as st
import pandas as pd
import re
import unicodedata
from urllib.parse import urlparse, urlunparse

from src.core.redirect_check import check_urls
from src.core.snowflake_regeneration import (
    check_not_regenerated_pages,
    extract_page_name_from_url,
)


def calculate_url_cleanliness(original_url: str) -> tuple[str, int, str, str]:
    """
    Audits a URL based on QA gates, calculates a cleanliness score,
    and provides a corrected URL.

    Returns:
        tuple[str, int, str, str]: suggested_url, score, status, issues_found
    """
    score = 100
    status = "Pass"
    issues = []

    if pd.isna(original_url) or not isinstance(original_url, str) or not original_url.strip():
        return "", 0, "Reject", "Invalid Input (empty)"

    # QA Gate 1: Percent Encoding (Auto-Reject)
    if "%" in original_url:
        return original_url, 0, "Reject", "Contains percent (%) encoding"

    corrected_url = original_url

    # QA Gate 2: Uppercase Characters (Auto-Correct)
    if any(c.isupper() for c in corrected_url):
        issues.append("Uppercase")
        score -= 25
        corrected_url = corrected_url.lower()

    # QA Gate 3: Special Characters in Path (Auto-Correct)
    try:
        parsed = urlparse(corrected_url)
        path = parsed.path

        normalized_path = unicodedata.normalize("NFD", path)
        ascii_path = "".join([c for c in normalized_path if not unicodedata.combining(c)])

        ascii_path = ascii_path.replace(" ", "-")
        cleaned_path = re.sub(r"[^a-z0-9-_./]", "", ascii_path)
        cleaned_path = re.sub(r"-+", "-", cleaned_path)

        if path != cleaned_path:
            issues.append("Special Characters")
            score -= 35
            corrected_url = urlunparse(
                (parsed.scheme, parsed.netloc, cleaned_path, parsed.params, parsed.query, parsed.fragment)
            )

    except Exception as e:
        issues.append(f"URL Parse Error: {e}")
        score = 0
        status = "Reject"

    # QA Gate 4: Length > 200 Chars (Flag for Review)
    if len(corrected_url) > 200:
        issues.append("Length > 100")
        score -= 15
        status = "Review"

    if issues and status == "Pass":
        status = "Corrected"

    score = max(0, score)
    issues_found_str = ", ".join(issues) if issues else "None"

    return corrected_url, score, status, issues_found_str


def render_url_qa():
    """Renders the URL QA & Cleaner tool."""

    st.header("🔗 URL QA & Cleaner")
    st.markdown(
        """
    This tool audits URLs against a QA checklist, provides a cleanliness score, and generates a corrected, ASCII-formatted URL.
    - **Reject (Score 0):** URL contains `%` encoding.
    - **Review:** URL is over 100 characters long.
    - **Auto-Corrected:** Uppercase letters, special characters, or accents were found and fixed.
    """
    )

    with st.sidebar:
        st.markdown("---")
        st.subheader("⚙️ URL QA & Cleaner")
        run_redirect_check = st.checkbox("Run redirect check", True, key="uq_en_redirect")
        redirect_mode = "quick"
        sf_customer = ""
        sf_region = ""
        sf_locale = ""
        sf_lookback_hours = 24
        if run_redirect_check:
            st.caption("Redirect-check engine")
            engine = st.radio(
                "Engine",
                ["Quick urllib", "Snowflake regeneration check"],
                index=0,
                key="uq_redirect_engine",
                label_visibility="collapsed",
            )
            redirect_mode = "snowflake" if engine.startswith("Snowflake") else "quick"
            if redirect_mode == "snowflake":
                sf_customer = st.text_input(
                    "Customer (Snowflake)",
                    value="",
                    key="uq_sf_customer",
                ).strip()
                sf_region = st.text_input("Region (Snowflake)", value="", key="uq_sf_region").strip()
                sf_locale = st.text_input("Locale (Snowflake)", value="", key="uq_sf_locale").strip()
                sf_lookback_hours = int(
                    st.number_input(
                        "Lookback Hours (Snowflake)",
                        min_value=1,
                        max_value=168,
                        value=24,
                        step=1,
                        key="uq_sf_lookback",
                    )
                )

    url_input_text = st.text_area(
        "Paste URLs here to run QA:",
        height=300,
        key="uq_url_input",
        placeholder="https://example.com/A-Good-Product\nhttps://example.com/path with spaces/CAFÉ-LATTE/\nhttps://example.com/bad%20encoded%20url",
    )

    if st.button("Run URL QA", key="uq_run_btn"):
        if url_input_text:
            if run_redirect_check and redirect_mode == "snowflake" and not sf_customer:
                st.warning("Enter `Customer (Snowflake)` to run Snowflake regeneration checks.")
                return
            urls_to_check = [u.strip() for u in url_input_text.split("\n") if u.strip()]

            report_data = [(url, *calculate_url_cleanliness(url)) for url in urls_to_check]

            report_df = pd.DataFrame(
                report_data,
                columns=["Original URL", "Suggested URL", "Cleanliness Score", "QA Status", "Issues Found"],
            )

            if run_redirect_check and urls_to_check:
                redirect_results = []
                if redirect_mode == "quick":
                    progress = st.progress(0.0, text="Checking URL redirects...")

                    def _progress_cb(*args):
                        if len(args) == 2:
                            done, total = args
                            text = f"Checking URL redirects... ({done}/{total})"
                        else:
                            done, total, text = args
                        pct = 0.0 if total == 0 else min(done / total, 1.0)
                        progress.progress(pct, text=text)

                    try:
                        redirect_results = check_urls(urls_to_check, mode="quick", progress_cb=_progress_cb)
                    except Exception as e:
                        st.error(f"Redirect check failed in 'quick' mode: {type(e).__name__}: {e}")
                        redirect_results = []
                    finally:
                        progress.empty()
                else:
                    try:
                        page_names = [extract_page_name_from_url(u) for u in urls_to_check]
                        sf_rows = check_not_regenerated_pages(
                            page_names=page_names,
                            customer=sf_customer,
                            region=sf_region,
                            locale=sf_locale,
                            lookback_hours=sf_lookback_hours,
                            secrets=st.secrets,
                        )
                        for i, row in enumerate(sf_rows):
                            redirect_results.append(
                                {
                                    "url": urls_to_check[i],
                                    "http_status": 0,
                                    "final_url": "",
                                    "redirected": bool(row.get("not_regenerated")),
                                    "error_message": row.get("error_message", ""),
                                    "is_ok": not bool(row.get("not_regenerated")) and not row.get("error_message"),
                                    "mode": "snowflake",
                                    "page_name": row.get("page_name", ""),
                                }
                            )
                    except Exception as e:
                        st.error(f"Snowflake check failed: {type(e).__name__}: {e}")
                        redirect_results = []

                if redirect_results:
                    def _redirect_reason(r: dict) -> str:
                        if r.get("is_ok"):
                            return ""
                        if str(r.get("mode", "")) == "snowflake":
                            if r.get("error_message"):
                                return f"snowflake-check-error: {r['error_message']}"
                            return f"not-regenerated (snowflake): {r.get('page_name', '')}"
                        final_url = str(r.get("final_url", ""))
                        if "cookiefailure.do" in final_url.lower():
                            return f"url-blocked: cookie-gate -> {final_url} (status {r.get('http_status', 0)})"
                        if r.get("redirected"):
                            rtype = f" [{r['redirect_type']}]" if r.get("redirect_type") else ""
                            return f"redirect{rtype} -> {final_url} (status {r.get('http_status', 0)})"
                        if r.get("error_message"):
                            return f"url-error: {r['error_message']}"
                        return f"url-status: {r.get('http_status', 0)}"

                    reasons = [_redirect_reason(r) for r in redirect_results]
                    report_df["Redirect Check"] = ["Pass" if not reason else "Flag" for reason in reasons]
                    report_df["Redirect Reason"] = reasons
                    report_df["Redirect Mode"] = [str(r.get("mode", "quick")) for r in redirect_results]
                    report_df["HTTP Status"] = [int(r.get("http_status", 0) or 0) for r in redirect_results]
                    report_df["Final URL"] = [str(r.get("final_url", "")) for r in redirect_results]

            st.subheader("URL QA Report")

            status_counts = (
                report_df["QA Status"]
                .value_counts()
                .reindex(["Pass", "Corrected", "Review", "Reject"])
                .fillna(0)
                .astype(int)
            )
            cols = st.columns(4)
            cols[0].metric("✅ Pass", status_counts["Pass"])
            cols[1].metric("🔧 Corrected", status_counts["Corrected"])
            cols[2].metric("📝 Review", status_counts["Review"])
            cols[3].metric("❌ Reject", status_counts["Reject"])
            if run_redirect_check and "Redirect Check" in report_df.columns:
                redirect_flags = int((report_df["Redirect Check"] == "Flag").sum())
                st.metric("🔁 Redirect Flags", redirect_flags)

            st.dataframe(report_df, use_container_width=True)

            report_csv = report_df.to_csv(index=False).encode("utf-8")
            st.download_button(
                label="📥 Download Full QA Report as CSV",
                data=report_csv,
                file_name="url_qa_report.csv",
                mime="text/csv",
                key="uq_download_report",
            )
        else:
            st.warning("Please paste some URLs to run the QA process.")
