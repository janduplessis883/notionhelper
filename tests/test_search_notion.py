from datetime import datetime, timezone
from unittest.mock import patch

import pytest
import pandas as pd


def test_search_filters_dates_in_utc_and_stops_at_cutoff(notion_helper):
    pages = [
        {"id": "recent", "last_edited_time": "2026-09-06T12:00:00Z"},
        {"id": "invalid", "last_edited_time": "invalid"},
        {"id": "missing"},
        {"id": "boundary", "last_edited_time": "2026-09-04T13:00:00+01:00"},
        {"id": "old", "last_edited_time": "2026-09-04T11:59:59Z"},
    ]
    with patch("notionhelper.helper.datetime") as clock, patch.object(
        notion_helper, "_make_request",
        return_value={"results": pages, "has_more": True, "next_cursor": "unused"},
    ) as request:
        clock.now.return_value = datetime(2026, 9, 7, 12, tzinfo=timezone.utc)
        assert notion_helper.search_notion("meeting") == [pages[0], pages[3]]
    request.assert_called_once_with("POST", "https://api.notion.com/v1/search", {
        "query": "meeting",
        "filter": {"value": "page", "property": "object"},
        "sort": {"direction": "descending", "timestamp": "last_edited_time"},
        "page_size": 100,
    })


def test_search_paginates_and_caps_total(notion_helper):
    pages = [{"id": str(i)} for i in range(105)]
    with patch.object(notion_helper, "_make_request", side_effect=[
        {"results": pages[:100], "has_more": True, "next_cursor": "next"},
        {"results": pages[100:], "has_more": True, "next_cursor": "unused"},
    ]) as request:
        assert notion_helper.search_notion("", None, 103) == pages[:103]
    assert request.call_count == 2
    assert request.call_args_list[0].args[2]["page_size"] == 100
    assert request.call_args_list[1].args[2]["page_size"] == 3
    assert request.call_args_list[1].args[2]["start_cursor"] == "next"


def test_search_continues_after_empty_batch(notion_helper):
    with patch.object(notion_helper, "_make_request", side_effect=[
        {"results": [], "has_more": True, "next_cursor": "next"},
        {"results": [{"id": "found"}], "has_more": False},
    ]):
        assert notion_helper.search_notion("", None) == [{"id": "found"}]


def test_search_zero_limit_skips_request(notion_helper):
    with patch.object(notion_helper, "_make_request") as request:
        assert notion_helper.search_notion("", return_pages=0) == []
    request.assert_not_called()


@pytest.mark.parametrize("kwargs", [
    {"query": None}, {"modified_in_last_days": -1},
    {"modified_in_last_days": 1.5}, {"modified_in_last_days": True},
    {"return_pages": -1}, {"return_pages": 1.5}, {"return_pages": True},
])
def test_search_rejects_invalid_inputs(notion_helper, kwargs):
    with patch.object(notion_helper, "_make_request") as request:
        with pytest.raises(ValueError):
            notion_helper.search_notion(**{"query": "test", **kwargs})
    request.assert_not_called()


def test_search_propagates_request_error(notion_helper):
    with patch.object(notion_helper, "_make_request", side_effect=RuntimeError("failed")):
        with pytest.raises(RuntimeError, match="failed"):
            notion_helper.search_notion("test")


def test_body_search_finds_match_without_title_match_and_reuses_content(notion_helper):
    page = {"id": "p", "properties": {"Name": {
        "type": "title", "title": [{"plain_text": "Unrelated"}]}}}
    with patch.object(notion_helper, "_make_request", return_value={"results": [page]}) as request, \
         patch.object(notion_helper, "get_page_markdown", return_value={"markdown": "A NEEDLE here"}) as read:
        result = notion_helper.search_notion("needle", None, search_in="body", include_content=True)
    assert request.call_args.args[2]["query"] == ""
    assert result[0]["content"] == "A NEEDLE here"
    assert "content" not in page
    read.assert_called_once_with("p")


def test_both_title_match_skips_body_fetch(notion_helper):
    page = {"id": "p", "properties": {"Name": {
        "type": "title", "title": [{"plain_text": "Straße"}]}}}
    with patch.object(notion_helper, "_make_request", return_value={"results": [page]}), \
         patch.object(notion_helper, "get_page_markdown") as read:
        assert notion_helper.search_notion("STRASSE", None, search_in="both") == [page]
    read.assert_not_called()


