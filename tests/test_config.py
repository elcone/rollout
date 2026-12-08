from pathlib import Path

import pytest
from pydantic import ValidationError

from rollout.config import EngineConfig, LoadStrategy, ModelConfig


def test_configuration_defaults_and_string_inputs():
    assert ModelConfig().materialization == "table"
    assert ModelConfig().load_strategy is LoadStrategy.FULL
    assert ModelConfig(load_strategy="FULL").load_strategy is LoadStrategy.FULL
    assert ModelConfig(load_strategy="APPEND").load_strategy is LoadStrategy.APPEND
    assert list(LoadStrategy) == [LoadStrategy.FULL, LoadStrategy.APPEND, LoadStrategy.DELETE_INSERT]
    assert EngineConfig().warehouse_path == Path(".rollout/warehouse.duckdb")
    assert EngineConfig(warehouse_path="warehouse.duckdb").warehouse_path == Path(
        "warehouse.duckdb"
    )


def test_view_accepts_default_values_and_round_trips():
    config = ModelConfig(materialization="view")
    assert config == ModelConfig(
        materialization="view", load_strategy="FULL", delete_insert=None
    )
    assert ModelConfig.model_validate(config.model_dump()) == config


@pytest.mark.parametrize(
    "values, message",
    [
        ({"load_strategy": "APPEND"}, "incremental load strategies"),
        ({"load_strategy": "DELETE_INSERT"}, "incremental load strategies"),
        ({"delete_insert": {"where": "TRUE"}}, "delete_insert configuration"),
    ],
)
def test_view_rejects_incremental_configuration(values, message):
    with pytest.raises(ValidationError, match=f"view does not allow {message}"):
        ModelConfig(materialization="view", **values)


@pytest.mark.parametrize(
    "config_type, values",
    [
        (ModelConfig, {"load_strategy": "MERGE"}),
        (ModelConfig, {"load_strategy": None}),
        (ModelConfig, {"materialization": "materialized_view"}),
        (ModelConfig, {"merge_key": "id"}),
        (EngineConfig, {"engine": "ducklake"}),
        (EngineConfig, {"warehouse_path": None}),
        (EngineConfig, {"warehouse_path": 123}),
        (EngineConfig, {"warehouse_path": {}}),
    ],
)
def test_invalid_external_configuration(config_type, values):
    with pytest.raises(ValidationError):
        config_type(**values)


@pytest.mark.parametrize(
    "config, attribute, value",
    [
        (EngineConfig(), "warehouse_path", Path("another.duckdb")),
        (ModelConfig(), "load_strategy", LoadStrategy.FULL),
    ],
)
def test_configuration_is_immutable(config, attribute, value):
    with pytest.raises(ValidationError) as error:
        setattr(config, attribute, value)
    assert error.value.errors()[0]["type"] == "frozen_instance"
    assert type(config).model_config["extra"] == "forbid"
    assert type(config).model_config["frozen"] is True


@pytest.mark.parametrize("delete_insert", [None, {}, {"where": None}, {"where": ""}, {"where": " \n\t"}, {"where": 123}])
def test_delete_insert_requires_valid_predicate(delete_insert):
    with pytest.raises(ValidationError):
        ModelConfig(load_strategy="DELETE_INSERT", delete_insert=delete_insert)


def test_delete_insert_requires_configuration():
    with pytest.raises(ValidationError):
        ModelConfig(load_strategy="DELETE_INSERT")


def test_delete_insert_configuration_preserves_sql():
    predicate = " EXISTS (SELECT 1 FROM staging.source WHERE target.period = operation_date)\n"
    config = ModelConfig(load_strategy="DELETE_INSERT", delete_insert={"where": predicate})
    assert config.delete_insert.where == predicate
    with pytest.raises(ValidationError):
        config.delete_insert.where = "TRUE"


@pytest.mark.parametrize("strategy", ["FULL", "APPEND"])
def test_non_delete_insert_strategy_rejects_delete_insert_configuration(strategy):
    with pytest.raises(ValidationError, match=f"{strategy} does not allow"):
        ModelConfig(load_strategy=strategy, delete_insert={"where": "target.id = 1"})
