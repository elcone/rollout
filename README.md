# Rollout

Rollout executes Python Seeders and SQL Models from a project directory in DuckDB, validates Model dependencies, and reports execution and quality results in Markdown.

## Quick start

Requires Python 3.12 or newer and uv.

```bash
uv sync
uv run rollout dag
uv run rollout dag --output dag.md
uv run rollout run
uv run pytest
```

The default project directory is `.`. Each project contains required `models/` and optional `seeders/` directories. To use another project:

```bash
uv run rollout dag --project-dir examples/basic --output dag.md
uv run rollout run --project-dir examples/basic
```

Without `--output`, Markdown is written to stdout. Progress messages and errors are written to stderr.

## Seeders and project structure

```text
project/
├── seeders/
│   ├── source.py
│   └── source.yaml
└── models/
    ├── silver/
    │   └── orders.sql
    └── gold/
        └── summary.sql
```

A Seeder is a Python file with an optional sibling `.yaml` declaring its outputs. Without YAML, the filename defines one output with default configuration: `customers.py` produces `staging.customers`. A present YAML file must contain valid output configuration; empty or invalid YAML fails discovery. `.yml` files are not loaded. A missing `seeders/` directory produces no Seeders; an existing path must be a directory. Seeders are discovered recursively in sorted path order; output names must be unique across the project. Each Seeder defines `run(connection, staging_dir)` and returns a Python dict mapping exactly its declared names to DuckDB relations:

```python
def run(connection, staging_dir):
    return {"orders": connection.sql("SELECT 1 AS order_id")}
```

```yaml
outputs:
  orders:
    quality:
      - type: row_count
        min: 1
        severity: ERROR
```

Rollout owns the `staging` schema; Models cannot be placed in `models/staging/`. Seeders always use FULL table replacement, with a separate transaction per output. Built-in and custom SQL quality checks use the same rules as Models: ERROR failures roll back that output, while WARNING failures commit. Successful outputs remain committed when another output fails. Later Seeders and Models continue after Seeder failures; a Python or output-contract failure produces no output results.

`staging_dir` is a persistent filesystem directory at `<project_dir>/.rollout/<seeder>/` (for example, `.rollout/alleva/`). Rollout creates it with `exist_ok=True` and the default `mkdir` permissions, reusing it across invocations. The directory remains available through Python execution, lazy relation materialization, and quality checks, and is retained afterward, including on failure. Seeders can use it for downloaded files or Parquet; it is separate from the warehouse's `staging` schema. Seeders and Models share the same open warehouse connection. Seeder output materialization does not create generated SQL artifacts.

The DAG and Mermaid execution lineage remain Model-only. References to `staging.*` appear as dashed external dependencies. Failed Seeder outputs do not automatically block Models; DuckDB determines whether referenced staging tables are available. Seeder aggregate status records whether Python execution and all outputs succeeded; individual dataset results remain authoritative.

## SQL execution

`rollout run` opens one DuckDB connection, discovers and executes Seeders in sorted path order, then discovers Models, builds and validates their DAG once, and executes Models in its stored order. The warehouse is created at `.rollout/warehouse.duckdb`, relative to the current working directory. Use `--project-dir PATH` to select another project.

Models default to `materialization: table` and the FULL load strategy, which uses `CREATE OR REPLACE TABLE "schema"."model" AS` followed by the original SQL. Schemas are prepared once before model execution begins. Each model runs in its own transaction. Success commits the transaction and failure rolls it back, restoring any previous target. Rollout sets the search path to `public,main`. External sources must already be accessible in the warehouse or through the model's SQL.

Set `materialization: view` in the model's YAML to create a conventional DuckDB view. Views accept the default `FULL` value and reject incremental strategies and non-null `delete_insert` settings. DuckDB stores the original query and evaluates it when the view is read, including by quality checks. Qualify source names in views to keep resolution consistent across connections.

When the existing target has a different type, Rollout drops that target and creates the configured type in the same transaction as quality checks. This also applies when switching to the default table materialization by removing the view setting. An incremental strategy initializes a new table from the full model query after replacing a view. A committed conversion from table to view removes the stored table data. Consumers of the target continue to depend on the columns and types it exposes.

Non-FULL load strategies initialize a missing target with the full dataset produced by the model SQL, using `CREATE TABLE "schema"."model" AS` followed by the original SQL. Once the target exists, including an empty table, Rollout applies the configured load strategy. Bootstrap and quality checks share the per-model transaction; an ERROR quality failure rolls back the newly created table.

