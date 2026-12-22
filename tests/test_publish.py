"""Publish endpoint tests: request/response contract and step ordering."""

from __future__ import annotations

import httpx
import respx

from tests.conftest import UPSTREAM, VALIDATE_URL, auth_headers

PUBLISH_PATH = "/api/v2/publish"


def _mock_weknora(router, *, fail_on_create: bool = False):
    """Wire the upstream endpoints the publish flow touches."""
    router.get(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(
        return_value=httpx.Response(
            200, json={"success": True, "data": {"data": [], "total": 0}}
        )
    )
    router.post(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(
        return_value=httpx.Response(
            200, json={"success": True, "data": {"id": "tag-1", "name": "技术文档"}}
        )
    )
    create = router.post(f"{UPSTREAM}/knowledge-bases/kb-1/knowledge/manual")
    if fail_on_create:
        create.mock(
            return_value=httpx.Response(500, json={"error": {"message": "db down"}})
        )
    else:
        create.mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"id": "kn-1", "parse_status": "pending"},
                },
            )
        )
    router.get(f"{UPSTREAM}/knowledge/kn-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "id": "kn-1",
                    "custom_metadata": {"origin": "qa"},
                    "parse_status": "pending",
                },
            },
        )
    )
    router.put(f"{UPSTREAM}/knowledge/kn-1").mock(
        return_value=httpx.Response(200, json={"success": True, "data": {}})
    )
    router.put(f"{UPSTREAM}/knowledge/manual/kn-1").mock(
        return_value=httpx.Response(
            200,
            json={"success": True, "data": {"id": "kn-1", "enable_status": "enabled"}},
        )
    )


def test_publish_returns_only_success_and_knowledge_id(client):
    body = {
        "kb_id": "kb-1",
        "title": "部署手册",
        "content": "# 部署手册\n\n本文档描述了系统的部署流程，包括环境准备、配置步骤和验证方法。",
        "tag_names": ["技术文档"],
        "custom_metas": {"level": 3},
    }
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        _mock_weknora(router)
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["knowledge_id"] == "kn-1"
    assert data["tag_ids"] == ["tag-1"]
    assert data["tag_names"] == ["技术文档"]
    # nothing else leaks into the success payload
    assert set(data) <= {
        "success",
        "knowledge_id",
        "tag_ids",
        "tag_names",
        "parse_status",
        "enable_status",
    }


def test_publish_writes_draft_then_metas_then_publish(client):
    body = {"kb_id": "kb-1", "title": "t", "content": "c", "custom_metas": {"level": 3}}
    order = []
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        _mock_weknora(router)

        def _record(request):
            payload = request.content.decode("utf-8")
            if "manual" in str(request.url):
                if request.method == "POST":
                    order.append("draft" if '"draft"' in payload else "create?")
                else:
                    order.append(
                        "publish" if '"publish"' in payload else "manual-update"
                    )
            else:
                order.append("metas")
            return httpx.Response(200, json={"success": True, "data": {"id": "kn-1"}})

        # Re-mock the two decisive endpoints so we can inspect the sequence
        router.post(f"{UPSTREAM}/knowledge-bases/kb-1/knowledge/manual").mock(
            side_effect=_record
        )
        router.put(f"{UPSTREAM}/knowledge/kn-1").mock(side_effect=_record)
        router.put(f"{UPSTREAM}/knowledge/manual/kn-1").mock(side_effect=_record)
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp.status_code == 200
    assert order == ["draft", "metas", "publish"]


def test_publish_merges_existing_metas_when_configured(client):
    body = {"kb_id": "kb-1", "title": "t", "content": "c", "custom_metas": {"level": 3}}
    captured = {}
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        _mock_weknora(router)

        def _capture(request):
            import json

            captured.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"success": True, "data": {}})

        router.put(f"{UPSTREAM}/knowledge/kn-1").mock(side_effect=_capture)
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp.status_code == 200
    # existing {"origin": "qa"} from GET /knowledge/kn-1 must be preserved
    assert captured["custom_metadata"] == {"origin": "qa", "level": 3}


