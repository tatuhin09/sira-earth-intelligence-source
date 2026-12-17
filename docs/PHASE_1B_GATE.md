# Phase 1b release criteria

This policy is for owner review before the first scored run. Freeze it with the accepted holdout and scoring rubric. If either changes, assign a new version, preserve the previous artifacts, and rescore the baseline and candidate on the new version. Review results only against the policy recorded before the run.

## Promotion threshold

Use the same 50 owner-approved items and the same model, decoding settings, retrieval settings, and scorer for the baseline and candidate. Compare answers across the current active snapshot and exactly one preregistered candidate. Use a fixed seed when the execution path supports one. Grade every item with the fixed rubric, including qualified abstentions. An incomplete run or operational failure has no promotion result.

A candidate passes evaluation only if all four conditions hold:

1. **Overall improvement** of at least 5 correct items out of 50, equivalent to 10 percentage points.
2. **Category guardrail** of at most 1 net loss in each 10-item category.
3. **Critical items** all pass. Their revision IDs are designated in the owner-approved private manifest before scoring.
4. **Paired evidence** passes a one-sided exact McNemar test at 0.05. Count gains where the candidate corrected a baseline error, and losses where the candidate regressed. The p-value is the probability of observing at least that many gains under a binomial distribution with gains plus losses trials and a 0.5 success probability. Five gains and zero losses meet both overall conditions. Six gains and one loss meet the net improvement rule and fail the paired test. Treat this as a gate on the frozen item set. Generalization beyond that set requires further evaluation.

Return aggregate and per-category scores to the owner. Keep the question-level answers and scores evaluator-only. Keep holdout questions, answers, and grading rubrics out of the research corpus, vector index, memory, worker logs, and training export. Give the answerer only its evaluation prompt in an isolated, read-only run with persistence disabled. Avoid adapting candidates to holdout outcomes. Use a development set for tuning.

Bind the receipt to the active snapshot hash, candidate hash, holdout version and digest, rubric/scorer version, and model configuration. Require an independently verifiable signed owner approval for the exact candidate and receipt. Re-evaluate if the active snapshot changes before activation.

## Owner signature verification

Verify the detached holdout review signature as OpenSSH SSHSIG on the exact manifest bytes. Call `ssh-keygen -Y verify` with namespace `sira-holdout-review-v1`, identity `sira-owner`, and `/etc/sira/trust/allowed_signers`. Provision that file with a single entry matching the independently pinned public key at `/etc/sira/trust/owner_ed25519.pub`, using the format `sira-owner namespaces="sira-holdout-review-v1" ssh-ed25519 <base64-key>`. Require a successful verifier exit and independently match the evaluation artifact's SHA-256 to the signed manifest. Test keys and signatures belong only in temporary fixtures.

The signed claim-approval log uses `sira-claim-approval-v1` and identity `sira-owner`, with a separate offline Ed25519 key pair. Pin its independently verified public key at `/etc/sira/trust/claim_owner_ed25519.pub`. Its separate `/etc/sira/trust/claim_allowed_signers` contains one `sira-owner namespaces="sira-claim-approval-v1" ssh-ed25519 <claim-base64-key>` entry. Keep both private keys offline. Verify each signing purpose under its assigned key and namespace.

## Synthetic implementation

The review branch provides an in-memory SQLite fixture with no production snapshot, key, holdout, checkpoint, CLI or worker integration. Mutations are disabled by default, and the fixture kill switch starts on. Tests that opt in can only change the fixture's own database. Production integration and activation are separate decisions after recorded owner approval and successful host permission verification.

- The evaluator freezes 50 generated fixture items in five ten-item categories with 13 critical items and sends question-only frames to a deterministic synthetic answer table. The CPU-only mock evaluator checks packet shape and replays outcomes before approval. It is not an isolation boundary for running production models or arbitrary answerers.
- The receipt binds both snapshot hashes, the fixture epoch, holdout version and digest, rubric and scorer versions, and model configuration. It is approved only when an SSHSIG-verified chain reaches the independently supplied fixture checkpoint and the final approval names that receipt hash. Both the allowed-signers entry and checkpoint are provided as fixture data in memory.
- Rollback changes the in-memory active pointer in one transaction after verifying the current and previous snapshot hashes. The final promotion rechecks the kill switch and epoch inside the same lock and explicit SQLite transaction that updates the pointer. A kill-switch change invalidates an in-flight promotion even if the switch is flipped back before commit. The dry run verifies and rolls back a scratch candidate while keeping the same fixture active hash.
- The 64 synthetic development records are stored under `benchmarks/synthetic_dev/`. The overlap check rejects exact normalized SHA-256 matches and lexical near-duplicates detected by word trigram and sequence similarity. Paraphrases and translated copies can pass this check. The fixture suite compares only synthetic prompts.

