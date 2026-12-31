# confgrab

A small, practical multi-conference paper grabber with a unified pipeline:
- Adapters: conference-specific link enumeration + metadata extraction
- Core: polite HTTP, retries, resume downloads
- Output: partitioned Parquet (metadata) + PDFs
- State: SQLite for resume / idempotency

## Quickstart

```bash
pip install -e .
confgrab fetch interspeech --year 2025 --out ./out --qps 2.0
```


## Supported venues

- interspeech (ISCA archive)
- acl / emnlp / naacl (ACL Anthology; use --year 0 for full history)

## Examples

```bash
confgrab fetch acl --year 0 --out ./out --qps 1.0
confgrab fetch acl --year 2024 --out ./out --qps 1.0
confgrab fetch interspeech --year 2025 --out ./out --qps 2.0
```


## Supported venues

- interspeech
- acl / emnlp / naacl (ACL Anthology)
- iclr (OpenReview)

Examples:

```bash
confgrab fetch iclr --year 2025 --out ./out --qps 1.0
confgrab fetch iclr --year 0 --out ./out --qps 1.0   # full history
```
