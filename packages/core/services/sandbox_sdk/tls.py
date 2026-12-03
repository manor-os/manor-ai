"""TLS for runners reached over the public internet (``https://`` base URLs).

A runner outside the cluster's private network answers on 443 behind a
reverse proxy that accepts only a client certificate signed by the runner CA
(``scripts/cloud/sandbox-runner/runner-tls.sh``). The control plane reads,
as PEM text:

* ``SANDBOX_RUNNER_TLS_CA``: the only CA a runner's server certificate may
  chain to (public CAs are not trusted for runners);
* ``SANDBOX_RUNNER_TLS_CLIENT_CERT`` / ``SANDBOX_RUNNER_TLS_CLIENT_KEY``: the
  certificate this side presents.

None of them set: an ``https://`` runner is verified against the system CAs
with no client certificate. ``http://`` runners (a private network) never
use TLS.
"""
from __future__ import annotations

import os
import ssl
import tempfile
from functools import lru_cache

CA_ENV = "SANDBOX_RUNNER_TLS_CA"
CLIENT_CERT_ENV = "SANDBOX_RUNNER_TLS_CLIENT_CERT"
CLIENT_KEY_ENV = "SANDBOX_RUNNER_TLS_CLIENT_KEY"


def _pem(name: str) -> str:
    # Secrets often arrive with literal "\n" when set from a one-line value.
    return os.getenv(name, "").strip().replace("\\n", "\n")


@lru_cache(maxsize=4)
def _context(ca: str, cert: str, key: str) -> ssl.SSLContext:
    if bool(cert) != bool(key):
        raise ValueError(f"{CLIENT_CERT_ENV} and {CLIENT_KEY_ENV} must be set together")
    context = ssl.create_default_context(cadata=ca) if ca else ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if cert:
        # load_cert_chain reads files only: hand it a private file for the
        # duration of the call.
        with tempfile.TemporaryDirectory(prefix="manor-runner-tls-") as directory:
            path = os.path.join(directory, "client.pem")
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as handle:
                handle.write(f"{cert}\n{key}\n")
            context.load_cert_chain(path)
    return context


def runner_ssl_context() -> ssl.SSLContext:
    """The context for ``https://`` runners, built once per configuration."""

    return _context(_pem(CA_ENV), _pem(CLIENT_CERT_ENV), _pem(CLIENT_KEY_ENV))


__all__ = ["CA_ENV", "CLIENT_CERT_ENV", "CLIENT_KEY_ENV", "runner_ssl_context"]