@pytest.mark.parametrize("search_in", ["title", "body", "both"])
def test_case_sensitive_search(notion_helper, search_in):
    page = {"id": "p", "properties": {"Name": {
        "type": "title", "title": [{"plain_text": "Needle"}]}}}
    with patch.object(notion_helper, "_make_request", return_value={"results": [page]}), \
         patch.object(notion_helper, "get_page_markdown", return_value={"markdown": "Needle"}):
        assert notion_helper.search_notion("needle", None, search_in=search_in, case_sensitive=True) == []


def test_parent_filter_avoids_unnecessary_content_reads(notion_helper):
    pages = [{"id": "no", "parent": {"page_id": "other"}},
             {"id": "yes", "parent": {"data_source_id": "ab-cd"}}]
    with patch.object(notion_helper, "_make_request", return_value={"results": pages}), \
         patch.object(notion_helper, "get_page_markdown", return_value={"markdown": "match"}) as read:
        assert notion_helper.search_notion("match", None, search_in="body", parent_id="ABCD") == [pages[1]]
    read.assert_called_once_with("yes")


def test_ascending_does_not_stop_at_old_pages(notion_helper):
    pages = [{"id": "old", "last_edited_time": "2020-01-01T00:00:00Z"},
             {"id": "new", "last_edited_time": "2026-09-07T00:00:00Z"}]
    with patch("notionhelper.helper.datetime") as clock, patch.object(
        notion_helper, "_make_request", return_value={"results": pages}
    ):
        clock.now.return_value = datetime(2026, 9, 7, tzinfo=timezone.utc)
        assert notion_helper.search_notion("", sort_direction="ascending") == [pages[1]]


def test_scan_cap_warns_and_limits_reads(notion_helper):
    with patch.object(notion_helper, "_make_request", return_value={
        "results": [{"id": "p"}], "has_more": True, "next_cursor": "next"
    }) as request, patch.object(notion_helper, "get_page_markdown", return_value={"markdown": "no"}) as read:
        with pytest.warns(RuntimeWarning, match="max_pages_to_scan"):
            assert notion_helper.search_notion("needle", None, search_in="body", max_pages_to_scan=1) == []
    assert request.call_args.args[2]["page_size"] == 1
    read.assert_called_once()


def test_incomplete_markdown_warns(notion_helper):
    with patch.object(notion_helper, "_make_request", return_value={"results": [{"id": "p"}]}), \
         patch.object(notion_helper, "get_page_markdown", return_value={"markdown": "yes", "truncated": True}):
        with pytest.warns(RuntimeWarning, match="incomplete"):
            result = notion_helper.search_notion("yes", None, search_in="body", include_content=True)
    assert result[0]["content_truncated"] is True


def test_dataframe_flattens_properties_and_includes_content(notion_helper):
    page = {"id": "p", "url": "https://notion.so/p", "last_edited_time": "2026-09-07T01:00:00+01:00",
            "properties": {"Name": {"type": "title", "title": [{"plain_text": "Meeting"}]},
                           "Count": {"type": "number", "number": 5}}}
    with patch.object(notion_helper, "_make_request", return_value={"results": [page]}), \
         patch.object(notion_helper, "get_page_markdown", return_value={"markdown": "Notes"}):
        result = notion_helper.search_notion("", None, 1, return_dataframe=True, include_content=True)
    assert isinstance(result, pd.DataFrame)
    assert result.iloc[0]["Name"] == "Meeting"
    assert result.iloc[0]["Count"] == 5
    assert result.iloc[0]["notion_page_id"] == "p"
    assert result.iloc[0]["notion_url"] == page["url"]
    assert result.iloc[0]["notion_last_edited_time"] == "2026-09-07T00:00:00Z"
    assert result.iloc[0]["notion_content"] == "Notes"


@pytest.mark.parametrize("limit", [0, 100])
def test_empty_dataframe_has_metadata_columns(notion_helper, limit):
    with patch.object(notion_helper, "_make_request", return_value={"results": []}):
        result = notion_helper.search_notion("", return_pages=limit, return_dataframe=True)
    assert isinstance(result, pd.DataFrame)
    assert result.empty
    assert list(result.columns) == ["notion_page_id", "notion_url", "notion_last_edited_time"]


@pytest.mark.parametrize("kwargs", [
    {"search_in": "invalid"}, {"sort_direction": "invalid"}, {"parent_id": ""},
    {"case_sensitive": 1}, {"include_content": "yes"}, {"return_dataframe": 1},
    {"max_pages_to_scan": 0}, {"max_pages_to_scan": True},
])
def test_new_options_validate_before_requests(notion_helper, kwargs):
    with patch.object(notion_helper, "_make_request") as request:
        with pytest.raises(ValueError):
            notion_helper.search_notion("test", **kwargs)
    request.assert_not_called()
