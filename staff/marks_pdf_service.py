"""
Adaptable PDF marksheet extraction, student matching, and validation service.
Uses pdfplumber for text-based PDF table and line extraction.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, BinaryIO

import pdfplumber

from academics.models import ExamSchedule, StudentMark
from accounts.models import StudentProfile

MAX_PDF_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB

_ROLL_HEADERS = ("roll", "roll no", "roll number", "roll_no", "seat", "enrollment", "student code", "code")
_NAME_HEADERS = ("name", "student name", "student", "full name", "candidate")
_MARKS_HEADERS = ("obtained", "marks obtained", "marks", "score", "total", "got")
_MAX_HEADERS = ("max", "max marks", "maximum", "out of")
_SUBJECT_HEADERS = ("subject", "subject code", "sub code", "course")
_REMARKS_HEADERS = ("remark", "remarks", "status", "result", "grade")


def validate_pdf_upload(uploaded_file) -> str | None:
    """Returns an error message string if invalid, else None."""
    if not uploaded_file:
        return "Please select a PDF file to upload."
    name = (getattr(uploaded_file, "name", "") or "").lower()
    if not name.endswith(".pdf"):
        return "Only PDF (.pdf) files are allowed."
    size = getattr(uploaded_file, "size", 0) or 0
    if size <= 0:
        return "The uploaded PDF file is empty."
    if size > MAX_PDF_SIZE_BYTES:
        return "PDF file size exceeds the 10 MB limit."
    pos = uploaded_file.tell() if hasattr(uploaded_file, "tell") else None
    header = uploaded_file.read(5)
    if pos is not None and hasattr(uploaded_file, "seek"):
        uploaded_file.seek(pos)
    if not header or not header.startswith(b"%PDF-"):
        return "The uploaded file is not a valid PDF document."
    return None


def _match_header_index(headers: list[str], candidates: tuple[str, ...]) -> int | None:
    for idx, raw in enumerate(headers):
        h = (raw or "").strip().lower()
        for c in candidates:
            if c in h:
                return idx
    return None


def _parse_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s or s.upper() in ("AB", "ABS", "ABSENT", "-", "N/A"):
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return Decimal(m.group(0))
    except InvalidOperation:
        return None


def extract_metadata_from_pdf(file_obj: BinaryIO) -> dict[str, str]:
    """
    Conservatively extracts academic metadata from the first page text of a PDF:
    programme, semester, division, subject, and import_name.
    Returns empty strings for any field that is missing or not clearly labeled.
    """
    meta = {
        "programme": "",
        "semester": "",
        "division": "",
        "subject": "",
        "import_name": "",
    }
    try:
        pos = file_obj.tell() if hasattr(file_obj, "tell") else None
        with pdfplumber.open(file_obj) as pdf:
            if not pdf.pages:
                return meta
            text = pdf.pages[0].extract_text() or ""
        if pos is not None and hasattr(file_obj, "seek"):
            file_obj.seek(pos)
    except Exception:
        return meta

    patterns = {
        "programme": r"(?:programme|program)\s*[:\-]\s*([^\n,|]+)",
        "semester": r"(?:semester|sem)\s*[:\-]?\s*(\d{1,2})\b",
        "division": r"(?:division|div)\s*[:\-]?\s*([A-Za-z0-9]{1,4})\b",
        "subject": r"(?:subject|sub(?:ject)?\s*code)\s*[:\-]\s*([^\n,|]+)",
        "import_name": r"(?:examination|exam(?:\s*name)?|test|assessment)\s*[:\-]\s*([^\n,|]+)",
    }
    for key, pat in patterns.items():
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            meta[key] = m.group(1).strip()
    return meta


def extract_raw_rows_from_pdf(file_obj: BinaryIO) -> tuple[list[dict[str, str]], list[str]]:
    """
    Extracts candidate mark rows from a PDF using pdfplumber tables first,
    falling back to whitespace/delimiter line parsing when no table is detected.
    Returns (rows, warnings).
    """
    rows: list[dict[str, str]] = []
    warnings: list[str] = []

    try:
        with pdfplumber.open(file_obj) as pdf:
            if not pdf.pages:
                return [], ["PDF contains no pages."]

            for page_idx, page in enumerate(pdf.pages, start=1):
                tables = page.extract_tables() or []
                page_rows_found = False

                for table in tables:
                    if not table or len(table) < 2:
                        continue
                    header_row = [str(c or "").strip() for c in table[0]]
                    roll_idx = _match_header_index(header_row, _ROLL_HEADERS)
                    name_idx = _match_header_index(header_row, _NAME_HEADERS)
                    marks_idx = _match_header_index(header_row, _MARKS_HEADERS)
                    max_idx = _match_header_index(header_row, _MAX_HEADERS)
                    subj_idx = _match_header_index(header_row, _SUBJECT_HEADERS)
                    rem_idx = _match_header_index(header_row, _REMARKS_HEADERS)

                    if roll_idx is None and name_idx is None:
                        continue
                    if marks_idx is None:
                        continue

                    for data_row in table[1:]:
                        if not data_row or not any(str(c or "").strip() for c in data_row):
                            continue
                        def _get(idx: int | None) -> str:
                            if idx is None or idx >= len(data_row):
                                return ""
                            return str(data_row[idx] or "").strip()

                        rows.append(
                            {
                                "roll_number": _get(roll_idx),
                                "student_name": _get(name_idx),
                                "marks_obtained": _get(marks_idx),
                                "max_marks": _get(max_idx),
                                "subject": _get(subj_idx),
                                "remarks": _get(rem_idx),
                                "source_page": str(page_idx),
                            }
                        )
                        page_rows_found = True

                if not page_rows_found:
                    text = page.extract_text() or ""
                    for line in text.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        # Match patterns like: "101  Aarav Sharma  42" or "101, Aarav Sharma, 42.5"
                        m = re.match(
                            r"^([A-Za-z0-9\-/]+)\s+([A-Za-z][A-Za-z .'\-]+?)\s+(\d+(?:\.\d+)?|AB|ABS|ABSENT)(?:\s*/\s*(\d+(?:\.\d+)?))?$",
                            line,
                            re.IGNORECASE,
                        )
                        if m:
                            rows.append(
                                {
                                    "roll_number": m.group(1).strip(),
                                    "student_name": m.group(2).strip(),
                                    "marks_obtained": m.group(3).strip(),
                                    "max_marks": (m.group(4) or "").strip(),
                                    "subject": "",
                                    "remarks": "",
                                    "source_page": str(page_idx),
                                }
                            )
    except Exception as exc:
        return [], [f"Could not parse PDF file: {type(exc).__name__}"]

    if not rows:
        warnings.append(
            "No structured marks rows could be extracted. Ensure the PDF is text-based (not a scanned image) "
            "and contains columns for Roll Number / Name and Marks."
        )
    return rows, warnings


def _normalize_name(value: str | None) -> str:
    """Case-insensitive name normalization: trims and collapses multiple spaces."""
    return " ".join((value or "").strip().lower().split())


def match_and_validate_rows(
    raw_rows: list[dict[str, str]],
    exam_schedule: ExamSchedule | None = None,
    division=None,
) -> list[dict[str, Any]]:
    """
    Matches extracted rows against active StudentProfiles strictly assigned to
    the selected division (and exam schedule's semester when present).
    Strictly requires BOTH roll number (or student code) AND normalized full name
    to match for automatic selection. Never auto-selects on partial or ambiguous matches.
    """
    students_qs = StudentProfile.objects.select_related("user", "division", "division__semester")
    if division is not None:
        students_qs = students_qs.filter(division=division)
    elif exam_schedule and exam_schedule.examination and exam_schedule.examination.semester_id:
        students_qs = students_qs.filter(
            division__semester_id=exam_schedule.examination.semester_id
        )
    students = list(students_qs)

    by_roll: dict[str, list[StudentProfile]] = {}
    by_code: dict[str, list[StudentProfile]] = {}
    by_name: dict[str, list[StudentProfile]] = {}
    for s in students:
        if s.roll_number:
            key = str(s.roll_number).strip().lower()
            by_roll.setdefault(key, []).append(s)
        if s.student_code:
            key = str(s.student_code).strip().lower()
            by_code.setdefault(key, []).append(s)
        if s.user:
            full = _normalize_name(f"{s.user.first_name} {s.user.last_name}")
            if full:
                by_name.setdefault(full, []).append(s)

    existing_map = (
        {
            str(m.student_id): m
            for m in StudentMark.objects.filter(exam_schedule=exam_schedule)
        }
        if exam_schedule is not None
        else {}
    )

    max_marks = Decimal(str(exam_schedule.max_marks or 100)) if exam_schedule is not None else Decimal("100")
    seen_student_ids: set[str] = set()
    preview_rows: list[dict[str, Any]] = []

    for idx, row in enumerate(raw_rows):
        roll = (row.get("roll_number") or "").strip()
        name = (row.get("student_name") or "").strip()
        norm_roll = roll.lower()
        norm_name = _normalize_name(name)
        raw_marks = (row.get("marks_obtained") or "").strip()
        remarks = (row.get("remarks") or "").strip()

        roll_matches: list[StudentProfile] = []
        if norm_roll:
            seen_cand_ids: set[str] = set()
            for cand in by_roll.get(norm_roll, []) + by_code.get(norm_roll, []):
                if str(cand.id) not in seen_cand_ids:
                    seen_cand_ids.add(str(cand.id))
                    roll_matches.append(cand)
        name_matches = by_name.get(norm_name, []) if norm_name else []

        matched: StudentProfile | None = None
        issues: list[str] = []

        if not roll and not name:
            issues.append("missing_student")
        else:
            roll_ids = {str(s.id) for s in roll_matches}
            name_ids = {str(s.id) for s in name_matches}
            both_matches = [s for s in roll_matches if str(s.id) in name_ids]

            if len(both_matches) == 1:
                matched = both_matches[0]
            elif len(both_matches) > 1:
                issues.append("ambiguous_match")
            elif roll_matches and norm_name:
                issues.append("roll_name_mismatch")
            elif roll_matches and not norm_name:
                issues.append("roll_name_mismatch")
            elif name_matches:
                issues.append("name_roll_mismatch")
            else:
                issues.append("unmatched_student")

        is_absent = raw_marks.upper() in ("AB", "ABS", "ABSENT")
        parsed_marks = Decimal("0.00") if is_absent else _parse_decimal(raw_marks)

        if matched:
            sid = str(matched.id)
            if sid in seen_student_ids:
                issues.append("duplicate_in_pdf")
            seen_student_ids.add(sid)
            if sid in existing_map:
                issues.append("existing_mark")

        if not is_absent:
            if parsed_marks is None:
                issues.append("invalid_marks")
            elif parsed_marks < Decimal("0"):
                issues.append("invalid_marks")
            elif parsed_marks > max_marks:
                issues.append("exceeds_max")

        preview_rows.append(
            {
                "index": idx,
                "roll_number": roll,
                "student_name": name,
                "matched_student_id": str(matched.id) if matched else "",
                "matched_student_label": (
                    f"{matched.roll_number or matched.student_code} - {matched.user.get_full_name() or matched.user.username}"
                    if matched and matched.user
                    else ""
                ),
                "marks_obtained": "0.00" if is_absent else (str(parsed_marks) if parsed_marks is not None else raw_marks),
                "max_marks": str(max_marks),
                "is_absent": is_absent,
                "remarks": remarks,
                "existing_marks": str(existing_map[str(matched.id)].marks_obtained) if matched and str(matched.id) in existing_map else "",
                "issues": issues,
                "has_blocking_error": any(
                    i in (
                        "missing_student",
                        "unmatched_student",
                        "roll_name_mismatch",
                        "name_roll_mismatch",
                        "ambiguous_match",
                        "duplicate_in_pdf",
                        "invalid_marks",
                        "exceeds_max",
                    )
                    for i in issues
                ),
            }
        )

    return preview_rows