Failed or skipped local dependencies cause a model to be skipped, even if an older table exists. Independent branches continue executing. Results remain in memory and the CLI prints SUCCESS (🟢), FAILED (🔴), and SKIPPED (🟡) results with totals. The command exits with code 1 if a Seeder, Seeder output, or Model fails, or project setup or validation fails. Execution status is not persisted. Each run saves generated SQL under `.rollout/models/<UTC timestamp>/<schema>/<model>.sql`. Files contain the exact materialization SQL sent to DuckDB, including the original model SQL. Replaying an artifact requires its target schema to exist; Rollout prepares schemas separately. SQL is saved before execution, so failed models can be inspected too; skipped models have no file. An error saving generated SQL is logged as a warning and does not prevent execution. When using a custom warehouse path from Python, artifacts are stored beside the warehouse. These debug artifacts are retained; no automatic cleanup is performed.

Use `rollout --verbose run` to see each model's file, dependencies, generated SQL path, transaction outcome, and blocking dependencies when skipped. The SQL body is not printed in verbose logs. Execution logs start with the model count and warehouse path. The console summary uses green for success, red for failure, and yellow for skipped models. Colors are automatically omitted when output is redirected.

After execution, Rollout saves a Markdown report in `.rollout/runs/` using a UTC filename such as `20261011T000332.123456Z.md`. Reports include the UTC run start and finish times, total elapsed execution duration, summary, Seeder results and Python/total durations, Seeder outputs, Model results, dataset quality details, full failure diagnostics, and execution lineage. Mermaid nodes show execution status and duration; skipped models have no duration.

Use `rollout run --output run.md` (or `-o run.md`) to save to an explicit path instead. Automatic save failures emit a warning and preserve the execution exit status. A failure writing an explicitly requested output returns a CLI error; model results remain unchanged.


## APPEND loading

Configure append-only loading in the model's sibling YAML file:

```yaml
load_strategy: APPEND
```

APPEND requires no additional configuration and rejects `delete_insert` configuration. For an existing target, it executes `INSERT INTO "schema"."model"` followed by the original model SQL. Rollout appends whatever dataset the model SQL produces; the model author decides which rows to produce. Repeated execution appends the rows again without deduplication or incremental state.

Loading and quality checks share the existing per-model transaction. INSERT failures and ERROR quality failures roll back appended rows. WARNING quality failures commit and the model succeeds. Generated SQL artifacts contain the actual CREATE or INSERT statement executed.

## DELETE_INSERT loading

Configure incremental replacement in the model's sibling YAML file:

```yaml
load_strategy: DELETE_INSERT
delete_insert:
  where: |
    EXISTS (
      SELECT 1
      FROM staging.orders AS source
      WHERE target.order_date = source.transaction_date
    )
```

`delete_insert` and its nonempty `where` SQL are required and validated by Pydantic. The stable alias `target` refers to the existing target in the DELETE predicate. Predicates may include subqueries and reference other accessible tables. Rollout parses DELETE_INSERT predicates as DuckDB SQL expressions and rejects malformed or multi-statement input. Model configuration is still treated as trusted developer input. The predicate selects only existing rows to remove; the original model SQL independently determines every row inserted, without additional filtering.

For an existing target, Rollout executes:

```sql
DELETE FROM "schema"."model" AS target
WHERE <delete_insert.where>;

INSERT INTO "schema"."model"
<model.sql>
```

DELETE and INSERT run in the same per-model transaction as quality checks. A SQL failure or failed ERROR check rolls everything back, restoring the previous target; a failed WARNING check commits. Generated SQL artifacts show the actual statements executed.

## Model discovery flow

Discovery starts at the selected directory and scans `.sql` files in sorted path order. Each file becomes a model whose name is its filename without the extension and whose schema comes from its location.

For example:

```text
models/
├── report.sql              → public.report
├── bronze/
│   └── clients.sql         → bronze.clients
└── silver/
    └── active_clients.sql  → silver.active_clients
```

Only files at the root or one schema directory below it are included. More deeply nested SQL files fail discovery with `ValueError`. Explicit `models/public/` and `models/staging/` directories are rejected even when empty; place public models directly under `models/`.

## SQL validation

Empty models, including files containing only comments, are skipped with a warning. Each non-empty model must contain exactly one read-only query producing a single dataset. SELECT, CTEs, UNION, INTERSECT, EXCEPT, VALUES, and PIVOT are supported. Multiple statements and explicit write operations are rejected, including SELECT INTO and data modifications inside CTEs. Function side effects are not analyzed in this milestone. Validation errors include the source file path.

