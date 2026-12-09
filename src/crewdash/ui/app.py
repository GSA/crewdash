"""Entry script of the crew-dash Streamlit app; ``crewdash-svc ui`` runs it.

It sets the page configuration and registers the seven pages with
``st.navigation`` (each a script under ``screens/`` with a fixed URL path).
Charts follow the app's light or dark theme.
"""

from __future__ import annotations

import streamlit as st

from crewdash.ui.nav import DEFAULT_PAGE, PAGES


def main() -> None:
    """Configure the app, register its pages, and run the current page."""
    st.set_page_config(page_title="crew-dash", layout="wide")
    pages = [
        (
            st.Page(page.script, title=page.title, default=True)
            if page.key == DEFAULT_PAGE
            else st.Page(page.script, title=page.title, url_path=page.url_path)
        )
        for page in PAGES
    ]
    current = st.navigation(pages)
    current.run()


main()
