#!/usr/bin/env python3
"""Report and clean up stale Pipefy review tasks from completed Ziflow work.

The default mode is read-only. It exports a configured saved Pipefy report,
groups its review-task rows by Ziflow proof, fetches each unique proof once,
and writes cards whose stage/proof is complete to CSV. For remaining proofs it
batch-checks one review task's parent job card and includes stale review tasks
whose parent is already in a configured terminal phase.

Live mode is deliberately report-driven: ``--apply`` is accepted only with
``--from-report``. The approved CSV is the complete mutation allowlist.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import csv
import hashlib
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree


PIPEFY_URL = "https://api.pipefy.com/graphql"
ZIFLOW_URL = "https://api.ziflow.io/v1/proofs/{proof_id}"

DEFAULT_PIPE_ID = "305709782"
DEFAULT_PIPE_REPORT_ID = "301092669"
DEFAULT_OUTPUT_CSV = "review_cleanup_candidates.csv"
TARGET_FIELD_ID = "ziflow_decision"
DECISION_ACTION = "Update decision"
CLOSE_ACTION = "Close stale review task"

BOARD_REPORTS_PATH = Path(__file__).with_name("board_reports.json")
BOARD_REPORTS = json.loads(BOARD_REPORTS_PATH.read_text(encoding="utf-8"))

SOURCE_HEADER_ALIASES = {
    "card_id": {"ID", "Card ID"},
    "title": {"Title"},
    "phase": {"Current phase", "Current Phase"},
    "reviewer": {"Reviewer"},
    "proof_id": {"ziflow_proof_id", "Ziflow Proof ID"},
    "stage_id": {"Online review proof stage id", "Ziflow Stage ID"},
    "stage_name": {"Online review proof stage name", "Ziflow Stage Name"},
    "decision": {"Online review decision", "Ziflow decision", "Current Decision"},
    "review_link": {"Ziflow review link", "Ziflow Proof Link"},
}

EXCLUDED_PHASE_NAMES = {"completed review tasks"}
REVIEW_MARKER_FIELD_IDS = {"review_card"}
CARD_TYPE_FIELD_IDS = {"card_type"}
PROOF_ID_FIELD_IDS = {"ziflow_proof_id"}
STAGE_ID_FIELD_IDS = {"ziflow_proof_stage_id"}
STAGE_NAME_FIELD_IDS = {"ziflow_proof_stage_name"}
REVIEW_LINK_FIELD_IDS = {"ziflow_review_link", "link_to_review"}
DECISION_FIELD_IDS = {"ziflow_decision", "online_review_decision_fail_safe"}

TARGET_DECISIONS = {
    "approved": "Approved",
    "changes required": "Changes Required",
    "changes_required": "Changes Required",
    "changesrequired": "Changes Required",
    "decision pending": "No decision",
    "decision_pending": "No decision",
    "in progress": "No decision",
    "in_progress": "No decision",
    "pending": "No decision",
    "not started": "No decision",
    "not_started": "No decision",
    "": "No decision",
}

# The live Pipefy radio option uses a lower-case "required" even though the
# operator-facing business label is "Changes Required".
PIPEFY_WRITE_VALUES = {
    "Approved": "Approved",
    "Changes Required": "Changes required",
    "No decision": "No decision",
}

REPORT_COLUMNS = [
    "Pipe Name",
    "Pipe ID",
    "Review Card Title",
    "Review Card ID",
    "Review Card URL",
    "Card Status",
    "Card Phase",
    "Current Decision",
    "Target Decision",
    "Cleanup Action",
    "Cleanup Eligibility",
    "Mapping Note",
    "Parent Card ID",
    "Parent Card Title",
    "Parent Card URL",
    "Parent Card Status",
    "Parent Card Phase",
    "Destination Phase ID",
    "Destination Phase Name",
    "Reviewer",
    "Ziflow User Role",
    "Ziflow User Status",
    "Ziflow Proof ID",
    "Ziflow Proof Link",
    "Ziflow Proof Status",
    "Ziflow Proof Completed",
    "Ziflow Stage ID",
    "Ziflow Stage Name",
    "Ziflow Stage Status",
    "Ziflow Stage Completed",
    "Completion Scope",
    "Report Generated At",
]

APPLY_COLUMNS = REPORT_COLUMNS + [
    "Apply Status",
    "Decision Before",
    "Decision After",
    "Card Status After",
    "Card Phase After",
    "Applied At",
    "Error",
]


def normalize(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().replace("_", " ").split())


def iso_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def extract_url(value: Any) -> str:
    text = str(value or "").strip()
    markdown = re.search(r"\((https?://[^)\s]+)\)", text)
    if markdown:
        return markdown.group(1).strip()
    plain = re.search(r"https?://[^\s)\]]+", text)
    return plain.group(0).strip() if plain else ""


def comparable_url(value: Any) -> str:
    return extract_url(value).rstrip("/")


def pipefy_graphql(
    query: str,
    variables: dict[str, Any] | None = None,
    timeout: int = 60,
    attempts: int = 3,
) -> dict[str, Any]:
    token = os.getenv("PIPEFY_TOKEN")
    if not token:
        raise RuntimeError("PIPEFY_TOKEN is not set.")

    body = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
    last_error = "unknown response error"
    for attempt in range(1, attempts + 1):
        request = urllib.request.Request(
            PIPEFY_URL,
            data=body,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                status = getattr(response, "status", 200)
                content_type = response.headers.get("Content-Type", "unknown")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            last_error = f"HTTP {exc.code}: {detail[:300] or 'empty response'}"
            if exc.code not in {408, 429, 500, 502, 503, 504} or attempt == attempts:
                raise RuntimeError(f"Pipefy {last_error}") from exc
        except urllib.error.URLError as exc:
            last_error = f"request failed: {exc}"
            if attempt == attempts:
                raise RuntimeError(f"Pipefy {last_error}") from exc
        else:
            if not raw.strip():
                last_error = f"returned an empty response (HTTP {status}, Content-Type {content_type})"
            else:
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    preview = raw[:200].decode("utf-8", errors="replace").replace("\n", " ")
                    last_error = (
                        f"returned non-JSON data (HTTP {status}, Content-Type {content_type}): {preview!r}"
                    )
                    if attempt == attempts:
                        raise RuntimeError(f"Pipefy {last_error}") from exc
                else:
                    if payload.get("errors"):
                        error_text = json.dumps(payload["errors"])
                        last_error = f"GraphQL errors: {error_text}"
                        retryable = any(
                            term in normalize(error_text)
                            for term in ("rate limit", "temporarily unavailable", "internal error", "timeout")
                        )
                        if not retryable or attempt == attempts:
                            raise RuntimeError(f"Pipefy {last_error}")
                    elif "data" not in payload:
                        last_error = "response did not contain a data object"
                        if attempt == attempts:
                            raise RuntimeError(f"Pipefy {last_error}")
                    else:
                        return payload["data"]

        if attempt < attempts:
            delay = attempt
            print(f"  Pipefy read attempt {attempt}/{attempts} failed ({last_error}); retrying in {delay}s...")
            time.sleep(delay)

    raise RuntimeError(f"Pipefy {last_error}")


def get_pipe(pipe_id: str) -> dict[str, Any]:
    query = """
    query($pipeId: ID!) {
      pipe(id: $pipeId) { id name organization { id name } }
    }
    """
    pipe = pipefy_graphql(query, {"pipeId": pipe_id}).get("pipe")
    if not pipe:
        raise RuntimeError(f"Pipefy board {pipe_id} was not found.")
    return pipe


def create_pipe_report_export(pipe_id: str, pipe_report_id: str) -> dict[str, Any]:
    mutation = """
    mutation($pipeId: ID!, $pipeReportId: ID!) {
      exportPipeReport(input: {pipeId: $pipeId, pipeReportId: $pipeReportId}) {
        pipeReportExport {
          id
          state
          fileURL
          report { id name }
        }
      }
    }
    """
    payload = pipefy_graphql(
        mutation,
        {"pipeId": pipe_id, "pipeReportId": pipe_report_id},
        timeout=60,
    ).get("exportPipeReport") or {}
    export = payload.get("pipeReportExport")
    if not export or not export.get("id"):
        raise RuntimeError("Pipefy did not return a saved-report export job.")
    return export


def get_pipe_report_export(export_id: str) -> dict[str, Any]:
    query = """
    query($exportId: ID!) {
      pipeReportExport(id: $exportId) {
        id
        state
        fileURL
        finishedAt
        report { id name }
      }
    }
    """
    export = pipefy_graphql(query, {"exportId": export_id}, timeout=30).get("pipeReportExport")
    if not export:
        raise RuntimeError(f"Pipefy report export {export_id} was not found.")
    return export


def wait_for_pipe_report_export(
    export: dict[str, Any],
    timeout: float = 300,
    poll_interval: float = 2,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    current = export
    while True:
        state = normalize(current.get("state"))
        if current.get("fileURL") and state in {"done", "finished", "completed", "success", "succeeded"}:
            return current
        if state in {"failed", "error", "cancelled", "canceled"}:
            raise RuntimeError(f"Pipefy report export {current.get('id')} ended in state {current.get('state')!r}.")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Timed out waiting for Pipefy report export {current.get('id')}.")
        time.sleep(poll_interval)
        current = get_pipe_report_export(str(current["id"]))


def download_file(url: str, destination: Path, timeout: int = 120, attempts: int = 3) -> None:
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            request = urllib.request.Request(url, headers={"Accept": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                destination.write_bytes(response.read())
            if not zipfile.is_zipfile(destination):
                raise RuntimeError("downloaded report is not a valid XLSX file")
            return
        except (OSError, urllib.error.URLError, urllib.error.HTTPError, RuntimeError) as exc:
            last_error = exc
            if attempt < attempts:
                time.sleep(attempt)
    raise RuntimeError(f"Unable to download Pipefy report export: {last_error}")


def _xlsx_column_index(reference: str) -> int:
    letters = "".join(character for character in reference if character.isalpha())
    index = 0
    for character in letters.upper():
        index = index * 26 + ord(character) - ord("A") + 1
    return index - 1


def read_xlsx_rows(path: Path, sheet_name: str = "Report") -> list[dict[str, str]]:
    """Read the simple tabular XLSX produced by Pipefy using only stdlib."""
    namespaces = {
        "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        "rel": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        "pkg": "http://schemas.openxmlformats.org/package/2006/relationships",
    }
    with zipfile.ZipFile(path) as archive:
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in root.findall("main:si", namespaces):
                shared_strings.append("".join(node.text or "" for node in item.findall(".//main:t", namespaces)))

        workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        relationships = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        targets = {
            relation.attrib["Id"]: relation.attrib["Target"]
            for relation in relationships.findall("pkg:Relationship", namespaces)
        }
        selected_target = ""
        for sheet in workbook.findall("main:sheets/main:sheet", namespaces):
            if sheet.attrib.get("name") == sheet_name:
                selected_target = targets.get(sheet.attrib.get(f"{{{namespaces['rel']}}}id", ""), "")
                break
        if not selected_target:
            sheets = workbook.findall("main:sheets/main:sheet", namespaces)
            if len(sheets) != 1:
                raise ValueError(f"Pipefy workbook does not contain a {sheet_name!r} sheet.")
            selected_target = targets.get(sheets[0].attrib.get(f"{{{namespaces['rel']}}}id", ""), "")
        worksheet_path = "xl/" + selected_target.lstrip("/").removeprefix("xl/")
        worksheet = ElementTree.fromstring(archive.read(worksheet_path))

        matrix: list[list[str]] = []
        for row in worksheet.findall(".//main:sheetData/main:row", namespaces):
            values: list[str] = []
            for cell in row.findall("main:c", namespaces):
                column_index = _xlsx_column_index(cell.attrib.get("r", "A1"))
                while len(values) <= column_index:
                    values.append("")
                cell_type = cell.attrib.get("t")
                if cell_type == "inlineStr":
                    value = "".join(node.text or "" for node in cell.findall(".//main:t", namespaces))
                else:
                    value_node = cell.find("main:v", namespaces)
                    value = value_node.text if value_node is not None and value_node.text is not None else ""
                    if cell_type == "s" and value:
                        value = shared_strings[int(value)]
                    elif cell_type == "b":
                        value = "TRUE" if value == "1" else "FALSE"
                values[column_index] = str(value).strip()
            matrix.append(values)

    if not matrix:
        raise ValueError("Pipefy report workbook is empty.")
    headers = [str(value).strip() for value in matrix[0]]
    if len(headers) != len(set(headers)):
        raise ValueError("Pipefy report contains duplicate column headers.")
    return [
        {header: row[index] if index < len(row) else "" for index, header in enumerate(headers)}
        for row in matrix[1:]
        if any(str(value).strip() for value in row)
    ]


def get_card(card_id: str) -> dict[str, Any] | None:
    query = """
    query($cardId: ID!) {
      card(id: $cardId) {
        id
        title
        url
        finished_at
        pipe { id name }
        current_phase { id name }
        parent_relations {
          id
          name
          cards {
            id
            title
            url
            finished_at
            pipe { id name }
            current_phase { id name }
          }
        }
        fields {
          field { id }
          value
          array_value
        }
      }
    }
    """
    return pipefy_graphql(query, {"cardId": card_id}, timeout=30).get("card")


def get_cards_with_parents(card_ids: list[str], batch_size: int = 25) -> dict[str, dict[str, Any]]:
    """Fetch representative review cards in GraphQL batches, not one request per proof."""
    cards: dict[str, dict[str, Any]] = {}
    for offset in range(0, len(card_ids), batch_size):
        batch = card_ids[offset:offset + batch_size]
        declarations = ", ".join(f"$id{index}: ID!" for index in range(len(batch)))
        selections = "\n".join(
            f"""c{index}: card(id: $id{index}) {{
              id
              parent_relations {{
                id
                name
                cards {{
                  id
                  title
                  url
                  finished_at
                  pipe {{ id name }}
                  current_phase {{ id name }}
                }}
              }}
            }}"""
            for index in range(len(batch))
        )
        query = f"query({declarations}) {{\n{selections}\n}}"
        variables = {f"id{index}": card_id for index, card_id in enumerate(batch)}
        data = pipefy_graphql(query, variables, timeout=60)
        for index, card_id in enumerate(batch):
            card = data.get(f"c{index}")
            if card:
                cards[card_id] = card
    return cards


def field_values(card: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for entry in card.get("fields") or []:
        field_id = entry["field"]["id"]
        value = entry.get("value")
        if value in (None, "") and entry.get("array_value") not in (None, []):
            value = entry["array_value"]
        values[field_id] = value if value is not None else ""
    return values


def first_value(values: dict[str, Any], ids: set[str]) -> Any:
    for field_id in ids:
        value = values.get(field_id)
        if value not in (None, "", []):
            return value
    return ""


def display_value(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    text = str(value or "").strip()
    if text.startswith("["):
        try:
            decoded = json.loads(text)
            if isinstance(decoded, list):
                return ", ".join(str(item) for item in decoded)
        except json.JSONDecodeError:
            pass
    return text


def is_review_card(
    card: dict[str, Any],
    values: dict[str, Any],
    *,
    allow_finished: bool = False,
) -> bool:
    if card.get("finished_at") and not allow_finished:
        return False
    phase = normalize((card.get("current_phase") or {}).get("name"))
    if phase in EXCLUDED_PHASE_NAMES:
        return False
    for field_id in REVIEW_MARKER_FIELD_IDS:
        if "yes" in normalize(values.get(field_id)):
            return True
    for field_id in CARD_TYPE_FIELD_IDS:
        if normalize(values.get(field_id)) == "ziflow review":
            return True
    return False


def get_ziflow_proof(proof_id: str, attempts: int = 3) -> dict[str, Any]:
    token = os.getenv("ZIFLOW_TOKEN")
    if not token:
        raise RuntimeError("ZIFLOW_TOKEN is not set.")
    last_error = "unknown response error"
    for attempt in range(1, attempts + 1):
        request = urllib.request.Request(
            ZIFLOW_URL.format(proof_id=proof_id),
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            last_error = f"HTTP {exc.code}: {detail[:300]}"
            if exc.code not in {408, 429, 500, 502, 503, 504} or attempt == attempts:
                raise RuntimeError(f"Ziflow {last_error} for proof {proof_id}") from exc
        except (urllib.error.URLError, json.JSONDecodeError) as exc:
            last_error = str(exc)
            if attempt == attempts:
                raise RuntimeError(f"Ziflow request failed for proof {proof_id}: {exc}") from exc
        if attempt < attempts:
            time.sleep(attempt)
    raise RuntimeError(f"Ziflow request failed for proof {proof_id}: {last_error}")


def find_stage(proof: dict[str, Any], stage_id: str, stage_name: str) -> dict[str, Any] | None:
    wanted_name = normalize(stage_name)
    stages = proof.get("stages") or []
    if stage_id:
        for stage in stages:
            if str(stage.get("id") or "") == str(stage_id):
                return stage
        return None
    if wanted_name:
        matches = [stage for stage in stages if normalize(stage.get("name")) == wanted_name]
        if len(matches) == 1:
            return matches[0]
    return None


def status_text(value: dict[str, Any] | None) -> str:
    if not isinstance(value, dict):
        return "Unknown"
    status = value.get("status")
    if isinstance(status, dict):
        status = status.get("status") or status.get("decision_status")
    return str(status or "Unknown")


def completed_status(value: dict[str, Any] | None) -> bool:
    if not isinstance(value, dict):
        return False
    status = value.get("status")
    status_object = status if isinstance(status, dict) else {}
    status_name = status_object.get("status") if status_object else status
    if normalize(status_name) in {"complete", "completed"}:
        return True
    progress = status_object.get("progress") if status_object else value.get("progress")
    return bool(isinstance(progress, dict) and progress.get("completed") is True)


def find_member(proof: dict[str, Any], stage: dict[str, Any] | None, review_link: str) -> dict[str, Any] | None:
    wanted = comparable_url(review_link)
    if wanted and stage:
        for member in stage.get("members") or []:
            if comparable_url(member.get("proof_url")) == wanted:
                return member
    return None


def member_mapping(member: dict[str, Any] | None) -> tuple[str, str, str] | None:
    """Return (role, Ziflow status, Pipefy target), or None if unsafe."""
    if not member:
        return None
    if member.get("decision") is False:
        return "View only", "View only", "No decision"
    raw_status = str(member.get("decision_status") or "")
    display_status = str(member.get("decision_status_label") or raw_status or "Decision pending")
    key = normalize(raw_status)
    target = TARGET_DECISIONS.get(key)
    if target is None:
        return None
    if key in {"in progress", "pending", "not started", "decision pending", ""}:
        display_status = "Decision pending"
    return "Decision maker", display_status, target


def completion_scope(proof_complete: bool, stage_complete: bool) -> str:
    if proof_complete and stage_complete:
        return "Proof and stage completed"
    if proof_complete:
        return "Proof completed"
    return "Stage completed"


def candidate_row(pipe: dict[str, Any], card: dict[str, Any], proof: dict[str, Any]) -> dict[str, Any] | None:
    values = field_values(card)
    proof_id = display_value(first_value(values, PROOF_ID_FIELD_IDS))
    stage_id = display_value(first_value(values, STAGE_ID_FIELD_IDS))
    stage_name = display_value(first_value(values, STAGE_NAME_FIELD_IDS))
    review_link = extract_url(first_value(values, REVIEW_LINK_FIELD_IDS))
    stage = find_stage(proof, stage_id, stage_name)
    proof_complete = completed_status(proof)
    stage_complete = completed_status(stage)
    if not (proof_complete or stage_complete):
        return None

    member = find_member(proof, stage, review_link)
    mapping = member_mapping(member)
    if mapping is None:
        role = "Decision maker" if member and member.get("decision") is not False else "Unknown"
        user_status = str(
            (member or {}).get("decision_status_label")
            or (member or {}).get("decision_status")
            or "Unknown"
        )
        target = ""
        eligibility = "Manual review required"
        mapping_note = "Reviewer link did not match a Ziflow member, or the member status is unsupported."
    else:
        role, user_status, target = mapping
        eligibility = "Ready"
        mapping_note = ""
    public_link = proof.get("public_link")
    if isinstance(public_link, dict):
        public_link = public_link.get("url")
    proof_link = str((member or {}).get("proof_url") or review_link or public_link or "")

    current_phase = (card.get("current_phase") or {}).get("name") or ""
    return {
        "Pipe Name": pipe["name"],
        "Pipe ID": pipe["id"],
        "Review Card Title": card.get("title") or "",
        "Review Card ID": card.get("id") or "",
        "Review Card URL": card.get("url") or "",
        "Card Status": "Completed" if card.get("finished_at") else "Open",
        "Card Phase": current_phase,
        "Current Decision": display_value(first_value(values, DECISION_FIELD_IDS)),
        "Target Decision": target,
        "Cleanup Action": DECISION_ACTION,
        "Cleanup Eligibility": eligibility,
        "Mapping Note": mapping_note,
        "Parent Card ID": "",
        "Parent Card Title": "",
        "Parent Card URL": "",
        "Parent Card Status": "",
        "Parent Card Phase": "",
        "Destination Phase ID": "",
        "Destination Phase Name": "",
        "Reviewer": display_value(values.get("reviewer")),
        "Ziflow User Role": role,
        "Ziflow User Status": user_status,
        "Ziflow Proof ID": proof_id,
        "Ziflow Proof Link": proof_link,
        "Ziflow Proof Status": status_text(proof),
        "Ziflow Proof Completed": str(proof_complete),
        "Ziflow Stage ID": stage_id,
        "Ziflow Stage Name": stage_name or str((stage or {}).get("name") or ""),
        "Ziflow Stage Status": status_text(stage),
        "Ziflow Stage Completed": str(stage_complete),
        "Completion Scope": completion_scope(proof_complete, stage_complete),
        "Report Generated At": iso_now(),
    }


def find_parent_card(review_card: dict[str, Any], config: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    relation_id = str(config.get("review_parent_relation_id") or "")
    relation_name = normalize(config.get("review_parent_relation_name") or "Review tasks")
    matches = []
    for relation in review_card.get("parent_relations") or []:
        id_matches = relation_id and str(relation.get("id") or "") == relation_id
        name_matches = not relation_id and normalize(relation.get("name")) == relation_name
        if id_matches or name_matches:
            matches.append(relation)
    if len(matches) != 1:
        return None, f"expected one {config.get('review_parent_relation_name') or 'Review tasks'} relation; found {len(matches)}"
    parents = matches[0].get("cards") or []
    if len(parents) != 1:
        return None, f"expected one parent job card; found {len(parents)}"
    return parents[0], ""


def parent_terminal_reason(parent: dict[str, Any], config: dict[str, Any]) -> str:
    phase = parent.get("current_phase") or {}
    phase_id = str(phase.get("id") or "")
    phase_name = str(phase.get("name") or "")
    normalized_phase = normalize(phase_name)
    if parent.get("finished_at"):
        return "Parent card is completed"
    if phase_id and phase_id in {str(value) for value in config.get("parent_terminal_phase_ids") or []}:
        return f"Parent phase is {phase_name}"
    exact_names = {normalize(value) for value in config.get("parent_terminal_phase_names") or []}
    if normalized_phase in exact_names:
        return f"Parent phase is {phase_name}"
    fragments = {normalize(value) for value in config.get("parent_terminal_phase_contains") or []}
    if any(fragment and fragment in normalized_phase for fragment in fragments):
        return f"Parent phase is {phase_name}"
    return ""


def parent_closure_row(
    pipe: dict[str, Any],
    card: dict[str, Any],
    proof: dict[str, Any] | None,
    parent: dict[str, Any],
    config: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    values = field_values(card)
    stage_id = display_value(first_value(values, STAGE_ID_FIELD_IDS))
    stage_name = display_value(first_value(values, STAGE_NAME_FIELD_IDS))
    stage = find_stage(proof or {}, stage_id, stage_name)
    proof_complete = completed_status(proof)
    stage_complete = completed_status(stage)
    review_link = extract_url(first_value(values, REVIEW_LINK_FIELD_IDS))
    member = find_member(proof or {}, stage, review_link)
    mapping = member_mapping(member)
    if mapping is None:
        role = "Decision maker" if member and member.get("decision") is not False else "Unknown"
        user_status = str(
            (member or {}).get("decision_status_label")
            or (member or {}).get("decision_status")
            or "Unknown"
        )
        target = ""
        eligibility = "Manual review required"
        mapping_note = (
            f"{reason}; reviewer link did not match a Ziflow member, or the member status is unsupported."
        )
    else:
        role, user_status, target = mapping
        eligibility = "Ready"
        mapping_note = reason
    parent_phase = (parent.get("current_phase") or {}).get("name") or ""
    return {
        "Pipe Name": pipe["name"],
        "Pipe ID": pipe["id"],
        "Review Card Title": card.get("title") or "",
        "Review Card ID": card.get("id") or "",
        "Review Card URL": card.get("url") or "",
        "Card Status": "Completed" if card.get("finished_at") else "Open",
        "Card Phase": (card.get("current_phase") or {}).get("name") or "",
        "Current Decision": display_value(first_value(values, DECISION_FIELD_IDS)),
        "Target Decision": target,
        "Cleanup Action": CLOSE_ACTION,
        "Cleanup Eligibility": eligibility,
        "Mapping Note": mapping_note,
        "Parent Card ID": parent.get("id") or "",
        "Parent Card Title": parent.get("title") or "",
        "Parent Card URL": parent.get("url") or "",
        "Parent Card Status": "Completed" if parent.get("finished_at") else "Open",
        "Parent Card Phase": parent_phase,
        "Destination Phase ID": str(config.get("completed_review_phase_id") or ""),
        "Destination Phase Name": str(config.get("completed_review_phase_name") or "Completed Review Tasks"),
        "Reviewer": display_value(values.get("reviewer")),
        "Ziflow User Role": role,
        "Ziflow User Status": user_status,
        "Ziflow Proof ID": display_value(first_value(values, PROOF_ID_FIELD_IDS)),
        "Ziflow Proof Link": str((member or {}).get("proof_url") or review_link),
        "Ziflow Proof Status": status_text(proof),
        "Ziflow Proof Completed": str(proof_complete),
        "Ziflow Stage ID": stage_id,
        "Ziflow Stage Name": stage_name or str((stage or {}).get("name") or ""),
        "Ziflow Stage Status": status_text(stage),
        "Ziflow Stage Completed": str(stage_complete),
        "Completion Scope": "Parent card terminal",
        "Report Generated At": iso_now(),
    }


def write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in fieldnames})


def source_header_map(source_rows: list[dict[str, str]]) -> dict[str, str]:
    if not source_rows:
        raise ValueError("Pipefy saved report contains no card rows.")
    headers = set(source_rows[0])
    mapping: dict[str, str] = {}
    for canonical, aliases in SOURCE_HEADER_ALIASES.items():
        matches = sorted(headers.intersection(aliases))
        if len(matches) != 1:
            expected = ", ".join(sorted(aliases))
            raise ValueError(f"Pipefy saved report must contain exactly one {canonical} column ({expected}).")
        mapping[canonical] = matches[0]
    return mapping


def clean_card_id(value: Any) -> str:
    text = str(value or "").strip()
    if re.fullmatch(r"\d+\.0", text):
        text = text[:-2]
    if not text.isdigit():
        raise ValueError(f"invalid card ID {value!r}")
    return text


def cards_from_source_rows(pipe: dict[str, Any], source_rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    columns = source_header_map(source_rows)
    cards: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row_number, source in enumerate(source_rows, start=2):
        try:
            card_id = clean_card_id(source.get(columns["card_id"]))
            if card_id in seen:
                raise ValueError(f"duplicate card ID {card_id}")
            seen.add(card_id)
            required = {
                key: str(source.get(columns[key]) or "").strip()
                for key in ("title", "phase", "proof_id", "stage_id", "stage_name")
            }
            decision = str(source.get(columns["decision"]) or "").strip()
            review_link = str(source.get(columns["review_link"]) or "").strip()
            missing = [key for key, value in required.items() if not value]
            if missing:
                raise ValueError("missing " + ", ".join(missing))
            if review_link and not comparable_url(review_link):
                raise ValueError("invalid Ziflow review link")
        except ValueError as exc:
            raise ValueError(f"Pipefy saved report row {row_number}: {exc}") from exc

        fields = {
            "review_card": "Yes",
            "reviewer": str(source.get(columns["reviewer"]) or "").strip(),
            "ziflow_proof_id": required["proof_id"],
            "ziflow_proof_stage_id": required["stage_id"],
            "ziflow_proof_stage_name": required["stage_name"],
            "ziflow_decision": decision,
            "ziflow_review_link": review_link,
        }
        cards.append({
            "id": card_id,
            "title": required["title"],
            "url": f"https://app.pipefy.com/pipes/{pipe['id']}#cards/{card_id}",
            "finished_at": None,
            "current_phase": {"id": "", "name": required["phase"]},
            "fields": [
                {"field": {"id": field_id}, "value": value, "array_value": None}
                for field_id, value in fields.items()
            ],
        })
    return cards


def build_candidate_rows(
    pipe: dict[str, Any],
    cards: list[dict[str, Any]],
    board_config: dict[str, Any] | None = None,
    progress_every: int = 50,
    max_proofs: int = 0,
    proof_workers: int = 4,
    parent_batch_size: int = 25,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    config = board_config or BOARD_REPORTS.get(str(pipe.get("id") or "")) or {}
    cards_by_proof: dict[str, list[dict[str, Any]]] = {}
    for card in cards:
        proof_id = display_value(first_value(field_values(card), PROOF_ID_FIELD_IDS))
        cards_by_proof.setdefault(proof_id, []).append(card)

    rows: list[dict[str, Any]] = []
    proof_errors = checked = 0
    proof_cache: dict[str, dict[str, Any] | None] = {}
    remaining_by_proof: dict[str, list[dict[str, Any]]] = {}
    manual_candidates: dict[str, dict[str, Any]] = {}
    proof_items = list(cards_by_proof.items())
    if max_proofs:
        proof_items = proof_items[:max_proofs]
    with concurrent.futures.ThreadPoolExecutor(max_workers=proof_workers) as executor:
        proof_futures = {
            proof_id: executor.submit(get_ziflow_proof, proof_id)
            for proof_id, _proof_cards in proof_items
        }
        for proof_id, proof_cards in proof_items:
            checked += 1
            try:
                proof = proof_futures[proof_id].result()
            except Exception as exc:
                proof_errors += 1
                proof_cache[proof_id] = None
                remaining_by_proof[proof_id] = proof_cards
                print(f"  Skipping proof {proof_id} ({len(proof_cards)} cards): {exc}")
                continue
            proof_cache[proof_id] = proof
            for card in proof_cards:
                row = candidate_row(pipe, card, proof)
                if not row:
                    remaining_by_proof.setdefault(proof_id, []).append(card)
                    continue
                if row["Cleanup Eligibility"] != "Ready":
                    manual_candidates[str(card["id"])] = row
                    remaining_by_proof.setdefault(proof_id, []).append(card)
                    print(f"  Flagging review card {card['id']}: completed work needs exact stage-member review")
                    continue
                rows.append(row)
            if progress_every and checked % progress_every == 0:
                print(f"  Progress: {checked}/{len(proof_items)} unique proofs; {len(rows)} candidates")

    decision_candidates = len(rows)
    parent_proofs_checked = parent_lookup_errors = ambiguous_parents = 0
    parent_closure_candidates = 0
    parent_closed_card_ids: set[str] = set()
    if remaining_by_proof and config:
        representative_ids = [proof_cards[0]["id"] for proof_cards in remaining_by_proof.values()]
        batch_lookup_failed = False
        try:
            representative_cards = get_cards_with_parents(representative_ids, parent_batch_size)
        except Exception as exc:
            representative_cards = {}
            parent_lookup_errors = len(representative_ids)
            batch_lookup_failed = True
            print(f"  Parent-card batch lookup failed: {exc}")
        for proof_id, proof_cards in remaining_by_proof.items():
            parent_proofs_checked += 1
            representative = representative_cards.get(str(proof_cards[0]["id"]))
            if not representative:
                if not batch_lookup_failed:
                    parent_lookup_errors += 1
                continue
            parent, parent_note = find_parent_card(representative, config)
            if not parent:
                ambiguous_parents += 1
                print(f"  Skipping parent check for proof {proof_id}: {parent_note}")
                continue
            reason = parent_terminal_reason(parent, config)
            if not reason:
                continue
            for card in proof_cards:
                rows.append(parent_closure_row(pipe, card, proof_cache.get(proof_id), parent, config, reason))
                parent_closed_card_ids.add(str(card["id"]))
                parent_closure_candidates += 1
        print(
            f"  Parent pass: {parent_proofs_checked} remaining proofs checked in "
            f"{(len(representative_ids) + parent_batch_size - 1) // parent_batch_size} batched request(s); "
            f"{parent_closure_candidates} stale review tasks"
        )
    unresolved_manual_rows = [
        row for card_id, row in manual_candidates.items()
        if card_id not in parent_closed_card_ids
    ]
    rows.extend(unresolved_manual_rows)
    return rows, {
        "proofs_checked": checked,
        "proof_errors": proof_errors,
        "unmatched_members": sum(
            1 for row in rows if row.get("Cleanup Eligibility") == "Manual review required"
        ),
        "unique_proofs": len(cards_by_proof),
        "decision_candidates": decision_candidates,
        "parent_proofs_checked": parent_proofs_checked,
        "parent_lookup_errors": parent_lookup_errors,
        "ambiguous_parents": ambiguous_parents,
        "parent_closure_candidates": parent_closure_candidates,
    }


def scan(args: argparse.Namespace) -> None:
    if not os.getenv("ZIFLOW_TOKEN"):
        raise RuntimeError("ZIFLOW_TOKEN is not set. Add it to the cleanup environment before making a report.")
    pipe = get_pipe(args.pipe_id)
    print(f"Board: {pipe['name']} ({pipe['id']})")
    print("Mode: SAVED PIPEFY REPORT -> CANDIDATE CSV (READ ONLY)")

    configured = BOARD_REPORTS.get(args.pipe_id) or {}
    report_id = args.pipe_report_id or configured.get("report_id")
    if not report_id:
        raise RuntimeError(f"No saved Pipefy report ID is configured for board {args.pipe_id}.")
    if not str(report_id).isdigit():
        raise RuntimeError("Pipefy report ID must contain digits only.")
    required_config = (
        "review_parent_relation_id",
        "completed_review_phase_id",
        "completed_review_phase_name",
    )
    missing_config = [key for key in required_config if not configured.get(key)]
    if missing_config:
        raise RuntimeError(
            f"Board {args.pipe_id} is missing parent-cleanup configuration: {', '.join(missing_config)}."
        )

    if args.source_xlsx:
        source = Path(args.source_xlsx).resolve()
        if not source.exists() or source.suffix.lower() != ".xlsx":
            raise ValueError("--source-xlsx must point to an existing XLSX report export.")
        print(f"Saved report source: {source}")
        source_rows = read_xlsx_rows(source)
    else:
        print(f"Saved report: {configured.get('report_name') or report_id} ({report_id})")
        export = create_pipe_report_export(args.pipe_id, str(report_id))
        print(f"Pipefy export job: {export['id']}")
        export = wait_for_pipe_report_export(export, args.export_timeout, args.poll_interval)
        with tempfile.TemporaryDirectory(prefix="ziflow_cleanup_") as temp_dir:
            source = Path(temp_dir) / f"pipefy_report_{report_id}.xlsx"
            download_file(str(export["fileURL"]), source)
            source_rows = read_xlsx_rows(source)

    cards = cards_from_source_rows(pipe, source_rows)
    rows, stats = build_candidate_rows(
        pipe,
        cards,
        board_config=configured,
        progress_every=args.progress_every,
        max_proofs=args.max_proofs,
        proof_workers=args.proof_workers,
        parent_batch_size=args.parent_batch_size,
    )

    output = Path(args.output).resolve()
    write_csv(output, rows, REPORT_COLUMNS)
    print("")
    print(f"Saved-report rows: {len(cards)}")
    print(f"Unique Ziflow proofs in report: {stats['unique_proofs']}")
    print(f"Ziflow proofs checked: {stats['proofs_checked']}")
    print(f"Completed proof/stage decision candidates: {stats['decision_candidates']}")
    print(f"Remaining proofs checked for terminal parents: {stats['parent_proofs_checked']}")
    print(f"Stale review tasks with terminal parents: {stats['parent_closure_candidates']}")
    print(f"Parent lookup errors or ambiguous relations: {stats['parent_lookup_errors'] + stats['ambiguous_parents']}")
    print(f"Proof lookup errors: {stats['proof_errors']}")
    print(f"Completed tasks requiring manual member/status review: {stats['unmatched_members']}")
    print(f"Total candidate rows: {len(rows)}")
    print(f"CSV report: {output}")
    print(f"CSV SHA-256: {sha256_file(output)}")
    print("No Pipefy cards were updated. Review the CSV, then approve that exact report in the browser app.")


def read_report(path: Path) -> list[dict[str, str]]:
    if not path.exists() or path.suffix.lower() != ".csv":
        raise ValueError("Approved report must be an existing CSV file.")
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        missing = [column for column in REPORT_COLUMNS if column not in (reader.fieldnames or [])]
        if missing:
            raise ValueError("Approved report is missing required columns: " + ", ".join(missing))
        rows = list(reader)
    seen: set[str] = set()
    for line_number, row in enumerate(rows, start=2):
        card_id = str(row.get("Review Card ID") or "").strip()
        if not card_id.isdigit():
            raise ValueError(f"Row {line_number}: Review Card ID must contain digits only.")
        if card_id in seen:
            raise ValueError(f"Row {line_number}: duplicate Review Card ID {card_id}.")
        seen.add(card_id)
        eligibility = row.get("Cleanup Eligibility")
        action = row.get("Cleanup Action")
        if action not in {DECISION_ACTION, CLOSE_ACTION}:
            raise ValueError(f"Row {line_number}: invalid Cleanup Action {action!r}.")
        if eligibility == "Ready" and row.get("Target Decision") not in PIPEFY_WRITE_VALUES:
            raise ValueError(f"Row {line_number}: invalid Target Decision {row.get('Target Decision')!r}.")
        if eligibility == "Ready" and action == CLOSE_ACTION:
            if not str(row.get("Parent Card ID") or "").isdigit():
                raise ValueError(f"Row {line_number}: Parent Card ID must contain digits for a close action.")
            if str(row.get("Parent Card ID")) not in str(row.get("Parent Card URL") or ""):
                raise ValueError(f"Row {line_number}: parent card URL does not match Parent Card ID.")
            if not str(row.get("Destination Phase ID") or "").isdigit():
                raise ValueError(f"Row {line_number}: Destination Phase ID must contain digits for a close action.")
        if eligibility not in {"Ready", "Manual review required"}:
            raise ValueError(f"Row {line_number}: invalid Cleanup Eligibility {eligibility!r}.")
        if card_id not in str(row.get("Review Card URL") or ""):
            raise ValueError(f"Row {line_number}: card URL does not match Review Card ID {card_id}.")
    return rows


def set_card_field(card_id: str, field_id: str, value: str) -> dict[str, Any] | None:
    mutation = """
    mutation($cardId: ID!, $fieldId: ID!, $newValue: [UndefinedInput]!) {
      updateCardField(input: {card_id: $cardId, field_id: $fieldId, new_value: $newValue}) {
        success
        card {
          id
          title
          url
          finished_at
          current_phase { id name }
          fields {
            field { id }
            value
            array_value
          }
        }
      }
    }
    """
    payload = pipefy_graphql(
        mutation,
        {"cardId": card_id, "fieldId": field_id, "newValue": [value]},
        timeout=30,
    ).get("updateCardField") or {}
    if payload.get("success") is False:
        raise RuntimeError(f"Pipefy reported that card {card_id} was not updated.")
    return payload.get("card")


def move_card_to_phase(card_id: str, phase_id: str) -> dict[str, Any] | None:
    mutation = """
    mutation($cardId: ID!, $phaseId: ID!) {
      moveCardToPhase(input: {card_id: $cardId, destination_phase_id: $phaseId}) {
        card {
          id
          title
          url
          finished_at
          pipe { id name }
          current_phase { id name }
          fields {
            field { id }
            value
            array_value
          }
        }
      }
    }
    """
    payload = pipefy_graphql(mutation, {"cardId": card_id, "phaseId": phase_id}, timeout=30)
    card = (payload.get("moveCardToPhase") or {}).get("card")
    if not card:
        raise RuntimeError(f"Pipefy did not return moved card {card_id}.")
    return card


def guard_card(row: dict[str, str], card: dict[str, Any]) -> tuple[dict[str, Any], str]:
    values = field_values(card)
    if normalize((card.get("current_phase") or {}).get("name")) in EXCLUDED_PHASE_NAMES:
        return values, "already_completed"
    # A done phase sets finished_at even when a review task was moved there by
    # mistake. Those cards are not cleaned up until they reach the dedicated
    # Completed Review Tasks phase, so keep validating and processing them.
    if not is_review_card(card, values, allow_finished=True):
        return values, "not_an_open_review_task"
    if display_value(first_value(values, PROOF_ID_FIELD_IDS)) != row["Ziflow Proof ID"]:
        return values, "proof_id_changed"
    if display_value(first_value(values, STAGE_ID_FIELD_IDS)) != row["Ziflow Stage ID"]:
        return values, "stage_id_changed"
    current = display_value(first_value(values, DECISION_FIELD_IDS))
    if normalize(current) != normalize(row.get("Current Decision")):
        return values, "decision_changed_since_report"
    return values, "ok"


def guard_ziflow_row(
    row: dict[str, str],
    proof: dict[str, Any],
    *,
    require_completion: bool = True,
) -> str:
    stage = find_stage(proof, row.get("Ziflow Stage ID", ""), row.get("Ziflow Stage Name", ""))
    if require_completion and not (completed_status(proof) or completed_status(stage)):
        return "ziflow_proof_or_stage_reopened"
    if not stage:
        return "ziflow_stage_not_found"
    member = find_member(proof, stage, row.get("Ziflow Proof Link", ""))
    mapping = member_mapping(member)
    if mapping is None:
        return "ziflow_member_or_decision_no_longer_matches"
    if mapping[2] != row.get("Target Decision"):
        return "ziflow_decision_changed_since_report"
    return "ok"


def guard_parent_closure(row: dict[str, str], card: dict[str, Any]) -> str:
    config = BOARD_REPORTS.get(str(row.get("Pipe ID") or ""))
    if not config:
        return "board_cleanup_configuration_missing"
    configured_destination = str(config.get("completed_review_phase_id") or "")
    if configured_destination != str(row.get("Destination Phase ID") or ""):
        return "destination_phase_changed"
    if normalize(config.get("completed_review_phase_name")) != normalize(row.get("Destination Phase Name")):
        return "destination_phase_changed"
    card_pipe_id = str((card.get("pipe") or {}).get("id") or "")
    if card_pipe_id and card_pipe_id != str(row.get("Pipe ID") or ""):
        return "card_pipe_changed"
    parent, note = find_parent_card(card, config)
    if not parent:
        return note.replace(" ", "_")
    if str(parent.get("id") or "") != str(row.get("Parent Card ID") or ""):
        return "parent_card_changed"
    if not parent_terminal_reason(parent, config):
        return "parent_card_no_longer_terminal"
    return "ok"


def configured_close_route(
    row: dict[str, str],
    card: dict[str, Any],
    config: dict[str, Any],
) -> list[str]:
    """Return an explicitly configured safe route to Completed Review Tasks."""
    destination = str(row.get("Destination Phase ID") or "")
    current_phase_id = str((card.get("current_phase") or {}).get("id") or "")
    configured_routes = config.get("completed_review_phase_routes") or {}
    configured = configured_routes.get(current_phase_id)
    if configured is None:
        return [destination]
    route = [str(phase_id) for phase_id in configured if str(phase_id)]
    if not route or route[-1] != destination:
        raise RuntimeError(
            f"Configured close route from phase {current_phase_id} must end at destination {destination}."
        )
    return route


def apply_report(args: argparse.Namespace) -> None:
    source = Path(args.from_report).resolve()
    rows = read_report(source)
    if not rows:
        print("Approved report contains 0 rows. Nothing to update.")
        write_csv(Path(args.output).resolve(), [], APPLY_COLUMNS)
        return
    if not args.yes:
        answer = input(f"Apply {len(rows)} captured review-task updates? Type {len(rows)} to continue: ").strip()
        if answer != str(len(rows)):
            raise RuntimeError("Live cleanup cancelled.")

    print(f"Mode: APPLY APPROVED REPORT ({len(rows)} rows)")
    print(f"Source report: {source}")
    print(f"Source SHA-256: {sha256_file(source)}")
    results: list[dict[str, Any]] = []
    updated = closed = already_completed = conflicts = errors = 0
    proof_cache: dict[str, dict[str, Any] | Exception] = {}

    for index, source_row in enumerate(rows, start=1):
        row: dict[str, Any] = dict(source_row)
        card_id = source_row["Review Card ID"]
        decision_written = False
        row.update({
            "Apply Status": "",
            "Decision Before": "",
            "Decision After": "",
            "Card Status After": "",
            "Card Phase After": "",
            "Applied At": iso_now(),
            "Error": "",
        })
        try:
            if source_row["Cleanup Eligibility"] != "Ready":
                conflicts += 1
                row["Apply Status"] = "SKIPPED - NEEDS REVIEW"
                row["Error"] = source_row.get("Mapping Note") or "Decision mapping requires manual review."
                results.append(row)
                print(f"  {index}/{len(rows)} card {card_id}: {row['Apply Status']}")
                continue
            action = source_row["Cleanup Action"]
            proof_id = source_row["Ziflow Proof ID"]
            if proof_id not in proof_cache:
                try:
                    proof_cache[proof_id] = get_ziflow_proof(proof_id)
                except Exception as exc:
                    proof_cache[proof_id] = exc
            proof = proof_cache[proof_id]
            if isinstance(proof, Exception):
                raise proof
            ziflow_guard = guard_ziflow_row(
                source_row,
                proof,
                require_completion=action == DECISION_ACTION,
            )
            if ziflow_guard != "ok":
                conflicts += 1
                row["Apply Status"] = "SKIPPED - ZIFLOW CHANGED"
                row["Error"] = ziflow_guard.replace("_", " ")
                results.append(row)
                print(f"  {index}/{len(rows)} card {card_id}: {row['Apply Status']}")
                continue
            card = get_card(card_id)
            if not card:
                raise RuntimeError("Card no longer exists or is not accessible.")
            values, guard = guard_card(source_row, card)
            before = display_value(first_value(values, DECISION_FIELD_IDS))
            row["Decision Before"] = before
            if guard == "already_completed":
                after_card = set_card_field(
                    card_id,
                    TARGET_FIELD_ID,
                    PIPEFY_WRITE_VALUES[source_row["Target Decision"]],
                ) or card
                decision_written = True
                updated += 1
                already_completed += 1
                row["Apply Status"] = "UPDATED - ALREADY COMPLETED"
                after_values = field_values(after_card)
                row["Decision After"] = (
                    display_value(first_value(after_values, DECISION_FIELD_IDS))
                    or source_row["Target Decision"]
                )
                row["Card Status After"] = "Completed" if after_card.get("finished_at") else "Open"
                row["Card Phase After"] = (after_card.get("current_phase") or {}).get("name") or ""
            elif guard != "ok":
                conflicts += 1
                row["Apply Status"] = "SKIPPED - CHANGED"
                row["Decision After"] = before
                row["Card Status After"] = "Open"
                row["Card Phase After"] = (card.get("current_phase") or {}).get("name") or ""
                row["Error"] = guard.replace("_", " ")
            elif action == CLOSE_ACTION:
                parent_guard = guard_parent_closure(source_row, card)
                if parent_guard != "ok":
                    conflicts += 1
                    row["Apply Status"] = "SKIPPED - PARENT CHANGED"
                    row["Decision After"] = before
                    row["Card Status After"] = "Open"
                    row["Card Phase After"] = (card.get("current_phase") or {}).get("name") or ""
                    row["Error"] = parent_guard.replace("_", " ")
                else:
                    config = BOARD_REPORTS[str(source_row["Pipe ID"])]
                    after_card = set_card_field(
                        card_id,
                        TARGET_FIELD_ID,
                        PIPEFY_WRITE_VALUES[source_row["Target Decision"]],
                    ) or card
                    decision_written = True
                    updated += 1
                    after_values = field_values(after_card)
                    row["Decision After"] = (
                        display_value(first_value(after_values, DECISION_FIELD_IDS))
                        or source_row["Target Decision"]
                    )
                    row["Card Status After"] = "Completed" if after_card.get("finished_at") else "Open"
                    row["Card Phase After"] = (after_card.get("current_phase") or {}).get("name") or ""
                    for phase_id in configured_close_route(source_row, card, config):
                        after_card = move_card_to_phase(card_id, phase_id)
                    closed += 1
                    row["Apply Status"] = "CLOSED - PARENT TERMINAL"
                    if args.sleep:
                        time.sleep(args.sleep)
                    after_values = field_values(after_card)
                    row["Decision After"] = display_value(first_value(after_values, DECISION_FIELD_IDS)) or before
                    row["Card Status After"] = "Completed" if after_card.get("finished_at") else "Open"
                    row["Card Phase After"] = (after_card.get("current_phase") or {}).get("name") or ""
            else:
                after_card = set_card_field(
                    card_id,
                    TARGET_FIELD_ID,
                    PIPEFY_WRITE_VALUES[source_row["Target Decision"]],
                ) or card
                decision_written = True
                updated += 1
                row["Apply Status"] = "UPDATED"
                if args.sleep:
                    time.sleep(args.sleep)
                after_values = field_values(after_card)
                row["Decision After"] = display_value(first_value(after_values, DECISION_FIELD_IDS))
                row["Card Status After"] = "Completed" if after_card.get("finished_at") else "Open"
                row["Card Phase After"] = (after_card.get("current_phase") or {}).get("name") or ""
        except Exception as exc:
            errors += 1
            row["Apply Status"] = (
                "ERROR - DECISION UPDATED, CLOSE FAILED"
                if decision_written and source_row.get("Cleanup Action") == CLOSE_ACTION
                else "ERROR"
            )
            row["Error"] = str(exc)
        results.append(row)
        print(f"  {index}/{len(rows)} card {card_id}: {row['Apply Status']}")

    output = Path(args.output).resolve()
    write_csv(output, results, APPLY_COLUMNS)
    print("")
    print(f"Decisions updated: {updated}")
    print(f"Stale review tasks closed: {closed}")
    print(f"Already completed: {already_completed}")
    print(f"Skipped (changed or needs manual review): {conflicts}")
    print(f"Errors: {errors}")
    print(f"Update report: {output}")
    print(f"Update report SHA-256: {sha256_file(output)}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pipe-id", default=DEFAULT_PIPE_ID, help=f"Pipefy board ID. Default: {DEFAULT_PIPE_ID}.")
    parser.add_argument(
        "--pipe-report-id",
        default=None,
        help=f"Saved Pipefy report ID. Creative default: {DEFAULT_PIPE_REPORT_ID}.",
    )
    parser.add_argument("--source-xlsx", help="Optional existing Pipefy XLSX export; skips the export API call.")
    parser.add_argument("--output", default=DEFAULT_OUTPUT_CSV, help="CSV report path.")
    parser.add_argument("--from-report", help="Exact approved candidate CSV to apply.")
    parser.add_argument("--apply", action="store_true", help="Apply only rows from --from-report.")
    parser.add_argument("--yes", action="store_true", help="Skip the CLI row-count confirmation (browser already confirms).")
    parser.add_argument("--sleep", type=float, default=0.35, help="Seconds between Pipefy mutations.")
    parser.add_argument("--progress-every", type=int, default=50, help="Unique-proof progress interval; 0 disables.")
    parser.add_argument("--max-proofs", type=int, default=0, help="Optional unique-proof limit for smoke tests; 0 checks all.")
    parser.add_argument("--proof-workers", type=int, default=4, help="Concurrent Ziflow proof reads (1-8).")
    parser.add_argument("--parent-batch-size", type=int, default=25, help="Representative parent-card reads per Pipefy GraphQL request (1-50).")
    parser.add_argument("--export-timeout", type=float, default=300, help="Seconds to wait for Pipefy report export.")
    parser.add_argument("--poll-interval", type=float, default=2, help="Seconds between Pipefy export status checks.")
    args = parser.parse_args()
    if not str(args.pipe_id).isdigit():
        parser.error("--pipe-id must contain digits only.")
    if args.pipe_report_id and not str(args.pipe_report_id).isdigit():
        parser.error("--pipe-report-id must contain digits only.")
    if min(args.progress_every, args.max_proofs, args.sleep, args.export_timeout, args.poll_interval) < 0:
        parser.error("Progress, limits, timing, and sleep values cannot be negative.")
    if not 1 <= args.proof_workers <= 8:
        parser.error("--proof-workers must be between 1 and 8.")
    if not 1 <= args.parent_batch_size <= 50:
        parser.error("--parent-batch-size must be between 1 and 50.")
    if args.apply and not args.from_report:
        parser.error("--apply requires --from-report; live rescans are not allowed.")
    if args.from_report and not args.apply:
        parser.error("--from-report is only valid with --apply.")
    if args.apply and (args.source_xlsx or args.pipe_report_id):
        parser.error("--source-xlsx and --pipe-report-id are report-generation options, not apply options.")
    return args


def main() -> None:
    args = parse_args()
    if args.apply:
        apply_report(args)
    else:
        scan(args)


if __name__ == "__main__":
    main()
