import streamlit as st
import pandas as pd
import string

from src.core.spell_check import check_spelling, suggest


def is_valid_keyword(keyword: str) -> bool:
    """
    Checks if a keyword contains only ASCII "normal text".
    """
    if not isinstance(keyword, str) or not keyword.strip():
        return False
    allowed_chars = string.ascii_letters + string.digits + string.whitespace + "'-" + '"'
    allowed_set = set(allowed_chars)
    for char in keyword:
        if char not in allowed_set:
            return False
    return True


def render_keyword_validator():
    """Renders the Keyword Validator tool."""

    st.header("✅ Keyword Validator")
    st.markdown(
        "Checks for non-ASCII/special characters and spelling errors in keywords. "
        "Paste keywords below to find invalid entries."
    )

    with st.sidebar:
        st.markdown("---")
        st.subheader("⚙️ Keyword Validator")
        check_spelling_enabled = st.checkbox("Spelling check", value=True, key="kv_en_spelling")

    validator_input_text = st.text_area(
        "Paste keywords here to validate:",
        height=300,
        key="kv_validator_input",
        placeholder="valid keyword\n-another- one\nkeyword with émoji 👍",
    )

    if st.button("Validate Keywords", key="kv_validate_btn"):
        if not validator_input_text:
            st.warning("Please paste some keywords to validate.")
            return

        keywords_to_check = [kw.strip() for kw in validator_input_text.split("\n") if kw.strip()]

        rows = []
        for kw in keywords_to_check:
            issues = []
            if not is_valid_keyword(kw):
                bad = sorted({c for c in kw if not c.isascii() or (not c.isalnum() and c not in " '-\"")})
                issues.append("special chars: " + " ".join(bad))
            if check_spelling_enabled:
                ok, misspelled = check_spelling(kw)
                if not ok:
                    hints = []
                    for w in misspelled[:3]:
                        s = suggest(w)
                        hints.append(f"{w}→{','.join(s) if s else '?'}")
                    issues.append("spelling: " + "; ".join(hints))
            rows.append({"Keyword": kw, "Issues": " | ".join(issues), "Valid": len(issues) == 0})

        result_df = pd.DataFrame(rows)
        flagged = result_df[~result_df["Valid"]]
        passed = result_df[result_df["Valid"]]

        st.subheader("Validation Results")
        c1, c2, c3 = st.columns(3)
        c1.metric("Total", len(result_df))
        c2.metric("Passed", len(passed))
        c3.metric("Flagged", len(flagged))

        if not flagged.empty:
            st.markdown("**Flagged keywords**")
            st.dataframe(flagged[["Keyword", "Issues"]], use_container_width=True, hide_index=True)
            st.download_button(
                label="📥 Download Flagged Keywords",
                data=flagged[["Keyword", "Issues"]].to_csv(index=False).encode("utf-8"),
                file_name="flagged_keywords.csv",
                mime="text/csv",
                key="kv_download_flagged",
            )
        else:
            st.success("All keywords are valid!")
