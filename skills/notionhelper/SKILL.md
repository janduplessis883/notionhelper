# NotionHelper

This is a routing skill that directs you to specialized references for using the **NotionHelper** Python library with the Notion API.

NotionHelper wraps `notion-client` to give a convenient, type-safe, synchronous interface for Notion. It targets **Notion API version 2025-09-03** for core objects (database/data source split) and **Notion's native 2026-03-11 markdown endpoints** for content.

## When to Use

Invoke this skill when the user's request involves:
- Using, learning, or debugging the NotionHelper library
- Creating, editing, querying, or deleting Notion databases, data sources, or pages
- Working with Notion's native markdown endpoints (`/v1/pages/{id}/markdown`)
- Uploading files to Notion and attaching/embedding them on pages or properties
- Converting Notion data sources to Pandas DataFrames
- Machine learning experiment tracking (`create_ml_database`, `log_ml_experiment`)
- Notion authentication, retry policies, error handling, or API versioning
- Building Notion-integrated apps, dashboards, or content pipelines

**Trigger phrases:** `notionhelper`, `NotionHelper`, `notion`, `Notion API`, `data source`, `data_source`, `database`, `page`, `markdown`, `ML experiment`, `log_ml_experiment`, `create_ml_database`, `upload file to notion`, `notion dataframe`, `retry policy`, `NOTION_TOKEN`

## Best Practices Quick Reference

> These summarize the references but don't replace them — before editing, also read the relevant section below for the task.

**Understand the 2025-09-03 database/data source split.** A *database* is a container holding one or more *data sources* (the actual tables). `get_database(id)` returns the container; call `get_data_source(id)` to get the schema (properties). **Pages are parented by `data_source_id`, never `database_id`.**

**Property JSON rules.** When defining a schema/property *definition*, use an empty object for the type, e.g. `"Status": {"select": {}}`. When defining properties for a *new page*, provide actual content, e.g. `"Status": {"select": {"name": "Done"}}`.

**Use native markdown endpoints for content.** `return_markdown=True` is the canonical parameter name. Deprecated aliases `returnmarkdown` and `markdownformat` still work but emit warnings. For updates, use `update_page_markdown` with commands: `update_content`, `replace_content`, `insert_content`, `replace_content_range`.

**Prefer `data_source_id` everywhere.** All page-creation and query methods take `data_source_id`. Never substitute `database_id` to parent a new page.

**Retry for resilience.** Set a global policy via `set_retry_policy(RetryPolicy(...))` and override per-call with the `retry_policy=` argument. Don't leave default behavior for production workloads against flaky networks.

**Timezone safety.** Use `utc=True` (default) on DataFrame/datetime helpers so comparisons are stable. Parse with `pd.to_datetime(..., utc=True)`.

**Security.** Store the token in `NOTION_TOKEN` env var. Never hard-code secrets or commit `.streamlit/secrets.toml`-style config. Share pages/databases with your integration from Notion's "Share" menu.

**Pagination.** For large data sources, prefer `iter_data_source_pages` / `iter_data_source_page_records` (streaming generators) over loading everything into memory.

**Don't guess the API.** NotionHelper evolves. Before using a method you're unsure about, verify its signature against the installed package (see "Proactively Look Up API Details").

## Proactively Look Up API Details

When selecting a NotionHelper method, discovering functionality newer than this skill's knowledge cutoff, or validating parameters/return shapes, inspect the installed library rather than relying on memory:

```bash
# Confirm the installed version
pip show notionhelper

# Inspect a class's public methods and docstrings
python -c "import notionhelper; help(notionhelper.NotionHelper)"

# Inspect a specific method's signature
python -c "import notionhelper, inspect; print(inspect.signature(notionhelper.NotionHelper.get_data_source_pages_as_dataframe))"

# Browse the source
python -c "import notionhelper, os; print(os.path.dirname(notionhelper.__file__))"
```

When annotating values returned by NotionHelper or stored in your own state, prefer the library's public types where exported. If a method's behavior here contradicts the installed package, **trust the installed package** and reconcile this skill file.

## Workflow

### Step 1: Locate the NotionHelper usage

Find where the app uses NotionHelper. Skip this step if the file is already clear from context.

Quick scan:
```bash
grep -rl 'import notionhelper\|from notionhelper' --include='*.py' . 2>/dev/null | head -20
```

Entry-point heuristics (in priority order):
- A file importing `NotionHelper` / `MLNotionHelper` and driving the app logic
- `main.py` / `app.py` / `streamlit_app.py` at root
- Files in `pages/` or `app_pages/` are sub-pages, not the entry point

Only ask if genuinely ambiguous.

### Step 2: Identify task type and route to guidance

Use the routing table below to select the relevant section. Read that section before making changes.

