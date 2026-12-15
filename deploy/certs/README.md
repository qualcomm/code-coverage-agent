# Private CA certificates

Docker Compose mounts this directory read-only at `/etc/codecoverage-agent/certs`.
Certificate files are intentionally ignored by Git, so each deployment host has
its own copy.

When the model service named by `MODEL_SERVICE_URL` in `.env` uses a private
root CA, set `QGENIE_CA_SHA256` in `.env` to the root's SHA-256 fingerprint and
create it here with:

```bash
./deploy/deploy.sh install-ca
```

It writes `qgenie-ca-bundle.pem` after checking that fingerprint and sets this
value in `.env`:

```dotenv
QGENIE_CA_BUNDLE=/etc/codecoverage-agent/certs/qgenie-ca-bundle.pem
```

To provide a certificate manually, copy the PEM file here and set
`QGENIE_CA_BUNDLE` to its container path. Keep the system CA trust intact and
add only the private root/intermediate certificates needed to validate the
model service.
Never disable TLS verification.