def test_publish_failure_uses_error_envelope(client):
    body = {"kb_id": "kb-1", "title": "t", "content": "c"}
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        _mock_weknora(router, fail_on_create=True)
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp.status_code == 502
    data = resp.json()
    assert data["success"] is False
    assert data["error_id"] == "UPSTREAM_ERROR"
    assert isinstance(data["error_message"], str) and data["error_message"]


def test_publish_upstream_error_omits_raw_article(client):
    """TC-10.10: upstream failure states the reason, never echoes the article."""
    import json

    article = "秘密正文" * 500  # 2000 chars, way over the 500-char redaction limit
    body = {"kb_id": "kb-1", "title": "t", "content": "c"}
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        _mock_weknora(router)
        # upstream rejects the draft AND echoes the article back in its body
        router.post(f"{UPSTREAM}/knowledge-bases/kb-1/knowledge/manual").mock(
            return_value=httpx.Response(
                500,
                json={
                    "error": {
                        "message": "manual knowledge rejected: unsupported markup"
                    },
                    "echoed": {"content": article},
                },
            )
        )
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp.status_code == 502
    data = resp.json()
    assert data["error_id"] == "UPSTREAM_ERROR"
    # the clear upstream reason survives
    assert "manual knowledge rejected" in data["error_message"]
    # the raw article is replaced by a placeholder everywhere
    dumped = json.dumps(data, ensure_ascii=False)
    assert article not in dumped
    assert "秘密正文" not in resp.text
    assert f"<omitted {len(article)} characters>" in dumped


def test_publish_requires_known_fields(client):
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        resp = client.post(
            PUBLISH_PATH,
            json={"title": "no kb"},
            headers=auth_headers("POST", PUBLISH_PATH),
        )
    assert resp.status_code == 422
    assert resp.json()["error_id"] == "INVALID_REQUEST"


def _post_invalid(client, body):
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )
    return resp


def test_publish_title_over_200_chars(client):
    """TC-10.1: title longer than 200 chars -> 422 with actual length."""
    resp = _post_invalid(client, {"kb_id": "kb-1", "title": "标" * 201, "content": "c"})
    assert resp.status_code == 422
    data = resp.json()
    assert data["error_id"] == "INVALID_REQUEST"
    err = next(d for d in data["details"] if "title" in d["loc"])
    assert err["type"] == "string_too_long"
    assert err["ctx"]["max_length"] == 200
    assert err["ctx"]["actual_length"] == 201
    assert "actual: 201" in err["msg"]
    assert "input" not in err


def test_publish_content_over_20000_chars(client):
    """TC-10.2: content longer than 20000 chars -> 422, body not echoed back."""
    content = "汉" * 20001
    resp = _post_invalid(client, {"kb_id": "kb-1", "title": "t", "content": content})
    assert resp.status_code == 422
    data = resp.json()
    assert data["error_id"] == "INVALID_REQUEST"
    err = next(d for d in data["details"] if "content" in d["loc"])
    assert err["type"] == "string_too_long"
    assert err["ctx"]["max_length"] == 20000
    assert err["ctx"]["actual_length"] == 20001
    assert "actual: 20001" in err["msg"]
    # the oversized article must not be echoed in the error envelope
    assert "input" not in err
    assert content not in resp.text


def test_publish_empty_title_or_content(client):
    """TC-10.3: empty title / content -> 422 (min_length=1)."""
    for field in ("title", "content"):
        body = {"kb_id": "kb-1", "title": "t", "content": "c"}
        body[field] = ""
        resp = _post_invalid(client, body)
        assert resp.status_code == 422, field
        data = resp.json()
        assert data["error_id"] == "INVALID_REQUEST"
        err = next(d for d in data["details"] if field in d["loc"])
        assert err["type"] == "string_too_short"
        assert err["ctx"]["min_length"] == 1
        assert "input" not in err


