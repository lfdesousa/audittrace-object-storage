# audittrace-object-storage

Object-storage provider abstraction shared by [AuditTrace-AI](https://github.com/lfdesousa/AuditTrace-AI) and `audittrace-content-control`. Exposes a single `S3ObjectStorageProvider` ABC with two backends:

- **`MinIOObjectStorageProvider`** — wraps the `minio` library (default for laptop and homelab).
- **`AWSObjectStorageProvider`** — wraps `boto3.client('s3')`, IRSA-native via boto3's default credential chain (no explicit key plumbing needed on EKS).

Anchors [ADR-006](https://github.com/lfdesousa/audittrace-deployment/blob/main/docs/adr/ADR-006-object-storage-aws-s3.md) in the deployment repo.

## Install

```bash
pip install "audittrace-object-storage @ git+https://github.com/lfdesousa/audittrace-object-storage.git@v0.2.0"
```

## Usage

```python
from audittrace_object_storage import create_provider, ObjectStorageConfig

# MinIO (laptop/homelab default)
config = ObjectStorageConfig(
    backend="minio",
    endpoint="localhost:9000",
    access_key="minioadmin",
    secret_key="...",
    secure=False,
)

# AWS S3 with IRSA (EKS production)
config = ObjectStorageConfig(
    backend="aws",
    region="eu-central-2",
    use_irsa=True,  # boto3 reads AWS_ROLE_ARN + AWS_WEB_IDENTITY_TOKEN_FILE
)

provider = create_provider(config)

with provider.get_object("memory-shared", "episodic/2026-05-21.md") as reader:
    content = reader.read().decode("utf-8")
```

## Staged write

For bytes that arrive piece by piece, with the length not known, and that must not become an object until the caller says so:

```python
with provider.staged_put("memory-shared", "quarantine/abc/original", "image/png") as staged:
    for piece in pieces:
        staged.write(piece)   # full 5 MiB parts go to the store as they fill
    staged.seal()             # the last part is sent; still no object
    staged.commit()           # the object exists from here
```

Leaving the block without a call to `commit()` aborts: no object and no parts. `staged.abort()` does it at once, for a refused file. An abort the store did not take can be tried again (another `abort()`, or the block exit). After a part failed to store, only an abort is left.

In asyncio code, `abort()` and the block exit do store I/O, and an abort waits for a call that is still running. Run them in a thread, like `write` and `commit`: end the write with `await asyncio.to_thread(staged.commit)` or `await asyncio.to_thread(staged.abort)`, shielded from cancellation; after that the block exit does no I/O.

Run `staged_put` itself where cancellation cannot orphan it: a task cancelled while the upload is being opened in a thread has no object to abort it with.

### What the deployment must provide

- **The abort grant.** `s3:AbortMultipartUpload` on every key written this way. Without it the parts stay (the failed abort is logged with its stack).
- **A lifecycle rule** on the bucket with `AbortIncompleteMultipartUpload`. A killed process aborts nothing, and a part whose client gave up can still land after an abort: the rule is the only cleaner of those.

## Running the tests

The `staged_put` tests need a real S3 store and fail (never skip) without one. CI uses RustFS, pinned by digest (see the workflow):

```bash
export STAGED_PUT_TEST_ENDPOINT=127.0.0.1:9000 STAGED_PUT_TEST_USER=... STAGED_PUT_TEST_PASSWORD=...
make test
```

## Discipline

- Per-file ≥90 % coverage gate (`make test`).
- Zero-skip policy in CI.
- All resources via `with` / contextlib — no `gc.collect()`, no `try/finally` for close.
- Module size floor: < 300 LOC per file.
- IRSA assertion: `AWSObjectStorageProvider` fails loud if `use_irsa=True` and `AWS_WEB_IDENTITY_TOKEN_FILE` env var is missing.

## Dependencies are hash-locked

CI and `make install` go through `scripts/install-locked.sh`: the build backend and pip itself from `requirements/build.lock`, the dependencies from `requirements/{runtime,dev}.lock`, all with `pip install --require-hashes`; the project is then installed with `--no-deps --no-build-isolation`, building with the locked backend. Nothing resolves a version range at build time, and a test (`tests/test_dependency_lock.py`) fails if any workflow, composite action, Makefile, Dockerfile or script installs anything else, or if a lock drifts from `pyproject.toml`. Workflow `run:` strings are judged as YAML decodes them, and any Python-level call into pip is refused; two forms are declared residuals the test does not cover: a program fetched and run with `curl ... | sh`, and a third-party action that installs through its `with:` inputs. Upgrades are deliberate: run `make lock` (needs `uv`; picks the newest releases at least 14 days old, override with `LOCK_MIN_AGE_DAYS`), review the diff, run the full gates, commit the lock with the change.

## License

AGPL-3.0
