"""Model read tools cannot bypass automatic-recall egress authorization."""

import json
from dataclasses import replace

import pytest

from tau_ai import FakeProvider
from tau_personal.memory import MemoryService
from tau_personal.runtime.host import CodingSessionHost
from tau_personal.runtime.memory_gate import GateClient
from tau_personal.tests.test_memory_recall import allow, auto_settings


@pytest.mark.anyio
@pytest.mark.parametrize("automatic", [False, True])
async def test_model_search_only_approved_records_even_when_auto_recall_off(tmp_path, automatic):
    cfg = auto_settings(tmp_path)
    cfg = replace(cfg, memory=replace(cfg.memory, auto_recall=automatic))
    with MemoryService(cfg.memory) as service:
        private = service.facts.add("health baseline", "alpha PRIVATE heart rate 70")
        visible = allow(service, content="alpha approved project")
        assert private.id in [item.id for item in service.facts.search("alpha")]
    auxiliary = FakeProvider([])
    host = await CodingSessionHost.open(
        cfg, FakeProvider([]), gate=GateClient(auxiliary, cfg.model) if automatic else None
    )
    try:
        tool = next(tool for tool in host.session.tools if tool.name == "memory_manage")
        response = await tool.execute("search", {"action": "search", "query": "alpha"})
        data = json.loads(response.text)
        assert data["scope"] == "model_authorized_only"
        assert [item["id"] for item in data["matches"]] == [visible.id]
        assert "PRIVATE" not in response.text and "heart rate" not in response.text
        empty = await tool.execute("missing", {"action": "search", "query": "absent"})
        assert json.loads(empty.text)["matches"] == []
        assert "不证明本地没有保存" in empty.text
        assert not auxiliary.calls
    finally:
        await host.aclose()
