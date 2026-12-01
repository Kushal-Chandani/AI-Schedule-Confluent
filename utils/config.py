"""Settings lookup: environment variables (incl. .env) first, then Streamlit secrets."""
from __future__ import annotations

import os
from typing import Optional

from dotenv import load_dotenv

load_dotenv()


def get_setting(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.getenv(name)
    if value:
        return value.strip()
    try:  # Streamlit Community Cloud stores credentials in st.secrets
        import streamlit as st

        if name in st.secrets:
            secret = st.secrets[name]
            return str(secret).strip() if secret else default
    except Exception:  # no secrets.toml / not running under Streamlit
        pass
    return default