| User need | Read |
|---|---|
| General NotionHelper usage, code review, or recommended patterns | Core Concepts + Best Practices above |
| Database / data source CRUD, schema design, the 2025-09-03 split | Database & Data Source Operations |
| Creating pages, appending/getting/updating content, markdown endpoints | Page Operations & Markdown |
| Querying, pagination, DataFrame conversion, timezone handling | Data Retrieval & Conversion |
| File uploads, attachments, one-step convenience methods | File Operations |
| ML experiment tracking, leaderboard, champion detection | ML Experiment Tracking |
| Auth, retries, structured exceptions, validation | Auth, Retries & Errors |
| Search across pages (title + body markdown), filtering | search_notion reference |
| Setting up the environment, installing the package, type checking | Environment & Tooling |

### Step 3: Apply guidance to edit code

Apply the patterns from the loaded section. Preserve existing functionality while improving it. Type-check edited files with `ty` (recommended) or `mypy` using the project's configured checker.

### Step 4: Verify the change

Run the code and check it behaves as intended. Note the caveats:

- NotionHelper requires `NOTION_TOKEN` and network access to the Notion API.
- **Ask before any request that could have external side effects** — creating pages, uploading files, appending content, or deleting/trashing resources. This includes the first load and widget changes, not only explicit triggers.
- If you lack credentials or network access, say so instead of altering code to fake a run. Verify what you can locally (imports, signatures, type checks) and report the rest as unverified.

### Step 5: Check running / offer to run

If the user has a script using NotionHelper, offer to run it once you have confirmation on credentials and side effects.

## Core Concepts

### The 2025-09-03 database/data source model

```
Database (container)
 └── data_sources: [ Data Source A, Data Source B ]
        └── properties: { schema }      ← what get_data_source returns
        └── pages: [ ... ]              ← parented by data_source_id
```

- `get_database(id)` → container object with a `data_sources` list.
- `get_data_source(id)` → the schema with `properties`.
- To add a page: `new_page_to_data_source(data_source_id, ...)`.

### Authentication

```python
import os
from notionhelper import NotionHelper, MLNotionHelper

helper = NotionHelper(os.getenv("NOTION_TOKEN"))
ml_helper = MLNotionHelper(os.getenv("NOTION_TOKEN"))
```

