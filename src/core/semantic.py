"""Shared embedding model loader for semantic similarity checks."""
from __future__ import annotations

import streamlit as st


@st.cache_resource(show_spinner=False)
def get_embedding_model():
    """Load BAAI/bge-small-en-v1.5 via fastembed (cached per server session)."""
    from fastembed import TextEmbedding  # noqa: PLC0415 — intentional lazy import
    return TextEmbedding(model_name="BAAI/bge-small-en-v1.5")