## Python usage

`run_project()` executes the complete project using the same orchestration as `rollout run`:

```python
from rollout import RunResult, run_project
from rollout.models import ModelId

result: RunResult = run_project("my_project", skip_seeders=True, output="run.md")
print(result.run_id, result.status.value)
orders = result.model_results[ModelId("public", "orders")]
print(orders.status.value, orders.quality_results)
```

`project_dir` defaults to `"."`; `skip_seeders` defaults to `False`; `output` defaults to the automatic run report. The warehouse remains relative to the current working directory, even when another project directory is selected. Seeder downloads remain under the selected project's `.rollout/` directory.

`RunResult` includes execution timing, `seeder_results`, `model_results`, `report_path`, and `report_error`. Quality results belong to each model result, including seeder `output_models`. Its `status` describes dataset execution only: report write failures populate `report_error` and emit a warning without changing that status. History write failures also emit warnings. Setup and project validation errors propagate as exceptions. The API uses standard logging without configuring it or printing a terminal summary.

With `skip_seeders=True`, seeders and their quality checks are omitted; SQL model checks still run. A missing staging table produces a failed model result and skips its descendants. Reports and history retain the CLI format.

The lower-level components remain available for inspecting or executing model DAGs:

```python
from rollout.discovery import discover_models
from rollout.parser import parse_models
from rollout.dag import build_dag
from rollout.renderer import render_markdown
from rollout.execution import execute_models
from rollout.config import EngineConfig

models = discover_models("models")
models = parse_models(models)
dag = build_dag(models)
markdown = render_markdown(dag)
results = execute_models(dag, EngineConfig(), run_id="example-run")
```

Discovery, parsing, DAG construction, and rendering return data without writing output files. `execute_models()` writes the DuckDB warehouse and returns in-memory model results. Model SQL errors become FAILED results; setup and validation errors propagate as exceptions.

`EngineConfig(warehouse_path="path/to/warehouse.duckdb")` selects the database path. `Model.config` defaults to `ModelConfig()`, which configures a table with the FULL strategy. Tables also support APPEND and DELETE_INSERT. Both configuration models use Pydantic validation and reject unknown fields. Internal models, DAGs, and execution results remain dataclasses.

## CLI

`rollout dag` validates SQL dependencies and generates a Markdown DAG. `rollout run` executes Seeders before validating and executing the Model DAG in DuckDB.

| Option | Description | Default |
| --- | --- | --- |
| `--project-dir PATH` | Project containing `models/` and optional `seeders/`. | `.` |
| `--output PATH`, `-o PATH` | Save Markdown to a file. | stdout |
| `--verbose`, `-v` (before the command) | Show Seeder and Model debug messages. | Disabled |
| `--help` | Show command usage and options. | — |

```bash
uv run rollout --help
uv run rollout dag --help
uv run rollout run --help
```

## Tests and coverage

Tests are organized by product responsibility: discovery, SQL validation, table lineage, DAGs, rendering, configuration, execution, FULL loading, and CLI integration. Shared fixtures in `tests/conftest.py` only write temporary models, build a test DAG, and provide a temporary warehouse configuration. Execution tests use real DuckDB. Generic SQL examples follow DuckDB's [PIVOT documentation](https://duckdb.org/docs/current/sql/statements/pivot) and [set operation documentation](https://duckdb.org/docs/current/sql/query_syntax/setops).

```bash
uv run pytest
uv run pytest --cov=rollout --cov-report=term-missing
uv run pytest --cov=rollout --cov-report=html
```

Coverage includes branches and uses an 85% minimum when coverage is requested. The HTML report is written to `htmlcov/index.html`. Missing coverage should guide behavioral review; the percentage is not the goal.

## Quality checks

Discovery loads an optional sibling `.yaml` file with the same stem as each SQL model, such as `models/bronze/orders.yaml` for `models/bronze/orders.sql`. Missing or empty YAML uses default configuration; `.yml` files are not loaded. Invalid YAML or configuration fails discovery with the YAML file path. You can also pass quality checks through `ModelConfig(quality=[...])` when constructing a model in Python. Configuration and nested checks are immutable and reject unknown fields. The configuration shape is:

```yaml
load_strategy: FULL
quality:
  - type: row_count
    min: 1
    severity: ERROR
  - type: nullness
    column: customer_id
    max: 0
    severity: WARNING
  - type: uniqueness
    columns: [order_id, line_id]
    max: 0
    severity: ERROR
```

