"""
Centralized Gemini AI Intelligence Service for the Staff Portal.

Architecture:
  Django data access (real DB aggregates only; never invents metrics)
    -> Sanitized summary payload (no student PII, no API keys)
    -> Existing llm_provider.call_llm_json()
    -> Structured {summary, facts, recommendations, ai_enabled, error}
"""

from typing import Any, Dict, List

from django.db.models import Count

from academics.models import (
    Classroom,
    Examination,
    Laboratory,
    StudentMark,
    TeacherLeave,
    TeacherSubstitution,
    Timetable,
    TimetableSlot,
)
from academics.services.llm_provider import LLMProviderError, call_llm_json, is_llm_configured
from accounts.models import StudentProfile, TeacherProfile


SYSTEM_PROMPT = (
    "You are an academic operations assistant for SMART-TIME AI. "
    "You will receive verified JSON metrics calculated by Django. "
    "NEVER invent numbers, percentages, grades, names, or counts. "
    "Clearly distinguish facts from suggestions. "
    "Respond ONLY as a JSON object with keys: "
    '{"summary": "<concise paragraph>", "recommendations": ["<actionable suggestion>", ...]}.'
)


def gather_staff_metrics() -> Dict[str, Any]:
    """Compute real, sanitized database metrics (no student PII)."""
    published_tt_count = Timetable.objects.filter(status=Timetable.Status.PUBLISHED).count()
    draft_tt_count = Timetable.objects.filter(status=Timetable.Status.DRAFT).count()
    active_teachers = TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE).count()
    active_students = StudentProfile.objects.filter(status=StudentProfile.Status.ACTIVE).count()
    pending_leaves = TeacherLeave.objects.filter(status=TeacherLeave.Status.PENDING).count()
    confirmed_subs = TeacherSubstitution.objects.filter(status=TeacherSubstitution.Status.CONFIRMED).count()
    published_exams = Examination.objects.filter(status=Examination.Status.PUBLISHED).count()
    published_marks = StudentMark.objects.filter(status=StudentMark.Status.PUBLISHED).count()
    classrooms = Classroom.objects.count()
    laboratories = Laboratory.objects.count()

    # Teacher workload distribution (published slots only)
    load_rows = list(
        TimetableSlot.objects.filter(timetable__status=Timetable.Status.PUBLISHED)
        .values("teacher__employee_code")
        .annotate(slot_count=Count("id"))
        .order_by("-slot_count")[:10]
    )

    return {
        "published_timetables": published_tt_count,
        "draft_timetables": draft_tt_count,
        "active_teachers": active_teachers,
        "active_students": active_students,
        "classrooms": classrooms,
        "laboratories": laboratories,
        "pending_leaves": pending_leaves,
        "confirmed_substitutions": confirmed_subs,
        "published_examinations": published_exams,
        "published_marks_count": published_marks,
        "top_teacher_loads": [
            {"employee_code": r["teacher__employee_code"], "slots": r["slot_count"]}
            for r in load_rows
            if r["teacher__employee_code"]
        ],
    }


def resolve_ai_context(raw_context: str) -> str:
    """Map a Staff page key or pathname to a supported module context."""
    val = (raw_context or "").strip().lower()
    if "substitut" in val:
        return "substitutions"
    if "mark" in val or "exam" in val:
        return "marks"
    if "report" in val:
        return "reports"
    if "teacher" in val:
        return "teachers"
    if "timetable" in val or "reschedul" in val or "conflict" in val:
        return "timetables"
    return "dashboard"


def _facts_from_metrics(m: Dict[str, Any], context: str = "dashboard") -> List[str]:
    base = [
        f"Timetables: {m['published_timetables']} published, {m['draft_timetables']} draft.",
        f"People: {m['active_teachers']} active teachers, {m['active_students']} active students.",
        f"Resources: {m['classrooms']} classrooms, {m['laboratories']} laboratories.",
        f"Operations: {m['pending_leaves']} pending leaves, {m['confirmed_substitutions']} confirmed substitutions.",
        f"Academics: {m['published_examinations']} published exams, {m['published_marks_count']} published marks.",
    ]
    if context == "timetables":
        return [base[0], base[2], base[3]]
    if context == "teachers":
        loads = ", ".join(f"{r['employee_code']} ({r['slots']})" for r in m["top_teacher_loads"][:5])
        return [base[1], base[3], f"Top published teacher loads: {loads or 'none'}."]
    if context == "marks":
        return [base[4], base[1]]
    if context == "reports":
        return [base[0], base[4], base[2]]
    if context == "substitutions":
        return [base[3], base[1], base[0]]
    return base


def analyze_staff_metrics(question: str = "", context: str = "dashboard") -> Dict[str, Any]:
    """
    Generate verified page-scoped facts + optional Gemini summary/recommendations.
    Never fails silently with invented metrics when Gemini is unavailable.
    """
    ctx_key = resolve_ai_context(context)
    metrics = gather_staff_metrics()
    facts = _facts_from_metrics(metrics, ctx_key)

    if not is_llm_configured():
        return {
            "context": ctx_key,
            "summary": f"AI summary for {ctx_key} is currently unavailable because no LLM provider is configured. Verified metrics are shown below.",
            "facts": facts,
            "recommendations": [],
            "metrics": metrics,
            "ai_enabled": False,
            "error": None,
        }

    prompt_parts = [
        f"Current Staff module context: {ctx_key}",
        f"Verified metrics JSON:\n{metrics}",
    ]
    if (question or "").strip():
        prompt_parts.append(f"Staff question: {question.strip()[:500]}")
    else:
        prompt_parts.append(
            f"Provide a concise summary focused on the '{ctx_key}' module and up to 4 actionable recommendations."
        )

    try:
        parsed = call_llm_json(SYSTEM_PROMPT, "\n\n".join(prompt_parts))
        summary = str(parsed.get("summary") or "").strip()
        recs_raw = parsed.get("recommendations")
        recommendations = (
            [str(r).strip() for r in recs_raw if str(r).strip()][:5]
            if isinstance(recs_raw, list)
            else []
        )
        if not summary:
            raise ValueError("Missing summary in AI response")
        return {
            "context": ctx_key,
            "summary": summary,
            "facts": facts,
            "recommendations": recommendations,
            "metrics": metrics,
            "ai_enabled": True,
            "error": None,
        }
    except (LLMProviderError, ValueError, TypeError) as exc:
        return {
            "context": ctx_key,
            "summary": "AI explanation could not be generated right now. Verified backend metrics remain accurate below.",
            "facts": facts,
            "recommendations": [],
            "metrics": metrics,
            "ai_enabled": False,
            "error": str(exc),
        }