1. Create an integration at [My Integrations](https://www.notion.so/my-integrations) and copy the Internal Integration Token.
2. Share the target page/database **with the integration** via Notion's "Share" menu.
3. Store the token in `NOTION_TOKEN` — never hard-code it.

## Reference Sections

### Database & Data Source Operations

```python
# Retrieve the database container
database_object = helper.get_database(database_id)
data_source_id = database_object["data_sources"][0]["id"]

# Retrieve a specific data source schema
data_source_schema = helper.get_data_source(data_source_id)

# Create a new database with an initial data source
data_source_id = helper.create_database(
    parent_page_id="...",
    database_title="My DB",
    initial_data_source_properties={"Name": {"title": {}}},
    initial_data_source_title="Table 1",
)

# Update a data source schema / title / icon
helper.update_data_source(
    data_source_id,
    properties={"Old Name": {"name": "New Name"}, "New Col": {"rich_text": {}}},
    title=[{"type": "text", "text": {"content": "New Title"}}],
)

# Search
pages = helper.notion_search_db(query="", filter_object_type="page")
```

**Schema property definitions use empty type objects** (`{"select": {}}`); **new-page properties carry values** (`{"select": {"name": "Done"}}`). To remove a property, set it to `None`.

### Page Operations & Markdown

```python
# Create a page (parented by data_source_id) with optional markdown body
new_page = helper.new_page_to_data_source(
    data_source_id,
    page_properties={"Task Name": {"title": [{"text": {"content": "Task"}}]}},
    markdown="# Notes\n\n- [ ] item",
)
page_id = new_page["id"]

# Append blocks or raw markdown
helper.append_page_body(page_id, blocks=[...])          # list[dict]
helper.append_page_body(page_id, body="# Hello\n...")   # raw markdown string

# Read back
result = helper.get_page(page_id)                                  # JSON blocks
result = helper.get_page(page_id, return_markdown=True)           # native markdown
md = helper.get_page_markdown(page_id, include_transcript=True)  # raw endpoint response

# Update via native markdown commands
helper.update_page_markdown(page_id, "update_content",
    content_updates=[{"old_str": "Draft", "new_str": "Draft (due Fri)"}])
helper.update_page_markdown(page_id, "replace_content", new_str="# Fresh Start\n...")
```

**Canonical parameter:** `return_markdown`. Aliases `returnmarkdown`/`markdownformat` are deprecated. Use `use_markdown_api=False` only to force legacy block-to-markdown conversion.

### Data Retrieval & Conversion

```python
# All pages as JSON
helper.get_data_source_pages_as_json(data_source_id, limit=None)

# All pages as a DataFrame (UTC-safe by default)
df = helper.get_data_source_pages_as_dataframe(data_source_id, utc=True)

# Stream pages without loading everything
for page in helper.iter_data_source_pages(data_source_id, page_size=50):
    print(page["id"])

# Timezone-safe filtering
due_ts = pd.to_datetime(df["Due"], utc=True, errors="coerce")
window = (pd.Timestamp("2026-03-01T00:00:00Z"), pd.Timestamp("2026-03-08T00:00:00Z"))
filtered = df[(due_ts >= window[0]) & (due_ts < window[1])]
```

Helper datetime functions: `parse_datetime_utc`, `normalize_datetime_iso`, `normalize_notion_date` — all default to `utc=True`.

### File Operations

```python
# Two-step
upload = helper.upload_file("path/to/file.pdf")
helper.attach_file_to_page(page_id, upload["id"])

# One-step convenience methods
helper.one_step_image_embed(page_id, "image.png")
helper.one_step_file_to_page(page_id, "document.pdf")
helper.one_step_file_to_page_property(page_id, "Files", "document.pdf", "Display Name.pdf")

# Multiple files to one property
helper.upload_multiple_files_to_property(page_id, "Output Files", ["a.h5", "b.pkl", "c.csv"])
```

### ML Experiment Tracking

```python
# One-time setup — auto-generates schema from config/metrics samples
data_source_id = helper.create_ml_database(
    parent_page_id="...",
    db_title="ML Experiments",
    config={"Experiment Name": "Run 1", "lr": 0.001, "batch_size": 32},
    metrics={"sMAPE": 12.5, "MAE": 0.85},
)

# Log a run — auto leaderboards, champion 🏆 tags, plot embedding, file attachment
helper.log_ml_experiment(
    data_source_id=data_source_id,
    config={"Experiment Name": "Run 2", "lr": 0.001},
    metrics={"sMAPE": 11.8, "MAE": 0.78},
    plots=["training_loss.png", "predictions.png"],
    output_files=["model.h5", "scaler.pkl"],
    target_metric="sMAPE",
    higher_is_better=False,
)

# Convert a dict to Notion property format
props = helper.dict_to_notion_props({"accuracy": 0.95, "is_best": True}, title_key="Experiment Name")
```

`create_ml_database` maps numbers→Number, bools→Checkbox, strings→Rich Text, uses the first config key as Title, and adds `Run Status` + a Files & Media property. `log_ml_experiment` compares against prior runs and tags new bests with 🏆.

### search_notion reference

```python
helper.search_notion(
    query="meeting",
    modified_in_last_days=3,      # None = any edit date
    return_pages=100,
    search_in="title",            # "title" | "body" | "both"
    case_sensitive=False,
    parent_id=None,               # filter by direct parent (no recursion)
    sort_direction="descending",  # "descending" = newest first
    include_content=False,        # adds notion_content (markdown)
    return_dataframe=False,       # DataFrame with flattened properties
    max_pages_to_scan=None,       # caps candidates; warns when limiting
)
```

- `search_in="body"`/`"both"` fetches each candidate's Markdown via extra API calls and does case-insensitive substring matching (literal if `case_sensitive=True`).
- Body search covers exported Markdown (markup + links), not rendered text, attachments, or OCR.
- DataFrame metadata columns (`notion_page_id`, `notion_url`, `notion_last_edited_time`, and content columns when enabled) are reserved and override same-named page properties.

### Auth, Retries & Errors

```python
from notionhelper import RetryPolicy

helper.set_retry_policy(RetryPolicy(max_retries=4, base_delay=0.5, jitter_ratio=0.25, timeout=20))

# Per-call override
df = helper.get_data_source_pages_as_dataframe(
    data_source_id, retry_policy=RetryPolicy(max_retries=1, base_delay=0.2, timeout=10),
)
```

Structured exceptions (all subclass `NotionAPIError`, carrying `status_code`, `request_path`, `notion_code`):
- `AuthError`, `RateLimitError`, `NotFoundError`, `ValidationError`, `TimeoutError`

### Environment & Tooling

- Install: `pip install notionhelper` (pulls `notion-client`, `pandas`, `requests`).
- Set the skill up for Codex: symlink/copy `skills/notionhelper` into `~/.codex/skills/`, then invoke with `Use $notionhelper to ...`.
- Type-check edited files with `ty` or `mypy`.

## Resources

- **Library docs / source:** inspect via `python -c "import notionhelper, os; print(os.path.dirname(notionhelper.__file__))"`.
- **Notion API JSON Builder Streamlit app** — use for help constructing property JSON (per the library README).
- **Notion API reference:** https://developers.notion.com
- **Authentication setup:** My Integrations + Share menu; token via `NOTION_TOKEN`.
- **Codex skill install:** `mkdir -p ~/.codex/skills && ln -s "$(pwd)/skills/notionhelper" ~/.codex/skills/notionhelper`

---

A couple of notes on choices I made:

- I kept this **self-contained in one file** (as you asked for "just a SKILL.md"), folding the reference sections inline rather than splitting into separate reference files. If you'd rather mirror the streamlit skill's multi-file layout (separate `references/*.md`), I can split it.
- The **Step 4 verification** section is honest about the credential/network dependency rather than pretending to a fully headless test loop like the streamlit agent API provides.
- I'd flag one thing to confirm: the skill references a **2026-03-11 markdown endpoint version** alongside the **2025-09-03 core API version**. Those future-dated version strings are unusual — if those are placeholders or draft versions, you may want to pin the real ones, since the skill tells agents to trust the installed package when it conflicts.