def test_publish_ignores_removed_request_parameters(client):
    """wait / wait_until / timeout / idempotency_key are not part of the API surface.

    Wait behaviour moved to config.json plus the new per-request ``sync`` flag.
    """
    body = {
        "kb_id": "kb-1",
        "title": "t",
        "content": "c",
        "wait": False,
        "wait_until": "completed",
        "timeout": 1,
        "idempotency_key": "k-1",
    }
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        _mock_weknora(router)
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )
    assert resp.status_code == 200
    assert resp.json()["knowledge_id"] == "kn-1"


def test_publish_default_does_not_wait(client):
    """sync defaults to false: the call must not poll after the publish flip."""
    body = {"kb_id": "kb-1", "title": "t", "content": "c", "custom_metas": {"level": 3}}
    gets = {"count": 0}

    def _get(request):
        gets["count"] += 1
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "id": "kn-1",
                    "custom_metadata": {},
                    "parse_status": "pending",
                    "enable_status": "pending",
                },
            },
        )

    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        _mock_weknora(router)
        router.get(f"{UPSTREAM}/knowledge/kn-1").mock(side_effect=_get)
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp.status_code == 200
    # exactly one GET: the merge-metas read; no post-publish polling
    assert gets["count"] == 1
    # statuses come straight from the publish response, not from a wait loop
    assert resp.json()["enable_status"] == "enabled"


def test_publish_sync_rejected_when_disabled(client):
    """sync is reserved: allow_sync=false (default) rejects before any upstream write."""
    body = {"kb_id": "kb-1", "title": "t", "content": "c", "sync": True}
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        _mock_weknora(router)
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp.status_code == 400
    data = resp.json()
    assert data["error_id"] == "SYNC_DISABLED"
    assert isinstance(data["error_message"], str) and data["error_message"]
    # fail-fast: no draft was created upstream
    manual_posts = [
        c
        for c in router.calls
        if c.request.method == "POST" and "knowledge/manual" in str(c.request.url)
    ]
    assert manual_posts == []


