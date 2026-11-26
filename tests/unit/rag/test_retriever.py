from agentops_commander.rag.bm25 import BM25, tokenize


def test_tokenize_normalises_and_stems():
    assert tokenize("Restarting the Consumers!") == tokenize("restart consumer")
    assert "the" not in tokenize("the error")


def test_bm25_prefers_matching_document():
    docs = [tokenize("queue backlog consumer stuck"), tokenize("camera rtsp stream offline"), tokenize("database")]
    bm = BM25(docs)
    q = tokenize("rtsp camera")
    assert bm.score(q, 1) > bm.score(q, 0) == 0.0


def test_search_filters_by_metadata(static):
    hits = static.retriever.search("restart", incident_type="camera_offline", service_kind="camera_gateway", k=3)
    assert hits and all(
        h["runbook_id"] in {"rb-camera-rtsp-offline", "rb-restart-procedure", "rb-escalation-policy"} for h in hits
    )


def test_search_finds_rollback_runbook(static):
    hits = static.retriever.search(
        "5xx errors after deploy rollback", incident_type="api_error_rate", service_kind="api", k=3
    )
    assert hits[0]["runbook_id"] == "rb-api-5xx-after-deploy"
    assert "rollback_deployment" in hits[0]["allowed_actions"]


def test_search_falls_back_when_filter_matches_nothing(static):
    hits = static.retriever.search("rtsp camera", incident_type="no_such_type", k=2)
    assert hits and hits[0]["runbook_id"] == "rb-camera-rtsp-offline"


def test_search_is_deterministic(static):
    a = static.retriever.search("queue backlog", k=5)
    b = static.retriever.search("queue backlog", k=5)
    assert a == b


def test_chunk_ids_are_runbook_and_section(static):
    c = static.retriever.runbook_of("rb-camera-rtsp-offline#remediation-restart-stream-worker")
    assert c is not None and c.runbook.allowed_actions == ["restart_service"]
