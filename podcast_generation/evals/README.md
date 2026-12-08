# LLM evals

Offline evals that tell you whether a change to a prompt, a model or the code made an agent better or worse.
Each run calls one agent on frozen inputs, in a throwaway project folder, and logs the scores to Opik as an
experiment in the project `podcast_generation_evals`.

## Suites

| Suite | What runs | Cases | Cost per run |
|---|---|---|---|
| `planner` | Script Planner | 4 | high: reads the whole source |
| `expert` | Expert Profile Builder, from nothing | 4 | medium |
| `drafter` | Script Drafter and its revision loop, from a frozen plan | 1 (2 more wait for a plan) | high |
| `judges` | the three script evaluators and the integrator, on a script with planted errors and a clean one | 2 | medium |
| `director` | the Content Director's persona review: does it pass or send back? | 5 | one model call |
| `report` | Report Writer | 3 | medium |
| `qa` | QA chat agent with its grounding guardrail, one question | 9 | low |
| `infographic` | the whole workflow: brief, image prompt, drawing, review and redraws | 4 | up to 3 images |

Not covered: diagram, demo, audio and distribution agents.

## Use

Run all commands from the project root.

```bash
# 1. Once per fixture: freeze a source (see "Fixtures" below)
uv run python -m evals.harness.prepare --name genai_masterplan --title "The Generative AI Career Masterplan"

# 2. Test the setup. No model calls. (`planner` can be any suite.)
uv run python -m evals.harness.run planner --check

# 3. Before your change
uv run python -m evals.harness.run planner --label baseline

# 4. After your change
uv run python -m evals.harness.run planner --label my-change
```

`--case genai_brief` runs one case, `--trials 1` runs it once (the default is 3), `--parallel 2` runs two at a time.

Then open the suite's dataset in Opik (`evals-<suite>`), select the two experiments and compare them.

Before trusting a difference, run the baseline twice. The gap between those two runs is noise, and only a change
larger than that means something. The code under test is read when each run starts, so do not edit it while an
experiment is going.

## Fixtures

A fixture is one source, frozen: its text, digest, expert persona, the host persona and, if it is search-indexed,
its own small copy of the vector index. Every agent can run against it.

| Fixture | Kind of source | Planner cases |
|---|---|---|
| `genai_masterplan` | a book | `genai_deep_dive`, `genai_brief` |
| `hacker_interview` | a long YouTube interview (read whole: no chunks, no digest) | `hacker_interview` |
| `mistral_large_4` | an AI technical report | `mistral_large_4` |

`prepare` copies a source the app already has from your data store, which it only reads. With `--pdf` it parses a new
PDF into the fixture alone, so the app and the bucket do not see it. Whatever is missing is built with real model
calls. If it fails, run the same command again: it continues where it stopped.

An existing persona is copied as it is. If the text was parsed again after the persona was written, its line numbers
are out of date: pass `--rebuild-persona`.

A transcript is only chunked and given a digest above 50,000 words, as in the app, so no fixture here covers a video
that long.

## Frozen plans for the drafter

The drafter starts from a plan that must not change between experiments. `genai_masterplan` has one. For the other two
fixtures, run the planner once, read the plan, and copy it into the fixture:

```bash
uv run python -m evals.harness.run planner --case mistral_large_4 --trials 1
cp evals/runs/<experiment>/<run>/data/mistral_large_4/script_plan.md evals/fixtures/mistral_large_4/extra/plan_deep_dive.md
```

Until then those drafter cases are skipped. A frozen plan was written for the persona of its time, so freeze it again
after rebuilding the fixture.

## Scores

Quality checks are code, not a model. 1.0 is best, and the reason field names what failed.

### planner

| Score | What it checks |
|---|---|
| `plan_written` | the plan file exists and is not empty |
| `sections_present`, `segment_count_ok`, `segment_layout` | the shape the format asks for |
| `evidence_cited` | every evidence item has a line citation or says it is not from the source |
| `citations_in_range`, `citations_narrow`, `citations_non_blank` | cited lines exist, span at most 30 lines, hold text |
| `quotes_on_cited_lines` | quotations of 5 words or more appear on the lines cited for them |
| `numbers_on_cited_lines` | figures appear on the cited lines (a figure the source spells out counts as missing) |
| `no_leftovers` | no TODO or end-of-plan marker |