def test_publish_sync_waits_for_processing(client):
    """sync=true (with allow_sync) blocks until processing finishes."""
    from tests.conftest import write_config

    write_config(
        {
            "publish": {
                "allow_sync": True,
                "wait_until": "enabled",
                "timeout_seconds": 2,
                "poll_interval_seconds": 0.01,
            }
        }
    )
    try:
        body = {"kb_id": "kb-1", "title": "t", "content": "c", "sync": True}
        polls = {"count": 0}

        def _poll(request):
            polls["count"] += 1
            enabled = polls["count"] > 1
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "id": "kn-1",
                        "enable_status": "enabled" if enabled else "pending",
                        "parse_status": "completed",
                    },
                },
            )

        with respx.mock(assert_all_called=False) as router:
            router.get(VALIDATE_URL).mock(
                return_value=httpx.Response(200, json={"success": True, "data": []})
            )
            _mock_weknora(router)
            router.get(f"{UPSTREAM}/knowledge/kn-1").mock(side_effect=_poll)
            resp = client.post(
                PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["enable_status"] == "enabled"
        assert polls["count"] >= 2
        # the response states how the wait went
        assert data["wait"] == {"timed_out": False, "attempts": polls["count"]}
    finally:
        write_config()  # restore BASE_CONFIG


def test_publish_sync_wait_error_keeps_publish_statuses(client):
    """TC-10.11: polling failure must not wipe statuses from the publish response."""
    from tests.conftest import write_config

    write_config(
        {
            "publish": {
                "allow_sync": True,
                "timeout_seconds": 2,
                "poll_interval_seconds": 0.01,
            }
        }
    )
    try:
        body = {"kb_id": "kb-1", "title": "t", "content": "c", "sync": True}
        with respx.mock(assert_all_called=False) as router:
            router.get(VALIDATE_URL).mock(
                return_value=httpx.Response(200, json={"success": True, "data": []})
            )
            _mock_weknora(router)
            # every poll fails: the wait layer swallows it, the publish does not
            router.get(f"{UPSTREAM}/knowledge/kn-1").mock(
                return_value=httpx.Response(500, json={"error": {"message": "db down"}})
            )
            resp = client.post(
                PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
            )
        assert resp.status_code == 200
        data = resp.json()
        # statuses still come from the publish flip, not from the failed wait
        assert data["enable_status"] == "enabled"
        assert data["wait"] == {"failed": True}
    finally:
        write_config()


def test_publish_sync_timeout_is_reported(client):
    """TC-10.12: wait exceeding timeout_seconds -> 200 with wait.timed_out."""
    from tests.conftest import write_config

    write_config(
        {
            "publish": {
                "allow_sync": True,
                "timeout_seconds": 1,
                "poll_interval_seconds": 0.01,
            }
        }
    )
    try:
        body = {"kb_id": "kb-1", "title": "t", "content": "c", "sync": True}
        with respx.mock(assert_all_called=False) as router:
            router.get(VALIDATE_URL).mock(
                return_value=httpx.Response(200, json={"success": True, "data": []})
            )
            _mock_weknora(router)
            router.get(f"{UPSTREAM}/knowledge/kn-1").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "id": "kn-1",
                            "parse_status": "pending",
                            "enable_status": "pending",
                        },
                    },
                )
            )
            resp = client.post(
                PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["wait"]["timed_out"] is True
        assert data["wait"]["attempts"] >= 1
        # last polled snapshot is still reported
        assert data["enable_status"] == "pending"
    finally:
        write_config()


def test_publish_flip_failure_rolls_back_draft(client):
    """TC-10.13: publish flip failure -> half-built draft is removed."""
    body = {"kb_id": "kb-1", "title": "t", "content": "c"}
    deletes = []
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        _mock_weknora(router)
        router.put(f"{UPSTREAM}/knowledge/manual/kn-1").mock(
            return_value=httpx.Response(500, json={"error": {"message": "flip failed"}})
        )

        def _delete(request):
            deletes.append(str(request.url))
            return httpx.Response(200, json={"success": True})

        router.delete(f"{UPSTREAM}/knowledge/kn-1").mock(side_effect=_delete)
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp.status_code == 502
    data = resp.json()
    assert data["error_id"] == "UPSTREAM_ERROR"
    assert "(step: publish)" in data["error_message"]
    # rollback_on_failure=true: the draft created in step 2.1 is cleaned up
    assert deletes, "draft must be rolled back after a failed publish flip"


def test_publish_reuses_existing_tag_when_create_conflicts(client):
    """Create-first: if WeKnora rejects the create (tag already exists), resolve by query."""
    body = {"kb_id": "kb-1", "title": "t", "content": "c", "tag_names": ["技术文档"]}
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        # create rejected because the tag already exists
        router.post(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(
            return_value=httpx.Response(
                409, json={"error": {"message": "tag already exists"}}
            )
        )
        # fallback lookup finds the existing tag and returns its id
        router.get(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "data": [{"id": "tag-exists", "name": "技术文档"}],
                        "total": 1,
                    },
                },
            )
        )
        router.post(f"{UPSTREAM}/knowledge-bases/kb-1/knowledge/manual").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"id": "kn-1", "parse_status": "pending"},
                },
            )
        )
        router.get(f"{UPSTREAM}/knowledge/kn-1").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "id": "kn-1",
                        "custom_metadata": {},
                        "parse_status": "pending",
                    },
                },
            )
        )
        router.put(f"{UPSTREAM}/knowledge/kn-1").mock(
            return_value=httpx.Response(200, json={"success": True, "data": {}})
        )
        router.put(f"{UPSTREAM}/knowledge/manual/kn-1").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"id": "kn-1", "enable_status": "enabled"},
                },
            )
        )
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["tag_ids"] == ["tag-exists"]
    assert data["tag_names"] == ["技术文档"]


