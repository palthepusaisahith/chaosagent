"""S1.2: migration 0011 widens only the Agent Configuration schema_version projection."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from alembic import command
from alembic.config import Config
from chaosagent_agent_configurations import (
    loads_agent_configuration,
    loads_versioned_agent_configuration,
)
from chaosagent_persistence import (
    PersistenceIntegrityError,
    PersistenceRepository,
    create_postgres_engine,
)
from sqlalchemy import Engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_agent_configuration_v1 import v1_per_token, v1_zero_rate

ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = ROOT / "packages/persistence/alembic.ini"
CONSTRAINT = "ck_agent_configuration_revisions_document_projection"
V0_PATH = ROOT / "benchmarks/shipment-refund/agent-configurations/gpt-4o-2024-08-06.v0.json"


@pytest.fixture(scope="module")
def migration_engine() -> Iterator[tuple[Engine, Config]]:
    url = os.environ.get("CHAOSAGENT_TEST_DATABASE_URL")
    if url is None:
        pytest.skip("CHAOSAGENT_TEST_DATABASE_URL is not configured")
    if os.environ.get("CHAOSAGENT_ALLOW_DESTRUCTIVE_DATABASE_TESTS") != "1":
        raise RuntimeError("destructive PostgreSQL tests require explicit opt-in")
    if not (make_url(url).database or "").endswith("_test"):
        raise RuntimeError("PostgreSQL integration database name must end with '_test'")
    prior = os.environ.get("CHAOSAGENT_DATABASE_URL")
    os.environ["CHAOSAGENT_DATABASE_URL"] = url
    config = Config(str(ALEMBIC_INI))
    try:
        command.downgrade(config, "base")
        command.upgrade(config, "head")
        engine = create_postgres_engine(url)
        try:
            yield engine, config
        finally:
            engine.dispose()
            command.downgrade(config, "base")
    finally:
        if prior is None:
            os.environ.pop("CHAOSAGENT_DATABASE_URL", None)
        else:
            os.environ["CHAOSAGENT_DATABASE_URL"] = prior


def _version(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(connection.scalar(text("SELECT version_num FROM public.alembic_version")))


def _constraint_definition(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(
            connection.scalar(
                text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :name"),
                {"name": CONSTRAINT},
            )
        )


def _insert(engine: Engine, document: object) -> None:
    configuration = loads_versioned_agent_configuration(json.dumps(document))
    with Session(engine) as session, session.begin():
        PersistenceRepository(session).insert_agent_configuration(
            configuration, created_by="stage1-test"
        )


def _fresh(config: Config) -> None:
    """Revisions are immutable, so each test starts from a full teardown and re-migration."""
    command.downgrade(config, "base")
    command.upgrade(config, "head")


@pytest.mark.postgres
def test_head_constraint_keeps_convention_name_and_accepts_exactly_v0_and_v1(
    migration_engine: tuple[Engine, Config],
) -> None:
    engine, _ = migration_engine
    assert _version(engine) == "0011_agent_configuration_v1"
    definition = _constraint_definition(engine)
    assert "chaosagent.agent-configuration/v0" in definition
    assert "chaosagent.agent-configuration/v1" in definition
    with engine.connect() as connection:
        names = connection.scalars(
            text(
                "SELECT conname FROM pg_constraint WHERE conrelid = "
                "'public.agent_configuration_revisions'::regclass AND contype = 'c'"
            )
        ).all()
    assert names.count(CONSTRAINT) == 1


@pytest.mark.postgres
def test_v0_and_v1_round_trip_with_identical_digests(
    migration_engine: tuple[Engine, Config],
) -> None:
    engine, config = migration_engine
    _fresh(config)
    v0 = loads_agent_configuration(V0_PATH.read_bytes())
    with Session(engine) as session, session.begin():
        PersistenceRepository(session).insert_agent_configuration(v0, created_by="stage1-test")
    for factory in (v1_zero_rate, v1_per_token):
        _insert(engine, factory())
    with Session(engine) as session:
        repository = PersistenceRepository(session)
        stored_v0 = repository.get_agent_configuration_reference(
            cast(str, v0.to_dict()["agent_configuration_id"]), cast(str, v0.to_dict()["revision"])
        )
        assert stored_v0 is not None and stored_v0.configuration is not None
        assert stored_v0.configuration.canonical_bytes == v0.canonical_bytes
        assert stored_v0.reference.digest == v0.digest
        for factory in (v1_zero_rate, v1_per_token):
            document = factory()
            expected = loads_versioned_agent_configuration(json.dumps(document))
            stored = repository.get_agent_configuration_reference(
                document["agent_configuration_id"], document["revision"]
            )
            assert stored is not None and stored.configuration is not None
            assert stored.configuration.digest == expected.digest
            assert stored.configuration.schema_version == "chaosagent.agent-configuration/v1"


@pytest.mark.postgres
def test_unknown_schema_version_is_rejected_by_the_database(
    migration_engine: tuple[Engine, Config],
) -> None:
    engine, _ = migration_engine
    document = v1_zero_rate()
    document["schema_version"] = "chaosagent.agent-configuration/v2"
    document["agent_configuration_id"] = "unknown-version"
    with pytest.raises(IntegrityError) as rejected, engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO public.agent_configuration_revisions (agent_configuration_id, "
                "revision, digest, schema_version, canonical_document, created_by) VALUES "
                "(:id, :revision, :digest, :version, CAST(:document AS jsonb), 'stage1-test')"
            ),
            {
                "id": document["agent_configuration_id"],
                "revision": document["revision"],
                "digest": "sha256:" + "0" * 64,
                "version": document["schema_version"],
                "document": json.dumps(document),
            },
        )
    assert getattr(rejected.value.orig, "sqlstate", None) == "23514"
    assert CONSTRAINT in str(rejected.value.orig)


@pytest.mark.postgres
def test_partial_downgrade_refuses_while_v1_exists_without_deleting(
    migration_engine: tuple[Engine, Config],
) -> None:
    engine, config = migration_engine
    _fresh(config)
    _insert(engine, v1_zero_rate())
    with pytest.raises(RuntimeError, match="non-v0 Agent Configuration revisions exist"):
        command.downgrade(config, "0010_campaign_memberships")
    assert _version(engine) == "0011_agent_configuration_v1"
    with engine.connect() as connection:
        remaining = connection.scalar(
            text("SELECT count(*) FROM public.agent_configuration_revisions")
        )
    assert remaining == 1, "a refused downgrade must not delete data"
    # A full teardown stays available exactly as before 0011.
    command.downgrade(config, "base")
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM public.alembic_version")) == 0
        assert (
            connection.scalar(text("SELECT to_regclass('public.agent_configuration_revisions')"))
            is None
        )
    command.upgrade(config, "head")


@pytest.mark.postgres
def test_v0_only_database_downgrades_and_v0_data_survives_upgrade(
    migration_engine: tuple[Engine, Config],
) -> None:
    engine, config = migration_engine
    _fresh(config)
    v0 = loads_agent_configuration(V0_PATH.read_bytes())
    with Session(engine) as session, session.begin():
        PersistenceRepository(session).insert_agent_configuration(v0, created_by="stage1-test")
    command.downgrade(config, "0010_campaign_memberships")
    try:
        assert _version(engine) == "0010_campaign_memberships"
        assert "chaosagent.agent-configuration/v1" not in _constraint_definition(engine)
        with pytest.raises(PersistenceIntegrityError):
            _insert(engine, v1_per_token())
    finally:
        command.upgrade(config, "head")
    assert _version(engine) == "0011_agent_configuration_v1"
    with Session(engine) as session:
        stored = PersistenceRepository(session).get_agent_configuration_reference(
            cast(str, v0.to_dict()["agent_configuration_id"]), cast(str, v0.to_dict()["revision"])
        )
    assert stored is not None and stored.configuration is not None
    assert stored.configuration.canonical_bytes == v0.canonical_bytes
    assert stored.reference.digest == v0.digest
