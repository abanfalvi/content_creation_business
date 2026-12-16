# Podcast Generation

A multi-agent pipeline that turns a source (a PDF or a YouTube video) into finished content, wrapped in a web app
(**Level Up Lab**). Everything lives inside a **notebook**: you add sources to it, the app ingests them, you chat with
the ones you select, and you generate artifacts from them — **podcast episodes** (an anonymous expert persona is
"interviewed" in a two-voice script that is checked against the source, then voiced and edited, with a human approving
the script and a rubric deciding whether the audio ships), **reports** (written markdown documents), **infographics**
(image briefs drawn and reviewed by a vision model) and, right inside a chat, **figures** (diagrams and interactive
demos made in the background). Every model call's cost is tracked per notebook. Everything runs on its own except the
script approval.

- **Home page**: your notebooks, with counts of their sources, chats, episodes, reports and infographics.
- **Sources** (left): add PDFs (upload or drag and drop) or YouTube videos (paste a link). They are processed automatically; tick the ones you want to work with.
- **Chat** (middle): ask questions about the ticked sources in **QA mode** (answers with numbered citations and the supporting passages shown), or switch to **Agent mode** to also grep the raw files and ask for a diagram or an interactive demo, which is made in the background and delivered into the chat. Start as many chats as you like. A ring shows how much of the model's context window the chat uses; the app remembers what you tell it about how you like answers (preferences), and shows what a notebook has cost so far.
- **Studio** (right): generate an artifact from the ticked sources — a **podcast episode** (you approve the script; the audio is rubric-scored automatically), a **report**, or an **infographic**. Tick one source for an artifact about it, or several for **one combined artifact** that draws on all of them.