def test_publish_finds_existing_tag_beyond_first_page(client):
    """Regression: the tag lookup must paginate past the first page.

    Upstream lists 100 tags per page; an existing tag that sits on page 2 used
    to be missed, so the fallback query after a 409 create-conflict failed and
    the publish aborted.
    """
    body = {"kb_id": "kb-1", "title": "t", "content": "c", "tag_names": ["深页标签"]}
    filler = [{"id": f"tag-{i}", "name": f"标签{i}"} for i in range(100)]

    def _list_tags(request):
        page = int(request.url.params.get("page", "1"))
        if page == 1:
            rows = filler
        elif page == 2:
            rows = [{"id": "tag-deep", "name": "深页标签"}]
        else:
            rows = []
        return httpx.Response(
            200, json={"success": True, "data": {"data": rows, "total": 101}}
        )

    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        router.post(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(
            return_value=httpx.Response(
                409, json={"error": {"message": "tag already exists"}}
            )
        )
        router.get(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(side_effect=_list_tags)
        router.post(f"{UPSTREAM}/knowledge-bases/kb-1/knowledge/manual").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"id": "kn-1", "parse_status": "pending"},
                },
            )
        )
        router.get(f"{UPSTREAM}/knowledge/kn-1").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "id": "kn-1",
                        "custom_metadata": {},
                        "parse_status": "pending",
                    },
                },
            )
        )
        router.put(f"{UPSTREAM}/knowledge/kn-1").mock(
            return_value=httpx.Response(200, json={"success": True, "data": {}})
        )
        router.put(f"{UPSTREAM}/knowledge/manual/kn-1").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"id": "kn-1", "enable_status": "enabled"},
                },
            )
        )
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["tag_ids"] == ["tag-deep"]
    assert data["tag_names"] == ["深页标签"]


def _publish_mocks(router, *, fail_on_create: bool = False):
    """Wire upstream mocks for a 409-conflict publish of a single existing tag.

    Returns ``(list_route, create_handler)``: ``list_route`` carries the respx
    call count, ``create_handler`` exposes ``.state["fail"]`` so a test can flip
    the article-step outcome between requests.
    """
    router.get(VALIDATE_URL).mock(
        return_value=httpx.Response(200, json={"success": True, "data": []})
    )
    router.post(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(
        return_value=httpx.Response(409, json={"error": {"message": "tag already exists"}})
    )
    list_route = router.get(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "data": {"data": [{"id": "tag-exists", "name": "技术文档"}], "total": 1},
            },
        )
    )
    create_handler = _create_manual_handler(fail_on_create=fail_on_create)
    router.post(f"{UPSTREAM}/knowledge-bases/kb-1/knowledge/manual").mock(
        side_effect=create_handler
    )
    router.get(f"{UPSTREAM}/knowledge/kn-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "id": "kn-1",
                    "custom_metadata": {},
                    "parse_status": "pending",
                },
            },
        )
    )
    router.put(f"{UPSTREAM}/knowledge/kn-1").mock(
        return_value=httpx.Response(200, json={"success": True, "data": {}})
    )
    router.put(f"{UPSTREAM}/knowledge/manual/kn-1").mock(
        return_value=httpx.Response(
            200,
            json={"success": True, "data": {"id": "kn-1", "enable_status": "enabled"}},
        )
    )
    return list_route, create_handler


def _create_manual_handler(*, fail_on_create: bool = False):
    """Handler for the manual-knowledge create route.

    ``fail_on_create`` is read per call, so a test can flip it between requests.
    """
    state = {"fail": fail_on_create}

    def _handler(request):
        if state["fail"]:
            return httpx.Response(500, json={"error": {"message": "db down"}})
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {"id": "kn-1", "parse_status": "pending"},
            },
        )

    _handler.state = state
    return _handler


