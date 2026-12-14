# AI Lessons Learned — Cloud Space

This page captures what I learned while building, modernizing, and testing **cloud-space** with AI coding tools.

## Key Takeaways

- Building an offline demo mode with sample files and photos first let me iterate on UI workflows and folder transfers with AI without risking real cloud accounts.
- Reviewing AI-generated auth and proxy handling line by line was essential—especially trusted proxy headers for HTTPS sign-in and reading checkbox state directly on folder transfers.
- Unifying multiple provider APIs behind a single workspace abstraction kept provider-specific quirks isolated.

## Workflow Notes

- I keep verification automated (unit tests, linters, or offline checks) so AI-assisted changes are validated objectively rather than by eye.
- I review security-sensitive paths—credentials, proxy headers, serialization, and file I/O—explicitly before publishing a repository.
