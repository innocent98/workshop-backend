# SOP: Staging-verified tags must carry the tested digest

**What shipped:** the `mark-verified` retag in `cd-staging.yml` is now a true copy (`--prefer-index=false`), and the
manual-rollback path in `cd-production.yml` requires the `verified-<digest>` proof tag to resolve to that same
digest, not merely to exist. **PR:** `fix/verified-tag-digest` → `develop`.

## Why (root cause)
The first staging deploy (run `48798779353`, 2026-12-11) built, deployed and passed the live E2E, but "Mark image
as staging-verified" failed:
`staging-verified-1d293c1… resolves to sha256:1878ede1…, not sha256:e98f4a47…`.

`build-push-action` pushes a **single-platform image manifest** here (`provenance: false`, `sbom: false`).
`docker buildx imagetools create` with ONE source defaults to `--prefer-index=true`, so it wraps that manifest in
a **new OCI image index** and pushes the index under the tags. The job log shows it plainly: `copying sha256:e98f…`
then `pushing sha256:1878…`. The tags therefore never named the tested bytes, and the post-tag check (correctly)
failed closed. The runner had buildx v0.39.1; the default is the same in v0.30.

Reproduced locally (`--dry-run`, a single-platform `redis` manifest as the source): `--prefer-index=true` → a new
index with a different digest; `--prefer-index=false` → the source manifest, byte-identical (same digest).

## How

| Decision | Choice | Rejected |
|---|---|---|
| Retag | `imagetools create --prefer-index=false`, and refuse to run if this buildx has no such flag | `crane copy` / `oras cp` (one more tool to install and pin on the runner); pushing provenance so the source is already an index (changes what gets built and scanned) |
| Post-tag check | unchanged: both tags must resolve to exactly the tested digest | accepting an index that *contains* the digest (production deploys by digest, so it must be the same digest) |
| Rollback proof | `verified-<digest>` must resolve to `<digest>` | existence-only (what `main` had): a same-name tag on other bytes would pass |

## What's involved
- `.github/workflows/cd-staging.yml`, job `mark-verified`, step "Add the verified tags to the tested image".
- `.github/workflows/cd-production.yml`, job `resolve-image`, rollback branch (`image_tag` set).
- No other `imagetools create` in the repo (`grep -rn imagetools .github scripts`).

## The stray tags from run 48798779353
`staging-verified-1d293c1de4f64ab5c65aa4314a95e4fbbabfd2ee` and `verified-sha256-e98f4a47…` point at the wrapper
index `1878ede1…`. **The next good run does not overwrite them:** it tags a new commit and a new digest (each build
gets its own `GIT_SHA`). They are harmless because every reader now fails closed on them:
- push to `main` at `1d293c1`: `sha-1d293c1` (`e98f…`) ≠ `staging-verified-1d293c1` (`1878…`) → refused (already true before this fix);
- manual rollback to `sha-1d293c1`: with this fix, `verified-sha256-e98f…` resolves to `1878…` ≠ `e98f…` → refused.
So `1d293c1`'s image cannot be promoted; the release that counts is the next verified `develop` commit (`main` is
fast-forwarded to it). Packages were not deleted. To make `1d293c1` promotable anyway, re-tag it correctly with a
token that has `write:packages`: `docker buildx imagetools create --prefer-index=false -t ghcr.io/innocent98/workshop-backend:<tag> ghcr.io/innocent98/workshop-backend@sha256:e98f4a47…` for both tags (this moves them).

## Verification
| Check | Result |
|---|---|
| Root cause | job log: `copying sha256:e98f…` → `pushing sha256:1878…`; local `--dry-run` reproduces with `--prefer-index=true` and shows a byte-identical copy with `false` |
| `actionlint` | clean |
| `bash -n` + `shellcheck -S warning` on both changed `run:` blocks | clean |
| Flag check as written | passes on local buildx v0.30.1 |
| Live | not yet: the merge of this PR into `develop` runs CD (staging); its "Mark image as staging-verified" must print `verified: … -> <the built digest>` for both tags |

## Operate / roll back
Revert the PR. With the old step, every `mark-verified` run fails at the post-tag check (fail closed): nothing wrong
ever gets promoted, but nothing can be promoted either.

## Follow-ups
- Production has never deployed yet; the first promotion will exercise the push-to-main lookup against a correctly tagged image.
