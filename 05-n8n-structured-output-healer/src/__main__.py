"""`python -m src` entrypoint: Apify runtime when on the platform, CLI otherwise."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from main import entrypoint  # noqa: E402

entrypoint()