def test_publish_caches_tag_lookup_between_publishes(client):
    """A resolved tag is cached: the second publish must not re-scan the listing.

    The conflict fallback resolves the tag once and primes the in-process tag
    cache; the next publish with the same (api key, kb, name) is served from
    cache instead of walking the paginated listing again.
    """
    body = {"kb_id": "kb-1", "title": "t", "content": "c", "tag_names": ["技术文档"]}
    with respx.mock(assert_all_called=False) as router:
        list_route, _create = _publish_mocks(router)
        resp1 = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )
        resp2 = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp1.status_code == 200
    assert resp2.status_code == 200
    assert resp1.json()["tag_ids"] == ["tag-exists"]
    assert resp2.json()["tag_ids"] == ["tag-exists"]
    # The listing was walked exactly once: the second publish hit the cache.
    assert list_route.call_count == 1


def test_publish_error_invalidates_tag_cache(client):
    """A failed publish evicts this request's cached tags.

    The first publish resolves and caches the tag; the second fails downstream
    (which must invalidate the cached entry); the third publish therefore has
    to walk the listing again instead of trusting a possibly stale cache.
    """
    body = {"kb_id": "kb-1", "title": "t", "content": "c", "tag_names": ["技术文档"]}
    with respx.mock(assert_all_called=False) as router:
        list_route, create_handler = _publish_mocks(router)
        resp1 = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )
        # Fail the article step; tag resolution still succeeds via the cache.
        create_handler.state["fail"] = True
        resp_fail = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )
        create_handler.state["fail"] = False
        resp3 = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp1.status_code == 200
    assert resp_fail.status_code >= 400
    assert resp3.status_code == 200
    assert resp3.json()["tag_ids"] == ["tag-exists"]
    # Walked on publish 1 and again after the eviction; publish 2 was cache-only.
    assert list_route.call_count == 2


def test_publish_primes_tag_cache_on_create_success(client):
    """The create-first path primes the cache; the follow-up publish skips the listing.

    The first publish creates the tag and the upstream echoes its id, which
    primes the in-process tag cache.  Once the tag exists the create attempt
    conflicts (409) and the fallback resolution must be served from that cache
    instead of walking the paginated listing again.
    """
    body = {"kb_id": "kb-1", "title": "t", "content": "c", "tag_names": ["技术文档"]}
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        state = {"created": False}

        def _create_tag_handler(request):
            if not state["created"]:
                state["created"] = True
                return httpx.Response(
                    200,
                    json={"success": True, "data": {"id": "tag-new", "name": "技术文档"}},
                )
            # The tag now exists upstream, so further creates conflict.
            return httpx.Response(409, json={"error": {"message": "tag already exists"}})

        router.post(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(
            side_effect=_create_tag_handler
        )
        list_route = router.get(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"data": [{"id": "tag-new", "name": "技术文档"}], "total": 1},
                },
            )
        )
        router.post(f"{UPSTREAM}/knowledge-bases/kb-1/knowledge/manual").mock(
            return_value=httpx.Response(
                200, json={"success": True, "data": {"id": "kn-1", "parse_status": "pending"}}
            )
        )
        router.get(f"{UPSTREAM}/knowledge/kn-1").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"id": "kn-1", "custom_metadata": {}, "parse_status": "pending"},
                },
            )
        )
        router.put(f"{UPSTREAM}/knowledge/kn-1").mock(
            return_value=httpx.Response(200, json={"success": True, "data": {}})
        )
        router.put(f"{UPSTREAM}/knowledge/manual/kn-1").mock(
            return_value=httpx.Response(
                200, json={"success": True, "data": {"id": "kn-1", "enable_status": "enabled"}}
            )
        )
        resp1 = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )
        resp2 = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp1.status_code == 200
    assert resp2.status_code == 200
    assert resp1.json()["tag_ids"] == ["tag-new"]
    assert resp2.json()["tag_ids"] == ["tag-new"]
    # Publish 1 created the tag without needing the listing; publish 2's 409
    # fallback was served from the cache primed during creation, so the
    # paginated listing was never walked.
    assert list_route.call_count == 0


