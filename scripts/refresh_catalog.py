"""Run one live scrape of all sources and write data/catalog.json.

Usage: python scripts/refresh_catalog.py [--sources nsp,ssp-karnataka,aicte,buddy4study]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass

from scholarsnap.catalog import Catalog  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sources", default="")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(name)s: %(message)s")
    cat = Catalog()
    cat.load()
    status = asyncio.run(cat.refresh(sources=[s for s in args.sources.split(",") if s] or None))
    for name, st in status.items():
        print(f"{name:15} ok={st.get('ok')} count={st.get('count')} secs={st.get('seconds')} err={st.get('error')}")
    print("total records:", len(cat.records), dict(Counter(r.source for r in cat.records)))


if __name__ == "__main__":
    main()