## Synthetic restart tests

`python3 -m unittest discover -s tests -p test_phase1b_synthetic.py -v` runs the fixture recovery checks with OpenSSH `ssh-keygen`. The tests copy synthetic state into temporary SQLite databases with DELETE and WAL journals and full synchronization. A child process exits immediately before or after promotion and rollback commits. A fresh process verifies the active and previous snapshot hashes, verification flags, epoch, and database integrity. The tests also check the persisted kill switch and verify that staging, rollback, and kill-switch changes take the SQLite write lock before reading state.

These checks cover process termination on local SQLite fixture storage. Production storage and host validation remain separate.

## Trust and holdout storage

Use separate Linux service accounts for the learner and the evaluation gate. Deploy these files outside the project checkout and every library and export root.

| Item | Linux location | Access |
|---|---|---|
| Pinned owner Ed25519 public key | `/etc/sira/trust/owner_ed25519.pub` | OpenSSH `ssh-ed25519 <base64-key>` line with an optional comment. Root-owned directory and file. Gate gets read access. |
| Holdout allowed signers | `/etc/sira/trust/allowed_signers` | `root:sira-eval`, mode `0640`. Gate gets read access. Learner read, write-open, and replacement probes must be denied. |
| Claim public key and allowed signers | `/etc/sira/trust/claim_owner_ed25519.pub`, `/etc/sira/trust/claim_allowed_signers` | Separate pinned claim key and namespace. `root:sira-eval`, mode `0640`. Gate gets read access. |
| Latest trusted signed-log head | `/var/lib/sira-trust/approval-head` | Root-owned directory and file. Gate gets read access. Owner or an authorized supervisor advances it atomically from the previously trusted head after verification. |
| Accepted questions and rubric | `/var/lib/sira-eval/holdout/<version>/` | Owner-controlled storage with read access for the evaluation service. The learner and training exporter have no read or write access. |
| Owner private signing key | Owner-controlled offline machine or hardware token | Owner only. The signing key stays outside SIRA. |

Use root-owned directories with mode `0750` and files with mode `0640` and a dedicated evaluator group. Keep the learner and training exporter out of that group and out of the owner account. Validate these permissions under the actual service identities. Confirm the learner cannot read the holdout or allowed signers, replace protected trust files, rename their parent directories, or redirect the gate to a different trust source. Treat an absent or inconsistent checkpoint as a hard failure. These are deployment targets that require provisioning and access checks on the intended host.

## Remaining Phase 1b validation

- The fixture stores paused status and epoch in the same in-memory SQLite state row as the active pointer. For production, keep that state in the same persistent SQLite database across the writer processes. The final check and pointer update must share a transaction that acquires the database write lock before reading the state. The process-local lock provides protection within a process.
- Repeat promotion and rollback tests against the intended on-disk storage backend. Inject process termination before and after the durable SQLite commit, or before and after the fsync and same-filesystem rename steps for a filesystem-backed pointer. Reopen in a fresh process and verify that the active hash identifies a complete, verified snapshot and the previous hash is recoverable. In-memory results establish thread-level behavior only.
- Run any comparison with the real holdout under the evaluator account. Expose only pass or fail to the learner and development pipeline. Keep prompts, item indices and detailed matches inside the evaluator boundary. Add cases for paraphrases and translations before relying on this check for semantic overlap.

## Before enabling background learning

- Owner review and freeze of all holdout answers and item revisions, with a verified evaluator-only mount.
- A promotion gate that enforces the frozen rules and signed approvals against the externally pinned key and checkpoint.
- Atomic rollback to the previous verified snapshot, with a tested restore.
- A tested learning kill switch that blocks new learning work and promotions while the last active snapshot continues serving reads.

Background learning workers and automatic promotion are gated on all four conditions.
