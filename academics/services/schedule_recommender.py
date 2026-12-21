"""
Deterministic Smart Schedule Recommendation Engine for SMART-TIME AI.

Analyzes ProgramScheduleConfig and curriculum Subject workloads to compute
explainable, non-destructive schedule recommendations (start/end time, lunch,
slot granularity, duration compatibility, and weekly capacity).
"""

from datetime import datetime, timedelta
import math
from typing import Any, Dict, List, Optional


def _parse_hhmm(val: Any, fallback: str) -> datetime:
    s = str(val or fallback).strip()
    if len(s) == 5:
        s = f"{s}:00"
    try:
        return datetime.strptime(s[:8], "%H:%M:%S")
    except ValueError:
        return datetime.strptime(fallback, "%H:%M:%S")


def compute_schedule_recommendations(
    program=None,
    daily_start_time: str = "09:00:00",
    daily_end_time: str = "16:00:00",
    period_duration_minutes: int = 60,
    working_days: Optional[List[str]] = None,
    lunch_enabled: bool = True,
    lunch_start_time: str = "13:00:00",
    lunch_end_time: str = "14:00:00",
) -> Dict[str, Any]:
    """
    Compute schedule recommendations and capacity diagnostics from actual
    program/curriculum data without modifying any database records.
    """
    days = working_days or ["MON", "TUE", "WED", "THU", "FRI", "SAT"]
    num_days = max(1, len(days))
    period_mins = max(15, int(period_duration_minutes or 60))

    start_dt = _parse_hhmm(daily_start_time, "09:00:00")
    end_dt = _parse_hhmm(daily_end_time, "16:00:00")
    lunch_s = _parse_hhmm(lunch_start_time, "13:00:00")
    lunch_e = _parse_hhmm(lunch_end_time, "14:00:00")

    # 1. Inspect curriculum durations & required weekly minutes
    required_weekly_minutes = 0
    practical_durations: List[int] = []
    if program is not None:
        from academics.models import Subject
        subjects = Subject.objects.filter(program=program)
        for subj in subjects:
            lec_count = int(getattr(subj, "weekly_lectures", 0) or 0)
            prac_count = int(getattr(subj, "weekly_practicals", 0) or 0)
            prac_dur = int(getattr(subj, "practical_duration_minutes", 60) or 60)
            required_weekly_minutes += lec_count * period_mins
            if prac_count > 0:
                practical_durations.append(prac_dur)
                required_weekly_minutes += prac_count * prac_dur

    # 2. Compute usable slots per day under current grid
    usable_slots_per_day = 0
    lunch_overlapping_slots = 0
    cur = start_dt
    step = timedelta(minutes=period_mins)
    while cur + step <= end_dt:
        slot_end = cur + step
        overlaps_lunch = lunch_enabled and (cur < lunch_e and slot_end > lunch_s)
        if overlaps_lunch:
            lunch_overlapping_slots += 1
        else:
            usable_slots_per_day += 1
        cur = slot_end

    available_weekly_minutes = usable_slots_per_day * period_mins * num_days

    # 3. Granularity recommendation (support 60, 90, 120, 180 min)
    all_durations = [period_mins] + practical_durations
    recommended_granularity = period_mins
    for d in all_durations:
        recommended_granularity = math.gcd(recommended_granularity, d)
    if recommended_granularity not in (15, 30, 60):
        recommended_granularity = 30 if any(d % 60 != 0 for d in all_durations) else 60

    recommendations: List[Dict[str, Any]] = []
    warnings: List[str] = []

    if recommended_granularity != period_mins:
        recommendations.append({
            "key": "period_duration_minutes",
            "label": "Slot Granularity",
            "current": f"{period_mins} min",
            "recommended": f"{recommended_granularity} min",
            "value": str(recommended_granularity),
            "reason": f"Curriculum includes {sorted(set(practical_durations))} min practicals; {recommended_granularity}-min granularity avoids rounding.",
        })

    # 4. Grid / Lunch alignment check
    if lunch_enabled and lunch_overlapping_slots > 1:
        aligned_start = lunch_s
        while aligned_start - step >= start_dt.replace(hour=7, minute=0):
            if aligned_start <= start_dt:
                break
            aligned_start -= step
        rec_start = aligned_start.strftime("%H:%M")
        warnings.append(
            f"Current start ({start_dt.strftime('%H:%M')}) causes {lunch_overlapping_slots} slots to overlap lunch ({lunch_s.strftime('%H:%M')}-{lunch_e.strftime('%H:%M')})."
        )
        recommendations.append({
            "key": "daily_start_time",
            "label": "Daily Start Time",
            "current": start_dt.strftime("%H:%M"),
            "recommended": rec_start,
            "value": rec_start,
            "reason": "Aligns teaching periods cleanly with the lunch boundary.",
        })

    if required_weekly_minutes > 0 and available_weekly_minutes < required_weekly_minutes:
        deficit_mins = required_weekly_minutes - available_weekly_minutes
        warnings.append(
            f"Weekly capacity ({available_weekly_minutes // 60}h) is below curriculum requirement ({required_weekly_minutes // 60}h) by {math.ceil(deficit_mins / 60)}h."
        )
        extra_per_day = math.ceil(deficit_mins / (num_days * period_mins)) * period_mins
        rec_end = (end_dt + timedelta(minutes=extra_per_day)).strftime("%H:%M")
        recommendations.append({
            "key": "daily_end_time",
            "label": "Daily End Time",
            "current": end_dt.strftime("%H:%M"),
            "recommended": rec_end,
            "value": rec_end,
            "reason": "Adds sufficient daily capacity to cover all required curriculum hours.",
        })

    if program is None or required_weekly_minutes == 0:
        status_message = "Curriculum-based recommendations are unavailable (no curriculum subjects configured yet)."
    elif not lunch_enabled:
        status_message = "No lunch break configured; lunch alignment was not evaluated."
    elif not recommendations and not warnings:
        status_message = "Current schedule configuration aligns cleanly with curriculum requirements and lunch boundaries."
    else:
        status_message = ""

    return {
        "usable_slots_per_day": usable_slots_per_day,
        "available_weekly_minutes": available_weekly_minutes,
        "required_weekly_minutes": required_weekly_minutes,
        "recommended_granularity": recommended_granularity,
        "recommendations": recommendations,
        "warnings": warnings,
        "status_message": status_message,
    }
