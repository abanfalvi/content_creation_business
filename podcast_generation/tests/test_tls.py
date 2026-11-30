"""HTTPS goes through the OS certificate store with a single copy of truststore.

Two copies (pip's vendored one, injected by pip-system-certs, and the standalone one httpcore2 uses) made every
HTTPS request recurse forever inside ssl.py: "RecursionError: maximum recursion depth exceeded".
"""
import ssl

import truststore


def test_the_package_injects_the_standalone_truststore_once():
    import podcast_generation  # noqa: F401  (importing the package is what injects it)

    assert ssl.SSLContext is truststore.SSLContext


def test_a_truststore_context_can_change_its_verify_mode_without_recursing():
    # truststore does this on every handshake on Windows (it turns verification off while the OS checks the chain).
    ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False

    ctx.verify_mode = ssl.CERT_NONE

    assert ctx.verify_mode == ssl.CERT_NONE


def test_a_second_injection_changes_nothing():
    truststore.inject_into_ssl()
    truststore.inject_into_ssl()

    ctx = ssl.create_default_context()

    assert isinstance(ctx, truststore.SSLContext)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
