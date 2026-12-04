## What this changes

<!-- One or two sentences. Link the issue or proposal it answers, if any. -->

## Kind

- [ ] Worked example (test case)
- [ ] Dictionary entry or review
- [ ] Guideline
- [ ] Outside source
- [ ] Test
- [ ] Code

## Checks

- [ ] `biogrounder validate` passes (CI runs it too: every ID must exist and be current)
- [ ] `pytest -m "not live"` passes
- [ ] If it changes how terms are chosen: `evaluate` before and after (or `score_answer` per example in client mode)

| | precision | recall | lenient recall | forbidden found |
|---|---|---|---|---|
| before | | | | |
| after | | | | |

- [ ] If an AI drafted any of it, I have read and checked all of it
- [ ] No API keys, personal data or text I don't have the right to share
- [ ] My commits are signed off (`git commit -s`): I wrote this or have the right to submit it under the project licence ([section 8](https://github.com/djportUCD/biogrounder/blob/main/LICENSE))