### The other suites

| Suite | Scores |
|---|---|
| `expert` | `persona_written`, `sections_present`, `anonymous`, `no_experience_claims`, `citations_in_range`, `quotes_in_source`, `numbers_in_source` |
| `drafter` | `script_written`, `speakers_ok`, `turns_alternate`, `no_stray_asterisks`, `delivery_tags`, `no_verify_flags`, `no_experience_claims`, `quotes_in_source`, `numbers_in_source`, `length_ok` |
| `judges` | `planted_caught`, `fidelity_caught`, `structure_caught`, `decision_correct` (the planted script is sent back); `no_false_alarms` on the clean one |
| `director` | `decision_correct` |
| `report` | `report_written`, `has_title`, `sections_present`, `no_internal_marks`, `quotes_in_source`, `numbers_in_source`, `length_ok` |
| `qa` | `facts_found`, `citations_resolve`, `answer_cites`, or `declines` for a question the source does not cover; `grounding_send_backs` |

### infographic

| Score | What it checks |
|---|---|
| `image_written`, `shape_ok` | there is a picture, in the aspect ratio asked for |
| `facts_found`, `numbers_in_source` | the brief has the case's facts, and its figures are in the source |
| `brief_text_drawn` | the share of the brief's title, labels and values that is in the picture, spelled as written |
| `drawn_numbers_in_brief`, `facts_drawn` | no figure appears from nowhere, and the case's facts made it into the picture |
| `reviewed`, `critic_passed`, `critic_average` | the workflow's own critic (average on its 1 to 5 scale) |
| `draws` | images drawn before it shipped (lower is better) |

The scores about the picture's text come from a vision model that copies the text out (`IMAGE_READER_MODEL` in
`harness/worker.py`), so a low one can be a misreading: look at `infographic.png` in the run folder. The critic is
part of what is under test, so after changing its model or thresholds do not compare its scores. It compares the
picture only with the image prompt, never with the source, which is why the brief has checks of its own.

`words` is reported as it is, with no better direction. `facts_found`, `declines`, `planted_caught` and
`no_experience_claims` match wordings, so read the output before believing a low score: a right answer phrased another
way looks like a miss.

### Run health

`completed`, `inputs_unchanged`, `cost_usd`, `minutes`, `verify_send_backs` (the plan judge sent it
back), `fallback_model_used`, `judge_skipped`. For cost, time and send-backs, lower is better. If a fallback answered
or the judge was skipped, that run did not test what you think it did.

None of these judge whether an output chose the right ideas or is deep enough. Read the outputs for that, in
`evals/runs/<experiment>/<run>/` (files under `data/<slug>/`, everything returned in `result.json`).

The `director` suite makes the director's one review call itself, with that step's real prompt and tools, so that no
specialist agent runs. It does not test the rest of the director's flow.

## Layout

```
evals/
  harness/    run.py, prepare.py, worker.py (runs inside a workspace), workspace.py, checks.py
  problems/   one YAML file per case, by suite
  fixtures/   frozen inputs: <name>/data/ and <name>/podcast_books_db/ (gitignored: they hold source text)
  runs/       one workspace per run: outputs, checkpoints, worker.log (gitignored; delete when you like)
```

## Add a case

Add `problems/<suite>/<name>.yaml`; the existing files show each suite's fields. A planner case:

```yaml
fixture: genai_masterplan                          # a folder under fixtures/
book_title: The Generative AI Career Masterplan
format: brief                                      # deep_dive, critical_overview, debate, brief or custom
instructions: Focus on career switchers.           # optional
min_segments: 2
max_segments: 3
required_sections: [thesis, cold open, setup, catch, practical close, outro]  # words looked for in headings
```

Fixtures are not in git, so keep a copy if experiments must stay comparable. Rebuilding one gives it a new
fingerprint, and the case shows up in Opik as a new dataset item.

## What a run touches

The workspace holds the data folder and the checkpoints; `DATA_STORE` is blanked, so a Hugging Face bucket is never
written. The worker refuses to start if either points elsewhere. Model calls cost money as in the app, traces and
plans go to your Opik workspace, and an edited prompt file is registered there as a new prompt version.
