from django.db import transaction


def check_academic_dependencies(obj):
    """
    Returns a list of human-readable dependency descriptions preventing safe deletion.
    """
    deps = []
    model_name = obj.__class__.__name__

    checks = {
        "Department": [("programs", "program(s)"), ("teachers", "teacher(s)")],
        "Program": [("semesters", "semester(s)"), ("subjects", "subject(s)")],
        "Semester": [("divisions", "division(s)"), ("timetables", "timetable(s)"), ("examinations", "examination(s)")],
        "Division": [("batches", "practical batch(es)"), ("students", "student(s)"), ("timetable_slots", "timetable slot(s)"), ("teacher_subjects", "teacher assignment(s)")],
        "PracticalBatch": [("students", "student(s)"), ("timetable_slots", "timetable slot(s)")],
        "Subject": [("timetable_slots", "timetable slot(s)"), ("teacher_subjects", "teacher assignment(s)"), ("exam_schedules", "exam schedule(s)"), ("student_marks", "student mark(s)")],
    }

    for rel_name, label in checks.get(model_name, []):
        rel = getattr(obj, rel_name, None)
        if rel is not None:
            cnt = rel.count()
            if cnt > 0:
                deps.append(f"{cnt} {label}")
    return deps


def safe_delete_academic_record(obj):
    """
    Deletes obj inside transaction.atomic() only if zero dependencies exist.
    Returns (deleted: bool, message: str).
    """
    model_name = obj.__class__.__name__
    label = str(obj)
    with transaction.atomic():
        deps = check_academic_dependencies(obj)
        if deps:
            return False, f"Cannot delete {model_name} '{label}': linked to {', '.join(deps)}."
        obj.delete()
        return True, f"{model_name} '{label}' deleted successfully."
