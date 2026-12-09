from academics.models import Division, Subject, TimetableSlot


def validate_timetable_completeness(timetable):
    """
    Validates that a Timetable satisfies weekly lecture, tutorial, and practical
    slot counts for its target divisions and program subjects.
    """
    slots = list(
        TimetableSlot.objects.filter(timetable=timetable).select_related("division", "subject")
    )
    division_ids = {s.division_id for s in slots}
    if division_ids:
        divisions = list(Division.objects.filter(id__in=division_ids).order_by("name"))
    else:
        divisions = list(Division.objects.filter(semester=timetable.semester).order_by("name"))

    subjects = list(timetable.semester.subjects.filter(program=timetable.semester.program).order_by("code"))

    counts = {}
    for s in slots:
        key = (s.division_id, s.subject_id, s.session_type)
        counts[key] = counts.get(key, 0) + 1

    total_required = 0
    total_scheduled = len(slots)
    issues = []

    for div in divisions:
        for subj in subjects:
            req_lec = getattr(subj, "weekly_lectures", 0) or 0
            req_tut = getattr(subj, "weekly_tutorials", 0) or 0
            req_prac = getattr(subj, "weekly_practicals", 0) or 0

            total_required += req_lec + req_tut + req_prac

            act_lec = counts.get((div.id, subj.id, "LECTURE"), 0)
            act_tut = counts.get((div.id, subj.id, "TUTORIAL"), 0)
            act_prac = counts.get((div.id, subj.id, "PRACTICAL"), 0)

            missing_parts = []
            if act_lec < req_lec:
                missing_parts.append(f"Lectures {act_lec}/{req_lec}")
            if act_tut < req_tut:
                missing_parts.append(f"Tutorials {act_tut}/{req_tut}")
            if act_prac < req_prac:
                missing_parts.append(f"Practicals {act_prac}/{req_prac}")

            if missing_parts:
                issues.append(f"{div.name} - {subj.code} ({subj.name}): {', '.join(missing_parts)}")

    return {
        "is_complete": len(issues) == 0,
        "total_required": total_required,
        "total_scheduled": total_scheduled,
        "issues": issues,
    }
