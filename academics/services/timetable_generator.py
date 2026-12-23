"""
Timetable Generation Service for SMART-TIME-AI (Phase 7).
Orchestrates database extraction, session expansion, CP-SAT solver execution,
and atomic timetable persistence with conflict checking.
"""

from datetime import date
import math
from typing import Any, Dict, List, Optional
from django.db import models, transaction
from django.db.models import Max

from academics.models import (
    Classroom,
    Division,
    Laboratory,
    Semester,
    Subject,
    TeacherAvailability,
    TeacherLeave,
    TeacherSubject,
    Timetable,
    TimetableConflict,
    TimetableSlot,
)
from academics.services.conflict_detection import ConflictDetectionService
from academics.services.timetable_solver import (
    SolverConfig,
    TimetableSolver,
    extract_leave_days,
)


class TimetableGenerationService:
    """
    Orchestration service to generate complete, constraint-compliant academic timetables.
    """

    def __init__(
        self,
        semester_id: Any,
        academic_year: str,
        created_by: Any = None,
        config: Optional[SolverConfig] = None,
        constraints: Optional[List[Any]] = None,
        division_id: Optional[Any] = None,
        effective_start_date: Optional[date] = None,
        effective_end_date: Optional[date] = None,
    ):
        self.semester_id = semester_id
        self.academic_year = str(academic_year).strip()
        self.created_by = created_by
        self.config = config or SolverConfig()
        self._has_explicit_config = config is not None
        self.constraints = constraints or []
        self.division_id = division_id
        self.effective_start_date = effective_start_date
        self.effective_end_date = effective_end_date

    def generate(self) -> Dict[str, Any]:
        """
        Loads academic data, expands required sessions, executes constraint solver,
        and saves generated timetable and slots atomically.
        """
        # 1. Load and validate Semester
        try:
            semester = Semester.objects.select_related("program").get(id=self.semester_id)
        except Semester.DoesNotExist:
            return {
                "status": TimetableSolver.STATUS_INFEASIBLE,
                "errors": [f"Semester with ID '{self.semester_id}' does not exist."],
                "conflicts": [],
            }

        prog_cfg = getattr(semester.program, "schedule_config", None)
        if prog_cfg is not None and not self._has_explicit_config:
            day_map = {
                "MON": "MONDAY",
                "TUE": "TUESDAY",
                "WED": "WEDNESDAY",
                "THU": "THURSDAY",
                "FRI": "FRIDAY",
                "SAT": "SATURDAY",
                "SUN": "SUNDAY",
            }
            mapped_days = [day_map.get(str(d).upper(), str(d).upper()) for d in (prog_cfg.working_days or [])]
            self.config = SolverConfig(
                days=mapped_days,
                daily_start_time=prog_cfg.daily_start_time.strftime("%H:%M:%S"),
                daily_end_time=prog_cfg.daily_end_time.strftime("%H:%M:%S"),
                slot_duration_minutes=prog_cfg.period_duration_minutes,
            )

        # 2. Load Divisions and Batches
        div_qs = Division.objects.filter(semester=semester)
        if self.division_id:
            div_qs = div_qs.filter(id=self.division_id)
        divisions = list(div_qs)
        if not divisions:
            return {
                "status": TimetableSolver.STATUS_INFEASIBLE,
                "errors": [f"No class divisions found for semester '{semester}'."],
                "conflicts": [],
            }

        if prog_cfg is not None:
            from types import SimpleNamespace

            restricted_intervals = []
            if prog_cfg.lunch_start and prog_cfg.lunch_end:
                restricted_intervals.append((
                    prog_cfg.lunch_start.strftime("%H:%M:%S"),
                    prog_cfg.lunch_end.strftime("%H:%M:%S"),
                ))
            for brk in (prog_cfg.break_intervals or []):
                if isinstance(brk, dict) and brk.get("start") and brk.get("end"):
                    s_t = brk["start"] if len(brk["start"]) == 8 else f"{brk['start']}:00"
                    e_t = brk["end"] if len(brk["end"]) == 8 else f"{brk['end']}:00"
                    restricted_intervals.append((s_t, e_t))
            for div in divisions:
                div_id_str = str(div.id)
                for day in self.config.days:
                    for start_str, end_str in restricted_intervals:
                        self.config.custom_constraints.append(
                            SimpleNamespace(
                                constraint_type="DIVISION_TIME_RESTRICTION",
                                target_id=div_id_str,
                                preferred_day=day,
                                preferred_start_time=start_str,
                                preferred_end_time=end_str,
                                mode="AVOID",
                                is_hard=True,
                                penalty_weight=100,
                            )
                        )

        # 3. Load Subjects assigned to this Semester (strict Semester.subjects scope)
        subjects = list(semester.subjects.filter(program=semester.program).order_by("code"))
        if not subjects:
            return {
                "status": TimetableSolver.STATUS_INFEASIBLE,
                "errors": [f"No subjects assigned to semester '{semester}'."],
                "conflicts": [],
            }

        subject_ids = [s.id for s in subjects]

        # 4. Load Qualified Teachers from TeacherSubject
        teacher_subject_qs = TeacherSubject.objects.filter(
            subject_id__in=subject_ids
        ).select_related("teacher", "teacher__user", "subject")

        ts_by_subject: Dict[str, List[Any]] = {str(s.id): [] for s in subjects}
        qualified_teachers_by_subject: Dict[str, List[Any]] = {
            str(s.id): [] for s in subjects
        }
        all_assigned_teachers_dict: Dict[str, Any] = {}
        teacher_qualified_subjects: Dict[str, List[str]] = {}

        for ts in teacher_subject_qs:
            subj_id_str = str(ts.subject_id)
            teacher_id_str = str(ts.teacher_id)
            ts_by_subject.setdefault(subj_id_str, []).append(ts)
            qualified_teachers_by_subject.setdefault(subj_id_str, []).append(ts.teacher)
            all_assigned_teachers_dict[teacher_id_str] = ts.teacher
            teacher_qualified_subjects.setdefault(teacher_id_str, []).append(subj_id_str)

        # 5. Session Expansion
        # For every division and subject, expand weekly_lectures and weekly_practicals
        sessions_to_schedule: List[Dict[str, Any]] = []
        errors: List[str] = []
        conflicts: List[str] = []
        missing_teacher_subjects = set()

        for div in divisions:
            for subj in subjects:
                ts_list = ts_by_subject.get(str(subj.id), [])
                tier1 = [ts.teacher for ts in ts_list if ts.division_id == div.id and ts.academic_year == self.academic_year]
                tier2 = [ts.teacher for ts in ts_list if ts.division_id == div.id and not ts.academic_year]
                tier3 = [ts.teacher for ts in ts_list if ts.division_id is None and not ts.academic_year]
                div_eligible = tier1 or tier2 or tier3
                allowed_tids = [str(t.id) for t in div_eligible] if div_eligible else None
                weekly_lectures = subj.weekly_lectures or 0
                weekly_tutorials = getattr(subj, "weekly_tutorials", 0) or 0
                weekly_practicals = subj.weekly_practicals or 0

                # Validate qualified teacher exists if session count > 0
                if (weekly_lectures > 0 or weekly_tutorials > 0 or weekly_practicals > 0) and not qualified_teachers_by_subject.get(str(subj.id)):
                    if str(subj.id) not in missing_teacher_subjects:
                        missing_teacher_subjects.add(str(subj.id))
                        err_msg = (
                            f"No qualified teacher assigned via TeacherSubject for subject "
                            f"'{subj.code}' ({subj.name})."
                        )
                        errors.append(err_msg)

                # Expand Lectures (1 requirement per weekly lecture per division)
                for i in range(1, weekly_lectures + 1):
                    sessions_to_schedule.append(
                        {
                            "id": f"lec_{div.id}_{subj.id}_{i}",
                            "subject_id": str(subj.id),
                            "division_id": str(div.id),
                            "batch_id": None,
                            "session_type": "LECTURE",
                            "duration_slots": 1,
                            "allowed_teacher_ids": allowed_tids,
                        }
                    )

                # Expand Tutorials (1 requirement per weekly tutorial per division)
                for k in range(1, weekly_tutorials + 1):
                    sessions_to_schedule.append(
                        {
                            "id": f"tut_{div.id}_{subj.id}_{k}",
                            "subject_id": str(subj.id),
                            "division_id": str(div.id),
                            "batch_id": None,
                            "session_type": "TUTORIAL",
                            "duration_slots": 1,
                            "allowed_teacher_ids": allowed_tids,
                        }
                    )

                # Expand Practicals (1 requirement per weekly practical per batch, or per division if no batches)
                if weekly_practicals > 0:
                    slot_dur = max(1, self.config.slot_duration_minutes)
                    prac_dur_mins = getattr(subj, "practical_duration_minutes", None) or subj.duration_minutes
                    if prac_dur_mins:
                        prac_duration_slots = max(
                            1,
                            math.ceil(prac_dur_mins / slot_dur),
                        )
                    elif prog_cfg and getattr(prog_cfg, "default_practical_periods", None):
                        prac_duration_slots = max(1, int(prog_cfg.default_practical_periods))
                    else:
                        prac_duration_slots = 1
                    for j in range(1, weekly_practicals + 1):
                        sessions_to_schedule.append(
                            {
                                "id": f"prac_{div.id}_{subj.id}_{j}",
                                "subject_id": str(subj.id),
                                "division_id": str(div.id),
                                "batch_id": None,
                                "session_type": "PRACTICAL",
                                "duration_slots": prac_duration_slots,
                                "allowed_teacher_ids": allowed_tids,
                            }
                        )

        if errors:
            return {
                "status": TimetableSolver.STATUS_INFEASIBLE,
                "errors": errors,
                "conflicts": conflicts,
            }

        if not sessions_to_schedule:
            return {
                "status": TimetableSolver.STATUS_INFEASIBLE,
                "errors": ["No academic sessions required to schedule (all subjects have 0 lectures and practicals)."],
                "conflicts": [],
            }

        # 6-7. Load Teachers, Rooms, and Divisions/Batches
        teachers_data, rooms_data, divisions_data = self._load_solver_resources(
            divisions=divisions,
            all_assigned_teachers_dict=all_assigned_teachers_dict,
            teacher_qualified_subjects=teacher_qualified_subjects,
        )

        # 8. Build Solver Input & Execute Solver
        solver_input = {
            "divisions": divisions_data,
            "teachers": teachers_data,
            "rooms": rooms_data,
            "sessions_to_schedule": sessions_to_schedule,
            "constraints": self.constraints,
        }

        solver = TimetableSolver(config=self.config)
        solver_result = solver.solve(solver_input)

        if solver_result.get("status") not in (
            TimetableSolver.STATUS_FEASIBLE,
            TimetableSolver.STATUS_OPTIMAL,
        ):
            status_val = solver_result.get("status", TimetableSolver.STATUS_INFEASIBLE)
            diagnostics = self._build_infeasibility_diagnostics(solver_input=solver_input, status=status_val)
            return {
                "status": status_val,
                "errors": solver_result.get("errors", ["Timetable generation is infeasible."]),
                "conflicts": solver_result.get("conflicts", []),
                "diagnostics": diagnostics,
            }

        # 9. Atomic Database Persistence (Timetable + TimetableSlots + Conflict Detection)
        persisted = self._persist_draft_timetable(semester=semester, solver_result=solver_result)
        if "quality_score" in solver_result:
            persisted["quality_score"] = solver_result["quality_score"]
            persisted["quality_breakdown"] = solver_result.get("quality_breakdown", {})
        return persisted

    def _build_infeasibility_diagnostics(
        self,
        solver_input: Dict[str, Any],
        status: str,
    ) -> List[Dict[str, Any]]:
        """Builds evidence-backed diagnostic hints for unsuccessful solver outcomes."""
        if status == TimetableSolver.STATUS_MODEL_INVALID:
            return [{
                "code": "MODEL_INVALID",
                "severity": "ERROR",
                "message": "The solver model configuration was invalid.",
                "related_resource": "SolverConfig",
                "suggestion": "Verify schedule start/end times, period duration, and constraint definitions.",
                "confidence": "HIGH",
            }]
        if status == TimetableSolver.STATUS_UNKNOWN:
            return [{
                "code": "SOLVER_UNKNOWN",
                "severity": "WARNING",
                "message": "The solver could not find a solution within the configured time limit.",
                "related_resource": "TimetableSolver",
                "suggestion": "Increase solver time limit or relax soft/schedule constraints.",
                "confidence": "MEDIUM",
            }]

        diagnostics: List[Dict[str, Any]] = []
        teachers_raw = solver_input.get("teachers", [])
        teachers = teachers_raw.values() if isinstance(teachers_raw, dict) else teachers_raw
        sessions = solver_input.get("sessions", [])
        for t in teachers:
            t_id = t.get("id") if isinstance(t, dict) else (getattr(t, "id", None) or getattr(t, "teacher_id", None))
            t_name = t.get("name", t_id) if isinstance(t, dict) else getattr(t, "name", t_id)
            t_week_cap = t.get("max_periods_per_week") if isinstance(t, dict) else getattr(t, "max_periods_per_week", None)
            t_leaves = t.get("leave_days") if isinstance(t, dict) else getattr(t, "leave_days", None)
            t_unavail = t.get("unavailable_slots") if isinstance(t, dict) else getattr(t, "unavailable_slots", None)
            t_has_avail = t.get("has_recurring_unavailability", bool(t_unavail)) if isinstance(t, dict) else bool(t_unavail)
            t_has_pub = t.get("has_published_conflicts", False) if isinstance(t, dict) else False
            if t_week_cap is not None:
                eligible_periods = sum(
                    s.duration_slots for s in sessions if t_id in (getattr(s, "eligible_teacher_ids", None) or getattr(s, "eligible_teachers", None) or [])
                )
                if eligible_periods > 0 and t_week_cap < eligible_periods and all(
                    len(getattr(s, "eligible_teacher_ids", None) or getattr(s, "eligible_teachers", None) or []) == 1
                    for s in sessions if t_id in (getattr(s, "eligible_teacher_ids", None) or getattr(s, "eligible_teachers", None) or [])
                ):
                    diagnostics.append({
                        "code": "TEACHER_WORKLOAD_CAP",
                        "severity": "ERROR",
                        "message": f"Teacher '{t_name}' has weekly cap {t_week_cap} but requires {eligible_periods} periods.",
                        "related_resource": f"Teacher:{t_id}",
                        "suggestion": "Increase weekly workload cap or assign another eligible teacher.",
                        "confidence": "HIGH",
                    })
            if t_has_avail:
                diagnostics.append({
                    "code": "TEACHER_AVAILABILITY",
                    "severity": "WARNING",
                    "message": f"Teacher '{t_name}' has recurring weekly availability restrictions.",
                    "related_resource": f"Teacher:{t_id}",
                    "suggestion": "Review teacher recurring weekly availability settings.",
                    "confidence": "MEDIUM",
                })
            if t_has_pub:
                diagnostics.append({
                    "code": "TEACHER_PUBLISHED_CONFLICT",
                    "severity": "WARNING",
                    "message": f"Teacher '{t_name}' has existing PUBLISHED timetable commitments.",
                    "related_resource": f"Teacher:{t_id}",
                    "suggestion": "Avoid overlapping slots with this teacher's published timetable.",
                    "confidence": "MEDIUM",
                })

        if not diagnostics:
            diagnostics.append({
                "code": "COMBINED_CONSTRAINTS",
                "severity": "ERROR",
                "message": "The combined scheduling constraints (schedule boundaries, breaks, rooms, and teacher availability) could not be satisfied simultaneously.",
                "related_resource": "Semester",
                "suggestion": "Review lunch/break intervals, room availability, and teacher assignments.",
                "confidence": "LOW",
            })
        return diagnostics

    def _load_solver_resources(
        self,
        divisions: List[Division],
        all_assigned_teachers_dict: Dict[str, Any],
        teacher_qualified_subjects: Dict[str, List[str]],
    ):
        """Loads teacher availabilities/leaves, available rooms, and division/batch capacities."""
        from accounts.models import StudentProfile

        teachers_data: List[Dict[str, Any]] = []
        for t_id, t_profile in all_assigned_teachers_dict.items():
            availabilities = list(
                TeacherAvailability.objects.filter(teacher=t_profile, is_available=False)
            )
            # Cross-program/semester protection: treat external PUBLISHED slots as unavailable
            from types import SimpleNamespace
            target_sem_id = divisions[0].semester_id if divisions else None
            ext_pub_qs = TimetableSlot.objects.filter(
                timetable__status=Timetable.Status.PUBLISHED,
                teacher=t_profile,
            )
            if target_sem_id:
                ext_pub_qs = ext_pub_qs.exclude(timetable__semester_id=target_sem_id)
            pub_slots = list(ext_pub_qs)
            all_unavail = availabilities + [
                SimpleNamespace(day=ps.day, start_time=ps.start_time, end_time=ps.end_time)
                for ps in pub_slots
            ]
            # Regular timetable is a recurring weekly schedule; date-specific TeacherLeave
            # is handled separately via substitution and must not block recurring weekly generation.
            teachers_data.append(
                {
                    "id": t_id,
                    "name": t_profile.user.get_full_name() or t_profile.user.username,
                    "max_periods_per_day": t_profile.max_periods_per_day,
                    "max_periods_per_week": t_profile.max_periods_per_week,
                    "employee_code": t_profile.employee_code,
                    "qualified_subject_ids": teacher_qualified_subjects.get(t_id, []),
                    "has_recurring_unavailability": bool(availabilities),
                    "has_published_conflicts": bool(pub_slots),
                    "unavailable_slots": [
                        {
                            "day": a.day,
                            "start_time": str(a.start_time),
                            "end_time": str(a.end_time),
                        }
                        for a in all_unavail
                    ],
                    "leave_days": [],
                }
            )

        rooms_data: List[Dict[str, Any]] = []
        for cr in Classroom.objects.filter(status=Classroom.Status.AVAILABLE):
            rooms_data.append(
                {
                    "id": str(cr.id),
                    "name": f"{cr.building}-{cr.room_number}",
                    "room_type": "CLASSROOM",
                    "capacity": cr.capacity,
                    "status": cr.status,
                }
            )

        for lab in Laboratory.objects.filter(status=Laboratory.Status.AVAILABLE):
            rooms_data.append(
                {
                    "id": str(lab.id),
                    "name": f"{lab.building}-{lab.lab_number} ({lab.name})",
                    "room_type": "LABORATORY",
                    "capacity": lab.capacity,
                    "status": lab.status,
                }
            )

        divisions_data = []
        for d in divisions:
            div_student_count = StudentProfile.objects.filter(
                division=d,
                status=StudentProfile.Status.ACTIVE,
                user__is_active=True,
            ).count()
            divisions_data.append(
                {
                    "id": str(d.id),
                    "name": d.name,
                    "capacity": d.capacity,
                    "student_count": div_student_count,
                }
            )

        return teachers_data, rooms_data, divisions_data

    def _persist_draft_timetable(self, semester: Semester, solver_result: Dict[str, Any]) -> Dict[str, Any]:
        """Atomically creates a new GENERATED draft Timetable version with slots, history, and conflicts."""
        with transaction.atomic():
            max_version = (
                Timetable.objects.filter(
                    semester=semester,
                    academic_year=self.academic_year,
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_version = max_version + 1

            timetable = Timetable.objects.create(
                semester=semester,
                academic_year=self.academic_year,
                version=new_version,
                status=Timetable.Status.GENERATED,
                created_by=self.created_by,
            )

            slots_to_create = [
                TimetableSlot(
                    timetable=timetable,
                    division_id=a["division_id"],
                    subject_id=a["subject_id"],
                    teacher_id=a["teacher_id"],
                    classroom_id=a.get("classroom_id"),
                    laboratory_id=a.get("laboratory_id"),
                    day=a["day"],
                    start_time=a["start_time"],
                    end_time=a["end_time"],
                    session_type=a["session_type"],
                    status=TimetableSlot.Status.SCHEDULED,
                )
                for a in solver_result.get("assignments", [])
            ]

            if slots_to_create:
                TimetableSlot.objects.bulk_create(slots_to_create)

            from academics.services.timetable_history_service import TimetableHistoryService
            TimetableHistoryService.log_timetable_generated(timetable, changed_by=self.created_by)

            conflict_service = ConflictDetectionService(timetable)
            detected_conflicts = conflict_service.detect_conflicts()
            serialized_conflicts = [
                {
                    "id": str(c.id),
                    "conflict_type": c.conflict_type,
                    "severity": c.severity,
                    "description": c.description,
                    "status": c.status,
                }
                for c in detected_conflicts
            ]

            res = {
                "status": solver_result.get("status", TimetableSolver.STATUS_FEASIBLE),
                "timetable_id": str(timetable.id),
                "timetable_status": timetable.status,
                "version": timetable.version,
                "total_slots": len(slots_to_create),
                "conflicts": serialized_conflicts,
                "errors": [],
            }
            if "objective_value" in solver_result:
                res["objective_value"] = solver_result["objective_value"]
            if "quality_breakdown" in solver_result:
                res["quality_breakdown"] = solver_result["quality_breakdown"]
            return res

    @classmethod
    def optimize_existing(
        cls,
        timetable_id: Any,
        created_by: Any = None,
        config: Optional[SolverConfig] = None,
        constraints: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        """
        Safely optimizes an existing timetable into a new GENERATED draft version
        while preserving existing assignments where possible and enforcing all hard constraints.
        Never mutates or overwrites the source timetable.
        """
        try:
            source_tt = Timetable.objects.select_related("semester", "semester__program").get(id=timetable_id)
        except (Timetable.DoesNotExist, ValueError):
            return {
                "status": TimetableSolver.STATUS_INFEASIBLE,
                "errors": [f"Timetable with ID '{timetable_id}' does not exist."],
                "conflicts": [],
            }

        if source_tt.status == Timetable.Status.ARCHIVED:
            return {
                "status": TimetableSolver.STATUS_INFEASIBLE,
                "errors": ["Cannot optimize an ARCHIVED timetable."],
                "conflicts": [],
            }

        existing_slots = list(
            TimetableSlot.objects.filter(timetable=source_tt).select_related("division", "subject")
        )

        # Preserve-First Check: if already complete with 0 avoidable internal gaps, do not rearrange
        from academics.services.timetable_completeness import validate_timetable_completeness
        if existing_slots and validate_timetable_completeness(source_tt).get("is_complete"):
            by_div_day: Dict[tuple, List[tuple]] = {}
            for sl in existing_slots:
                s_min = sl.start_time.hour * 60 + sl.start_time.minute
                e_min = sl.end_time.hour * 60 + sl.end_time.minute
                by_div_day.setdefault((sl.division_id, sl.day), []).append((s_min, e_min))
            avoidable_gaps = 0
            for intervals in by_div_day.values():
                intervals.sort()
                for idx in range(len(intervals) - 1):
                    gap_start, gap_end = intervals[idx][1], intervals[idx + 1][0]
                    if gap_end > gap_start and not (gap_start == 13 * 60 and gap_end == 14 * 60):
                        avoidable_gaps += 1
            if avoidable_gaps == 0:
                return {
                    "status": TimetableSolver.STATUS_OPTIMAL,
                    "timetable_id": str(source_tt.id),
                    "version": source_tt.version,
                    "preserved_slots": len(existing_slots),
                    "total_slots": len(existing_slots),
                    "already_optimal": True,
                    "errors": [],
                    "conflicts": [],
                }

        if not existing_slots:
            service = cls(
                semester_id=source_tt.semester_id,
                academic_year=source_tt.academic_year,
                created_by=created_by,
                config=config,
                constraints=constraints,
            )
            res = service.generate()
            res["source_timetable_id"] = str(source_tt.id)
            res["preserved_slots"] = 0
            return res

        # Build SolverConfig covering all existing slot days & time bounds if none provided
        if config is None:
            default_days = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY"]
            extra_days = [s.day for s in existing_slots if s.day not in default_days]
            all_days = default_days + list(dict.fromkeys(extra_days))
            min_start = min(s.start_time.strftime("%H:%M:%S") for s in existing_slots)
            max_end = max(s.end_time.strftime("%H:%M:%S") for s in existing_slots)
            solver_config = SolverConfig(
                days=all_days,
                daily_start_time=min("09:00:00", min_start),
                daily_end_time=max("17:00:00", max_end),
                time_limit_seconds=15.0,
                num_search_workers=1,
            )
        else:
            solver_config = config
            solver_config.time_limit_seconds = min(float(getattr(solver_config, "time_limit_seconds", 15.0) or 15.0), 15.0)
            solver_config.num_search_workers = 1

        service = cls(
            semester_id=source_tt.semester_id,
            academic_year=source_tt.academic_year,
            created_by=created_by,
            config=solver_config,
            constraints=constraints,
        )

        divisions = list(
            Division.objects.filter(semester=source_tt.semester)
        )
        subject_ids = {s.subject_id for s in existing_slots}
        teacher_subject_qs = TeacherSubject.objects.filter(
            subject_id__in=subject_ids
        ).select_related("teacher", "teacher__user", "subject")

        all_assigned_teachers_dict: Dict[str, Any] = {}
        teacher_qualified_subjects: Dict[str, List[str]] = {}
        for ts in teacher_subject_qs:
            t_id_str = str(ts.teacher_id)
            all_assigned_teachers_dict[t_id_str] = ts.teacher
            teacher_qualified_subjects.setdefault(t_id_str, []).append(str(ts.subject_id))

        slot_dur = max(1, solver_config.slot_duration_minutes)
        sessions_to_schedule: List[Dict[str, Any]] = []
        original_by_session_id: Dict[str, Dict[str, Any]] = {}

        for idx, slot in enumerate(existing_slots):
            sess_id = f"opt_{slot.id}_{idx}"
            if slot.session_type == TimetableSlot.SessionType.PRACTICAL:
                d_slots = max(1, math.ceil((slot.subject.duration_minutes or slot_dur) / slot_dur))
            else:
                d_slots = 1

            pref_room_id = str(slot.laboratory_id or slot.classroom_id) if (slot.laboratory_id or slot.classroom_id) else None
            pref_start = slot.start_time.strftime("%H:%M:%S")
            pref_end = slot.end_time.strftime("%H:%M:%S")

            sessions_to_schedule.append(
                {
                    "id": sess_id,
                    "subject_id": str(slot.subject_id),
                    "division_id": str(slot.division_id),
                    "session_type": slot.session_type,
                    "duration_slots": d_slots,
                    "preferred_teacher_id": str(slot.teacher_id),
                    "preferred_room_id": pref_room_id,
                    "preferred_day": slot.day,
                    "preferred_start_time": pref_start,
                    "preferred_end_time": pref_end,
                }
            )
            original_by_session_id[sess_id] = {
                "day": slot.day,
                "start_time": pref_start,
                "teacher_id": str(slot.teacher_id),
                "room_id": pref_room_id,
            }

        teachers_data, rooms_data, divisions_data = service._load_solver_resources(
            divisions=divisions,
            all_assigned_teachers_dict=all_assigned_teachers_dict,
            teacher_qualified_subjects=teacher_qualified_subjects,
        )

        solver_input = {
            "divisions": divisions_data,
            "teachers": teachers_data,
            "rooms": rooms_data,
            "sessions_to_schedule": sessions_to_schedule,
            "constraints": service.constraints,
        }

        solver_config.optimization.lexicographic = True
        solver_config.optimization.source_zero_gap_pairs = [
            (str(d_id), day)
            for (d_id, day), ivs in by_div_day.items()
            if sum(
                1
                for idx in range(len(ivs) - 1)
                if ivs[idx + 1][0] > ivs[idx][1] and not (ivs[idx][1] == 780 and ivs[idx + 1][0] == 840)
            ) == 0
        ] if "by_div_day" in locals() else []

        solver_result = TimetableSolver(config=solver_config).solve(solver_input)
        if solver_result.get("status") not in (
            TimetableSolver.STATUS_FEASIBLE,
            TimetableSolver.STATUS_OPTIMAL,
        ):
            return {
                "status": solver_result.get("status", TimetableSolver.STATUS_INFEASIBLE),
                "source_timetable_id": str(source_tt.id),
                "errors": solver_result.get("errors", ["Timetable optimization is infeasible."]),
                "conflicts": solver_result.get("conflicts", []),
            }

        preserved_count = 0
        for a in solver_result.get("assignments", []):
            orig = original_by_session_id.get(a["session_id"])
            if orig and (
                a["day"] == orig["day"]
                and a["start_time"] == orig["start_time"]
                and a["teacher_id"] == orig["teacher_id"]
                and a["room_id"] == orig["room_id"]
            ):
                preserved_count += 1

        # Compare candidate internal gaps against source internal gaps before persisting
        def _to_mins(t_val):
            if isinstance(t_val, str):
                parts = t_val.split(":")
                return int(parts[0]) * 60 + int(parts[1])
            return t_val.hour * 60 + t_val.minute

        src_by_dd: Dict[tuple, List[tuple]] = {}
        for sl in existing_slots:
            src_by_dd.setdefault((str(sl.division_id), sl.day), []).append(
                (_to_mins(sl.start_time), _to_mins(sl.end_time))
            )
        source_gaps = 0
        for ivs in src_by_dd.values():
            ivs.sort()
            for idx in range(len(ivs) - 1):
                gs, ge = ivs[idx][1], ivs[idx + 1][0]
                if ge > gs and not (gs == 780 and ge == 840):
                    source_gaps += 1

        cand_by_dd: Dict[tuple, List[tuple]] = {}
        for a in solver_result.get("assignments", []):
            cand_by_dd.setdefault((str(a["division_id"]), a["day"]), []).append(
                (_to_mins(a["start_time"]), _to_mins(a["end_time"]))
            )
        cand_gaps = 0
        for ivs in cand_by_dd.values():
            ivs.sort()
            for idx in range(len(ivs) - 1):
                gs, ge = ivs[idx][1], ivs[idx + 1][0]
                if ge > gs and not (gs == 780 and ge == 840):
                    cand_gaps += 1

        assignments = solver_result.get("assignments", [])
        if len(assignments) != len(sessions_to_schedule):
            return {
                "status": solver_result.get("status", TimetableSolver.STATUS_FEASIBLE),
                "timetable_id": str(source_tt.id),
                "version": source_tt.version,
                "preserved_slots": len(existing_slots),
                "total_slots": len(existing_slots),
                "source_gaps": source_gaps,
                "candidate_gaps": cand_gaps,
                "retained_source": True,
                "reason": f"Candidate is incomplete ({len(assignments)}/{len(sessions_to_schedule)} slots); retained source timetable.",
                "errors": [],
                "conflicts": [],
            }

        if cand_gaps >= source_gaps:
            return {
                "status": solver_result.get("status", TimetableSolver.STATUS_FEASIBLE),
                "timetable_id": str(source_tt.id),
                "version": source_tt.version,
                "preserved_slots": len(existing_slots),
                "total_slots": len(existing_slots),
                "source_gaps": source_gaps,
                "candidate_gaps": cand_gaps,
                "retained_source": True,
                "reason": f"Candidate did not reduce internal gaps ({cand_gaps} >= {source_gaps}); retained source timetable.",
                "errors": [],
                "conflicts": [],
            }

        res = service._persist_draft_timetable(semester=source_tt.semester, solver_result=solver_result)
        res["source_timetable_id"] = str(source_tt.id)
        res["preserved_slots"] = preserved_count
        res["source_gaps"] = source_gaps
        res["candidate_gaps"] = cand_gaps
        return res
