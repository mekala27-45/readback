"""The API over real HTTP: the answer observed from an independent connection, the audit row before
the final event, both transports answering the same list, the version error, and the statement."""

from __future__ import annotations

import datetime as dt
import json
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from mcp import Client
from readback_api.client_budget import ClientBudget
from readback_core.statements import STATEMENT
from readback_mcp_server.server import build_server

META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}


def chat_events(url: str, question: str, on_event: Any = None) -> list[dict[str, Any]]:
    out = []
    with httpx.stream("POST", f"{url}/v1/chat", json={"question": question}, timeout=120) as r:
        kind = None
        for line in r.iter_lines():
            if line.startswith("event:"):
                kind = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                event = json.loads(line[5:])
                event["kind"] = kind
                if on_event:
                    on_event(event)
                out.append(event)
    return out


def test_answer_is_committed(live: dict[str, Any]) -> None:
    events = chat_events(str(live["url"]), "What was the payment share in Denver in 2024?")
    answer = next(e for e in events if e["kind"] == "answer")
    independent = sa.create_engine(f"sqlite+pysqlite:///{live['db']}")
    with independent.connect() as conn:
        row = conn.execute(
            sa.text("select verdict, trace_id, question from answers where id = :i"),
            {"i": answer["answer_id"]},
        ).first()
    assert row is not None and row[0] == "verified" and row[1] == answer["trace_id"]
    stored = httpx.get(f"{live['url']}/v1/answers/{answer['answer_id']}").json()
    assert stored["trace_id"] == answer["trace_id"] and stored["statement"] == STATEMENT
    spans = httpx.get(f"{live['url']}/v1/traces/{answer['trace_id']}").json()["spans"]
    assert any(s["name"] == "invoke_agent readback" for s in spans)


def test_audit_precedes_final_event(live: dict[str, Any]) -> None:
    independent = sa.create_engine(f"sqlite+pysqlite:///{live['db']}")
    seen: list[bool] = []

    def check(event: dict[str, Any]) -> None:
        if event["kind"] == "answer":
            with independent.connect() as conn:
                seen.append(
                    conn.execute(
                        sa.text("select count(*) from answers where id = :i"), {"i": event["answer_id"]}
                    ).scalar()
                    == 1
                )

    chat_events(str(live["url"]), "What was Delta's on time rate in 2019?", check)
    assert seen == [True]


def test_the_stream_carries_classification_tools_gate_and_answer(live: dict[str, Any]) -> None:
    kinds = [
        e["kind"]
        for e in chat_events(
            str(live["url"]), "What was the net interest margin at Harborline Bank in 2024Q4?"
        )
    ]
    assert (
        kinds[0] == "classified" and "tool" in kinds and "gate" in kinds and kinds[-2:] == ["answer", "done"]
    )


async def test_streamable_http_and_in_memory_answer_the_same_list(live: dict[str, Any]) -> None:
    async with Client(f"{live['url']}/mcp") as over_http:
        a = await over_http.list_tools(cache_mode="refresh")
    async with Client(build_server()) as in_memory:
        b = await in_memory.list_tools(cache_mode="refresh")
    assert [t.model_dump() for t in a.tools] == [t.model_dump() for t in b.tools]


def test_an_unsupported_protocol_version_gets_the_version_error(live: dict[str, Any]) -> None:
    meta = {**META, "io.modelcontextprotocol/protocolVersion": "1999-01-01"}
    r = httpx.post(
        f"{live['url']}/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": meta}},
        headers={
            "accept": "application/json, text/event-stream",
            "mcp-protocol-version": "1999-01-01",
            "mcp-method": "tools/list",
        },
    )
    body = r.json()
    assert body["error"]["code"] == -32022 and "2026-07-28" in body["error"]["data"]["supported"]


def _list_headers(address: str) -> dict[str, str]:
    return {
        "accept": "application/json, text/event-stream",
        "mcp-protocol-version": "2026-07-28",
        "mcp-method": "tools/list",
        "x-forwarded-for": address,
    }


def test_a_forwarded_client_can_list_tools_over_http(live: dict[str, Any]) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": META}}
    response = httpx.post(f"{live['url']}/mcp", json=body, headers=_list_headers("203.0.113.77"))
    assert response.status_code == 200
    assert response.json()["result"]["tools"]


def test_the_hourly_budget_resets_at_the_utc_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from readback_api import app

    now = dt.datetime(2026, 10, 23, 14, 59, 59, 999999, tzinfo=dt.UTC)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("READBACK_SQLITE", str(tmp_path / "budget.sqlite"))
    monkeypatch.setattr(app, "ClientBudget", partial(ClientBudget, clock=lambda: now))

    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": META}}
    headers = _list_headers("203.0.113.77")
    with TestClient(app.create_app()) as client:
        for _ in range(60):
            assert client.post("/mcp", json=body, headers=headers).status_code == 200
        refused = client.post("/mcp", json=body, headers=headers)
        assert refused.status_code == 429
        assert "15:00 UTC" in refused.json()["error"]
        assert client.post("/mcp", json=body, headers=_list_headers("203.0.113.78")).status_code == 200

        now += dt.timedelta(microseconds=1)
        assert client.post("/mcp", json=body, headers=headers).status_code == 200


def test_health_carries_the_revision_the_pick_and_the_statement(live: dict[str, Any]) -> None:
    h = httpx.get(f"{live['url']}/health").json()
    assert h["protocol_revision"] == "2026-07-28" and h["statement"] == STATEMENT and h["database"] == "ok"
    assert h["budgets"][-1]["provider"] == "floor"
