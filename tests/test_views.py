import duckdb
import pytest

from rollout import run_project
from rollout.execution import ExecutionStatus, execute_models
from rollout.models import ModelId
from rollout.quality import CheckStatus


def test_view_preserves_sql_and_reads_current_source(model_dag, engine_config):
    original = "-- original\nSELECT * FROM public.source; -- trailing comment"
    dag = model_dag({
        "source.sql": "SELECT 1 AS number",
        'a"b/x"y.sql': original,
        'a"b/x"y.yaml': "materialization: view",
        "report.sql": 'SELECT * FROM "a""b"."x""y"',
    })
    results = execute_models(dag, engine_config, run_id="create")
    assert all(result.status is ExecutionStatus.SUCCESS for result in results.values())
    artifact = engine_config.warehouse_path.parent / 'models/create/a"b/x"y.sql'
    assert artifact.read_text() == f'CREATE OR REPLACE VIEW "a""b"."x""y" AS\n{original}'

    with duckdb.connect(str(engine_config.warehouse_path)) as connection:
        connection.execute("INSERT INTO public.source VALUES (2)")
        assert connection.execute('SELECT * FROM "a""b"."x""y" ORDER BY number').fetchall() == [
            (1,), (2,),
        ]
        assert connection.execute("SELECT * FROM public.report").fetchall() == [(1,)]

    dag = model_dag({'a"b/x"y.sql': "SELECT 3 AS number"})
    results = execute_models(dag, engine_config, run_id="replace")
    assert results[ModelId('a"b', 'x"y')].status is ExecutionStatus.SUCCESS
    with duckdb.connect(str(engine_config.warehouse_path)) as connection:
        assert connection.execute('SELECT * FROM "a""b"."x""y"').fetchall() == [(3,)]


@pytest.mark.parametrize("strategy", ["FULL", "APPEND", "DELETE_INSERT"])
def test_converts_table_to_view_and_back(model_dag, engine_config, strategy):
    dag = model_dag({"numbers.sql": "SELECT 1 AS number"})
    identity = ModelId("public", "numbers")
    results = execute_models(dag, engine_config, run_id="table")
    assert results[identity].status is ExecutionStatus.SUCCESS

    dag = model_dag({
        "numbers.sql": "SELECT 2 AS number",
        "numbers.yaml": "materialization: view",
    })
    results = execute_models(dag, engine_config, run_id="view")
    assert results[identity].status is ExecutionStatus.SUCCESS
    artifacts = engine_config.warehouse_path.parent / "models"
    assert (artifacts / "view/public/numbers.sql").read_text().startswith(
        'DROP TABLE "warehouse"."public"."numbers";\n\nCREATE OR REPLACE VIEW'
    )

    config = "" if strategy == "FULL" else f"load_strategy: {strategy}\n"
    if strategy == "DELETE_INSERT":
        config += "delete_insert:\n  where: target.number = 2\n"
    dag = model_dag({"numbers.sql": "SELECT 3 AS number", "numbers.yaml": config})
    results = execute_models(dag, engine_config, run_id="back")
    assert results[identity].status is ExecutionStatus.SUCCESS
    sql = (artifacts / "back/public/numbers.sql").read_text()
    prefix = "CREATE OR REPLACE TABLE" if strategy == "FULL" else "CREATE TABLE"
    assert sql.startswith(f'DROP VIEW "warehouse"."public"."numbers";\n\n{prefix}')
    with duckdb.connect(str(engine_config.warehouse_path)) as connection:
        assert connection.execute("SELECT * FROM public.numbers").fetchall() == [(3,)]
        connection.execute("INSERT INTO public.numbers VALUES (4)")


@pytest.mark.parametrize(
    "previous, desired, failure, expected_type, expected_rows",
    [
        ("table", "view", "ERROR", "BASE TABLE", [(1,)]),
        ("view", "table", "ERROR", "VIEW", [(1,)]),
        ("view", "view", "ERROR", "VIEW", [(1,)]),
        ("table", "view", "WARNING", "VIEW", [(2,)]),
        ("table", "view", "sql", "BASE TABLE", [(1,)]),
    ],
)
def test_view_transactions(
    model_dag, engine_config, previous, desired, failure, expected_type, expected_rows
):
    identity = ModelId("public", "numbers")
    dag = model_dag({
        "numbers.sql": "SELECT 1 AS number",
        "numbers.yaml": f"materialization: {previous}",
    })
    results = execute_models(dag, engine_config, run_id="first")
    assert results[identity].status is ExecutionStatus.SUCCESS

    config = f"materialization: {desired}\n"
    query = "SELECT 2 AS number"
    if failure == "sql":
        query = "SELECT * FROM missing.numbers"
    else:
        config += f"quality:\n  - type: row_count\n    min: 2\n    severity: {failure}\n"
    dag = model_dag({
        "numbers.sql": query,
        "numbers.yaml": config,
        "report.sql": "SELECT * FROM public.numbers",
    })
    results = execute_models(dag, engine_config, run_id="second")
    status = ExecutionStatus.SUCCESS if failure == "WARNING" else ExecutionStatus.FAILED
    assert results[identity].status is status
    if failure != "sql":
        assert results[identity].quality_results[0].status is CheckStatus.FAIL
    assert results[ModelId("public", "report")].status is (
        ExecutionStatus.SUCCESS if failure == "WARNING" else ExecutionStatus.SKIPPED
    )
    with duckdb.connect(str(engine_config.warehouse_path)) as connection:
        assert connection.execute(
            "SELECT table_type FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = 'numbers'"
        ).fetchone() == (expected_type,)
        assert connection.execute("SELECT * FROM public.numbers").fetchall() == expected_rows


@pytest.mark.parametrize("staging_exists", [False, True])
def test_view_with_skip_seeders(write_models, tmp_path, monkeypatch, staging_exists):
    monkeypatch.chdir(tmp_path)
    write_models({
        "numbers.sql": "SELECT * FROM staging.numbers",
        "numbers.yaml": "materialization: view",
    })
    if staging_exists:
        (tmp_path / ".rollout").mkdir()
        with duckdb.connect(".rollout/warehouse.duckdb") as connection:
            connection.execute("CREATE SCHEMA staging")
            connection.execute("CREATE TABLE staging.numbers AS SELECT 1 AS number")

    result = run_project(skip_seeders=True)
    expected = ExecutionStatus.SUCCESS if staging_exists else ExecutionStatus.FAILED
    assert result.status is expected
    assert result.model_results[ModelId("public", "numbers")].status is expected
    assert result.seeder_results == {}
    assert "Seeder mode: skipped" in result.report_path.read_text()
