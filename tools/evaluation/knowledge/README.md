# Course material acceptance checks

Run these commands from the repository root using the backend test environment. The benchmark uses synthetic originals and two disposable teachers. It requires the local Tesseract executable and its English data for the pixel tests. Tesseract runs only in the benchmark adapter. The application needs no new service.

```sh
scratch=$(mktemp -d)
python -m tools.evaluation.knowledge.benchmark "$scratch/current"
python -m pytest -q -s backend/tests/test_knowledge_course_evidence.py
```

For a before/after comparison, give the same harness to a clean copy of the base. The harness refuses to reuse an output directory. Do not point it at a working database or copy the databases into a report.

```sh
mkdir -p "$scratch/base"
git archive b0aebcca backend tools/runner_spike | tar -x -C "$scratch/base"
mkdir -p "$scratch/base/tools/evaluation"
cp -R tools/evaluation/knowledge "$scratch/base/tools/evaluation/"
(cd "$scratch/base" && PYTHONPATH="$PWD" python -m tools.evaluation.knowledge.benchmark "$scratch/previous")
python -m tools.evaluation.knowledge.compare "$scratch/previous" "$scratch/current"
```

The worker reads actual uploads. The harness replaces the recognition route with a local pixel reader and explicitly advances queued work to avoid races with a polling worker. Search uses the teacher API in local mode. Each match is read back by chunk ID and by original download. The result files retain page text, offsets, warnings, excerpts, model use and times. Long documents use a length and a whole-text comparison to keep the report small.

`corpus.py` defines the expected sources, physical pages or native sections and required context. Identical copies of one source page count once. All other locations are negatives. Keep the reserved questions independent of tuning. In the comparison, top one counts answerable queries and recall counts distinct required locations. The context check is a literal excerpt check. A valid location does not establish transcription quality or prove that a model used the passage.

The grading integration tests exercise frozen teacher selection, controlled replies, real Python test execution, editing, confirmation and report download. The controlled replies measure call accounting and data flow. Model quality requires a separate inference run.
