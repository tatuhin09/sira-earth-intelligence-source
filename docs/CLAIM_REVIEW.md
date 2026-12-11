# Local claim review

Phase 1a is a staging workflow. An owner-approved proposal stays in the local review queue under `memory/claim_review/`. The active knowledge store and existing research workers use their current paths. Connect background learning to this workflow only after the evaluation and snapshot gates are available.

## Submit and review

Save JSON with a `claim` and either an `evidence` list or a `library_query`. A library query uses the existing FTS index and returns only passages from evidence-eligible collections. For submitted evidence, include the observed HTTP(S) `url`, the `content` passage, and a `publisher` slug identifying the original producer. Include `canonical_url` and `origin_url` when the publisher declares an alternate canonical location or a syndicated origin. Include `source_date` in YYYY-MM-DD format when known. Supply different publisher IDs only for independently produced work. Source details and content stay local to the queue.

```bash
python3 sira.py claims propose proposal.json
python3 sira.py claims list
python3 sira.py claims show PROPOSAL_ID
python3 sira.py claims approve PROPOSAL_ID --support 1 2
python3 sira.py claims reject PROPOSAL_ID --note "Origin or support could not be established"
```

Each new proposal starts quarantined. In `show`, review the excerpts, provenance, and duplicate links. Approval attests that the two selected items directly support the claim and originate independently. Use the owner’s local shell for review. The queue has no operation that publishes a claim.

## Review audit record

`claims show PROPOSAL_ID` includes the decision status, UTC review time, selected evidence numbers, and optional note. The decision is stored on the proposal row; its ID is the SHA-256 of the claim, evidence, and independence assessment under the current policy. A proposal can transition out of quarantine only once. The CLI and store API reject a second review, preserve the first decision on resubmission, and expose no delete operation.

## Source independence

Two items count as one origin if any of the rules below link them. Linked copies form a single group, including across chains of mirrors.

- The normalized observed, canonical, or syndication-origin URLs overlap. Normalization folds HTTP and HTTPS, hostname case, and the `www.` prefix. It removes default ports, fragments, and common tracking parameters while preserving meaningful query arguments.
- The publisher IDs or hostnames match. Use the same publisher ID across an organization’s domains. The local library uses its configured source folder as that identifier. An unknown publisher cannot count toward approval.
- The SHA-256 hashes match after Unicode, case, and whitespace normalization, or both indexed excerpts have the same underlying file hash.
- At least 85% of the smaller set of distinct three-word sequences appears in the larger set, and both sets contain at least 10 such sequences. The inclusive threshold is `NEAR_DUPLICATE_PERCENT` in `src/sira/claim_independence.py`. The score is shared distinct sequences divided by the smaller distinct-sequence count.

`tests/test_claim_review.py` checks that a copy with 17 of 20 shared sequences (85%) is grouped, while a fixture with 16 of 20 (80%) stays separate. It also checks that independently written accounts of the same subject stay separate. Dedicated tests cover the A–B–C copy chain, same-publisher articles on different domains, and rejection when approval selects a pair in the same group.

The owner should check original reporting and direct support before approving. Claim-specific tests will need an owner-written or owner-approved suite when that verification path is added.

## Limitations

- Phase 1a approval records lack tamper evidence. Reviewer identity relies on the owner's local OS account. Anyone with direct write access to the SQLite file can alter or delete records outside the application.
- Near-duplicate detection has been tested on word-sequence fixtures. Detection of paraphrases, translations, and structurally rewritten copies remains unverified. A shared passage can also group independently written material.

## Before Phase 1b

- Add a hash-chained, append-only approval log signed with an owner-controlled key. Verify the signature and bind the approval to the exact claim and evidence before any promotion. Keep a signed checkpoint outside the review database so truncation can be detected.
- Add paraphrase, translation, and rewritten-copy fixtures alongside independently written reports on the same topic. Record the detection coverage and any cases that still need manual provenance review.

## Sandbox verification

The Linux `sandbox-conformance` job for baseline `99209e8` ran all four sandbox tests, including the live namespace isolation test, and passed. The Phase 1a review runner received a namespace permission error from Bubblewrap before the probe could execute. The review compared the Phase 1a diff against the baseline and checked the sandbox files byte-for-byte.

The commit changes only these files:

- `docs/CLAIM_REVIEW.md`
- `src/sira/claim_independence.py`
- `src/sira/claim_review.py`
- `src/sira/cli.py` (local claim queue commands)
- `tests/test_claim_review.py`

The sandbox workflow, test, and runner files match the baseline, including `.github/workflows/core-ci.yml`, `tests/test_candidate_sandbox.py`, `src/sira/candidate_sandbox.py`, `src/sira/engineering_verification.py`, and `src/sira/improvement.py`. Depend on the baseline CI result for the unchanged isolation implementation.

[Baseline Linux sandbox-conformance job](https://github.com/tatuhin09/sira-earth-intelligence-source/actions/runs/48857721022/job/150239909399)
