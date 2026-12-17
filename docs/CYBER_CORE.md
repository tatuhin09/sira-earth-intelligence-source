# SIRA Cyber Core • Phase 01

এই মডিউলে বাংলা বা ইংরেজি প্রশ্ন থেকে NIST-এর প্রাসঙ্গিক নির্দেশনা দেখা যায়। উত্তর হিসেবে মূল ইংরেজি উদ্ধৃতি, উৎস ও হ্যাশ পাওয়া যায়। বাংলা শব্দের তালিকা সীমিত। ফল না পেলে আরও নির্দিষ্ট শব্দ বা সরাসরি CSF ID দিয়ে খুঁজুন।

## Quick start

From the repository root with Python 3.10+ and the standard library, run

```sh
python3 sira.py cyber search "ব্যাকআপ পরীক্ষা" --limit 1
python3 sira.py cyber related PR.DS-11
python3 sira.py cyber triage --logging-gaps 1 --auth-failures 4
python3 sira.py cyber benchmark
python3 sira.py cyber dataset
python3 sira.py cyber hardware
python3 -m unittest discover -s tests -p 'test_cyber_core.py'
```

Benchmark and dataset commands save separate runs under `runs/`. Set `--root DIR` before `cyber` for an alternate output directory. Hardware inspection optionally uses installed PyTorch. No provider key is needed.

## Review a batch locally

Pass only de-identified, non-overlapping count increments for one environment. Each row uses Unix seconds, one signal name and an integer count. The caller must remove duplicates. Never send raw logs, identities, secrets or production incident records to the notebook.

```sh
printf '%s\n' '{"at":60,"signal":"auth_failures","count":3}' \
  '{"at":850,"signal":"auth_failures","count":2}' | python3 sira.py cyber logs
```

The CLI groups events into 900-second UTC windows. It flags five failed sign-ins or any unexpected admin grant, logging gap, backup failure, endpoint alert or network anomaly. These are local review heuristics. No response action runs. Omitted counters remain unknown, absent windows are omitted, and low counts do not establish safety. Limits are 512 characters per line including newline, 10,000 lines and 96 distinct windows. See `cyber triage --help` for signal names. JSON uses underscores.

## Evidence and measurement

The [NIST OSCAL CSF 2.0 catalog](https://github.com/usnistgov/oscal-content/blob/f0de6d8d8c059d374f15e0ae07508d82e370fc1d/nist.gov/CSF/v2.0/json/NIST_CSF_v2.0_catalog.json) is a single [CC0 source](https://github.com/usnistgov/oscal-content/tree/f0de6d8d8c059d374f15e0ae07508d82e370fc1d). The extract retains 106 active outcomes and 363 examples. To reproduce it, download the linked raw file and run `python3 tools/build_cyber_catalog.py PATH_TO_JSON`. The builder checks the source digest, and the loader checks the resulting digest. Exact source IDs and hashes help trace evidence. They do not establish independent corroboration.

[Public development report](../benchmarks/cyber_baseline.json) records deterministic fields from the first revision. The two diagnostics ask different questions.

- The bilingual set has 20 paired queries and four paired negatives written alongside the vocabulary. BM25 searches statements and examples. Expanded search returned the expected ID within three results on 20/20 per language and abstained on all eight negatives. The paired translations and vocabulary overlap make this an optimistic check.
- The harder English diagnostic uses the 63 examples linked to those 20 outcomes as queries against only the 106 statements. BM25 got 19 first and 40 within three. The experimental ranker combines BM25 with character 3–5 gram IDF cosine using reciprocal rank fusion. It got 26 first and 49 within three. Nine top-three gains and zero top-three regressions on this development set leave 14 cases for review. This ranker is confined to the experiment. The review queue records missed IDs without changing the runtime.
- Training candidates exclude all 20 development outcomes and all repeated normalized example texts, leaving 296 source-linked mappings pending review. No weight training or automatic promotion occurs. The independent evaluator, private holdout and owner review remain separate. Next, review the 14 misses, collect independently authored tasks and assess regressions before considering activation.

## Kaggle

Open [SIRA_Cyber_Core.ipynb](../tools/SIRA_Cyber_Core.ipynb) in a new notebook. Run all cells with Internet for setup or set LOCAL_REPO to a clean Git checkout of [the pinned code](https://github.com/tatuhin09/sira-earth-intelligence-source/commit/3aa3691bb8c14399f216fb87838fe0a8fdaf10d7) for offline use. The notebook checks the Git tree and runs CPU tests, diagnostics, a synthetic example and candidate export in a fresh directory. Save the hardware JSON and run outputs before ending the session. The notebook leaves existing training sessions, checkpoints and models alone.

## Retrieval experience

Run `python3 sira.py cyber experience-eval` to rebuild the public replay and transfer report. Run `python3 sira.py cyber recall "Which outcome covers disk encryption for laptops?"` for experimental English lookup with citations. Both commands accept the existing global `--root` option.

The local snapshot under `memory/cyber/` records the 14 errors from the pinned Phase 01 diagnostic. Its entries link each example, its source hash, its outcome and the original three predictions. The first run writes the snapshot atomically. Later runs check it against the pinned catalog and report. The candidate moves the outcome of the closest remembered example to first place at character-feature cosine similarity of 0.45 or higher. It shows the example that influenced the result.

In the [recorded experiment](../benchmarks/cyber_experience_baseline.json), the statement ranker and the memory candidate scored 0 and 14 respectively on 14 replayed errors, 5 and 6 on 12 newly authored prompts, and 187 each on 345 other distinct, unambiguous catalog examples. All scores count correct outcomes in the first three results. The 12 prompts are public development cases written with knowledge of the earlier gaps. The ordinary bilingual search has a larger index that already includes the examples. These experiments measure transfer against the English statement ranker. They do not measure changes to the ordinary search or model weights.
