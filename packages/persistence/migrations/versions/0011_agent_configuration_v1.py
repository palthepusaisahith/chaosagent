"""Accept provider-neutral Agent Configuration v1 documents beside v0.

Only the ``schema_version`` conjunct of the ``document_projection`` CHECK changes, from
``= v0`` to ``IN (v0, v1)``. The constraint is dropped and re-created through ``op`` with
its convention name ``document_projection`` exactly as 0007 created it, so the database
name resolves identically (``ck_agent_configuration_revisions_document_projection``).

Agent Configuration revisions are append-only (immutability trigger), so a partial
downgrade below 0011 is refused while any non-v0 document exists; it never deletes data.
A full teardown to ``base`` remains allowed exactly as before: it drops every table and
all revisions of every version, which is the existing disposable-database behaviour.

Revision ID: 0011_agent_configuration_v1
Revises: 0010_campaign_memberships
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0011_agent_configuration_v1"
down_revision: str | None = "0010_campaign_memberships"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_V0 = "chaosagent.agent-configuration/v0"
_V1 = "chaosagent.agent-configuration/v1"


def _projection(version_clause: str) -> str:
    return (
        "(schema_version IS NULL AND canonical_document IS NULL) OR "
        "(schema_version IS NOT NULL AND "
        f"{version_clause} AND "
        "canonical_document IS NOT NULL AND "
        "jsonb_typeof(canonical_document) IS NOT DISTINCT FROM 'object' AND "
        "(canonical_document ->> 'schema_version') IS NOT DISTINCT FROM schema_version AND "
        "(canonical_document ->> 'agent_configuration_id') IS NOT DISTINCT FROM "
        "agent_configuration_id AND "
        "(canonical_document ->> 'revision') IS NOT DISTINCT FROM revision)"
    )


V0_PROJECTION = _projection(f"schema_version = '{_V0}'")
V1_PROJECTION = _projection(f"schema_version IN ('{_V0}', '{_V1}')")


def upgrade() -> None:
    op.drop_constraint(
        "document_projection",
        "agent_configuration_revisions",
        type_="check",
        schema="public",
    )
    op.create_check_constraint(
        "document_projection",
        "agent_configuration_revisions",
        V1_PROJECTION,
        schema="public",
    )


def downgrade() -> None:
    if context.is_offline_mode():
        # Offline SQL generation cannot inspect rows; the emitted ADD CONSTRAINT validates
        # existing rows and therefore still fails closed if any v1 document exists.
        op.drop_constraint(
            "document_projection",
            "agent_configuration_revisions",
            type_="check",
            schema="public",
        )
        op.create_check_constraint(
            "document_projection",
            "agent_configuration_revisions",
            V0_PROJECTION,
            schema="public",
        )
        return
    # Assumes env.py runs a downgrade in ONE transaction (no transaction_per_migration): the
    # NOT VALID constraint below is then dropped by 0007 before anything commits.
    connection = op.get_bind()
    blocking = connection.execute(
        sa.text(
            "SELECT 1 FROM public.agent_configuration_revisions "
            "WHERE schema_version IS NOT NULL AND schema_version <> :v0 LIMIT 1"
        ),
        {"v0": _V0},
    ).first()
    # Alembic resolves the "base" destination to None (full teardown).
    if blocking is not None and context.get_revision_argument() not in (None, "base"):
        raise RuntimeError(
            "cannot downgrade below 0011: non-v0 Agent Configuration revisions exist and "
            "revisions are immutable; use a full teardown to base or a database without v1"
        )
    op.drop_constraint(
        "document_projection",
        "agent_configuration_revisions",
        type_="check",
        schema="public",
    )
    # Only reachable with v1 rows during a full teardown to base: 0007's downgrade drops this
    # constraint (and every document) moments later, so it is created without validating rows.
    op.create_check_constraint(
        "document_projection",
        "agent_configuration_revisions",
        V0_PROJECTION,
        schema="public",
        postgresql_not_valid=blocking is not None,
    )