Every check requires a severity. Built-in checks require a nonnegative integer expectation. Uniqueness counts duplicate key groups, including groups containing NULLs, rather than excess rows. Column names are quoted as SQL identifiers.

Checks run after materialization inside its transaction. PASS continues; failed WARNING checks commit and keep the model successful; failed ERROR checks roll back and skip local dependents. Check execution or invalid scalar results always fail and roll back the model, even for a WARNING check. Completed check results remain in memory and appear in the execution report's quality summary and details. Mermaid cards show only quality counts and retain execution-status colors.

Custom checks use a required name, authored SQL, and one or more numeric expectations:

```yaml
quality:
  - type: custom_sql
    name: completion_rate
    sql: |
      SELECT count(*) FILTER (WHERE completed) * 1.0 / count(*)
      FROM silver.orders
    expectations:
      - operator: gte
        value: 0.95
      - operator: lte
        value: 1
    severity: WARNING
```

Custom SQL runs exactly as authored, without Jinja rendering or reformatting. It is validated during quality execution as one read-only query using the same parser as model SQL; data modification, DDL, SELECT INTO, and multiple statements are rejected. The query may access warehouse tables and must return exactly one row and one column containing a numeric value; strings, dates, booleans, and NULL are unsupported.

Expectations support `gt`, `gte`, `eq`, `neq`, `lt`, and `lte`. All expectations must pass (AND semantics). Reports display the check name and SQL-style comparisons, such as `>= 0.95 AND <= 1`. Invalid SQL, execution errors, and invalid scalar results roll back regardless of severity.

## Project lineage viewer

From a project directory containing `models/`, run:

```bash
uv run rollout viewer
```

Open http://127.0.0.1:8000. The server resolves the project relative to its working directory. The installed package includes the Viewer; when running from another project directory, use the environment where Rollout is installed. The browser loads Tailwind and JointJS OSS from CDNs, so internet access is required for the interface.

The Viewer discovers and parses project files on each `GET /api/project`. It shows SQL Models, Seeders and their declared outputs, schemas, dependency edges, and referenced datasets whose producer is not defined in the project without executing SQL or Python Seeders, connecting to DuckDB, or reading execution history. The API returns `models` (with internal origin classifications `internal`, `seeder`, or `source`; `source` is the fallback for a referenced dataset without a known producer), `seeders` (relative path identities and declared outputs), and `lineage` (typed source/target references). Model references retain catalog, schema, and name.

Select an execution from Execution history to overlay its SUCCESS, FAILED, and SKIPPED results on the current project DAG. NO RESULT means the selected execution has no recorded result for that node. The panel shows execution date, duration and global status, plus node timestamps, timings, errors and available quality checks. Historical results without a matching current node remain inspectable from the project summary. The selector also offers the current project without an overlay.

Cards retain the execution status and add the recorded duration and a secondary quality summary. Quality counts only recorded PASS/FAIL evaluations: all passing checks appear as `4/4 PASS`; FAIL checks with WARNING severity appear as warnings, and other FAIL checks as failed evaluations. Passing checks with WARNING severity do not produce an alert. Missing evaluations produce no quality indicator, and a quality warning does not change a SUCCESS execution status. These counts describe executed checks, not coverage of configured rules.

Node details include check type and name, result, severity, observed value, expectation and duration. Recorded job lineage shows the historical job and its recorded inputs and outputs, including the producing Seeder for a Seeder output. This history remains separate from current upstream/downstream navigation; absent lineage is not inferred from the current DAG.

History is read from `.rollout/state.jsonl` in the consumer project working directory through `GET /api/runs` and `GET /api/runs/{run_id}`. Missing or empty history leaves the project graph usable; corrupt history produces an explicit error. The graph and column lineage always reflect current project files. The selected execution survives navigation into column lineage and back. The JSONL only contains persisted executions; an interrupted run that never reached persistence cannot be identified.

Wheel to zoom, drag blank canvas to pan, click a node to toggle selection, click blank canvas to clear, and double-click blank canvas to Fit. The panel lists immediate upstream dependencies and downstream dependents; graph highlighting follows transitive upstream (cyan) and downstream (magenta) paths. Seeder selection lists declared outputs. Empty projects show no demo nodes; invalid project files produce a visible API error.

Double-click an internal SQL Model to explore its column lineage. Select a column to highlight its upstream and downstream paths and read its textual lineage; use `← Project` to return to the project DAG. Column lineage is derived from SQL without querying the warehouse. References to external datasets stop at that boundary; columns that cannot be resolved without dataset metadata produce an error instead of guessed lineage.
