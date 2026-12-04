"""
Rescheduling Suggestion Service for SMART-TIME AI (Phase 10C).

Generates valid, constraint-compliant alternative scheduling suggestions
(substitute teacher, alternative time, alternative room, and combinations)
for affected published TimetableSlots and supports safe confirmation workflows.
"""

from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple
import uuid

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Q

from academics.models import (
    Classroom,
    Laboratory,
    Notification,
    Semester,
    SlotReschedule,
    Subject,
    TeacherAvailability,
    TeacherLeave,
    TeacherSubject,
    TeacherSubstitution,
    Timetable,
    TimetableConflict,
    TimetableSlot,
)
from academics.services.conflict_detection import ConflictDetectionService
from academics.services.substitute_service import SubstituteSuggestionService
from accounts.models import TeacherProfile, User


class ReschedulingSuggestionService:
    """
    Service to generate ranked, deterministic rescheduling suggestions
    for published TimetableSlots affected by teacher absences or schedule changes.
    """

    DAYS_ORDER = [
        "MONDAY",
        "TUESDAY",
        "WEDNESDAY",
        "THURSDAY",
        "FRIDAY",
        "SATURDAY",
        "SUNDAY",
    ]

    @classmethod
    def _minutes_between(cls, start_t: time, end_t: time) -> int:
        return int(
            (datetime.combine(datetime.today(), end_t) - datetime.combine(datetime.today(), start_t)).total_seconds() // 60
        )

    @classmethod
    def get_working_days_for_timetable(
        cls,
        timetable: Timetable,
        fallback_day: Optional[str] = None,
        config: Optional[Any] = None,
    ) -> List[str]:
        """
        Derives working days from SolverConfig if provided, otherwise from the
        distinct non-cancelled slot days in the timetable.
        """
        if config and getattr(config, "days", None):
            return [d.upper() for d in config.days]

        existing_days = set(
            TimetableSlot.objects.filter(timetable=timetable)
            .exclude(status=TimetableSlot.Status.CANCELLED)
            .values_list("day", flat=True)
            .distinct()
        )
        if len(existing_days) <= 1:
            return cls.DAYS_ORDER[:-1]

        return [d for d in cls.DAYS_ORDER if d in existing_days]

    @classmethod
    def get_time_slots_for_timetable(
        cls,
        timetable: Timetable,
        default_start: time,
        default_end: time,
        required_minutes: Optional[int] = None,
        config: Optional[Any] = None,
    ) -> List[Tuple[time, time]]:
        """
        Derives candidate time slot intervals from SolverConfig (if provided) or
        from the timetable's existing slot boundaries (respecting 45/50/60-min periods,
        custom college timings, and break gaps).
        """
        orig_minutes = cls._minutes_between(default_start, default_end)
        target_minutes = max(orig_minutes, required_minutes or orig_minutes)

        base_intervals: Set[Tuple[time, time]] = set()
        if config and getattr(config, "daily_start_time", None) and getattr(config, "daily_end_time", None):
            s_fmt = "%H:%M:%S" if len(config.daily_start_time) == 8 else "%H:%M"
            e_fmt = "%H:%M:%S" if len(config.daily_end_time) == 8 else "%H:%M"
            c_start = datetime.strptime(config.daily_start_time, s_fmt)
            c_end = datetime.strptime(config.daily_end_time, e_fmt)
            step = timedelta(minutes=max(1, int(getattr(config, "slot_duration_minutes", 60))))
            curr = c_start
            while curr + step <= c_end:
                base_intervals.add((curr.time(), (curr + step).time()))
                curr += step
        else:
            existing_pairs = (
                TimetableSlot.objects.filter(timetable=timetable)
                .exclude(status=TimetableSlot.Status.CANCELLED)
                .values_list("start_time", "end_time")
                .distinct()
            )
            for s_t, e_t in existing_pairs:
                base_intervals.add((s_t, e_t))
            base_intervals.add((default_start, default_end))
            # Safe fallback when timetable has only a single slot and no SolverConfig
            if len(base_intervals) <= 1:
                step = timedelta(minutes=max(1, orig_minutes))
                curr = datetime.combine(datetime.today(), time(9, 0))
                day_end = datetime.combine(datetime.today(), time(17, 0))
                while curr + step <= day_end:
                    base_intervals.add((curr.time(), (curr + step).time()))
                    curr += step

        ordered_base = sorted(list(base_intervals), key=lambda x: (x[0], x[1]))
        time_pairs: Set[Tuple[time, time]] = set()

        # Include any single existing/configured interval that already meets target_minutes
        for s_t, e_t in ordered_base:
            if cls._minutes_between(s_t, e_t) == target_minutes:
                time_pairs.add((s_t, e_t))

        # For multi-period blocks (e.g. 2-period practical), combine contiguous base intervals
        # without crossing break gaps (slot[k].end_time == slot[k+1].start_time).
        for i in range(len(ordered_base)):
            block_start, block_end = ordered_base[i]
            if cls._minutes_between(block_start, block_end) >= target_minutes:
                time_pairs.add((block_start, block_end))
                continue
            curr_end = block_end
            for j in range(i + 1, len(ordered_base)):
                next_start, next_end = ordered_base[j]
                if next_start != curr_end:
                    break  # Break gap — do not span across breaks
                curr_end = next_end
                if cls._minutes_between(block_start, curr_end) >= target_minutes:
                    time_pairs.add((block_start, curr_end))
                    break

        return sorted(list(time_pairs), key=lambda x: (x[0], x[1]))

    @classmethod
    def resolve_required_capacity(cls, division: Any, batch: Optional[Any]) -> Optional[int]:
        """
        Returns active enrolled student count (> 0) if available, otherwise batch/division capacity.
        """
        from accounts.models import StudentProfile

        if batch:
            cnt = StudentProfile.objects.filter(
                batch=batch, status=StudentProfile.Status.ACTIVE, user__is_active=True
            ).count()
            return cnt if cnt > 0 else batch.capacity
        if division:
            cnt = StudentProfile.objects.filter(
                division=division, status=StudentProfile.Status.ACTIVE, user__is_active=True
            ).count()
            return cnt if cnt > 0 else division.capacity
        return None

    @classmethod
    def is_teacher_on_leave_on_day(cls, teacher: TeacherProfile, day: str) -> bool:
        """
        Checks whether the teacher has any approved leave spanning this weekday.
        """
        approved_leaves = TeacherLeave.objects.filter(
            teacher=teacher,
            status=TeacherLeave.Status.APPROVED,
        )
        for leave in approved_leaves:
            leave_days = SubstituteSuggestionService.get_days_for_date_range(
                leave.start_date, leave.end_date
            )
            if day.upper() in leave_days:
                return True
        return False

    @classmethod
    def is_teacher_available_at(
        cls,
        teacher: TeacherProfile,
        day: str,
        start_time: time,
        end_time: time,
        exclude_slot_id: Optional[Any] = None,
    ) -> bool:
        """
        Verifies teacher active status, qualification, absence of leave, availability,
        and absence of published timetable / active substitution clashes.
        """
        if teacher.status != TeacherProfile.Status.ACTIVE or not teacher.user.is_active:
            return False

        if cls.is_teacher_on_leave_on_day(teacher, day):
            return False

        # Teacher Availability check
        has_unavail = TeacherAvailability.objects.filter(
            teacher=teacher,
            day=day,
            is_available=False,
            start_time__lt=end_time,
            end_time__gt=start_time,
        ).exists()
        if has_unavail:
            return False

        # Published Timetable class clash
        slot_clash_qs = TimetableSlot.objects.filter(
            timetable__status=Timetable.Status.PUBLISHED,
            teacher=teacher,
            day=day,
            start_time__lt=end_time,
            end_time__gt=start_time,
        )
        if exclude_slot_id:
            slot_clash_qs = slot_clash_qs.exclude(id=exclude_slot_id)
        if slot_clash_qs.exists():
            return False

        # Active confirmed substitution clash
        sub_clash_qs = TeacherSubstitution.objects.filter(
            status=TeacherSubstitution.Status.CONFIRMED,
            substitute_teacher=teacher,
            timetable_slot__day=day,
            timetable_slot__start_time__lt=end_time,
            timetable_slot__end_time__gt=start_time,
        )
        if exclude_slot_id:
            sub_clash_qs = sub_clash_qs.exclude(timetable_slot_id=exclude_slot_id)
        if sub_clash_qs.exists():
            return False

        return True

    @classmethod
    def is_division_available_at(
        cls,
        division: Any,
        batch: Optional[Any],
        day: str,
        start_time: time,
        end_time: time,
        exclude_slot_id: Optional[Any] = None,
    ) -> bool:
        """
        Verifies that the division and batch have no timetable class clash at day/time.
        """
        div_clash_qs = TimetableSlot.objects.filter(
            timetable__status=Timetable.Status.PUBLISHED,
            division=division,
            day=day,
            start_time__lt=end_time,
            end_time__gt=start_time,
        )
        if exclude_slot_id:
            div_clash_qs = div_clash_qs.exclude(id=exclude_slot_id)

        if batch:
            # For batch-specific slot, only conflicts if same batch or whole-division lecture
            div_clash_qs = div_clash_qs.filter(Q(batch=batch) | Q(batch__isnull=True))

        return not div_clash_qs.exists()

    @classmethod
    def is_room_available_at(
        cls,
        classroom: Optional[Classroom],
        laboratory: Optional[Laboratory],
        day: str,
        start_time: time,
        end_time: time,
        required_capacity: int,
        exclude_slot_id: Optional[Any] = None,
    ) -> bool:
        """
        Verifies room availability, status, capacity, and lack of published timetable clashes.
        """
        if classroom:
            if classroom.status != Classroom.Status.AVAILABLE or classroom.capacity < required_capacity:
                return False
            cr_clash_qs = TimetableSlot.objects.filter(
                timetable__status=Timetable.Status.PUBLISHED,
                classroom=classroom,
                day=day,
                start_time__lt=end_time,
                end_time__gt=start_time,
            )
            if exclude_slot_id:
                cr_clash_qs = cr_clash_qs.exclude(id=exclude_slot_id)
            return not cr_clash_qs.exists()

        if laboratory:
            if laboratory.status != Laboratory.Status.AVAILABLE or laboratory.capacity < required_capacity:
                return False
            lab_clash_qs = TimetableSlot.objects.filter(
                timetable__status=Timetable.Status.PUBLISHED,
                laboratory=laboratory,
                day=day,
                start_time__lt=end_time,
                end_time__gt=start_time,
            )
            if exclude_slot_id:
                lab_clash_qs = lab_clash_qs.exclude(id=exclude_slot_id)
            return not lab_clash_qs.exists()

        return True

    @classmethod
    def get_suggestions_for_slot(cls, slot_id: Any, config: Optional[Any] = None) -> Dict[str, Any]:
        """
        Generates deterministic, ranked rescheduling suggestions for an affected published TimetableSlot.
        """
        try:
            slot = TimetableSlot.objects.select_related(
                "timetable",
                "timetable__semester",
                "subject",
                "division",
                "batch",
                "teacher",
                "teacher__user",
                "classroom",
                "laboratory",
            ).get(id=slot_id)
        except (TimetableSlot.DoesNotExist, ValueError):
            raise ValidationError({"timetable_slot": "Timetable slot does not exist."})

        if slot.timetable.status != Timetable.Status.PUBLISHED:
            raise ValidationError(
                {"timetable_slot": "Rescheduling suggestions are only available for PUBLISHED timetable slots."}
            )

        absent_teacher = slot.teacher
        subject = slot.subject
        division = slot.division
        batch = slot.batch
        session_type = slot.session_type
        orig_classroom = slot.classroom
        orig_laboratory = slot.laboratory
        orig_day = slot.day
        orig_start = slot.start_time
        orig_end = slot.end_time
        required_capacity = cls.resolve_required_capacity(division, batch) or 30

        # 1. Qualified Teachers for Subject
        qualified_teacher_profiles = list(
            TeacherProfile.objects.filter(
                teacher_subjects__subject=subject,
                status=TeacherProfile.Status.ACTIVE,
                user__is_active=True,
            )
            .select_related("user")
            .distinct()
        )

        # 2. Working days & time intervals derived from timetable/config (preserving practical duration)
        working_days = cls.get_working_days_for_timetable(slot.timetable, fallback_day=orig_day, config=config)
        req_minutes = (
            subject.duration_minutes
            if session_type == TimetableSlot.SessionType.PRACTICAL and subject and subject.duration_minutes
            else None
        )
        time_intervals = cls.get_time_slots_for_timetable(
            slot.timetable, orig_start, orig_end, required_minutes=req_minutes, config=config
        )

        # 3. Candidate Rooms
        candidate_classrooms: List[Classroom] = []
        candidate_laboratories: List[Laboratory] = []

        if session_type in [TimetableSlot.SessionType.LECTURE, TimetableSlot.SessionType.TUTORIAL]:
            candidate_classrooms = list(
                Classroom.objects.filter(
                    status=Classroom.Status.AVAILABLE,
                    capacity__gte=required_capacity,
                ).order_by("room_number")
            )
            if orig_classroom and orig_classroom not in candidate_classrooms:
                candidate_classrooms.insert(0, orig_classroom)
        else:
            candidate_laboratories = list(
                Laboratory.objects.filter(
                    status=Laboratory.Status.AVAILABLE,
                    capacity__gte=required_capacity,
                ).order_by("lab_number")
            )
            if orig_laboratory and orig_laboratory not in candidate_laboratories:
                candidate_laboratories.insert(0, orig_laboratory)

        suggestions: List[Dict[str, Any]] = []
        seen_keys: Set[Tuple[Any, str, str, str, Any, Any]] = set()

        def add_suggestion(
            s_type: str,
            teacher: TeacherProfile,
            day: str,
            start_t: time,
            end_t: time,
            c_room: Optional[Classroom],
            c_lab: Optional[Laboratory],
            score: int,
            reasons: List[str],
        ):
            key = (
                teacher.id,
                day,
                str(start_t)[:5],
                str(end_t)[:5],
                c_room.id if c_room else None,
                c_lab.id if c_lab else None,
            )
            if key in seen_keys:
                return
            seen_keys.add(key)

            teacher_name = teacher.user.get_full_name() or teacher.user.username
            suggestions.append(
                {
                    "type": s_type,
                    "teacher_id": str(teacher.id),
                    "teacher_name": teacher_name,
                    "day": day,
                    "start_time": str(start_t)[:5],
                    "end_time": str(end_t)[:5],
                    "classroom_id": str(c_room.id) if c_room else None,
                    "classroom_name": f"{c_room.building}-{c_room.room_number}" if c_room else None,
                    "laboratory_id": str(c_lab.id) if c_lab else None,
                    "laboratory_name": f"{c_lab.building}-{c_lab.lab_number}" if c_lab else None,
                    "score": score,
                    "reasons": reasons,
                }
            )

        # Priority 1: Qualified substitute at original time & original room
        for sub_teacher in qualified_teacher_profiles:
            if sub_teacher.id == absent_teacher.id:
                continue

            if cls.is_teacher_available_at(sub_teacher, orig_day, orig_start, orig_end, exclude_slot_id=slot.id):
                if cls.is_room_available_at(orig_classroom, orig_laboratory, orig_day, orig_start, orig_end, required_capacity, exclude_slot_id=slot.id):
                    add_suggestion(
                        s_type="SUBSTITUTE_TEACHER",
                        teacher=sub_teacher,
                        day=orig_day,
                        start_t=orig_start,
                        end_t=orig_end,
                        c_room=orig_classroom,
                        c_lab=orig_laboratory,
                        score=95,
                        reasons=[
                            "Qualified for subject",
                            "Available at original time",
                            "No timetable clash",
                            "Original room retained",
                        ],
                    )

        # Priority 2: Alternative Room at original time (if original room had clash or to offer alternatives)
        for room in (candidate_classrooms if session_type != TimetableSlot.SessionType.PRACTICAL else candidate_laboratories):
            c_room = room if session_type != TimetableSlot.SessionType.PRACTICAL else None
            c_lab = room if session_type == TimetableSlot.SessionType.PRACTICAL else None

            # Skip if same as original room
            if (c_room and orig_classroom and c_room.id == orig_classroom.id) or (c_lab and orig_laboratory and c_lab.id == orig_laboratory.id):
                continue

            if cls.is_room_available_at(c_room, c_lab, orig_day, orig_start, orig_end, required_capacity, exclude_slot_id=slot.id):
                # For each qualified substitute (or original teacher if free)
                for cand_teacher in qualified_teacher_profiles:
                    if cls.is_teacher_available_at(cand_teacher, orig_day, orig_start, orig_end, exclude_slot_id=slot.id):
                        is_sub = cand_teacher.id != absent_teacher.id
                        add_suggestion(
                            s_type="ALTERNATIVE_ROOM",
                            teacher=cand_teacher,
                            day=orig_day,
                            start_t=orig_start,
                            end_t=orig_end,
                            c_room=c_room,
                            c_lab=c_lab,
                            score=80 if is_sub else 82,
                            reasons=[
                                "Original time retained",
                                "Alternative room with adequate capacity",
                                "No room clash",
                            ],
                        )

        # Priority 3 & 4 & 5: Alternative Time slots across the timetable's working days
        for day in working_days:
            for start_t, end_t in time_intervals:
                is_orig_time = (day == orig_day and start_t == orig_start and end_t == orig_end)
                if is_orig_time:
                    continue  # Already handled above

                # Division must be free at this time
                if not cls.is_division_available_at(division, batch, day, start_t, end_t, exclude_slot_id=slot.id):
                    continue

                # Check original teacher at new time (Priority 3: ALTERNATIVE_TIME)
                if cls.is_teacher_available_at(absent_teacher, day, start_t, end_t, exclude_slot_id=slot.id):
                    # Check original room
                    if cls.is_room_available_at(orig_classroom, orig_laboratory, day, start_t, end_t, required_capacity, exclude_slot_id=slot.id):
                        add_suggestion(
                            s_type="ALTERNATIVE_TIME",
                            teacher=absent_teacher,
                            day=day,
                            start_t=start_t,
                            end_t=end_t,
                            c_room=orig_classroom,
                            c_lab=orig_laboratory,
                            score=85,
                            reasons=[
                                "Original teacher available at new time",
                                "Division available",
                                "Room available",
                            ],
                        )
                    else:
                        # Alternative room
                        for room in (candidate_classrooms if session_type != TimetableSlot.SessionType.PRACTICAL else candidate_laboratories):
                            c_room = room if session_type != TimetableSlot.SessionType.PRACTICAL else None
                            c_lab = room if session_type == TimetableSlot.SessionType.PRACTICAL else None
                            if cls.is_room_available_at(c_room, c_lab, day, start_t, end_t, required_capacity, exclude_slot_id=slot.id):
                                add_suggestion(
                                    s_type="ALTERNATIVE_TIME_ROOM",
                                    teacher=absent_teacher,
                                    day=day,
                                    start_t=start_t,
                                    end_t=end_t,
                                    c_room=c_room,
                                    c_lab=c_lab,
                                    score=75,
                                    reasons=[
                                        "Original teacher available at alternative time and room",
                                        "Division available",
                                        "No resource clash",
                                    ],
                                )

                # Check qualified substitute teachers at new time (Priority 2: SUBSTITUTE_ALTERNATIVE_TIME)
                for sub_teacher in qualified_teacher_profiles:
                    if sub_teacher.id == absent_teacher.id:
                        continue

                    if cls.is_teacher_available_at(sub_teacher, day, start_t, end_t, exclude_slot_id=slot.id):
                        if cls.is_room_available_at(orig_classroom, orig_laboratory, day, start_t, end_t, required_capacity, exclude_slot_id=slot.id):
                            add_suggestion(
                                s_type="SUBSTITUTE_ALTERNATIVE_TIME",
                                teacher=sub_teacher,
                                day=day,
                                start_t=start_t,
                                end_t=end_t,
                                c_room=orig_classroom,
                                c_lab=orig_laboratory,
                                score=90,
                                reasons=[
                                    "Qualified substitute",
                                    "Division and room available",
                                    "No schedule clash",
                                ],
                            )
                        else:
                            for room in (candidate_classrooms if session_type != TimetableSlot.SessionType.PRACTICAL else candidate_laboratories):
                                c_room = room if session_type != TimetableSlot.SessionType.PRACTICAL else None
                                c_lab = room if session_type == TimetableSlot.SessionType.PRACTICAL else None
                                if cls.is_room_available_at(c_room, c_lab, day, start_t, end_t, required_capacity, exclude_slot_id=slot.id):
                                    add_suggestion(
                                        s_type="ALTERNATIVE_TIME_ROOM",
                                        teacher=sub_teacher,
                                        day=day,
                                        start_t=start_t,
                                        end_t=end_t,
                                        c_room=c_room,
                                        c_lab=c_lab,
                                        score=75,
                                        reasons=[
                                            "Qualified substitute at alternative time and room",
                                            "All hard constraints satisfied",
                                            "No resource clash",
                                        ],
                                    )

        # Deterministic sorting: Highest score first, then day index, start time, teacher id
        day_index_map = {d: i for i, d in enumerate(cls.DAYS_ORDER)}
        suggestions.sort(
            key=lambda s: (
                -s["score"],
                day_index_map.get(s["day"], 99),
                str(s["start_time"]),
                str(s["teacher_id"]),
            )
        )

        res_payload: Dict[str, Any] = {
            "slot_id": str(slot.id),
            "original": {
                "teacher_id": str(absent_teacher.id),
                "teacher_name": absent_teacher.user.get_full_name() or absent_teacher.user.username,
                "subject_id": str(subject.id),
                "subject_name": subject.name,
                "day": orig_day,
                "start_time": str(orig_start)[:5],
                "end_time": str(orig_end)[:5],
                "classroom_id": str(orig_classroom.id) if orig_classroom else None,
                "classroom_name": f"{orig_classroom.building}-{orig_classroom.room_number}" if orig_classroom else None,
                "laboratory_id": str(orig_laboratory.id) if orig_laboratory else None,
                "laboratory_name": f"{orig_laboratory.building}-{orig_laboratory.lab_number}" if orig_laboratory else None,
            },
            "suggestions": suggestions,
        }
        if not suggestions:
            res_payload["message"] = (
                "No conflict-free rescheduling alternatives found matching the timetable's schedule structure."
            )
        return res_payload

    @classmethod
    @transaction.atomic
    def confirm_reschedule(
        cls,
        slot_id: Any,
        teacher_id: Any,
        day: str,
        start_time: Any,
        end_time: Any,
        classroom_id: Optional[Any] = None,
        laboratory_id: Optional[Any] = None,
        reason: str = "",
        user: Optional[User] = None,
    ) -> Dict[str, Any]:
        """
        Validates the chosen reschedule parameters with zero-trust server-side checks,
        creates a new draft timetable version (status: GENERATED, preserving history),
        copies existing slots while updating the rescheduled slot,
        and records a SlotReschedule audit instance.
        """
        # 1. Fetch and validate original slot
        try:
            slot = TimetableSlot.objects.select_related(
                "timetable",
                "timetable__semester",
                "subject",
                "division",
                "batch",
                "teacher",
                "classroom",
                "laboratory",
            ).get(id=slot_id)
        except (TimetableSlot.DoesNotExist, ValueError):
            raise ValidationError({"timetable_slot": "Timetable slot does not exist."})

        if slot.timetable.status != Timetable.Status.PUBLISHED:
            raise ValidationError(
                {"timetable_slot": "Rescheduling is only allowed for PUBLISHED timetable slots."}
            )

        # 2. Fetch and validate Teacher
        try:
            new_teacher = TeacherProfile.objects.select_related("user").get(id=teacher_id)
        except (TeacherProfile.DoesNotExist, ValueError):
            raise ValidationError({"teacher": "Teacher does not exist."})

        if new_teacher.status != TeacherProfile.Status.ACTIVE or not new_teacher.user.is_active:
            raise ValidationError({"teacher": "Selected teacher is inactive."})

        # Qualification check
        is_qualified = TeacherSubject.objects.filter(
            teacher=new_teacher,
            subject=slot.subject,
        ).exists()
        if not is_qualified:
            raise ValidationError(
                {"teacher": f"Teacher is not qualified to teach subject '{slot.subject.name}'."}
            )

        # Normalize day & times
        day = day.strip().upper()
        if day not in TimetableSlot.Day.values:
            raise ValidationError({"day": f"Invalid day of week '{day}'."})

        # Parse times
        if isinstance(start_time, str):
            if len(start_time) == 5:
                start_time += ":00"
            start_t = datetime.strptime(start_time, "%H:%M:%S").time()
        elif isinstance(start_time, time):
            start_t = start_time
        else:
            raise ValidationError({"start_time": "Invalid start time format."})

        if isinstance(end_time, str):
            if len(end_time) == 5:
                end_time += ":00"
            end_t = datetime.strptime(end_time, "%H:%M:%S").time()
        elif isinstance(end_time, time):
            end_t = end_time
        else:
            raise ValidationError({"end_time": "Invalid end time format."})

        if start_t >= end_t:
            raise ValidationError({"end_time": "End time must be strictly after start time."})

        if slot.session_type == TimetableSlot.SessionType.PRACTICAL and slot.subject and slot.subject.duration_minutes:
            resched_minutes = int(
                (datetime.combine(datetime.today(), end_t) - datetime.combine(datetime.today(), start_t)).total_seconds() // 60
            )
            if resched_minutes < slot.subject.duration_minutes:
                raise ValidationError(
                    {
                        "end_time": (
                            f"Practical session '{slot.subject.code}' requires at least "
                            f"{slot.subject.duration_minutes} minutes."
                        )
                    }
                )

        # Check Teacher Availability & Leave & Clashes
        if not cls.is_teacher_available_at(new_teacher, day, start_t, end_t, exclude_slot_id=slot.id):
            raise ValidationError(
                {"teacher": "Teacher is unavailable, on approved leave, or has a timetable clash at this time."}
            )

        # Check Division & Batch availability
        if not cls.is_division_available_at(slot.division, slot.batch, day, start_t, end_t, exclude_slot_id=slot.id):
            raise ValidationError(
                {"division": "Division or batch already has another class scheduled at this time."}
            )

        # Fetch and validate Room
        new_classroom = None
        new_laboratory = None
        required_capacity = cls.resolve_required_capacity(slot.division, slot.batch) or 30

        if slot.session_type == TimetableSlot.SessionType.PRACTICAL:
            lab_target = laboratory_id or (slot.laboratory_id if slot.laboratory else None)
            if not lab_target:
                raise ValidationError({"laboratory": "A laboratory must be allocated for practical sessions."})
            try:
                new_laboratory = Laboratory.objects.get(id=lab_target)
            except (Laboratory.DoesNotExist, ValueError):
                raise ValidationError({"laboratory": "Laboratory does not exist."})
        else:
            cr_target = classroom_id or (slot.classroom_id if slot.classroom else None)
            if not cr_target:
                raise ValidationError({"classroom": "A classroom must be allocated for lecture/tutorial sessions."})
            try:
                new_classroom = Classroom.objects.get(id=cr_target)
            except (Classroom.DoesNotExist, ValueError):
                raise ValidationError({"classroom": "Classroom does not exist."})

        if not cls.is_room_available_at(new_classroom, new_laboratory, day, start_t, end_t, required_capacity, exclude_slot_id=slot.id):
            raise ValidationError(
                {"room": "The selected room/laboratory is unavailable, has insufficient capacity, or has a timetable clash."}
            )

        # 3. Create new draft Timetable version (status: GENERATED, preserving history)
        max_version = (
            Timetable.objects.filter(
                semester=slot.timetable.semester,
                academic_year=slot.timetable.academic_year,
            ).aggregate(Max("version"))["version__max"]
            or slot.timetable.version
        )
        new_version = max_version + 1

        new_timetable = Timetable.objects.create(
            semester=slot.timetable.semester,
            academic_year=slot.timetable.academic_year,
            version=new_version,
            status=Timetable.Status.GENERATED,  # Kept as GENERATED / review mode, NOT auto-published
            created_by=user,
        )

        # 4. Clone slots from original published timetable to new timetable
        original_slots = TimetableSlot.objects.filter(
            timetable=slot.timetable,
        ).exclude(status=TimetableSlot.Status.CANCELLED)

        created_slots = []
        for s in original_slots:
            if s.id == slot.id:
                # Create updated rescheduled slot on new timetable
                new_slot = TimetableSlot.objects.create(
                    timetable=new_timetable,
                    division=s.division,
                    batch=s.batch,
                    subject=s.subject,
                    teacher=new_teacher,
                    classroom=new_classroom,
                    laboratory=new_laboratory,
                    day=day,
                    start_time=start_t,
                    end_time=end_t,
                    session_type=s.session_type,
                    status=TimetableSlot.Status.SCHEDULED,
                )
                created_slots.append(new_slot)
            else:
                # Copy other existing slot intact
                copied_slot = TimetableSlot.objects.create(
                    timetable=new_timetable,
                    division=s.division,
                    batch=s.batch,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                    status=s.status,
                )
                created_slots.append(copied_slot)

        # 5. Record SlotReschedule instance
        reschedule = SlotReschedule.objects.create(
            original_slot=slot,
            new_teacher=new_teacher,
            new_day=day,
            new_start_time=start_t,
            new_end_time=end_t,
            new_classroom=new_classroom,
            new_laboratory=new_laboratory,
            new_timetable=new_timetable,
            reason=reason or "",
            status=SlotReschedule.Status.CONFIRMED,
            created_by=user,
        )

        # Phase 11: Log reschedule history
        from academics.services.timetable_history_service import TimetableHistoryService
        TimetableHistoryService.log_slot_rescheduled(
            old_slot=slot,
            new_slot=new_slot,
            changed_by=user,
            reason=reason,
            new_timetable=new_timetable,
        )

        # Notify affected teachers and students
        from accounts.models import StudentProfile

        sub_name = slot.subject.name if slot.subject else "Class"
        div_str = f", Division {slot.division.name}" if slot.division else ""
        day_str = day.capitalize()
        time_str = f"{str(start_t)[:5]}–{str(end_t)[:5]}"

        created_notifications = []
        if new_teacher.user_id:
            created_notifications.append(
                Notification.objects.create(
                    recipient=new_teacher.user,
                    notification_type=Notification.NotificationType.GENERAL,
                    title="Class Rescheduled (Draft Created)",
                    message=f"{sub_name}{div_str} has been rescheduled to {day_str} {time_str} (draft v{new_timetable.version}).",
                )
            )
        if slot.teacher and slot.teacher.user_id and slot.teacher.user_id != new_teacher.user_id:
            created_notifications.append(
                Notification.objects.create(
                    recipient=slot.teacher.user,
                    notification_type=Notification.NotificationType.GENERAL,
                    title="Class Rescheduled (Draft Created)",
                    message=f"Your {sub_name}{div_str} class has a rescheduled draft at {day_str} {time_str} (v{new_timetable.version}).",
                )
            )
        if slot.division_id:
            students_qs = StudentProfile.objects.filter(
                division_id=slot.division_id,
                status=StudentProfile.Status.ACTIVE,
                user__is_active=True,
            ).select_related("user")
            if slot.batch_id:
                students_qs = students_qs.filter(batch_id=slot.batch_id)
            student_notifs = [
                Notification(
                    recipient=sp.user,
                    notification_type=Notification.NotificationType.GENERAL,
                    title="Schedule Reschedule Update",
                    message=f"{sub_name}{div_str} has a rescheduled draft for {day_str} {time_str} (v{new_timetable.version}).",
                )
                for sp in students_qs
            ]
            if student_notifs:
                created_notifications.extend(Notification.objects.bulk_create(student_notifs))

        if created_notifications:
            from academics.services.fcm_service import FCMService
            new_slot_id_str = str(new_slot.id)
            transaction.on_commit(
                lambda: FCMService.dispatch_notifications_push(created_notifications, slot_id=new_slot_id_str)
            )

        return {
            "reschedule_id": str(reschedule.id),
            "status": reschedule.status,
            "original_slot_id": str(slot.id),
            "new_timetable": {
                "id": str(new_timetable.id),
                "version": new_timetable.version,
                "status": new_timetable.status,
                "academic_year": new_timetable.academic_year,
            },
            "new_assignment": {
                "teacher_id": str(new_teacher.id),
                "teacher_name": new_teacher.user.get_full_name() or new_teacher.user.username,
                "day": day,
                "start_time": str(start_t)[:5],
                "end_time": str(end_t)[:5],
                "classroom_id": str(new_classroom.id) if new_classroom else None,
                "laboratory_id": str(new_laboratory.id) if new_laboratory else None,
            },
            "reason": reschedule.reason,
        }
