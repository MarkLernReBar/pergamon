"""Copy SEC filing data for chosen CIKs from the public syncster-data dataset.

Thin wrapper around pergamon.providers.public_filings. Needs the optional pyarrow extra:

    uv run --with pyarrow python scripts/import_filings.py import --store ./filings --cik 320193
"""

from __future__ import annotations

from pergamon.providers.public_filings import main

if __name__ == "__main__":
    raise SystemExit(main())
