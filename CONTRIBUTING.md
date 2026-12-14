# Contributing to Cloud Space

Thanks for your interest in contributing to **cloud-space**.

## Workflow

1. Fork the repository and create a topic branch from the default branch (`master`).
2. Keep pull requests focused on a single bug fix or enhancement.
3. Do not commit credentials, tokens, or personal data. Never commit provider tokens, your `CLOUDSPACE_PASSWORD`, session secrets, or the contents of a `CLOUDSPACE_DATA_DIR`.
4. Run the local checks before opening a pull request:

```sh
.venv/bin/python -m pytest
```

## Reporting issues

- Search existing issues first to avoid duplicates.
- Include reproduction steps, expected vs. actual behaviour, and your environment (OS, runtime/tool versions).
- For security issues, follow [SECURITY.md](SECURITY.md) instead of opening a public issue.

## Code of conduct

Participation is covered by [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
