"""Multi-agent pipeline that turns books into podcast episodes.

Importing the package loads `.env` (see `settings`), so submodules can read
environment variables without calling `load_dotenv()` themselves.

It also makes Python's HTTPS use the operating system's certificate store (needed behind a TLS-inspecting proxy).
This is done here, exactly once, with the standalone `truststore` that `httpcore2` (the HTTP client of
huggingface_hub 2.x) uses too. Do not add `pip-system-certs`: it injects pip's *vendored* copy of truststore
first, and the standalone copy imported later then recurses forever inside `ssl.py` (RecursionError).
"""
import truststore

from . import settings as settings  # noqa: F401  (side effect: loads .env)

truststore.inject_into_ssl()
