from typing import Optional, Dict, List, Any, Union, Iterator
import pandas as pd
import os
import requests
import mimetypes
import json
import re
import time
import logging
import warnings
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timedelta, timezone
import numpy as np

from .converter_adapter import ConverterAdapter, InternalConverterAdapter, NotionBlockifyAdapter
from .retry_policy import RetryPolicy
from .errors import (
    NotionAPIError,
    AuthError,
    RateLimitError,
    NotFoundError,
    ValidationError,
    TimeoutError,
)


# NotionHelper can be used in conjunction with the Streamlit APP: (Notion API JSON)[https://notioinapiassistant.streamlit.app]
LOGGER = logging.getLogger(__name__)

DEFAULT_NOTION_API_VERSION = "2025-09-03"
MARKDOWN_NOTION_API_VERSION = "2026-03-11"


class NotionHelper:
    """
    A helper class to interact with the Notion API.

    Methods
    -------
    __init__():
        Initializes the NotionHelper instance and authenticates with the Notion API.

    _make_request(method, url, payload=None, api_version=DEFAULT_NOTION_API_VERSION):
        Internal helper to make authenticated requests to the Notion API.

    get_database(database_id):
        Retrieves the database object, which contains a list of data sources.

    get_data_source(data_source_id):
        Retrieves a specific data source, including its properties (schema).

    notion_search_db(query="", filter_object_type="page"):
        Searches for pages or data sources in Notion.

    search_notion(query, modified_in_last_days=3, return_pages=100):
        Searches page titles, returning recently modified pages newest first.

    notion_get_page(page_id):
        Returns the JSON of the page properties and an array of blocks on a Notion page given its page_id.

    create_database(parent_page_id, database_title, initial_data_source_properties, initial_data_source_title=None):
        Creates a new database in Notion with an initial data source.

    new_page_to_db(data_source_id, page_properties):
        Adds a new page to a Notion data source with the specified properties.

    append_page_body(page_id, body):
        Appends Notion blocks or raw markdown text to the body of a Notion page.

    get_all_page_ids(data_source_id):
        Returns the IDs of all pages in a given Notion data source.

    get_all_pages_as_json(data_source_id, limit=None):
        Returns a list of JSON objects representing all pages in the given data source, with all properties.

    get_all_pages_as_dataframe(data_source_id, limit=None):
        Returns a Pandas DataFrame representing all pages in the given data source, with selected properties.

    upload_file(file_path):
        Uploads a file to Notion and returns the file upload object.

    attach_file_to_page(page_id, file_upload_id):
        Attaches an uploaded file to a specific page.

    embed_image_to_page(page_id, file_upload_id):
        Embeds an uploaded image to a specific page.

    attach_file_to_page_property(page_id, property_name, file_upload_id, file_name):
        Attaches a file to a Files & Media property on a specific page.

    update_data_source(data_source_id, properties=None, title=None, icon=None, in_trash=None, parent=None):
        Updates the attributes of a specified data source.
    """

    def __init__(
        self,
        notion_token: str,
        debug: bool = False,
        max_retries: int = 3,
        retry_base_delay: float = 1.0,
        request_timeout: float = 30.0,
        converter_adapter: Optional[ConverterAdapter] = None,
        retry_policy: Optional[RetryPolicy] = None,
    ):
        """Initializes the NotionHelper instance with the provided token.

        Parameters:
            notion_token (str): Notion API secret.
            debug (bool): Enables verbose debug logging for API calls.
            max_retries (int): Number of retries for 429/5xx and transient request failures.
            retry_base_delay (float): Base delay (seconds) for exponential backoff.
            request_timeout (float): Timeout (seconds) for HTTP requests.
            converter_adapter (ConverterAdapter, optional): Custom markdown/block conversion adapter.
            retry_policy (RetryPolicy, optional): Global retry policy; overrides retry params when provided.
        """
        self.notion_token = notion_token
        self.debug = debug
        if retry_policy is None:
            retry_policy = RetryPolicy(
                max_retries=max_retries,
                base_delay=retry_base_delay,
                timeout=request_timeout,
            )
        self.retry_policy = retry_policy.clamp()
        # Backward-compatible attributes retained for callers that read these values directly.
        self.max_retries = self.retry_policy.max_retries
        self.retry_base_delay = self.retry_policy.base_delay
        self.request_timeout = self.retry_policy.timeout
        self._supported_block_types = {
            "bookmark",
            "breadcrumb",
            "bulleted_list_item",
            "callout",
            "child_database",
            "child_page",
            "code",
            "column",
            "column_list",
            "divider",
            "embed",
            "equation",
            "file",
            "heading_1",
            "heading_2",
            "heading_3",
            "image",
            "link_preview",
            "link_to_page",
            "numbered_list_item",
            "paragraph",
            "pdf",
            "quote",
            "synced_block",
            "table",
            "table_row",
            "table_of_contents",
            "to_do",
            "toggle",
            "video",
        }
        self._converter_adapter = converter_adapter or self._build_default_converter_adapter()

    def set_retry_policy(self, retry_policy: RetryPolicy) -> None:
        """Overrides the active retry policy."""
        self.retry_policy = retry_policy.clamp()
        self.max_retries = self.retry_policy.max_retries
        self.retry_base_delay = self.retry_policy.base_delay
        self.request_timeout = self.retry_policy.timeout

    def _build_default_converter_adapter(self) -> ConverterAdapter:
        """Builds the default conversion adapter stack."""
        fallback = InternalConverterAdapter(
            markdown_to_blocks_fn=self._internal_markdown_to_blocks,
            blocks_to_markdown_fn=self._blocks_to_markdown,
        )
        return NotionBlockifyAdapter(fallback=fallback)

    def set_converter_adapter(self, converter_adapter: ConverterAdapter) -> None:
        """Overrides the active conversion adapter."""
        self._converter_adapter = converter_adapter

    def _utf16_units(self, value: str) -> int:
        """Returns the number of UTF-16 code units in a string."""
        return len(value.encode("utf-16-le")) // 2

    def parse_datetime_utc(self, value: Any, utc: bool = True) -> Optional[pd.Timestamp]:
        """Parses a datetime-like value to a pandas Timestamp with UTC-safe defaults."""
        if value is None:
            return None
        try:
            parsed = pd.to_datetime(value, utc=utc, errors="coerce")
        except Exception:
            return None
        if pd.isna(parsed):
            return None
        if isinstance(parsed, pd.DatetimeIndex):
            return parsed[0] if len(parsed) else None
        return parsed

    def normalize_datetime_iso(self, value: Any, utc: bool = True) -> str:
        """Normalizes datetime-like values to ISO 8601 strings.

        Date-only values stay as YYYY-MM-DD. Datetime values are normalized to UTC
        and serialized with a trailing Z when utc=True.
        """
        if value is None:
            return ""
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return ""
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", stripped):
                return stripped
        parsed = self.parse_datetime_utc(value, utc=utc)
        if parsed is None:
            return ""
        iso_value = parsed.isoformat()
        if utc:
            iso_value = iso_value.replace("+00:00", "Z")
        return iso_value

    def normalize_notion_date(self, date_value: Optional[Dict[str, Any]], utc: bool = True) -> Dict[str, Any]:
        """Normalizes a Notion date object (`start`, `end`, `time_zone`) to ISO 8601."""
        if not isinstance(date_value, dict):
            return {}
        normalized_start = self.normalize_datetime_iso(date_value.get("start"), utc=utc)
        normalized_end = self.normalize_datetime_iso(date_value.get("end"), utc=utc)
        normalized: Dict[str, Any] = {
            "start": normalized_start or None,
            "end": normalized_end or None,
            "time_zone": date_value.get("time_zone"),
        }
        has_datetime = bool(
            (normalized_start and "T" in normalized_start) or
            (normalized_end and "T" in normalized_end)
        )
        if utc and has_datetime:
            normalized["time_zone"] = "UTC"
        return normalized

    def _normalize_notion_id(self, value: str, with_hyphens: bool = True) -> Optional[str]:
        """Normalizes a Notion UUID/hex ID to either 32-char or hyphenated UUID format."""
        if not isinstance(value, str):
            return None
        compact = value.strip().replace("-", "")
        if not re.fullmatch(r"[0-9a-fA-F]{32}", compact):
            return None
        compact = compact.lower()
        if not with_hyphens:
            return compact
        return (
            f"{compact[0:8]}-{compact[8:12]}-{compact[12:16]}-"
            f"{compact[16:20]}-{compact[20:32]}"
        )

    def extract_page_id_from_url(self, page_url_or_id: str, with_hyphens: bool = True) -> str:
        """Extracts a Notion page ID from a page URL or raw page ID string.

        Parameters:
            page_url_or_id (str): Notion page URL or raw page ID.
            with_hyphens (bool): Return UUID with hyphens if True, else compact 32-char form.

        Returns:
            str: Normalized Notion page ID.
        """
        direct = self._normalize_notion_id(page_url_or_id, with_hyphens=with_hyphens)
        if direct:
            return direct

        if not isinstance(page_url_or_id, str):
            raise TypeError("page_url_or_id must be a string")

        parsed = urlparse(page_url_or_id.strip())
        candidates: List[str] = []

        # Path is most reliable for shared page URLs
        candidates.extend(
            re.findall(
                r"([0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
                parsed.path,
            )
        )

        # Query params fallback
        query_values = parse_qs(parsed.query)
        for key in ("p", "page_id", "id"):
            for value in query_values.get(key, []):
                candidates.append(value)

        for candidate in candidates:
            normalized = self._normalize_notion_id(candidate, with_hyphens=with_hyphens)
            if normalized:
                return normalized

        raise ValueError("Could not extract a valid Notion page ID from the input")

    def _chunk_text(self, value: str, max_utf16_units: int = 2000) -> List[str]:
        """Splits text into chunks that each fit Notion's UTF-16 length limit."""
        if not value:
            return [""]

        chunks = []
        current_chars: List[str] = []
        current_units = 0

        for char in value:
            char_units = self._utf16_units(char)
            if current_chars and current_units + char_units > max_utf16_units:
                chunks.append("".join(current_chars))
                current_chars = [char]
                current_units = char_units
            else:
                current_chars.append(char)
                current_units += char_units

        if current_chars:
            chunks.append("".join(current_chars))

        return chunks

    def _normalize_rich_text(self, items: Any) -> List[Dict[str, Any]]:
        """Normalizes rich text entries into a Notion-safe text-only representation."""
        if not isinstance(items, list):
            return []

        normalized: List[Dict[str, Any]] = []
        default_annotations = {
            "bold": False,
            "italic": False,
            "strikethrough": False,
            "underline": False,
            "code": False,
            "color": "default",
        }

        for item in items:
            content = ""
            link_url = None
            annotations = default_annotations.copy()

            if isinstance(item, str):
                content = item
            elif isinstance(item, dict):
                item_annotations = item.get("annotations", {})
                if isinstance(item_annotations, dict):
                    annotations.update(
                        {
                            "bold": bool(item_annotations.get("bold", False)),
                            "italic": bool(item_annotations.get("italic", False)),
                            "strikethrough": bool(item_annotations.get("strikethrough", False)),
                            "underline": bool(item_annotations.get("underline", False)),
                            "code": bool(item_annotations.get("code", False)),
                            "color": item_annotations.get("color", "default") or "default",
                        }
                    )

                text_obj = item.get("text") if isinstance(item.get("text"), dict) else {}
                if item.get("type") == "text" and isinstance(text_obj, dict):
                    text_obj = item["text"]
                    content = text_obj.get("content", "") or item.get("plain_text", "")
                    link_obj = text_obj.get("link")
                    if isinstance(link_obj, dict):
                        link_url = link_obj.get("url")
                else:
                    content = text_obj.get("content", "") or item.get("plain_text", "")

                if item.get("href"):
                    link_url = item.get("href")
            else:
                continue

            if not isinstance(content, str):
                content = str(content)

            for chunk in self._chunk_text(content, 2000):
                text_entry: Dict[str, Any] = {"content": chunk}
                if link_url:
                    text_entry["link"] = {"url": link_url}
                normalized.append(
                    {
                        "type": "text",
                        "text": text_entry,
                        "annotations": annotations.copy(),
                    }
                )

        return normalized

    def _sanitize_notion_block(self, block: Any) -> Optional[Dict[str, Any]]:
        """Sanitizes a single Notion block for the children append API."""
        if not isinstance(block, dict):
            return None

        raw_type = block.get("type")
        if not isinstance(raw_type, str):
            return None

        block_type = raw_type
        if raw_type.startswith("heading_"):
            match = re.match(r"heading_(\d+)$", raw_type)
            if match and int(match.group(1)) > 3:
                block_type = "heading_3"

        if block_type not in self._supported_block_types:
            return None

        block_payload = block.get(raw_type, {})
        if not isinstance(block_payload, dict):
            block_payload = {}

        sanitized_payload: Dict[str, Any] = {}
        for key, value in block_payload.items():
            if key in {"rich_text", "caption"}:
                sanitized_payload[key] = self._normalize_rich_text(value)
            elif key == "children":
                if isinstance(value, list):
                    sanitized_payload[key] = self._sanitize_blocks(value)
            elif key == "cells" and isinstance(value, list):
                normalized_cells: List[List[Dict[str, Any]]] = []
                for cell in value:
                    if isinstance(cell, list):
                        normalized_cells.append(self._normalize_rich_text(cell))
                    elif isinstance(cell, str):
                        normalized_cells.append(self._plain_text_rich_text(cell))
                    else:
                        normalized_cells.append([])
                sanitized_payload[key] = normalized_cells
            else:
                sanitized_payload[key] = value

        if block_type == "code":
            if not isinstance(sanitized_payload.get("language"), str) or not sanitized_payload.get("language"):
                sanitized_payload["language"] = "plain text"

        return {
            "object": "block",
            "type": block_type,
            block_type: sanitized_payload,
        }

    def _sanitize_blocks(self, blocks: Any) -> List[Dict[str, Any]]:
        """Sanitizes a list of blocks, dropping unsupported or malformed blocks."""
        if not isinstance(blocks, list):
            return []
        sanitized_blocks = []
        for block in blocks:
            sanitized = self._sanitize_notion_block(block)
            if sanitized:
                sanitized_blocks.append(sanitized)
        return sanitized_blocks

    def _plain_text_rich_text(self, value: str) -> List[Dict[str, Any]]:
        """Builds a plain text rich_text array, using the shared normalizer/chunker."""
        return self._normalize_rich_text([{"type": "text", "text": {"content": value}}])

    def _parse_inline_markdown_segments(
        self,
        value: str,
        inherited_annotations: Optional[Dict[str, Any]] = None,
        inherited_href: Optional[str] = None,
        depth: int = 0,
    ) -> List[Dict[str, Any]]:
        """Parses basic inline markdown syntax into text segments with annotations."""
        if not value:
            return []
        if depth > 8:
            return [
                {
                    "text": value,
                    "annotations": inherited_annotations or {},
                    "href": inherited_href,
                }
            ]

        annotations = {
            "bold": False,
            "italic": False,
            "strikethrough": False,
            "underline": False,
            "code": False,
            "color": "default",
        }
        if isinstance(inherited_annotations, dict):
            annotations.update(inherited_annotations)

        token_patterns = [
            ("link", re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")),
            ("code", re.compile(r"`([^`\n]+)`")),
            ("bold", re.compile(r"\*\*(.+?)\*\*")),
            ("strike", re.compile(r"~~(.+?)~~")),
            ("italic", re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")),
        ]

        earliest_match = None
        earliest_kind = None
        for kind, pattern in token_patterns:
            match = pattern.search(value)
            if not match:
                continue
            if earliest_match is None or match.start() < earliest_match.start():
                earliest_match = match
                earliest_kind = kind

        if earliest_match is None or earliest_kind is None:
            return [{"text": value, "annotations": annotations, "href": inherited_href}]

        segments: List[Dict[str, Any]] = []
        prefix = value[:earliest_match.start()]
        if prefix:
            segments.append({"text": prefix, "annotations": annotations.copy(), "href": inherited_href})

        token_inner = earliest_match.group(1)
        token_href = inherited_href
        nested_annotations = annotations.copy()

        if earliest_kind == "link":
            token_href = earliest_match.group(2)
        elif earliest_kind == "code":
            nested_annotations["code"] = True
            segments.append({"text": token_inner, "annotations": nested_annotations, "href": token_href})
            suffix = value[earliest_match.end():]
            if suffix:
                segments.extend(
                    self._parse_inline_markdown_segments(
                        suffix,
                        inherited_annotations=annotations,
                        inherited_href=inherited_href,
                        depth=depth + 1,
                    )
                )
            return segments
        elif earliest_kind == "bold":
            nested_annotations["bold"] = True
        elif earliest_kind == "strike":
            nested_annotations["strikethrough"] = True
        elif earliest_kind == "italic":
            nested_annotations["italic"] = True

        segments.extend(
            self._parse_inline_markdown_segments(
                token_inner,
                inherited_annotations=nested_annotations,
                inherited_href=token_href,
                depth=depth + 1,
            )
        )

        suffix = value[earliest_match.end():]
        if suffix:
            segments.extend(
                self._parse_inline_markdown_segments(
                    suffix,
                    inherited_annotations=annotations,
                    inherited_href=inherited_href,
                    depth=depth + 1,
                )
            )
        return segments

    def _markdown_inline_to_rich_text(self, value: str) -> List[Dict[str, Any]]:
        """Converts inline markdown (bold/italic/strike/code/links) to Notion rich_text."""
        segments = self._parse_inline_markdown_segments(value)
        rich_text_items: List[Dict[str, Any]] = []
        for segment in segments:
            text = segment.get("text", "")
            if not text:
                continue
            text_payload: Dict[str, Any] = {"content": text}
            href = segment.get("href")
            if isinstance(href, str) and href:
                text_payload["link"] = {"url": href}
            rich_text_items.append(
                {
                    "type": "text",
                    "text": text_payload,
                    "annotations": segment.get("annotations", {}),
                }
            )
        return self._normalize_rich_text(rich_text_items)

    def _parse_markdown_table(self, lines: List[str], start_idx: int) -> Optional[tuple[Dict[str, Any], int]]:
        """Parses a simple markdown table starting at start_idx."""
        first = lines[start_idx].strip()
        if "|" not in first:
            return None

        table_lines: List[str] = []
        idx = start_idx
        while idx < len(lines):
            candidate = lines[idx].strip()
            if not candidate or "|" not in candidate:
                break
            table_lines.append(candidate)
            idx += 1

        if len(table_lines) < 2:
            return None

        sep_line = table_lines[1].strip()
        sep_cells = [cell.strip() for cell in sep_line.strip("|").split("|")]
        if not sep_cells or not all(re.match(r"^:?-{3,}:?$", cell) for cell in sep_cells):
            return None

        header_cells = [cell.strip() for cell in table_lines[0].strip("|").split("|")]
        col_count = len(header_cells)
        if col_count == 0:
            return None

        def to_cells(raw_cells: List[str]) -> List[List[Dict[str, Any]]]:
            normalized = raw_cells[:col_count] + ([""] * max(0, col_count - len(raw_cells)))
            return [self._markdown_inline_to_rich_text(cell.strip()) for cell in normalized]

        children = [
            {
                "object": "block",
                "type": "table_row",
                "table_row": {"cells": to_cells(header_cells)},
            }
        ]

        for raw_line in table_lines[2:]:
            row_cells = [cell.strip() for cell in raw_line.strip("|").split("|")]
            children.append(
                {
                    "object": "block",
                    "type": "table_row",
                    "table_row": {"cells": to_cells(row_cells)},
                }
            )

        return (
            {
                "object": "block",
                "type": "table",
                "table": {
                    "table_width": col_count,
                    "has_column_header": True,
                    "has_row_header": False,
                    "children": children,
                },
            },
            idx,
        )

    def _markdown_to_blocks(self, markdown: str) -> List[Dict[str, Any]]:
        """Converts markdown to Notion blocks through the configured adapter."""
        return self._converter_adapter.markdown_to_blocks(markdown)

    def _internal_markdown_to_blocks(self, markdown: str) -> List[Dict[str, Any]]:
        """Internal markdown parser for critical block types."""
        lines = markdown.splitlines()
        blocks: List[Dict[str, Any]] = []
        paragraph_lines: List[str] = []

        def flush_paragraph() -> None:
            if not paragraph_lines:
                return
            text = " ".join(part.strip() for part in paragraph_lines if part.strip()).strip()
            paragraph_lines.clear()
            if not text:
                return
            blocks.append(
                {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {"rich_text": self._markdown_inline_to_rich_text(text)},
                }
            )

        in_code_fence = False
        code_language = "plain text"
        code_lines: List[str] = []

        line_idx = 0
        while line_idx < len(lines):
            line = lines[line_idx]
            stripped = line.strip()

            if in_code_fence:
                if stripped.startswith("```"):
                    blocks.append(
                        {
                            "object": "block",
                            "type": "code",
                            "code": {
                                "language": code_language,
                                "rich_text": self._plain_text_rich_text("\n".join(code_lines)),
                            },
                        }
                    )
                    in_code_fence = False
                    code_language = "plain text"
                    code_lines = []
                else:
                    code_lines.append(line.rstrip("\n"))
                line_idx += 1
                continue

            fence_match = re.match(r"^```([a-zA-Z0-9_+\- ]*)\s*$", stripped)
            if fence_match:
                flush_paragraph()
                in_code_fence = True
                parsed_language = fence_match.group(1).strip()
                code_language = parsed_language if parsed_language else "plain text"
                code_lines = []
                line_idx += 1
                continue

            if not stripped:
                flush_paragraph()
                line_idx += 1
                continue

            heading_match = re.match(r"^(#{1,6})\s+(.*)$", stripped)
            if heading_match:
                flush_paragraph()
                level = min(len(heading_match.group(1)), 3)
                text = heading_match.group(2).strip()
                blocks.append(
                    {
                        "object": "block",
                        "type": f"heading_{level}",
                        f"heading_{level}": {"rich_text": self._markdown_inline_to_rich_text(text)},
                    }
                )
                line_idx += 1
                continue

            if re.match(r"^([-*_])(?:\s*\1){2,}\s*$", stripped):
                flush_paragraph()
                blocks.append({"object": "block", "type": "divider", "divider": {}})
                line_idx += 1
                continue

            quote_match = re.match(r"^>\s?(.*)$", stripped)
            if quote_match:
                flush_paragraph()
                blocks.append(
                    {
                        "object": "block",
                        "type": "quote",
                        "quote": {"rich_text": self._markdown_inline_to_rich_text(quote_match.group(1).strip())},
                    }
                )
                line_idx += 1
                continue

            unordered_match = re.match(r"^[-*+]\s+(.*)$", stripped)
            if unordered_match:
                flush_paragraph()
                blocks.append(
                    {
                        "object": "block",
                        "type": "bulleted_list_item",
                        "bulleted_list_item": {
                            "rich_text": self._markdown_inline_to_rich_text(unordered_match.group(1).strip())
                        },
                    }
                )
                line_idx += 1
                continue

            ordered_match = re.match(r"^\d+\.\s+(.*)$", stripped)
            if ordered_match:
                flush_paragraph()
                blocks.append(
                    {
                        "object": "block",
                        "type": "numbered_list_item",
                        "numbered_list_item": {
                            "rich_text": self._markdown_inline_to_rich_text(ordered_match.group(1).strip())
                        },
                    }
                )
                line_idx += 1
                continue

            table_parse = self._parse_markdown_table(lines, line_idx)
            if table_parse:
                flush_paragraph()
                table_block, next_idx = table_parse
                blocks.append(table_block)
                line_idx = next_idx
                continue

            paragraph_lines.append(line)
            line_idx += 1

        if in_code_fence:
            blocks.append(
                {
                    "object": "block",
                    "type": "code",
                    "code": {
                        "language": code_language,
                        "rich_text": self._plain_text_rich_text("\n".join(code_lines)),
                    },
                }
            )

        flush_paragraph()
        return blocks

    def _make_request(
        self,
        method: str,
        url: str,
        payload: Optional[Dict[str, Any]] = None,
        api_version: str = DEFAULT_NOTION_API_VERSION,
        params: Optional[Dict[str, Any]] = None,
        retry_policy: Optional[RetryPolicy] = None,
        request_timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Internal helper to make authenticated requests to the Notion API.
        Handles headers, JSON serialization, retries/backoff, and structured error reporting.
        """
        effective_policy = self._build_retry_policy(retry_policy, request_timeout)
        headers = {
            "Authorization": f"Bearer {self.notion_token}",
            "Content-Type": "application/json",
            "Notion-Version": api_version,
        }
        request_method = method.upper()
        if request_method not in {"GET", "POST", "PATCH"}:
            raise ValueError(f"Unsupported HTTP method: {method}")
        request_path = urlparse(url).path

        if self.debug:
            LOGGER.debug(
                "Notion request method=%s url=%s params=%s payload_keys=%s",
                request_method,
                url,
                params,
                sorted(payload.keys()) if isinstance(payload, dict) else None,
            )

        for attempt in range(effective_policy.max_retries + 1):
            response = None
            try:
                if request_method == "GET":
                    response = requests.get(
                        url,
                        headers=headers,
                        params=params,
                        timeout=effective_policy.timeout,
                    )
                elif request_method == "POST":
                    response = requests.post(
                        url,
                        headers=headers,
                        data=json.dumps(payload),
                        timeout=effective_policy.timeout,
                    )
                else:
                    response = requests.patch(
                        url,
                        headers=headers,
                        data=json.dumps(payload),
                        timeout=effective_policy.timeout,
                    )

                if response.status_code in effective_policy.retry_statuses and attempt < effective_policy.max_retries:
                    retry_after = response.headers.get("Retry-After") if response.headers else None
                    retry_after_value: Optional[float] = None
                    if retry_after:
                        try:
                            retry_after_value = float(retry_after)
                        except ValueError:
                            retry_after_value = None
                    delay = effective_policy.compute_delay(attempt, retry_after=retry_after_value)
                    LOGGER.warning(
                        "Transient Notion error status=%s on %s %s. Retrying in %.2fs (attempt %s/%s).",
                        response.status_code,
                        request_method,
                        url,
                        delay,
                        attempt + 1,
                        effective_policy.max_retries,
                    )
                    time.sleep(delay)
                    continue

                if 200 <= response.status_code < 300:
                    try:
                        return response.json()
                    except ValueError:
                        return {}

                error = self._classify_api_error(response, request_path)
                if attempt < effective_policy.max_retries and response.status_code in effective_policy.retry_statuses:
                    delay = effective_policy.compute_delay(attempt)
                    LOGGER.warning(
                        "Request failed on %s %s with %s. Retrying in %.2fs (attempt %s/%s).",
                        request_method,
                        url,
                        error,
                        delay,
                        attempt + 1,
                        effective_policy.max_retries,
                    )
                    time.sleep(delay)
                    continue
                self._log_bad_child_block(payload, response)
                raise error

            except requests.exceptions.Timeout as req_err:
                is_last_attempt = attempt >= effective_policy.max_retries
                if not is_last_attempt and effective_policy.retry_on_timeout:
                    delay = effective_policy.compute_delay(attempt)
                    LOGGER.warning(
                        "Timeout on %s %s: %s. Retrying in %.2fs (attempt %s/%s).",
                        request_method,
                        url,
                        req_err,
                        delay,
                        attempt + 1,
                        effective_policy.max_retries,
                    )
                    time.sleep(delay)
                    continue
                raise TimeoutError(
                    "Notion API request timed out",
                    status_code=None,
                    request_path=request_path,
                    notion_code=None,
                ) from req_err
            except requests.exceptions.RequestException as req_err:
                is_last_attempt = attempt >= effective_policy.max_retries
                if not is_last_attempt and effective_policy.retry_on_connection_error:
                    delay = effective_policy.compute_delay(attempt)
                    LOGGER.warning(
                        "Request error on %s %s: %s. Retrying in %.2fs (attempt %s/%s).",
                        request_method,
                        url,
                        req_err,
                        delay,
                        attempt + 1,
                        effective_policy.max_retries,
                    )
                    time.sleep(delay)
                    continue
                raise NotionAPIError(
                    "Notion API request failed",
                    status_code=response.status_code if response is not None else None,
                    request_path=request_path,
                    notion_code=None,
                ) from req_err

        raise RuntimeError("Request retry loop exited unexpectedly")

    def _build_retry_policy(
        self,
        retry_policy: Optional[RetryPolicy] = None,
        request_timeout: Optional[float] = None,
    ) -> RetryPolicy:
        """Builds the effective retry policy for a request."""
        if retry_policy is not None:
            policy = RetryPolicy(
                max_retries=retry_policy.max_retries,
                base_delay=retry_policy.base_delay,
                max_delay=retry_policy.max_delay,
                jitter_ratio=retry_policy.jitter_ratio,
                timeout=retry_policy.timeout,
                retry_statuses=set(retry_policy.retry_statuses),
                retry_on_timeout=retry_policy.retry_on_timeout,
                retry_on_connection_error=retry_policy.retry_on_connection_error,
            )
        else:
            policy = RetryPolicy(
                max_retries=self.retry_policy.max_retries,
                base_delay=self.retry_policy.base_delay,
                max_delay=self.retry_policy.max_delay,
                jitter_ratio=self.retry_policy.jitter_ratio,
                timeout=self.retry_policy.timeout,
                retry_statuses=set(self.retry_policy.retry_statuses),
                retry_on_timeout=self.retry_policy.retry_on_timeout,
                retry_on_connection_error=self.retry_policy.retry_on_connection_error,
            )
        if request_timeout is not None:
            policy.timeout = request_timeout
        return policy.clamp()

    def _parse_error_payload(self, response: requests.Response) -> Dict[str, Any]:
        """Extracts error metadata from a Notion API response."""
        try:
            payload = response.json()
            if isinstance(payload, dict):
                return payload
        except ValueError:
            pass
        return {}

    def _classify_api_error(self, response: requests.Response, request_path: str) -> NotionAPIError:
        """Maps HTTP/status payload errors to structured exceptions."""
        error_payload = self._parse_error_payload(response)
        notion_code = error_payload.get("code")
        message = (
            error_payload.get("message")
            if isinstance(error_payload.get("message"), str)
            else f"Notion API error status={response.status_code}"
        )
        status_code = response.status_code

        if status_code in {401, 403}:
            return AuthError(message, status_code=status_code, request_path=request_path, notion_code=notion_code)
        if status_code == 429 or notion_code == "rate_limited":
            return RateLimitError(message, status_code=status_code, request_path=request_path, notion_code=notion_code)
        if status_code == 404 or notion_code == "object_not_found":
            return NotFoundError(message, status_code=status_code, request_path=request_path, notion_code=notion_code)
        if status_code in {400, 422} or notion_code == "validation_error":
            return ValidationError(message, status_code=status_code, request_path=request_path, notion_code=notion_code)
        return NotionAPIError(message, status_code=status_code, request_path=request_path, notion_code=notion_code)

    def _log_bad_child_block(self, payload: Optional[Dict[str, Any]], response: Optional[requests.Response]) -> None:
        """Logs likely failing child block for append payload diagnostics."""
        if response is None or not payload or not isinstance(payload.get("children"), list):
            return
        message = ""
        try:
            err_json = response.json()
            message = err_json.get("message", "") if isinstance(err_json, dict) else ""
        except ValueError:
            message = response.text

        block_index_match = re.search(r"children\[(\d+)\]", message or "")
        if not block_index_match:
            return
        bad_index = int(block_index_match.group(1))
        if 0 <= bad_index < len(payload["children"]):
            LOGGER.error(
                "Likely failing child block at index %s: %s",
                bad_index,
                json.dumps(payload["children"][bad_index], indent=2),
            )

    def get_database(self, database_id: str) -> Dict[str, Any]:
        """Retrieves the schema of a Notion database given its database_id.
        With API version 2025-09-03, this now returns the database object
        which contains a list of data sources. To get the actual schema (properties),
        you need to retrieve a specific data source.

        Parameters
        ----------
        database_id : str
            The unique identifier of the Notion database.

        Returns
        -------
        dict
            A dictionary representing the database object, including its data sources.
        """
        url = f"https://api.notion.com/v1/databases/{database_id}"
        return self._make_request("GET", url)

    def get_data_source(self, data_source_id: str) -> Dict[str, Any]:
        """Retrieves a specific data source given its data_source_id.
        This is used to get the schema (properties) of a data source.

        Parameters
        ----------
        data_source_id : str
            The unique identifier of the Notion data source.

        Returns
        -------
        dict
            A dictionary representing the data source object, including its properties.
        """
        url = f"https://api.notion.com/v1/data_sources/{data_source_id}"
        return self._make_request("GET", url)

    def notion_search_db(self, query: str = "", filter_object_type: str = "page") -> List[Dict[str, Any]]:
        """Searches for pages or data sources in Notion.

        Parameters
        ----------
        query : str
            The search query.
        filter_object_type : str
            The type of object to filter by. Can be "page" or "data_source".

        Returns
        -------
        List[Dict[str, Any]]
            A list of dictionaries representing the search results.
        """
        if filter_object_type not in ["page", "data_source"]:
            raise ValueError("filter_object_type must be 'page' or 'data_source'")

        url = "https://api.notion.com/v1/search"
        payload = {
            "query": query,
            "filter": {
                "value": filter_object_type,
                "property": "object"
            }
        }
        response = self._make_request("POST", url, payload)
        return response.get("results", [])

    def search_notion(
        self,
        query: str,
        modified_in_last_days: Optional[int] = 3,
        return_pages: int = 100,
        *,
        search_in: str = "title",
        case_sensitive: bool = False,
        parent_id: Optional[str] = None,
        sort_direction: str = "descending",
        include_content: bool = False,
        return_dataframe: bool = False,
        max_pages_to_scan: Optional[int] = None,
    ) -> Union[List[Dict[str, Any]], pd.DataFrame]:
        """Search accessible pages by title and optionally by exported Markdown.

        Parameters
        ----------
        query : str
            Search text; an empty string matches all candidate pages.
        modified_in_last_days : int or None, optional
            Include edits at or after now minus this many 24-hour days (UTC).
            Defaults to 3. Use None to disable the date filter.
        return_pages : int, optional
            Maximum total number of matching pages, default 100. Larger limits
            are fetched across multiple requests. Zero returns an empty list.
        search_in : {"title", "body", "both"}, optional
            Default "title" uses Notion's title search. "body" and "both" scan
            pages returned by an unfiltered title search, matching a literal
            substring in exported Markdown (or title for "both"). Body scans
            need additional API calls and do not search attachments or OCR.
        case_sensitive : bool, optional
            Default False. Body/both matching uses Unicode case folding.
            True also applies a literal case-sensitive filter to title results.
        parent_id : str or None, optional
            Restrict to a direct parent page, data source, or database ID.
            Accepts IDs with or without hyphens; does not traverse descendants.
        sort_direction : {"ascending", "descending"}, optional
            Order by last edit time, newest first by default.
        include_content : bool, optional
            Add a "content" Markdown string and "content_truncated" boolean
            to each returned page. Default False preserves raw page objects.
        return_dataframe : bool, optional
            Return a pandas DataFrame with flattened page properties and metadata
            columns notion_page_id, notion_url, notion_last_edited_time. Content
            columns are notion_content and notion_content_truncated when enabled.
            These metadata names are reserved and override same-named properties.
        max_pages_to_scan : int or None, optional
            Maximum candidate pages examined, before local filters. None scans
            until enough matches or exhaustion. A reached cap emits a warning
            if further candidates remain and the result limit is not satisfied.

        Returns
        -------
        List[Dict[str, Any]] or pandas.DataFrame
            Notion page dictionaries. Date filtering is performed locally;
            pages with missing or invalid edit times are excluded when enabled.
            Markdown truncation/unknown blocks emit warnings; API errors propagate.
            Results are limited to pages discoverable through Notion search.
        """
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        if modified_in_last_days is not None and (
            isinstance(modified_in_last_days, bool)
            or not isinstance(modified_in_last_days, int)
            or modified_in_last_days < 0
        ):
            raise ValueError("modified_in_last_days must be a non-negative integer or None")
        if isinstance(return_pages, bool) or not isinstance(return_pages, int) or return_pages < 0:
            raise ValueError("return_pages must be a non-negative integer")
        if search_in not in ("title", "body", "both"):
            raise ValueError("search_in must be 'title', 'body', or 'both'")
        if sort_direction not in ("ascending", "descending"):
            raise ValueError("sort_direction must be 'ascending' or 'descending'")
        if not isinstance(case_sensitive, bool) or not isinstance(include_content, bool):
            raise ValueError("case_sensitive and include_content must be booleans")
        if parent_id is not None and (not isinstance(parent_id, str) or not parent_id.strip()):
            raise ValueError("parent_id must be a non-empty ID string or None")
        if max_pages_to_scan is not None and (
            isinstance(max_pages_to_scan, bool)
            or not isinstance(max_pages_to_scan, int)
            or max_pages_to_scan < 1
        ):
            raise ValueError("max_pages_to_scan must be a positive integer or None")
        if not isinstance(return_dataframe, bool):
            raise ValueError("return_dataframe must be a boolean")

        def finish(pages: List[Dict[str, Any]]) -> Union[List[Dict[str, Any]], pd.DataFrame]:
            if not return_dataframe:
                return pages
            columns = ["notion_page_id", "notion_url", "notion_last_edited_time"]
            if include_content:
                columns += ["notion_content", "notion_content_truncated"]
            records = []
            for page in pages:
                row = self._page_properties_to_record(page)
                row.update(notion_page_id=page.get("id", ""),
                           notion_url=page.get("url", ""),
                           notion_last_edited_time=self.normalize_datetime_iso(
                               page.get("last_edited_time")))
                if include_content:
                    row.update(notion_content=page.get("content", ""),
                               notion_content_truncated=page.get("content_truncated", False))
                records.append(row)
            return pd.DataFrame(records) if records else pd.DataFrame(columns=columns)

        if return_pages == 0:
            return finish([])

        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=modified_in_last_days)
            if modified_in_last_days is not None else None
        )
        pages: List[Dict[str, Any]] = []
        scanned = 0
        needle = query if case_sensitive else query.casefold()
        normalized_parent = parent_id.replace("-", "").lower() if parent_id else None

        def matches(text: str) -> bool:
            return needle in (text if case_sensitive else text.casefold())

        def read_content(page: Dict[str, Any]) -> Dict[str, Any]:
            content = self.get_page_markdown(page["id"])
            if content.get("truncated") or content.get("unknown_block_ids"):
                warnings.warn(
                    f"Markdown for page {page['id']} is incomplete; search may miss matches.",
                    RuntimeWarning, stacklevel=3,
                )
            return content

        cursor = None
        while len(pages) < return_pages:
            page_size = min(100, return_pages - len(pages))
            if max_pages_to_scan is not None:
                page_size = min(page_size, max_pages_to_scan - scanned)
            payload = {
                "query": query if search_in == "title" else "",
                "filter": {"value": "page", "property": "object"},
                "sort": {"direction": sort_direction, "timestamp": "last_edited_time"},
                "page_size": page_size,
            }
            if cursor:
                payload["start_cursor"] = cursor
            response = self._make_request("POST", "https://api.notion.com/v1/search", payload)
            for page in response.get("results", []):
                if max_pages_to_scan is not None and scanned >= max_pages_to_scan:
                    warnings.warn("max_pages_to_scan reached; search results may be incomplete.",
                                  RuntimeWarning, stacklevel=2)
                    return finish(pages)
                scanned += 1
                if cutoff is not None:
                    edited = self.parse_datetime_utc(page.get("last_edited_time"))
                    if edited is None:
                        continue
                    if edited < cutoff:
                        if sort_direction == "descending":
                            return finish(pages)
                        continue
                if normalized_parent is not None:
                    parent = page.get("parent", {})
                    parent_ids = [parent.get(key, "") for key in
                                  ("page_id", "data_source_id", "database_id")]
                    if not any(value.replace("-", "").lower() == normalized_parent
                               for value in parent_ids if isinstance(value, str)):
                        continue
                title = "".join(
                    self._extract_rich_text(prop.get("title", []))
                    for prop in page.get("properties", {}).values()
                    if prop.get("type") == "title" or "title" in prop
                )
                content = None
                if query:
                    if search_in == "title":
                        if case_sensitive and not matches(title):
                            continue
                    elif search_in == "body" or not matches(title):
                        content = read_content(page)
                        if not matches(content.get("markdown", "")):
                            continue
                if include_content:
                    if content is None:
                        content = read_content(page)
                    page = dict(page, content=content.get("markdown", ""),
                                content_truncated=bool(content.get("truncated")
                                                       or content.get("unknown_block_ids")))
                pages.append(page)
                if len(pages) == return_pages:
                    return finish(pages)
            cursor = response.get("next_cursor")
            if not response.get("has_more") or not cursor:
                break
            if max_pages_to_scan is not None and scanned >= max_pages_to_scan:
                warnings.warn("max_pages_to_scan reached; search results may be incomplete.",
                              RuntimeWarning, stacklevel=2)
                break
        return finish(pages)

    def _blocks_to_markdown(self, blocks: List[Dict[str, Any]]) -> str:
        """Converts Notion blocks to markdown format.

        Parameters:
            blocks (list): List of block objects from Notion API

        Returns:
            str: Markdown formatted string
        """
        markdown_lines = []

        for block in blocks:
            block_type = block.get("type", "")
            block_data = block.get(block_type, {})

            if block_type == "paragraph":
                text = self._extract_rich_text(block_data.get("rich_text", []))
                if text:
                    markdown_lines.append(text)
                markdown_lines.append("")

            elif block_type == "heading_1":
                text = self._extract_rich_text(block_data.get("rich_text", []))
                markdown_lines.append(f"# {text}")
                markdown_lines.append("")

            elif block_type == "heading_2":
                text = self._extract_rich_text(block_data.get("rich_text", []))
                markdown_lines.append(f"## {text}")
                markdown_lines.append("")

            elif block_type == "heading_3":
                text = self._extract_rich_text(block_data.get("rich_text", []))
                markdown_lines.append(f"### {text}")
                markdown_lines.append("")

            elif block_type == "bulleted_list_item":
                text = self._extract_rich_text(block_data.get("rich_text", []))
                markdown_lines.append(f"- {text}")

            elif block_type == "numbered_list_item":
                text = self._extract_rich_text(block_data.get("rich_text", []))
                markdown_lines.append(f"1. {text}")

            elif block_type == "code":
                code_text = self._extract_rich_text(block_data.get("rich_text", []))
                language = block_data.get("language", "")
                markdown_lines.append(f"```{language}")
                markdown_lines.append(code_text)
                markdown_lines.append("```")
                markdown_lines.append("")

            elif block_type == "image":
                image_data = block_data.get("external", {}) or block_data.get("file", {})
                image_url = image_data.get("url", "")
                if image_url:
                    markdown_lines.append(f"![Image]({image_url})")
                    markdown_lines.append("")

            elif block_type == "divider":
                markdown_lines.append("---")
                markdown_lines.append("")

            elif block_type == "quote":
                text = self._extract_rich_text(block_data.get("rich_text", []))
                markdown_lines.append(f"> {text}")
                markdown_lines.append("")

            elif block_type in {"bookmark", "embed", "link_preview"}:
                block_url = block_data.get("url", "")
                if block_url:
                    markdown_lines.append(f"[{block_url}]({block_url})")
                    markdown_lines.append("")

            elif block_type in {"file", "pdf", "video"}:
                media_data = block_data.get("external", {}) or block_data.get("file", {})
                media_url = media_data.get("url", "")
                if media_url:
                    markdown_lines.append(f"[{block_type}]({media_url})")
                    markdown_lines.append("")

            elif block_type == "table":
                table_rows = block_data.get("children", [])
                if not isinstance(table_rows, list):
                    table_rows = []
                rendered_rows: List[List[str]] = []
                for row_block in table_rows:
                    row_data = row_block.get("table_row", {}) if isinstance(row_block, dict) else {}
                    cells = row_data.get("cells", []) if isinstance(row_data, dict) else []
                    if not isinstance(cells, list):
                        continue
                    rendered_rows.append(
                        [self._extract_rich_text(cell) if isinstance(cell, list) else "" for cell in cells]
                    )
                if rendered_rows:
                    header = rendered_rows[0]
                    markdown_lines.append(f"| {' | '.join(header)} |")
                    markdown_lines.append(f"| {' | '.join(['---'] * len(header))} |")
                    for row in rendered_rows[1:]:
                        padded = row[:len(header)] + ([""] * max(0, len(header) - len(row)))
                        markdown_lines.append(f"| {' | '.join(padded)} |")
                    markdown_lines.append("")

        return "\n".join(markdown_lines).strip()

    def _extract_rich_text(self, rich_text_array: List[Dict[str, Any]]) -> str:
        """Extracts and formats rich text from Notion rich_text array.

        Parameters:
            rich_text_array (list): Array of rich text objects

        Returns:
            str: Formatted text with markdown syntax
        """
        result = []

        for text_obj in rich_text_array:
            if not isinstance(text_obj, dict):
                continue

            text_data = text_obj.get("text", {}) if isinstance(text_obj.get("text"), dict) else {}
            content = text_data.get("content", "") or text_obj.get("plain_text", "") or ""
            if not isinstance(content, str):
                content = str(content)

            annotations = text_obj.get("annotations", {})
            href = text_obj.get("href", None)
            if not href:
                link_obj = text_data.get("link")
                if isinstance(link_obj, dict):
                    href = link_obj.get("url")
            if href and not content:
                content = href

            # Apply markdown formatting based on annotations
            if annotations.get("bold"):
                content = f"**{content}**"
            if annotations.get("italic"):
                content = f"*{content}*"
            if annotations.get("strikethrough"):
                content = f"~~{content}~~"
            if annotations.get("code"):
                content = f"`{content}`"
            if href:
                content = f"[{content}]({href})"

            result.append(content)

        return "".join(result)

    def get_page_markdown(
        self,
        page_id: str,
        include_transcript: bool = False,
        *,
        retry_policy: Optional[RetryPolicy] = None,
        request_timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Retrieves page content using Notion's native markdown endpoint.

        Parameters:
            page_id (str): The Notion page ID.
            include_transcript (bool): Include meeting note transcripts when available.
            retry_policy (RetryPolicy, optional): Per-call retry policy override.
            request_timeout (float, optional): Per-call timeout override.

        Returns:
            dict: Native page_markdown response containing markdown, truncation info, and unknown block IDs.
        """
        url = f"https://api.notion.com/v1/pages/{page_id}/markdown"
        params = {"include_transcript": True} if include_transcript else None
        return self._make_request(
            "GET",
            url,
            api_version=MARKDOWN_NOTION_API_VERSION,
            params=params,
            retry_policy=retry_policy,
            request_timeout=request_timeout,
        )

    def update_page_markdown(
        self,
        page_id: str,
        command: str,
        *,
        content_updates: Optional[List[Dict[str, Any]]] = None,
        new_str: Optional[str] = None,
        content: Optional[str] = None,
        after: Optional[str] = None,
        content_range: Optional[str] = None,
        allow_deleting_content: bool = False,
    ) -> Dict[str, Any]:
        """Updates page content using Notion's native markdown update endpoint.

        Supported commands are `update_content`, `replace_content`, `insert_content`,
        and `replace_content_range`.
        """
        command = command.strip()
        payload: Dict[str, Any] = {"type": command}

        if command == "update_content":
            if not content_updates:
                raise ValueError("content_updates is required for command='update_content'")
            body: Dict[str, Any] = {"content_updates": content_updates}
            if allow_deleting_content:
                body["allow_deleting_content"] = True
            payload["update_content"] = body
        elif command == "replace_content":
            if new_str is None:
                raise ValueError("new_str is required for command='replace_content'")
            body = {"new_str": new_str}
            if allow_deleting_content:
                body["allow_deleting_content"] = True
            payload["replace_content"] = body
        elif command == "insert_content":
            if content is None:
                raise ValueError("content is required for command='insert_content'")
            body = {"content": content}
            if after is not None:
                body["after"] = after
            payload["insert_content"] = body
        elif command == "replace_content_range":
            if content is None:
                raise ValueError("content is required for command='replace_content_range'")
            if content_range is None:
                raise ValueError(
                    "content_range is required for command='replace_content_range'"
                )
            body = {"content": content, "content_range": content_range}
            if allow_deleting_content:
                body["allow_deleting_content"] = True
            payload["replace_content_range"] = body
        else:
            raise ValueError(
                "command must be one of: update_content, replace_content, "
                "insert_content, replace_content_range"
            )

        url = f"https://api.notion.com/v1/pages/{page_id}/markdown"
        return self._make_request(
            "PATCH",
            url,
            payload,
            api_version=MARKDOWN_NOTION_API_VERSION,
        )

    def _get_page_blocks(
        self,
        page_id: str,
        prefetched_blocks_page: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """Retrieves all child blocks for a page/block and hydrates nested children."""
        blocks_url = f"https://api.notion.com/v1/blocks/{page_id}/children"
        content_blocks: List[Dict[str, Any]] = []
        next_cursor = None if prefetched_blocks_page is None else prefetched_blocks_page.get("next_cursor")
        first_iteration = True
        while True:
            if first_iteration and prefetched_blocks_page is not None:
                blocks = prefetched_blocks_page
            else:
                params = {"page_size": 100}
                if next_cursor:
                    params["start_cursor"] = next_cursor
                blocks = self._make_request("GET", blocks_url, params=params)
            first_iteration = False
            content_blocks.extend(blocks.get("results", []))
            if not blocks.get("has_more"):
                break
            next_cursor = blocks.get("next_cursor")
            if not next_cursor:
                break

        return self._hydrate_block_children(content_blocks)

    def _hydrate_block_children(self, blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Hydrates nested block children for blocks that support block children."""
        hydrated: List[Dict[str, Any]] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("has_children") and block.get("id"):
                block_id = block["id"]
                children = self._get_page_blocks(block_id)
                block_type = block.get("type")
                if isinstance(block_type, str):
                    block_payload = block.get(block_type, {})
                    if isinstance(block_payload, dict):
                        block_payload["children"] = children
                        block[block_type] = block_payload
            hydrated.append(block)
        return hydrated

    def _expand_child_pages(
        self,
        blocks: List[Dict[str, Any]],
        *,
        return_markdown: bool,
        use_markdown_api: Optional[bool],
        include_transcript: bool,
        max_child_page_depth: int,
        child_page_depth: int,
        visited_page_ids: set[str],
        export_markdown_dir: Optional[str],
        overwrite_existing_export: bool,
    ) -> List[Dict[str, Any]]:
        """Fetches child_page blocks with get_page and embeds their page payload."""
        expanded: List[Dict[str, Any]] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue

            block_type = block.get("type")
            if block_type == "child_page":
                child_page_id = block.get("id")
                child_payload = block.get("child_page", {})
                if (
                    isinstance(child_page_id, str)
                    and child_page_depth < max_child_page_depth
                    and child_page_id not in visited_page_ids
                ):
                    child_payload = child_payload if isinstance(child_payload, dict) else {}
                    child_payload["page"] = self.get_page(
                        child_page_id,
                        return_markdown=return_markdown,
                        use_markdown_api=use_markdown_api,
                        include_transcript=include_transcript,
                        expand_child_pages=True,
                        max_child_page_depth=max_child_page_depth,
                        export_markdown_dir=export_markdown_dir,
                        overwrite_existing_export=overwrite_existing_export,
                        _child_page_depth=child_page_depth + 1,
                        _visited_page_ids=visited_page_ids | {child_page_id},
                    )
                    block["child_page"] = child_payload

            block_payload = block.get(block_type, {}) if isinstance(block_type, str) else {}
            if isinstance(block_payload, dict) and isinstance(block_payload.get("children"), list):
                block_payload["children"] = self._expand_child_pages(
                    block_payload["children"],
                    return_markdown=return_markdown,
                    use_markdown_api=use_markdown_api,
                    include_transcript=include_transcript,
                    max_child_page_depth=max_child_page_depth,
                    child_page_depth=child_page_depth,
                    visited_page_ids=visited_page_ids,
                    export_markdown_dir=export_markdown_dir,
                    overwrite_existing_export=overwrite_existing_export,
                )
                block[block_type] = block_payload

            expanded.append(block)
        return expanded

    def _collect_expanded_child_pages(self, blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Collects child page payloads embedded by _expand_child_pages."""
        child_pages: List[Dict[str, Any]] = []

        def walk(items: List[Dict[str, Any]]) -> None:
            for item in items:
                if not isinstance(item, dict):
                    continue
                block_type = item.get("type")
                block_payload = item.get(block_type, {}) if isinstance(block_type, str) else {}
                if block_type == "child_page" and isinstance(block_payload, dict):
                    page_payload = block_payload.get("page")
                    if isinstance(page_payload, dict):
                        child_pages.append(
                            {
                                "id": item.get("id"),
                                "title": block_payload.get("title", ""),
                                "page": page_payload,
                            }
                        )
                if isinstance(block_payload, dict) and isinstance(block_payload.get("children"), list):
                    walk(block_payload["children"])

        walk(blocks)
        return child_pages

    def _export_page_markdown(
        self,
        page_id: str,
        markdown: str,
        export_markdown_dir: str,
        overwrite_existing_export: bool = True,
    ) -> None:
        """Writes page markdown to `{page_id}.md` in the requested directory."""
        os.makedirs(export_markdown_dir, exist_ok=True)
        export_path = os.path.join(export_markdown_dir, f"{page_id}.md")
        if os.path.exists(export_path) and not overwrite_existing_export:
            return
        with open(export_path, "w", encoding="utf-8") as markdown_file:
            markdown_file.write(markdown)

    def get_page(
        self,
        page_id: str,
        return_markdown: bool = False,
        use_markdown_api: Optional[bool] = None,
        include_transcript: bool = False,
        expand_child_pages: bool = True,
        max_child_page_depth: int = 3,
        export_markdown_dir: Optional[str] = None,
        overwrite_existing_export: bool = True,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Retrieves the JSON of the page properties and an array of blocks on a Notion page given its page_id.

        Parameters:
            page_id (str): The ID of the Notion page
            return_markdown (bool): Canonical flag. If True, returns markdown content.
            use_markdown_api (bool | None): When returning markdown, use Notion's native
                `/v1/pages/{page_id}/markdown` endpoint by default. Set to False to force
                legacy block retrieval plus local conversion.
            include_transcript (bool): Forwarded to the native markdown endpoint when used.
            expand_child_pages (bool): When True, recursively calls get_page for child_page
                blocks and embeds the result.
            max_child_page_depth (int): Maximum recursion depth for child_page expansion.
            export_markdown_dir (str | None): Directory where page markdown should be
                saved as `{page_id}.md`. Works with either return mode.
            overwrite_existing_export (bool): If False, keeps an existing markdown export
                instead of writing the file again.
            **kwargs: Deprecated aliases accepted for compatibility:
                - returnmarkdown
                - returnMarkdown
                - markdownformat
                - markdown_format
                - markdownFormat

        Returns:
            dict: Dictionary with 'properties' and 'content' (as JSON or markdown string)
        """
        alias_map = {
            "returnmarkdown": "return_markdown",
            "returnMarkdown": "return_markdown",
            "markdownformat": "return_markdown",
            "markdown_format": "return_markdown",
            "markdownFormat": "return_markdown",
        }

        for alias, canonical in alias_map.items():
            if alias not in kwargs:
                continue

            alias_value = bool(kwargs.pop(alias))
            warnings.warn(
                (
                    f"`{alias}` is deprecated and will be removed in a future release. "
                    f"Use `{canonical}` instead."
                ),
                FutureWarning,
                stacklevel=2,
            )
            if return_markdown != alias_value:
                if return_markdown is not False:
                    raise ValueError(
                        f"Conflicting values for `{canonical}` and deprecated alias `{alias}`."
                    )
            return_markdown = alias_value

        if kwargs:
            child_page_depth = int(kwargs.pop("_child_page_depth", 0))
            visited_page_ids = kwargs.pop("_visited_page_ids", {page_id})
            if not isinstance(visited_page_ids, set):
                visited_page_ids = {page_id}
            if kwargs:
                unknown = ", ".join(sorted(kwargs.keys()))
                raise TypeError(f"get_page() got unexpected keyword argument(s): {unknown}")
        else:
            child_page_depth = 0
            visited_page_ids = {page_id}

        if max_child_page_depth < 0:
            raise ValueError("max_child_page_depth must be >= 0")

        if use_markdown_api is None:
            use_markdown_api = return_markdown

        # Retrieve the page properties
        page_url = f"https://api.notion.com/v1/pages/{page_id}"
        page = self._make_request("GET", page_url)
        properties = page.get("properties", {})
        prefetched_blocks_page: Optional[Dict[str, Any]] = None
        native_markdown: Optional[str] = None

        if return_markdown and use_markdown_api:
            markdown_response = self.get_page_markdown(
                page_id,
                include_transcript=include_transcript,
            )
            if isinstance(markdown_response, dict) and "markdown" in markdown_response:
                native_markdown = markdown_response.get("markdown", "")
            # Gracefully fall back to legacy block retrieval if callers/tests mock the
            # block endpoint shape while requesting markdown output.
            elif isinstance(markdown_response, dict) and "results" in markdown_response:
                prefetched_blocks_page = markdown_response

        content_blocks = self._get_page_blocks(page_id, prefetched_blocks_page=prefetched_blocks_page)
        if expand_child_pages:
            content_blocks = self._expand_child_pages(
                content_blocks,
                return_markdown=return_markdown,
                use_markdown_api=use_markdown_api,
                include_transcript=include_transcript,
                max_child_page_depth=max_child_page_depth,
                child_page_depth=child_page_depth,
                visited_page_ids=visited_page_ids,
                export_markdown_dir=export_markdown_dir,
                overwrite_existing_export=overwrite_existing_export,
            )
        child_pages = self._collect_expanded_child_pages(content_blocks) if expand_child_pages else []

        # Convert to markdown if requested
        if return_markdown:
            content = (
                native_markdown
                if native_markdown is not None
                else self._converter_adapter.blocks_to_markdown(content_blocks)
            )
        else:
            content = content_blocks

        if export_markdown_dir is not None:
            export_markdown = (
                content
                if isinstance(content, str)
                else self._converter_adapter.blocks_to_markdown(content_blocks)
            )
            self._export_page_markdown(
                page_id,
                export_markdown,
                export_markdown_dir,
                overwrite_existing_export=overwrite_existing_export,
            )

        # Return the properties JSON and blocks content
        result = {"properties": properties, "content": content}
        if child_pages:
            result["child_pages"] = child_pages
        return result

    def create_database(self, parent_page_id: str, database_title: str, initial_data_source_properties: Dict[str, Any], initial_data_source_title: Optional[str] = None) -> Dict[str, Any]:
        """Creates a new database in Notion with an initial data source.

        This method creates a new database under a specified parent page with the provided title
        and defines the schema for its initial data source.

        Parameters:
            parent_page_id (str): The unique identifier of the parent page.
            database_title (str): The title for the new database container.
            initial_data_source_properties (dict): A dictionary defining the property schema for the initial data source.
            initial_data_source_title (str, optional): The title for the initial data source. Defaults to database_title.

        Returns:
            dict: The JSON response from the Notion API containing details about the created database and its initial data source.

        Example JSON p[ayload:
            properties = {
                "Mandatory Title": {"title": {}},
                "Description": {"rich_text": {}}
            }
        """
        if initial_data_source_title is None:
            initial_data_source_title = database_title

        payload = {
            "parent": {"type": "page_id", "page_id": parent_page_id},
            "title": [{"type": "text", "text": {"content": database_title}}],
            "initial_data_source": {
                "title": [{"type": "text", "text": {"content": initial_data_source_title}}],
                "properties": initial_data_source_properties,
            },
        }
        url = "https://api.notion.com/v1/databases"
        return self._make_request("POST", url, payload)

    def update_data_source(self, data_source_id: str, properties: Optional[Dict[str, Any]] = None, title: Optional[List[Dict[str, Any]]] = None, icon: Optional[Dict[str, Any]] = None, in_trash: Optional[bool] = None, parent: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Updates the attributes of a specified data source.

        Parameters:
            data_source_id (str): The unique identifier of the Notion data source to update.
            properties (dict, optional): A dictionary defining the property schema updates for the data source.
                                         Use `{"Property Name": null}` to remove a property.
                                         Use `{"Old Name": {"name": "New Name"}}` to rename.
                                         Use `{"New Property": {"type": "rich_text", "rich_text": {}}}` to add.
            title (list, optional): The new title for the data source.
            icon (dict, optional): The new icon for the data source.
            in_trash (bool, optional): Whether to move the data source to or from the trash.
            parent (dict, optional): The new parent database if moving the data source.

        Returns:
            dict: The JSON response from the Notion API containing details about the updated data source.
        """
        payload = {}
        if properties is not None:
            payload["properties"] = properties
        if title is not None:
            payload["title"] = title
        if icon is not None:
            payload["icon"] = icon
        if in_trash is not None:
            payload["in_trash"] = in_trash
        if parent is not None:
            payload["parent"] = parent

        if not payload:
            raise ValueError("No update parameters provided. Please provide at least one of: properties, title, icon, in_trash, parent.")

        url = f"https://api.notion.com/v1/data_sources/{data_source_id}"
        return self._make_request("PATCH", url, payload)

    def new_page_to_data_source(
        self,
        data_source_id: str,
        page_properties: Optional[Dict[str, Any]] = None,
        markdown: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Adds a new page to a Notion data source.
        With API version 2025-09-03, pages are parented by data_source_id, not database_id.

        Parameters:
            data_source_id (str): The unique identifier of the Notion data source.
            page_properties (dict | None): A dictionary defining the properties for the new page.
            markdown (str | None): Optional enhanced markdown body for native markdown page creation.

        Returns:
            dict: The JSON response from the Notion API containing details about the created page.
        """
        if page_properties is None:
            page_properties = {}
        if not page_properties and markdown is None:
            raise ValueError("Either page_properties or markdown must be provided")

        payload = {
            "parent": {"data_source_id": data_source_id},
        }
        if page_properties:
            payload["properties"] = page_properties
        if markdown is not None:
            payload["markdown"] = markdown
        url = "https://api.notion.com/v1/pages"
        api_version = (
            MARKDOWN_NOTION_API_VERSION if markdown is not None else DEFAULT_NOTION_API_VERSION
        )
        return self._make_request("POST", url, payload, api_version=api_version)

    def trash_page(self, page_id: str) -> Dict[str, Any]:
        """Moves a Notion page to trash."""
        url = f"https://api.notion.com/v1/pages/{page_id}"
        payload = {"in_trash": True}
        return self._make_request("PATCH", url, payload)

    def restore_page(self, page_id: str) -> Dict[str, Any]:
        """Restores a Notion page from trash."""
        url = f"https://api.notion.com/v1/pages/{page_id}"
        payload = {"in_trash": False}
        return self._make_request("PATCH", url, payload)

    def append_page_body(
        self,
        page_id: str,
        body: Optional[Union[str, List[Dict[str, Any]]]] = None,
        sanitize: bool = True,
        blocks: Optional[List[Dict[str, Any]]] = None,
        batch_size: int = 100,
    ) -> Dict[str, Any]:
        """Appends blocks or markdown text to a Notion page body.

        Parameters:
            page_id (str): The Notion page ID.
            body (str | list[dict]): Raw markdown text or a Notion blocks array.
            sanitize (bool): If True, run block/rich_text sanitization before request.
            blocks (list[dict] | None): Backward-compatible alias for body when passing blocks.
            batch_size (int): Number of child blocks per append request (Notion max is 100).
        """
        if body is None and blocks is not None:
            body = blocks
        elif body is not None and blocks is not None:
            raise ValueError("Provide either body or blocks, not both")
        elif body is None:
            raise ValueError("Either body or blocks must be provided")

        if isinstance(body, str):
            payload_blocks = self._markdown_to_blocks(body)
        elif isinstance(body, list):
            payload_blocks = body
        else:
            raise TypeError("body must be a markdown string or a list of Notion blocks")

        if sanitize:
            payload_blocks = self._sanitize_blocks(payload_blocks)

        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        batch_size = min(batch_size, 100)

        url = f"https://api.notion.com/v1/blocks/{page_id}/children"
        if not payload_blocks:
            return {"object": "list", "results": []}

        responses = []
        for start_idx in range(0, len(payload_blocks), batch_size):
            payload = {"children": payload_blocks[start_idx:start_idx + batch_size]}
            responses.append(self._make_request("PATCH", url, payload))

        if len(responses) == 1:
            return responses[0]

        merged_results: List[Dict[str, Any]] = []
        for response in responses:
            if isinstance(response, dict) and isinstance(response.get("results"), list):
                merged_results.extend(response["results"])

        return {
            "object": "list",
            "results": merged_results,
            "batch_count": len(responses),
            "responses": responses,
        }

    def iter_data_source_pages(
        self,
        data_source_id: str,
        limit: Optional[int] = None,
        page_size: int = 100,
        start_cursor: Optional[str] = None,
        retry_policy: Optional[RetryPolicy] = None,
        request_timeout: Optional[float] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Yields pages from a data source incrementally using cursor pagination."""
        if page_size < 1:
            raise ValueError("page_size must be >= 1")
        page_size = min(page_size, 100)
        if limit is not None and limit < 0:
            raise ValueError("limit must be >= 0")
        if limit == 0:
            return

        url = f"https://api.notion.com/v1/data_sources/{data_source_id}/query"
        has_more = True
        cursor = start_cursor
        yielded = 0

        while has_more:
            payload: Dict[str, Any] = {"page_size": page_size}
            if cursor:
                payload["start_cursor"] = cursor
            if limit is not None:
                payload["page_size"] = min(page_size, limit - yielded)

            response = self._make_request(
                "POST",
                url,
                payload,
                retry_policy=retry_policy,
                request_timeout=request_timeout,
            )
            results = response.get("results", [])
            if not isinstance(results, list):
                break

            for page in results:
                if not isinstance(page, dict):
                    continue
                yield page
                yielded += 1
                if limit is not None and yielded >= limit:
                    return

            has_more = bool(response.get("has_more", False))
            cursor = response.get("next_cursor", None)
            if has_more and not cursor:
                break

    def get_data_source_page_ids(
        self,
        data_source_id: str,
        retry_policy: Optional[RetryPolicy] = None,
        request_timeout: Optional[float] = None,
    ) -> List[str]:
        """Returns the IDs of all pages in a given data source."""
        return [
            page["id"]
            for page in self.iter_data_source_pages(
                data_source_id,
                retry_policy=retry_policy,
                request_timeout=request_timeout,
            )
            if isinstance(page.get("id"), str)
        ]

    def get_data_source_pages_as_json(
        self,
        data_source_id: str,
        limit: Optional[int] = None,
        retry_policy: Optional[RetryPolicy] = None,
        request_timeout: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Returns all page properties for a data source as JSON objects.

        Each returned object includes the page's Notion ID under the key
        ``notion_page_id`` in addition to the page's properties.
        """
        pages_json: List[Dict[str, Any]] = []
        for page in self.iter_data_source_pages(
            data_source_id,
            limit=limit,
            retry_policy=retry_policy,
            request_timeout=request_timeout,
        ):
            properties = page.get("properties", {})
            if isinstance(properties, dict):
                record = dict(properties)
                record["notion_page_id"] = page.get("id", "")
                pages_json.append(record)
        return pages_json

    def _page_properties_to_record(
        self,
        page: Dict[str, Any],
        include_page_ids: bool = True,
        utc: bool = True,
    ) -> Dict[str, Any]:
        """Converts a raw page payload to a flat row record."""
        properties = page.get("properties", {})
        if not isinstance(properties, dict):
            properties = {}

        row: Dict[str, Any] = {}
        if include_page_ids:
            row["notion_page_id"] = page.get("id", "")

        allowed_properties = {
            "title",
            "status",
            "number",
            "date",
            "url",
            "checkbox",
            "rich_text",
            "email",
            "select",
            "people",
            "phone_number",
            "multi_select",
            "created_time",
            "created_by",
            "rollup",
            "relation",
            "last_edited_by",
            "last_edited_time",
            "formula",
            "file",
        }

        for key, value in properties.items():
            if not isinstance(value, dict):
                continue
            property_type = value.get("type", "")
            if property_type not in allowed_properties:
                continue
            if property_type == "title":
                title_list = value.get("title", [])
                row[key] = title_list[0].get("plain_text", "") if title_list else ""
            elif property_type == "status":
                row[key] = value.get("status", {}).get("name", "")
            elif property_type == "number":
                number_value = value.get("number", None)
                row[key] = float(number_value) if isinstance(number_value, (int, float)) else None
            elif property_type == "date":
                date_field = self.normalize_notion_date(value.get("date", {}), utc=utc)
                row[key] = date_field.get("start", "") if date_field else ""
            elif property_type == "url":
                row[key] = value.get("url", "")
            elif property_type == "checkbox":
                row[key] = value.get("checkbox", False)
            elif property_type == "rich_text":
                rich_text_field = value.get("rich_text", [])
                row[key] = rich_text_field[0].get("plain_text", "") if rich_text_field else ""
            elif property_type == "email":
                row[key] = value.get("email", "")
            elif property_type == "select":
                select_field = value.get("select", {})
                row[key] = select_field.get("name", "") if select_field else ""
            elif property_type == "people":
                people_list = value.get("people", [])
                if people_list:
                    person = people_list[0]
                    row[key] = {"name": person.get("name", ""), "email": person.get("person", {}).get("email", "")}
            elif property_type == "phone_number":
                row[key] = value.get("phone_number", "")
            elif property_type == "multi_select":
                multi_select_field = value.get("multi_select", [])
                row[key] = [item.get("name", "") for item in multi_select_field]
            elif property_type == "created_time":
                row[key] = self.normalize_datetime_iso(value.get("created_time", ""), utc=utc)
            elif property_type == "created_by":
                created_by = value.get("created_by", {})
                row[key] = created_by.get("name", "")
            elif property_type == "rollup":
                rollup_field = value.get("rollup", {}).get("array", [])
                row[key] = [
                    self.normalize_notion_date(item.get("date", {}), utc=utc).get("start", "")
                    for item in rollup_field
                ]
            elif property_type == "relation":
                relation_list = value.get("relation", [])
                row[key] = [relation.get("id", "") for relation in relation_list]
            elif property_type == "last_edited_by":
                last_edited_by = value.get("last_edited_by", {})
                row[key] = last_edited_by.get("name", "")
            elif property_type == "last_edited_time":
                row[key] = self.normalize_datetime_iso(value.get("last_edited_time", ""), utc=utc)
            elif property_type == "formula":
                formula_value = value.get("formula", {})
                row[key] = formula_value.get(formula_value.get("type", ""), "")
            elif property_type == "file":
                files = value.get("files", [])
                row[key] = [file.get("name", "") for file in files]
        return row

    def iter_data_source_page_records(
        self,
        data_source_id: str,
        limit: Optional[int] = None,
        include_page_ids: bool = True,
        utc: bool = True,
        page_size: int = 100,
        start_cursor: Optional[str] = None,
        retry_policy: Optional[RetryPolicy] = None,
        request_timeout: Optional[float] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Yields flattened row records from a data source before dataframe conversion."""
        for page in self.iter_data_source_pages(
            data_source_id=data_source_id,
            limit=limit,
            page_size=page_size,
            start_cursor=start_cursor,
            retry_policy=retry_policy,
            request_timeout=request_timeout,
        ):
            yield self._page_properties_to_record(page, include_page_ids=include_page_ids, utc=utc)

    def get_data_source_pages_as_dataframe(
        self,
        data_source_id: str,
        limit: Optional[int] = None,
        include_page_ids: bool = True,
        utc: bool = True,
        columns: Optional[List[str]] = None,
        retry_policy: Optional[RetryPolicy] = None,
        request_timeout: Optional[float] = None,
        include_body_markdown: bool = False,
    ) -> pd.DataFrame:
        """Retrieves all pages from a Notion data source and returns them as a Pandas DataFrame.

        This method collects pages from the specified Notion data source, optionally including the page IDs,
        and extracts a predefined set of allowed properties from each page to form a structured DataFrame.
        Numeric values are formatted to avoid scientific notation.

        Parameters:
            data_source_id (str): The identifier of the Notion data source.
            limit (int, optional): Maximum number of page entries to include. If None, all pages are retrieved.
            include_page_ids (bool, optional): If True, includes an additional column 'notion_page_id' in the DataFrame.
                                               Defaults to True.
            utc (bool, optional): If True, normalize datetime values to UTC ISO 8601.
                                  Defaults to True.
            columns (list of str, optional): Specific columns to include in the output DataFrame.
                                             If specified, only these columns (and 'notion_page_id' if requested)
                                             will be present.
            retry_policy (RetryPolicy, optional): Per-call retry policy override.
            request_timeout (float, optional): Per-call timeout override.
            include_body_markdown (bool, optional): Fetch each page body into
                'body_markdown'. Requires an additional API request per page.

        Returns:
            pandas.DataFrame: A DataFrame where each row represents a page with columns corresponding to page properties.
                              If include_page_ids is True, an additional column 'notion_page_id' is included.
        """
        records = list(
            self.iter_data_source_page_records(
                data_source_id=data_source_id,
                limit=limit,
                include_page_ids=include_page_ids or include_body_markdown,
                utc=utc,
                retry_policy=retry_policy,
                request_timeout=request_timeout,
            )
        )
        if include_body_markdown:
            for record in records:
                page_id = record["notion_page_id"]
                content = self.get_page_markdown(
                    page_id,
                    retry_policy=retry_policy,
                    request_timeout=request_timeout,
                )
                if content.get("truncated") or content.get("unknown_block_ids"):
                    warnings.warn(
                        f"Markdown for page {page_id} may be incomplete.",
                        RuntimeWarning,
                        stacklevel=2,
                    )
                record["body_markdown"] = content.get("markdown", "")
                if not include_page_ids:
                    record.pop("notion_page_id", None)
        df = pd.DataFrame(records)
        if include_body_markdown and "body_markdown" not in df.columns:
            df["body_markdown"] = pd.Series(dtype="object")
        if columns is not None and not df.empty:
            # Ensure notion_page_id is preserved if requested/present and specified or kept
            target_cols = list(columns)
            if include_body_markdown and "body_markdown" not in target_cols:
                target_cols.append("body_markdown")
            if include_page_ids and "notion_page_id" in df.columns and "notion_page_id" not in target_cols:
                target_cols.insert(0, "notion_page_id")
            # Only select columns that actually exist in the dataframe
            existing_cols = [col for col in target_cols if col in df.columns]
            df = df[existing_cols]
        pd.options.display.float_format = "{:.3f}".format
        return df

    def upload_file(self, file_path: str) -> Dict[str, Any]:
        """Uploads a file to Notion and returns the file upload object."""
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"File not found: {file_path}")

        try:
            # Step 1: Create a File Upload object
            create_upload_url = "https://api.notion.com/v1/file_uploads"
            headers = {
                "Authorization": f"Bearer {self.notion_token}",
                "Content-Type": "application/json",
                "Notion-Version": "2025-09-03",
            }
            response = requests.post(create_upload_url, headers=headers, json={})
            response.raise_for_status()
            upload_data = response.json()
            upload_url = upload_data["upload_url"]

            # Step 2: Upload file contents
            with open(file_path, "rb") as f:
                upload_headers = {
                    "Authorization": f"Bearer {self.notion_token}",
                    "Notion-Version": "2025-09-03",
                }
                files = {'file': (os.path.basename(file_path), f, mimetypes.guess_type(file_path)[0] or 'application/octet-stream')}
                upload_response = requests.post(upload_url, headers=upload_headers, files=files)
                upload_response.raise_for_status()

            return upload_response.json()
        except requests.RequestException as e:
            raise Exception(f"Failed to upload file {file_path}: {str(e)}")
        except Exception as e:
            raise Exception(f"Error uploading file {file_path}: {str(e)}")

    def attach_file_to_page(self, page_id: str, file_upload_id: str) -> Dict[str, Any]:
        """Attaches an uploaded file to a specific page."""
        attach_url = f"https://api.notion.com/v1/blocks/{page_id}/children"
        headers = {
            "Authorization": f"Bearer {self.notion_token}",
            "Content-Type": "application/json",
            "Notion-Version": "2025-09-03",
        }
        data = {
            "children": [
                {
                    "type": "file",
                    "file": {
                        "type": "file_upload",
                        "file_upload": {
                            "id": file_upload_id
                        }
                    }
                }
            ]
        }
        response = requests.patch(attach_url, headers=headers, json=data)
        return response.json()

    def embed_image_to_page(self, page_id: str, file_upload_id: str) -> Dict[str, Any]:
        """Embeds an uploaded image to a specific page."""
        attach_url = f"https://api.notion.com/v1/blocks/{page_id}/children"
        headers = {
            "Authorization": f"Bearer {self.notion_token}",
            "Content-Type": "application/json",
            "Notion-Version": "2025-09-03",
        }
        data = {
            "children": [
                {
                    "type": "image",
                    "image": {
                        "type": "file_upload",
                        "file_upload": {
                            "id": file_upload_id
                        }
                    }
                }
            ]
        }
        response = requests.patch(attach_url, headers=headers, json=data)
        return response.json()

    def attach_file_to_page_property(
        self, page_id: str, property_name: str, file_upload_id: str, file_name: str
    ) -> Dict[str, Any]:
        """Attaches a file to a Files & Media property on a specific page."""
        update_url = f"https://api.notion.com/v1/pages/{page_id}"
        headers = {
            "Authorization": f"Bearer {self.notion_token}",
            "Content-Type": "application/json",
            "Notion-Version": "2025-09-03",
        }
        data = {
            "properties": {
                property_name: {
                    "files": [
                        {
                            "type": "file_upload",
                            "file_upload": {"id": file_upload_id},
                            "name": file_name,
                        }
                    ]
                }
            }
        }
        response = requests.patch(update_url, headers=headers, json=data)
        return response.json()

    def one_step_image_embed(self, page_id: str, file_path: str) -> Dict[str, Any]:
        """Uploads an image and embeds it in a Notion page in one step."""

        # Upload the file
        file_upload = self.upload_file(file_path)
        file_upload_id = file_upload["id"]

        # Embed the image in the page
        return self.embed_image_to_page(page_id, file_upload_id)

    def one_step_file_to_page(self, page_id: str, file_path: str) -> Dict[str, Any]:
        """Uploads a file and attaches it to a Notion page in one step."""

        # Upload the file
        file_upload = self.upload_file(file_path)
        file_upload_id = file_upload["id"]

        # Attach the file to the page
        return self.attach_file_to_page(page_id, file_upload_id)

    def one_step_file_to_page_property(self, page_id: str, property_name: str, file_path: str, file_name: str) -> Dict[str, Any]:
        """Uploads a file and attaches it to a Notion page property in one step."""

        # Upload the file
        file_upload = self.upload_file(file_path)
        file_upload_id = file_upload["id"]

        # Attach the file to the page property
        return self.attach_file_to_page_property(page_id, property_name, file_upload_id, file_name)

    def upload_multiple_files_to_property(self, page_id: str, property_name: str, file_paths: List[str]) -> Dict[str, Any]:
        """Uploads multiple files and attaches them all to a single Notion property."""
        file_assets = []

        for path in file_paths:
            if os.path.exists(path):
                # 1. Upload each file individually
                upload_resp = self.upload_file(path)
                file_upload_id = upload_resp["id"]

                # 2. Build the 'files' array for the Notion request
                file_assets.append({
                    "type": "file_upload",
                    "file_upload": {"id": file_upload_id},
                    "name": os.path.basename(path)
                })

        # 3. Update the page property with the full list
        update_url = f"https://api.notion.com/v1/pages/{page_id}"
        headers = {
            "Authorization": f"Bearer {self.notion_token}",
            "Content-Type": "application/json",
            "Notion-Version": "2025-09-03",
        }
        data = {
            "properties": {
                property_name: {
                    "files": file_assets  # This array contains all your files
                }
            }
        }
        response = requests.patch(update_url, headers=headers, json=data)
        return response.json()