Built on [LangGraph](https://github.com/langchain-ai/langgraph) / [LangChain](https://github.com/langchain-ai/langchain).
Every model call is routed through [OpenRouter](https://openrouter.ai/), traced in
[Opik](https://www.comet.com/site/products/opik/), and priced into a per-notebook cost total.

## How it works

```
 PDF ──► INGEST ──► CONTENT ──────────────────────────► PRODUCTION ──► (optional, currently disconnected) ──► DISTRIBUTION
 YouTube   parse     Expert Profile Builder              TTS per turn      social posts, publishing
           chunk     Script Planner  ─► plan w/ citations  Audio Engineer    (agents present in the repo but
           embed     Script Drafter  ◄─ 3 evaluators       rubric score      gitignored and not wired in)
           digest        │                                 │
                     human gate (approve script)          avg >= 4?
                                                        (else edit again)

Beside the episode pipeline, per notebook: QA/agent chat (with figures), reports, infographics.
```

Three ideas run through the whole design:

1. **The source is the only source of truth.** Every claim in a script has to trace back to a line of the source.
   The planner cites line numbers, the drafter only writes what the plan supports, and independent evaluators check
   the result against the source. Chat answers carry `[[ref]]` citations to the passages they used, and a guardrail
   checks the answer's grounding.
2. **Graphs route, specialists work.** The episode pipeline is a hardcoded LangGraph graph that decides which
   *specialist* runs next and passes feedback along; the specialists do all of the creative work.
3. **Everything is a background job with a status.** Ingestion, episode generation, reports and infographics all run
   async; the UI polls and shows progress stages. Human gates (script approval) are LangGraph interrupts that survive
   a server restart.

### 1. Ingest a source

Adding a PDF in the web app runs `preprocess_book` ([pipeline.py](podcast_generation/book_preprocessing/pipeline.py)),
one source at a time in the background, and produces everything the agents (and the chat) read later. The source's title
comes from the file name.

| Step | What happens | Output |
|---|---|---|
| Parse | The PDF is sent to MinerU (Datalab) in 200-page batches and converted to Markdown | `data/<slug>/book_content.md` |
| Chunk | The table of contents is matched to headers to find chapter boundaries; the text is split into ~2k-character chunks | chunks tagged with `chapter` |
| Contextualise | An LLM writes a short summary of each chunk's neighbours, so an isolated chunk still says where it sits in the book | `context_summary` per chunk |
| Embed | Chunks are embedded and stored in Chroma, keyed by `source_slug` (re-ingesting replaces its chunks) | `podcast_books_db/` |

The *slug* is the source's identity everywhere: the title lowercased with spaces, colons and commas
turned into underscores (`get_book_path` in [utils.py](podcast_generation/agents/content_specialists/utils.py)). It names the
`data/<slug>/` folder and filters vector search.

Each indexed source records the **index version** (embedding model + chunker, see
[index_version.py](podcast_generation/book_preprocessing/index_version.py)). Sources indexed with an older version
show as stale at startup and can be rebuilt without re-parsing:

```bash
uv run python -m podcast_generation.services.reindex --dry-run   # list stale sources
uv run python -m podcast_generation.services.reindex             # rebuild them, one at a time
```

### Adding a YouTube video

Pasting a video link in *Add sources* runs `preprocess_video` (same [pipeline.py](podcast_generation/book_preprocessing/pipeline.py),
code in [video.py](podcast_generation/book_preprocessing/video.py)). The video's title is its title, its channel is its author.

| Step | What happens | Output |
|---|---|---|
| Download | `yt-dlp` fetches the audio; ffmpeg turns it into mono 16 kHz mp3 (~48 kbps) | temporary |
| Split | The audio is cut into parts of about 5 minutes, at pauses found with ffmpeg's `silencedetect`, because the provider times out after about a minute per request | temporary |
| Transcribe | The parts are sent to `x-ai/grok-stt-2.0` on OpenRouter, four at a time, and joined into paragraphs of ~90 words; each part opens with its start time (`[05:00]`), so line numbers and timestamps both work for citations | `data/<slug>/book_content.md` |
| Decide | **Over 50,000 words**: chunked, contextualised and embedded exactly like a book. **50,000 words or fewer**: not chunked or embedded; the model reads the whole file | `data/<slug>/source.json` (`indexed`) |

A short (unindexed) video changes what the agents do, because there is nothing to search:

- **Chat** gets a `read_full_source` tool. The search tools skip such sources and say to read them whole; the passages it returns are
  paragraphs with their time stamps, so answers cite them like any other passage.
- **No digest** is built when an episode is generated; the Expert Builder's `read_book_digest` returns the whole transcript with line
  numbers instead, the Planner reads the file as it does for a book, and `retrieve_info` says that the source has no index rather than
  returning nothing (which would read as "the source never says this").

Requirements: `OPENROUTER_API_KEY`, and Node.js or Deno on the PATH (YouTube needs a JavaScript runtime for `yt-dlp`). Videos longer than 8 hours,
live streams, playlists and channel links are refused. The transcript is kept if a later step fails, and reused when the same video is added again.

Agents reach the source in three ways: **`semantic_search_sources`** / **`keyword_search_sources`** (vector and keyword search: the top 75
chunks for the source are reranked down to 6 and returned with their context summaries), **line-range reads** of
`book_content.md`, and **grep** over the `data/` folder (agent mode only; model-written patterns are abandoned after a
timeout, hence the `regex` dependency).

### 2. Chat: QA mode and Agent mode

The chat is an agent ([qa_chat/](podcast_generation/agents/qa_chat/)), not a fixed chain. A selector next to the
message box switches between two modes, each with its own slice of the system prompt:

- **QA**: `semantic_search_sources`, `keyword_search_sources`, `read_full_source`, plus the preference tools
  (`update_user_preference`, `forget_user_preference`). Answers cite passages inline as `[[ref]]`, which the UI turns
  into numbered badges; a guardrail (`check_grounding`) flags answers that claim more than their passages support.
- **Agent**: all of the above plus `grep_sources`, `make_diagram` and `make_demo`.

**Figures** ([services/figures.py](podcast_generation/services/figures.py)) are what the last two tools start: a row in
the `figures` table goes `running` → `done`/`failed` while a visual specialist works in an [E2B](https://e2b.dev)
sandbox, and the result is delivered back into the chat as a follow-up turn (a diagram with its picture, a demo with
the creator's note):

- **Diagram** (`visual_specialists/diagram_creator/`): writes SVG, renders it to PNG (`resvg-py`) and looks at the
  render, in a write-and-check loop, then saves it under `diagrams/` in the data store.
- **Demo** (`visual_specialists/demo_creator/`): writes an interactive HTML/Remotion demo, runs it in the sandbox
  (template built by [sandbox_template.py](podcast_generation/sandbox_template.py)) and checks the console, then
  saves it under `demos/`.

**Preference memory** ([services/preferences.py](podcast_generation/services/preferences.py)): one live value per
(scope, notebook, attribute) slot — answer length, tone, jargon level, and more, plus free-form "other" keys. Explicit
statements override inferred ones, notebook values override global ones, and the chat's answers are steered by the
resolved preferences (the modal lets you review and delete them). **Context usage**
([services/context_usage.py](podcast_generation/services/context_usage.py)) looks up each model's context window
(OpenRouter's models endpoint; `CHAT_CONTEXT_WINDOW` overrides) and the UI shows the share used as a ring.

### 3. Content: from source to approved script

**Several sources, one episode.** When more than one source is ticked, `prepare_combined_source`
([combined.py](podcast_generation/book_preprocessing/combined.py)) joins them into one virtual source with its own
`data/<slug>/` folder: `book_content.md` holds every source's text under `=== SOURCE i of N: Title ===` banners, behind an
index of which lines belong to which source, and `source.json` lists the members. Everything downstream is keyed on the
slug, so line numbers, the digest, grep, the plan's citations, the persona, the script and the audio work unchanged;
`retrieve_info` searches every member's chunks and labels each passage with its source, and the prompts tell the agents
to keep each claim attributed to its own source. The job stores the member slugs and the combined title in `result`.

**Episode formats.** A generation can pick a format (deep dive, critical overview, debate, brief, custom — the markdown
files in [content_specialists/formats/](podcast_generation/agents/content_specialists/formats/)) plus free-form custom
instructions. Together they form the run's *brief*, written to `data/<slug>/episode_brief.md`; the workflow appends it
to each specialist's query and the evaluators see it. The default format with no instructions writes no file, so such a
run is exactly the plain pipeline. The episode also gets a short LLM-written title.

Before the workflow starts, a new generation job builds the **book digest** (`digest_book` in
[digest.py](podcast_generation/book_preprocessing/digest.py)), because only the expert builder and the planner read it, so
ingestion and chat don't pay for it. A map/reduce pass over the whole source builds a line-cited map: thesis,
structure, frameworks, examples, objections, verbatim author quotes. Quotes are verified against the text, and the
digest is skipped if the source file hasn't changed since the last one. Output: `data/<slug>/book_digest.md`.

The **script workflow** ([script_workflow.py](podcast_generation/agents/content_specialists/script_workflow.py))
is a hardcoded LangGraph graph — no routing agent — that chains the specialists through the stages:

```
call_expert_builder ─► call_script_drafter ─► human_review
 (Expert Builder)       (Planner, then      │ approve ─► done
                         Drafter)            └ reject ─► feedback back to the drafter
                                               (the replan judge may rebuild the plan first)
```

- **Expert Profile Builder** reads the source digest first, then retrieves and reads further passages,
  and writes `expert_persona.md`: an *anonymous* expert (Expertise, Core arguments, Voice, Signature
  material, Likely pushback), grounded in the source. The persona is anonymous: no name, title, employer or invented
  claims — everything traces back to the source.
- **Script Planner** does *all* of the source research. It reads the whole source in windows, keeps working
  notes, and writes `script_plan.md`: thesis, cold-open candidates, setup, four to six main segments
  (one idea each, with self-contained evidence), a counterargument ("the turn"), a practical close and outro takeaways.
  **Every piece of evidence ends with a line citation** like `[L120-135]`. An automated check
  (an LLM judge via OpenRouter's decisions endpoint) scores whether the plan is finished, complete and cited,
  and sends the planner back for up to three attempts. The planner runs when no plan exists, or when the replan
  judge decides that a rejected draft's feedback calls for rebuilding it.
- **Script Drafter** turns the plan plus the host persona (`data/host_persona.md`, shared by every episode)
  and the expert persona into `script.md`, built up segment by segment. The script is plain
  `**Speaker:** line` turns because the audio stage parses it directly. It is not supposed to research:
  `retrieve_info` is only a fallback for confirming or filling a thin spot in the plan.
- **Revision loop** ([revision_loop.py](podcast_generation/agents/content_specialists/script_drafter_agent/revision_loop.py)).
  When the drafter finishes, three evaluators run in parallel against the script and the source:

  *fidelity* (does the script match the source?), *structure* (alternating turns, pacing, no repeats) and
  *depth* (does it reach second examples and mechanisms?). Each returns a 0–1 score and findings that quote
  the exact spot to fix. If the average is at least 0.8 the script passes. Otherwise an integrator merges the
  findings (fidelity > structure > depth) into one set of instructions and sends them back to the drafter,
  for at most two rounds.
- **Human review.** The run then pauses with the script on screen. Approve it, or reject it with feedback.
  The **replan judge** — an LLM judge via OpenRouter's decisions endpoint — reads the feedback against the plan
  and decides whether the plan itself is rebuilt or only the script is re-drafted. The feedback always reaches
  the drafter; the persona is not rebuilt.

**Context compaction.** The Expert Builder and Script Drafter each have a `compact_context_window` tool. When
their context grows long they call it, and a cheap model replaces the whole history with a structured memory
entry (what's been read or written, confirmed facts with line citations, ruled-out paths, open feedback, next
steps). The agent chooses when to do it, rather than a middleware trimming at a fixed token count.

### 4. Production: from script to audio

`speech_gen_workflow` ([speech_generation.py](podcast_generation/agents/production_specialists/speech_generation.py))
is a plain LangGraph graph:

1. **Generate**: each `**Speaker:**` turn is voiced with an OpenRouter TTS model (one voice for the host
   "Jordan", one for the expert), joined with short pauses, and saved to `data/<slug>/audio_contents/`.
2. **Audio Engineer Agent**: a multimodal model *listens* to the episode and fixes it with editing tools
   (volume, fades, trims, silence removal, overlays, regenerating a line), then scores it on a 1–5 rubric:
   loudness consistency, noise and clarity, silence and pacing, transitions, technical compliance.
3. **Rubric pass** (`evaluate_rubric` in [speech_generation.py](podcast_generation/agents/production_specialists/speech_generation.py)):
   in its review step the engineer records a 1–5 score per dimension plus a piece of evidence for each one
   (`record_rubric_scores`). The episode ships when the average of the five scores reaches 4; below that, the
   under-threshold dimensions and their evidence go back to the Audio Engineer as feedback. This loops until the
   average passes, or until `MAX_REVIEW_ATTEMPTS` is reached, after which the best version ships anyway.
4. **Cleanup**: after approval the workflow kills the audio engineer's sandbox and ends.

### 5. Reports and infographics

- **Reports** ([services/reports.py](podcast_generation/services/reports.py),
  [report_specialists/report_writer/](podcast_generation/agents/report_specialists/report_writer/)): a background
  agent writes a markdown document (blog post, briefing doc, study guide, or custom) from the ticked sources, in a
  chosen format (markdown files in [report_specialists/formats/](podcast_generation/agents/report_specialists/formats/)).
  No approval step and no citations — the report is stored as written, tidied up. Stored in the `reports` table; the
  Studio polls the list.
- **Infographics** ([services/infographic_creation.py](podcast_generation/services/infographic_creation.py),
  [visual_specialists/infographic_workflow/](podcast_generation/agents/visual_specialists/infographic_workflow/)):
  a LangGraph workflow writes a structured **brief** from the sources, turns it into a drawing prompt, generates the
  image, and has a vision critic score it against a rubric; failing dimensions send the prompt back for revision
  (bounded number of passes). Aspect ratio is chosen up front; the finished PNG is stored under `infographics/` in
  the data store, with the brief, prompt and review kept alongside.

### Cost tracking

Every LangGraph run gets a `CostCallback` ([services/llm_usage.py](podcast_generation/services/llm_usage.py)) attached
through a context hook, so every model call it makes is priced from the reply's `cost` metadata; calls whose reply
carries no price are collected by OpenRouter generation id and looked up afterwards (the TTS stage makes one call per
script line, so lookups run in a small thread pool). Totals are stored per notebook and shown in the app
(`/api/notebooks/{id}/llm-usage`, the cost modal).

### State, jobs and resuming

- Each tier checkpoints to its own SQLite file in `checkpoints/` (content, production, chat).
- The web app's own records are in `app.db`: `notebooks`, `sources`, `sessions` (chats), `jobs`, `episodes`, `reports`,
  `infographics`, `figures`, `preferences`.
- Generating an episode is a *job*. Its id is the LangGraph thread id of the content workflow, and each specialist gets a
  child thread such as `<id>::expert_builder`. A job runs content, then production, pausing only at the script's human gate.
- Human gates are LangGraph interrupts. The Studio panel shows the script and sends your decision back,
  which resumes the graph. Jobs, reports, infographics and source ingestion run in the worker process, so they survive
  an API restart. A job waiting for your approval also survives a worker restart; one that was mid-run does not (the
  worker marks it failed when it starts, and it can be started again). Each new run starts from a fresh persona, plan
  and script; the previous ones are moved to `data/<slug>/archive/`.
- Models are chosen per agent in [models.py](podcast_generation/agents/models.py). Several agents have fallback models
  that take over if the primary one fails.

## Project layout

```
podcast_generation/
  agents/
    models.py                  which OpenRouter model each agent uses, Opik tracing, usage tracking helpers
    utils.py                   get_book_path: the canonical slug every folder and index key uses
    qa_chat/                   the chat agent: two modes (QA / agent), citations, guardrail, grep, preference tools
    content_specialists/
      script_workflow.py      the LangGraph graph that sequences the specialists and judges replans
      expert_builder_agent/
      script_planner_agent/    writes the cited plan; verified by an LLM judge
      script_drafter_agent/    writes the script; revision_loop.py + evaluator_prompts/ check it
      formats/                 episode formats (deep_dive, critical_overview, debate, brief, custom)
      shared_tools.py          retrieve_info (vector search + rerank)
      compaction.py            the compact_context_window mechanism
      utils.py                 SQLite checkpointer, split_turns
    production_specialists/    speech_generation.py (TTS graph), audio engineer, voice tools
    visual_specialists/        diagram_creator (SVG, rendered), demo_creator (HTML in an E2B sandbox),
                               infographic_workflow (brief -> prompt -> image -> VLM rubric loop)
    report_specialists/        report_writer agent + formats/ (blog_post, briefing_doc, study_guide, custom)
    distribution_specialists/  social-media writer (Canva MCP) + publisher (Buffer MCP); NOT wired into the app
                               and gitignored — kept for later re-enablement
  book_preprocessing/          pdf_parsing, video (yt-dlp + speech-to-text), source_meta, toc, chunking, context,
                               embeddings, store (Chroma), digest, index_version, combined, pipeline
  settings.py                  where everything lives on disk (data/, checkpoints/, skills/...) and .env loading
  worker.py                    the Huey queue (queue.db) and the background jobs the worker process runs
  data_store.py                local folder or Hugging Face bucket backend for data/
  media.py                     lazy ffmpeg / pydub setup
  reranker.py                  rerank adapter used by the search tools
  sandbox_template.py          E2B sandbox templates (Remotion demo, diagram render)
  skills/                      generated skill files, one folder per agent
  prune_checkpoints.py         standalone utility: deletes checkpoint threads older than 30 days (run by hand)
  services/                    the app's logic: notebooks, sources, chat, generation, figures, reports,
                               infographic_creation, formats, preferences, context_usage, llm_usage, reindex, db
  api/                         FastAPI routes (/api/...) and the app that also serves the built frontend
frontend/                      React + TypeScript UI (Vite); `npm run build` writes frontend/dist
                               (pages: HomePage with notebooks, NotebookPage with Sources/Chat/Studio)
tests/                         API and workflow tests (stubbed models, no network)
evals/                         eval harness (empty for now)
data/                          per-source working files (gitignored)
uploads/  app.db  checkpoints/  podcast_books_db/   runtime state (gitignored)
```

`clustering.py` (HDBSCAN/UMAP theme clustering over chunk embeddings) and `assets/PROJECT.md` (design notes) are
gitignored scratch files, not part of the app.

Every agent folder follows the same pattern, with everything specific to the agent beside it:

```
<agent>/
  agent.py          builds the agent (model, middleware, tools) and exports it
  prompt.md         system prompt
  tools.py          its tools
  state.py          its LangGraph state schema
  step_prompts.py   directors only: per-step prompts
```

### What ends up in `data/<slug>/`

| File | Written by |
|---|---|
| `book_content.md` | ingestion |
| `book_digest.md` | the start of a generation job (not for a short video transcript) |
| `source.json` | ingestion: what kind of source it is and whether it is indexed |
| `episode_brief.md` | the start of a generation job, when a format or instructions were given |
| `expert_persona.md` | Expert Profile Builder |
| `planner_notes.md` | Script Planner (working notes) |
| `script_plan.md` | Script Planner |
| `script.md` | Script Drafter |
| `audio_contents/` | TTS and Audio Engineer |
| `episodes/` | approved episodes (audio + script), one pair per generated episode |
| `archive/` | the previous run's persona, plan and script |

Diagrams, demos and infographics live in their own folders at the data-store root (`diagrams/`, `demos/`,
`infographics/`), not under a source. `data/host_persona.md` (the host, shared by every source) is a file you maintain
by hand.

## Setup

Requires [uv](https://docs.astral.sh/uv/) (it fetches Python 3.13 if you don't have it), [Node.js](https://nodejs.org/) 20+
(only to build the frontend) and [ripgrep](https://github.com/BurntSushi/ripgrep) (`rg`) on your `PATH` (the grep tool and
the script evaluators use it).

```bash
uv sync                                   # creates .venv from uv.lock and installs the project (editable)
cd frontend && npm install && npm run build   # builds the UI into frontend/dist
```

ffmpeg for audio editing comes from `static_ffmpeg` (downloaded on first use). Dependencies live in `pyproject.toml`
(pinned) and `uv.lock`; change them with `uv add` / `uv remove` rather than editing the venv by hand, because
`uv sync` removes anything not declared.

Create `.env` in the project root (the folder containing `pyproject.toml`) with the variables below — `.env.example`
is a ready-made template. It is found from the package location, so the app works from any directory. Set `PODCAST_HOME` in
the real environment to use a different root for `.env`, `data/` and the other runtime folders. The server checks the required
keys at startup (and logs which optional integrations are not configured) instead of failing halfway through a job.

| Variable | Used for |
|---|---|
| `OPENROUTER_API_KEY` | every LLM, embedding, rerank, TTS and image call |
| `DATALAB_API_KEY` | PDF parsing during ingestion (MinerU runs on Datalab) |
| `E2B_API_KEY` | the sandboxes that render diagrams and run demos (`E2B_TEMPLATE` / `E2B_DEMO_TEMPLATE` name the templates) |
| `OPIK_API_KEY`, `OPIK_WORKSPACE`, `OPIK_CONSOLE_LOGGING_LEVEL` | tracing (Opik is configured from the environment; the project name `podcast_generation` is set in `settings.py`) |
| `DATA_STORE` | optional: `hf://buckets/<namespace>/<bucket>[/<prefix>]` to keep `data/` in a Hugging Face bucket instead of the local folder (see below) |

The server also reads `PODCAST_HOST` / `PODCAST_PORT` (default `127.0.0.1:8000`) and `CHROMA_HOST` / `CHROMA_PORT` (default `localhost:8001`, the Chroma server; an empty
`CHROMA_HOST` opens `podcast_books_db/` directly, which is only safe when a single process uses it, as tests and
evals do). `CHAT_CONTEXT_WINDOW` optionally overrides the chat model's context-window size.

### Keeping `data/` in a Hugging Face bucket

By default the per-source working files live in the local `data/` folder. Set `DATA_STORE` to an
`hf://buckets/<namespace>/<bucket>[/<prefix>]` URI (with `HF_TOKEN` set for a private bucket) and all reads and
writes go through `HfFileSystem` instead — no code changes needed. Everything goes through
`podcast_generation/data_store.py`, which exposes the store plus a local view (`local_path()`/`local_root()`) for
the consumers that need a real file (the agents' file-search middleware, `FileResponse`, the e2b sandbox, pydub).
That local view is a cache under `tmp/data_cache/`, synced with the bucket (`sync_down()`/`sync_up()`) around
ingestion and generation runs, so set `DATA_STORE` only on a single server — concurrent servers would race on the
cache.

## Usage

Background jobs (ingestion, episodes, reports, infographics) are queued in `queue.db`, a SQLite file, and run by a
separate [Huey](https://huey.readthedocs.io/) worker process. The search index (`podcast_books_db/`) is served by a Chroma
server, so the worker's writes are visible to the API's searches at once: a process that opens the folder itself
keeps its own view of it. One command starts Chroma, the worker and the API together (run `npm install` once
first, for [concurrently](https://github.com/open-cli-tools/concurrently)):

```bash
npm start                    # then open http://127.0.0.1:8000
```

Their logs share the terminal, prefixed `[chroma]`, `[worker]` and `[api]`. If one of them stops, the others are
stopped too, so nothing is left running in the background. The three commands it runs (see `package.json`) can
also be started by hand, each in its own terminal:

```bash
uv run chroma run --path podcast_books_db --port 8001
uv run huey_consumer podcast_generation.worker.huey -k thread -w 4 -m 1
uv run podcast-server
```

Run exactly one worker process. When it starts it marks every job still `running` as failed, which would also fail
the live jobs of a second worker. `-w` is how many jobs run at once (as threads; `-k thread` also works on Windows),
and `-m 1` lets an idle worker wait at most a second before it looks at the queue again. The worker takes about as
long to start as the API: a job queued meanwhile waits in `queue.db` and runs once it is up.

1. **Create a notebook** on the home page and open it.
2. **Add sources.** Click *Add sources*, drop one or more PDFs, and wait for each to finish processing (a progress
   label shows on the row). New sources are ticked automatically; untick any you don't want to discuss.
3. **Chat.** Ask questions in the middle panel. QA mode answers with citations; Agent mode can also grep the sources
   and start a diagram or demo (watch the figure card appear when it finishes). *New chat* starts another
   conversation; the chat menu switches between them.
4. **Generate.** Tick one or more sources and pick what to make in the Studio panel:
   - *Generate podcast* — choose an episode format (or custom) and instructions. The Studio shows progress and opens
     a review dialog when the script is ready: approve it, or request changes with feedback and the workflow will
     rework it, rebuilding the plan first when the feedback calls for it. After approval the audio is produced and rubric-scored automatically.
   - *Write report* — pick a report format; the markdown appears in the list when done (no approval).
   - *Create infographic* — pick an aspect ratio; poll the list while the critic loop draws and reviews it.

For development, `npm run dev` starts the same three plus the UI dev server (hot reload at http://localhost:5173,
proxying `/api` to the API). Run the tests with
`uv run pytest`; they run each background job in the call that queues it (Huey's immediate mode) and open their own search index,
so they need neither a worker nor Chroma.

The host is always called "Jordan" in scripts (the TTS voice map in `speech_generation.py` is keyed on that name).
The expert is anonymous and labelled "Expert"; the label is read from the script, so older scripts with a named expert
still work.