def test_publish_resolves_tag_when_create_returns_no_id(client):
    """A create that succeeds without echoing an id still resolves the tag by name.

    WeKnora accepted the tag creation but the response carried no id; the
    fallback name lookup must resolve the freshly created tag instead of
    letting a None id flow into the publish payload.
    """
    body = {"kb_id": "kb-1", "title": "t", "content": "c", "tag_names": ["技术文档"]}
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        # The create is accepted but the response carries no id.
        router.post(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(
            return_value=httpx.Response(200, json={"success": True})
        )
        list_route = router.get(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"data": [{"id": "tag-new", "name": "技术文档"}], "total": 1},
                },
            )
        )
        router.post(f"{UPSTREAM}/knowledge-bases/kb-1/knowledge/manual").mock(
            return_value=httpx.Response(
                200, json={"success": True, "data": {"id": "kn-1", "parse_status": "pending"}}
            )
        )
        router.get(f"{UPSTREAM}/knowledge/kn-1").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"id": "kn-1", "custom_metadata": {}, "parse_status": "pending"},
                },
            )
        )
        router.put(f"{UPSTREAM}/knowledge/kn-1").mock(
            return_value=httpx.Response(200, json={"success": True, "data": {}})
        )
        router.put(f"{UPSTREAM}/knowledge/manual/kn-1").mock(
            return_value=httpx.Response(
                200, json={"success": True, "data": {"id": "kn-1", "enable_status": "enabled"}}
            )
        )
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp.status_code == 200
    # The id-less create fell back to the name lookup instead of sending [None].
    assert resp.json()["tag_ids"] == ["tag-new"]
    assert list_route.call_count == 1


def test_publish_rejects_listing_row_without_id(client):
    """A listing row that matches by name but carries no id is not a usable match.

    The malformed row cannot supply a tag id for the publish payload; treating
    it as a match would leak ``[None]`` downstream. Resolution must fail loudly
    (502) and the publish must abort before any tag_ids payload is sent.
    """
    body = {"kb_id": "kb-1", "title": "t", "content": "c", "tag_names": ["技术文档"]}
    with respx.mock(assert_all_called=False) as router:
        router.get(VALIDATE_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": []})
        )
        router.post(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(
            return_value=httpx.Response(409, json={"error": {"message": "tag already exists"}})
        )

        def _list_handler(request):
            # Page 1 carries a malformed row (name, no id); page 2 is empty so
            # the paginated walk terminates quickly.
            page = request.url.params.get("page", "1")
            data = [{"name": "技术文档"}] if page == "1" else []
            return httpx.Response(
                200, json={"success": True, "data": {"data": data, "total": len(data)}}
            )

        list_route = router.get(f"{UPSTREAM}/knowledge-bases/kb-1/tags").mock(
            side_effect=_list_handler
        )
        manual_calls = {"n": 0}

        def _manual_handler(request):
            manual_calls["n"] += 1
            return httpx.Response(
                200,
                json={"success": True, "data": {"id": "kn-1", "parse_status": "pending"}},
            )

        router.post(f"{UPSTREAM}/knowledge-bases/kb-1/knowledge/manual").mock(
            side_effect=_manual_handler
        )
        resp = client.post(
            PUBLISH_PATH, json=body, headers=auth_headers("POST", PUBLISH_PATH)
        )

    assert resp.status_code == 502
    # The id-less row was treated as a non-match: resolution failed loudly and
    # the publish aborted before the article step could send [None] downstream.
    assert manual_calls["n"] == 0
    # The walk saw page 1 (malformed row) and page 2 (empty) before giving up.
    assert list_route.call_count == 2
