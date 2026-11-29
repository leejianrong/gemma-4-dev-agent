# External trajectories: SWE-smith (2026-11-29)

Owner approved teacher traces and LoRA for this competition (A50). SWE-smith trajectories are external data
(MIT, `SWE-bench/SWE-smith-trajectories`), not competition data, so rules 4b do not apply. Nothing converted is committed.

## Converter

`python -m analysis.smith_dataset OUT TEMPLATE_JSONL SHARD.parquet... [--max N] [--per-repo N] [--per-instance N]`
needs `pyarrow` (scratch venv, not a project dependency). The template is a teacher `train.jsonl`: it supplies the system
prompt, the user layout and the tool schemas. Tool map: `bash` to `run_command`, editor `view` to `read_file` (a directory
view to `find -maxdepth 2`), `str_replace` to `edit_file`, `create` to `write_file`, final `submit` to `submit_patch`.
`/testbed` becomes `/workspace`; scratch files the fix does not keep move to `/tmp`.

Filters: resolved only; competition repos (fastapi, rich, requests, httpx) excluded; the run must end on `submit` with a
non-empty patch; at most 20 calls and 30k characters; no `insert`/`undo_edit`; repeated-call loops dropped. Views the
harness could not serve (over 150 lines or 10k characters, abbreviated, invalid range) are dropped as pairs, so every
`edit_file` `old_string` must appear in something the model saw (otherwise the run is rejected: A66 showed that invented
`old_string` is what a bad adapter learns). Narration beside tool calls is removed: the chat template drops it from
history, so those turns cannot be masked (the render check made every record unmaskable until then).

## Yield (all 8 `tool` shards, 24,100 rows)

9,427 resolved; 5,426 of those end by exit with no `submit`; 982 edits not grounded; 650 empty patch; 575 over 20 calls;
349 too long. Kept 328 (one per instance, 91 repos, median 7.2k tokens, 18 over the 9k training cap). Whole repos are held
out for validation by hash (35 records). The set is smaller than hoped (about 330, not 1,000) because most "resolved" runs
are exit-submitted.

## Lossy parts

Observations are rebuilt in our JSON shape: exit codes are guessed (1 when a traceback appears, else 0), `write_file`
results and edit diffs are synthetic, `read_file` has no `total_lines`. Claude reads and tests more than E4B does (median 13
calls), and there is no thought channel, so train and evaluate with `thinking_budget: 0` (A65).

## Trainer fix

Smith records carry far more assistant text than the Haiku ones (whole scripts in `write_file`). `loss_of` built float32
logits for every assistant token at once, and one 8.6k-token validation record died with `CUDA driver error: device not ready`
(three identical failures, a smoke run on the old data passed). The head and cross-entropy now run in 512-token chunks with
checkpointing.

## Run

`lora-e4b-smith1`: all-turns loss, rank 16, lr 1e-4, 2 epochs, 293 train and 35 val records, smith only (no Haiku
records, to keep the data source the only change from A65). Result: see `docs/QUESTIONS.md` A73 when it lands.
