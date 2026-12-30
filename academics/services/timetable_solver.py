"""
OR-Tools CP-SAT Constraint Solver Foundation for SMART-TIME-AI Timetable Scheduling.
Phase 6: Reusable constraint satisfaction solver engine.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
import uuid

from ortools.sat.python import cp_model

ALL_WEEKDAYS: Tuple[str, ...] = (
    "MONDAY",
    "TUESDAY",
    "WEDNESDAY",
    "THURSDAY",
    "FRIDAY",
    "SATURDAY",
    "SUNDAY",
)

def extract_leave_days(
    leaves: Iterable[Any],
    effective_start_date: Optional[date] = None,
    effective_end_date: Optional[date] = None,
    academic_year: Optional[str] = None,
) -> Set[str]:
    """
    Converts approved TeacherLeave records into uppercase weekday names,
    clipped to the timetable's effective date range or academic year bounds.
    """
    bound_start: Optional[date] = None
    bound_end: Optional[date] = None

    if academic_year and "-" in str(academic_year):
        parts = str(academic_year).strip().split("-")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            bound_start = date(int(parts[0]), 1, 1)
            bound_end = date(int(parts[1]), 12, 31)

    if effective_start_date is not None:
        bound_start = effective_start_date
    if effective_end_date is not None:
        bound_end = effective_end_date

    leave_days: Set[str] = set()
    for leave in leaves:
        if getattr(leave, "status", None) != "APPROVED":
            continue

        l_start = leave.start_date
        l_end = leave.end_date
        if bound_start is not None:
            l_start = max(l_start, bound_start)
        if bound_end is not None:
            l_end = min(l_end, bound_end)

        if l_start > l_end:
            continue

        if (l_end - l_start).days >= 7:
            leave_days.update(ALL_WEEKDAYS)
            break

        curr = l_start
        while curr <= l_end:
            leave_days.add(curr.strftime("%A").upper())
            curr += timedelta(days=1)

    return leave_days

@dataclass
class TimeSlot:
    """Represents a discrete scheduling timeslot."""
    day: str
    slot_index: int
    start_time: str
    end_time: str

@dataclass
class SchedulingSession:
    """Represents an individual academic session requirement to schedule."""
    id: str
    subject_id: str
    division_id: str
    session_type: str = "LECTURE"  # LECTURE, PRACTICAL, TUTORIAL
    duration_slots: int = 1
    required_capacity: Optional[int] = None
    preferred_teacher_id: Optional[str] = None
    preferred_room_id: Optional[str] = None
    preferred_day: Optional[str] = None
    preferred_start_time: Optional[str] = None
    preferred_end_time: Optional[str] = None
    allowed_teacher_ids: Optional[List[str]] = None
    allowed_room_ids: Optional[List[str]] = None

@dataclass
class TeacherInfo:
    """Teacher metadata and constraints for scheduling."""
    id: str
    name: str
    employee_code: str
    qualified_subject_ids: Set[str] = field(default_factory=set)
    unavailable_slots: Set[Tuple[str, str, str]] = field(default_factory=set)  # (day, start_time, end_time)
    leave_days: Set[str] = field(default_factory=set)  # days where teacher has approved leave
    max_periods_per_day: Optional[int] = None
    daily_period_limits: Optional[Dict[str, int]] = None
    exact_practical_days: Optional[int] = None
    excluded_practical_days: Optional[List[str]] = None
    preferred_practical_days: Optional[List[str]] = None
    practical_time_window: Optional[Dict[str, str]] = None
    practical_first_lectures_after: Optional[int] = None
    max_practicals_per_day: Optional[int] = None
    num_search_workers: int = 4

    def __post_init__(self):
        if self.num_search_workers < 1:
            raise ValueError(f"num_search_workers must be >= 1 (got {self.num_search_workers}).")
    max_periods_per_week: Optional[int] = None

@dataclass
class RoomInfo:
    """Classroom or Laboratory resource."""
    id: str
    name: str
    room_type: str  # CLASSROOM, LABORATORY
    capacity: Optional[int] = None
    status: str = "AVAILABLE"  # AVAILABLE, UNAVAILABLE, MAINTENANCE

@dataclass
class DivisionInfo:
    """Division structure."""
    id: str
    name: str
    capacity: Optional[int] = None
    student_count: Optional[int] = None

    def resolve_required_capacity(self) -> Optional[int]:
        """
        Resolves required seating capacity for a division:
        prefers actual active student count (> 0) when available, else configured capacity.
        Returns None if neither is available.
        """
        if self.student_count is not None and self.student_count > 0:
            return self.student_count
        return self.capacity

@dataclass
class OptimizationConfig:
    """Configuration weights and toggles for timetable soft constraints / optimization."""
    enabled: bool = True
    subject_distribution_weight: int = 10
    consecutive_subject_weight: int = 20
    teacher_consecutive_weight: int = 5
    division_gap_weight: int = 15
    daily_load_balance_weight: int = 10
    preservation_weight: int = 5

    def __post_init__(self):
        for fname in (
            "subject_distribution_weight",
            "consecutive_subject_weight",
            "teacher_consecutive_weight",
            "division_gap_weight",
            "daily_load_balance_weight",
            "preservation_weight",
        ):
            val = getattr(self, fname)
            if val < 0:
                raise ValueError(f"{fname} must be >= 0 (got {val}).")

    lexicographic: bool = False
    source_zero_gap_pairs: Optional[List[Any]] = None


@dataclass
class SolverConfig:
    """Solver grid, execution, and optimization configuration."""
    days: List[str] = field(
        default_factory=lambda: [
            "MONDAY",
            "TUESDAY",
            "WEDNESDAY",
            "THURSDAY",
            "FRIDAY",
            "SATURDAY",
        ]
    )
    daily_start_time: str = "09:00:00"
    daily_end_time: str = "17:00:00"
    slot_duration_minutes: int = 60
    time_limit_seconds: float = 30.0
    random_seed: int = 42
    deterministic: bool = True
    optimization: OptimizationConfig = field(default_factory=OptimizationConfig)
    custom_constraints: List[Any] = field(default_factory=list)
    effective_start_date: Optional[date] = None
    effective_end_date: Optional[date] = None
    max_periods_per_day: Optional[int] = None
    daily_period_limits: Optional[Dict[str, int]] = None
    exact_practical_days: Optional[int] = None
    excluded_practical_days: Optional[List[str]] = None
    preferred_practical_days: Optional[List[str]] = None
    practical_time_window: Optional[Dict[str, str]] = None
    practical_first_lectures_after: Optional[int] = None
    max_practicals_per_day: Optional[int] = None
    num_search_workers: int = 4

    def __post_init__(self):
        if self.num_search_workers < 1:
            raise ValueError(f"num_search_workers must be >= 1 (got {self.num_search_workers}).")


class TimetableSolver:
    """
    CP-SAT constraint solver engine for timetable generation, scheduling validation, and optimization.
    """

    STATUS_OPTIMAL = "OPTIMAL"
    STATUS_FEASIBLE = "FEASIBLE"
    STATUS_INFEASIBLE = "INFEASIBLE"
    STATUS_MODEL_INVALID = "MODEL_INVALID"
    STATUS_UNKNOWN = "UNKNOWN"

    def __init__(self, config: Optional[SolverConfig] = None):
        self.config = config or SolverConfig()
        self.time_slots: List[TimeSlot] = self._generate_time_slots()

    def _generate_time_slots(self) -> List[TimeSlot]:
        """Generates discrete time slots across configured working days and hours."""
        slots: List[TimeSlot] = []
        try:
            start_dt = datetime.strptime(self.config.daily_start_time, "%H:%M:%S" if len(self.config.daily_start_time) == 8 else "%H:%M")
            end_dt = datetime.strptime(self.config.daily_end_time, "%H:%M:%S" if len(self.config.daily_end_time) == 8 else "%H:%M")
        except ValueError:
            # Fallback format parsing
            start_dt = datetime.strptime("09:00:00", "%H:%M:%S")
            end_dt = datetime.strptime("17:00:00", "%H:%M:%S")

        duration = timedelta(minutes=self.config.slot_duration_minutes)
        if start_dt >= end_dt or self.config.slot_duration_minutes <= 0:
            return slots

        slot_idx = 0
        for day in self.config.days:
            current = start_dt
            while current + duration <= end_dt:
                slot_start_str = current.strftime("%H:%M:%S")
                slot_end_str = (current + duration).strftime("%H:%M:%S")
                slots.append(
                    TimeSlot(
                        day=day.upper(),
                        slot_index=slot_idx,
                        start_time=slot_start_str,
                        end_time=slot_end_str,
                    )
                )
                slot_idx += 1
                current += duration
        return slots

    def solve(self, input_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Executes CP-SAT constraint satisfaction for provided structured input.
        Returns:
            {
                "status": "FEASIBLE | INFEASIBLE | UNKNOWN",
                "assignments": [...],
                "conflicts": [...],
                "errors": [...]
            }
        """
        errors: List[str] = []
        conflicts: List[str] = []

        # Validate input timeslot grid
        if not self.time_slots:
            errors.append("Invalid time configuration: no usable time slots generated.")
            return {
                "status": self.STATUS_INFEASIBLE,
                "assignments": [],
                "conflicts": conflicts,
                "errors": errors,
            }

        # Parse entities
        sessions_data = input_data.get("sessions_to_schedule", [])
        teachers_data = input_data.get("teachers", [])
        rooms_data = input_data.get("rooms", [])
        divisions_data = input_data.get("divisions", [])

        # Parse and compile custom natural-language constraints (Phase 9C)
        from academics.services.constraint_integration import (
            ConstraintIntegrationService,
            SolverConstraintMap,
            _normalize_time_str,
        )

        constraints_input = (
            input_data.get("constraints")
            or getattr(self.config, "custom_constraints", None)
            or []
        )
        if isinstance(constraints_input, SolverConstraintMap):
            constraint_map = constraints_input
        else:
            integration_service = ConstraintIntegrationService()
            constraint_map = integration_service.compile_constraints(constraints_input)

        if not sessions_data:
            return {
                "status": self.STATUS_FEASIBLE,
                "assignments": [],
                "conflicts": [],
                "errors": [],
            }

        teachers_by_id: Dict[str, TeacherInfo] = {}
        for t in teachers_data:
            t_id = str(t["id"])
            teachers_by_id[t_id] = TeacherInfo(
                id=t_id,
                name=t.get("name", t_id),
                employee_code=t.get("employee_code", t_id),
                qualified_subject_ids={str(s) for s in t.get("qualified_subject_ids", [])},
                max_periods_per_day=t.get("max_periods_per_day"),
                max_periods_per_week=t.get("max_periods_per_week"),
                unavailable_slots={
                    (u["day"].upper(), u["start_time"], u["end_time"])
                    for u in t.get("unavailable_slots", [])
                },
                leave_days={d.upper() for d in t.get("leave_days", [])},
            )

        rooms_by_id: Dict[str, RoomInfo] = {}
        for r in rooms_data:
            r_id = str(r["id"])
            status = str(r.get("status", "AVAILABLE")).upper()
            raw_cap = r.get("capacity")
            rooms_by_id[r_id] = RoomInfo(
                id=r_id,
                name=r.get("name", r_id),
                room_type=str(r.get("room_type", "CLASSROOM")).upper(),
                capacity=int(raw_cap) if raw_cap is not None else None,
                status=status,
            )

        divisions_by_id: Dict[str, DivisionInfo] = {}
        for d in divisions_data:
            d_id = str(d["id"])
            raw_div_cap = d.get("capacity")
            raw_div_cnt = d.get("student_count")
            divisions_by_id[d_id] = DivisionInfo(
                id=d_id,
                name=d.get("name", d_id),
                capacity=int(raw_div_cap) if raw_div_cap is not None else None,
                student_count=int(raw_div_cnt) if raw_div_cnt is not None else None,
            )

        # Parse sessions
        sessions: List[SchedulingSession] = []
        for s in sessions_data:
            raw_req_cap = s.get("required_capacity")
            sessions.append(
                SchedulingSession(
                    id=str(s["id"]),
                    subject_id=str(s["subject_id"]),
                    division_id=str(s["division_id"]),
                    session_type=str(s.get("session_type", "LECTURE")).upper(),
                    duration_slots=int(s.get("duration_slots", 1)),
                    required_capacity=int(raw_req_cap) if raw_req_cap is not None else None,
                    preferred_teacher_id=str(s["preferred_teacher_id"]) if s.get("preferred_teacher_id") else None,
                    preferred_room_id=str(s["preferred_room_id"]) if s.get("preferred_room_id") else None,
                    preferred_day=str(s["preferred_day"]).upper() if s.get("preferred_day") else None,
                    preferred_start_time=str(s["preferred_start_time"]) if s.get("preferred_start_time") else None,
                    preferred_end_time=str(s["preferred_end_time"]) if s.get("preferred_end_time") else None,
                    allowed_teacher_ids=[str(tid) for tid in s.get("allowed_teacher_ids", [])] if s.get("allowed_teacher_ids") else None,
                    allowed_room_ids=[str(rid) for rid in s.get("allowed_room_ids", [])] if s.get("allowed_room_ids") else None,
                )
            )

        # -------------------------------------------------------------
        # CP-SAT Model Construction
        # -------------------------------------------------------------
        model = cp_model.CpModel()

        # Variable map: session_id -> list of (var, block_slots, teacher_id, room_id)
        session_var_map: Dict[str, List[Tuple[Any, List[TimeSlot], str, str]]] = {
            s.id: [] for s in sessions
        }

        # Organize timeslots by day in chronological order for contiguous block lookup
        slots_by_day_ordered: Dict[str, List[TimeSlot]] = {}
        for slot in self.time_slots:
            slots_by_day_ordered.setdefault(slot.day, []).append(slot)
        for d in slots_by_day_ordered:
            slots_by_day_ordered[d].sort(key=lambda sl: sl.start_time)

        # Map starting slot_index -> contiguous block of length d_slots (same day, end_time == next.start_time)
        def _get_contiguous_blocks(d_slots: int) -> List[List[TimeSlot]]:
            if d_slots <= 1:
                return [[sl] for sl in self.time_slots]
            blocks: List[List[TimeSlot]] = []
            for day_slots in slots_by_day_ordered.values():
                if len(day_slots) < d_slots:
                    continue
                for idx in range(len(day_slots) - d_slots + 1):
                    candidate_block = day_slots[idx : idx + d_slots]
                    is_contiguous = all(
                        candidate_block[k].end_time == candidate_block[k + 1].start_time
                        for k in range(d_slots - 1)
                    )
                    if is_contiguous:
                        blocks.append(candidate_block)
            return blocks

        # Track usage per resource and timeslot
        teacher_slot_vars: Dict[Tuple[str, int], List[Any]] = {}
        room_slot_vars: Dict[Tuple[str, int], List[Any]] = {}
        division_slot_vars: Dict[Tuple[str, int], List[Any]] = {}
        batch_slot_vars: Dict[Tuple[str, int], List[Any]] = {}

        for s in sessions:
            # 1. Determine qualified teachers
            candidate_teachers: List[TeacherInfo] = []
            for t_info in teachers_by_id.values():
                if s.allowed_teacher_ids and t_info.id not in s.allowed_teacher_ids:
                    continue
                if s.subject_id in t_info.qualified_subject_ids:
                    candidate_teachers.append(t_info)

            if not candidate_teachers:
                err_msg = (
                    f"Session {s.id} (Subject: {s.subject_id}) has no qualified teachers "
                    f"assigned via TeacherSubject."
                )
                errors.append(err_msg)
                conflicts.append(f"UNASSIGNED_TEACHER: {err_msg}")
                continue

            # 2. Determine eligible rooms by session type and capacity
            div_info = divisions_by_id.get(s.division_id)
            required_cap = (
                s.required_capacity
                if s.required_capacity is not None
                else (div_info.resolve_required_capacity() if div_info else None)
            )

            type_matched_rooms: List[RoomInfo] = []
            candidate_rooms: List[RoomInfo] = []
            for r_info in rooms_by_id.values():
                if r_info.status != "AVAILABLE":
                    continue
                if s.allowed_room_ids and r_info.id not in s.allowed_room_ids:
                    continue

                if s.session_type == "PRACTICAL":
                    if r_info.room_type != "LABORATORY":
                        continue
                elif s.session_type in ("LECTURE", "TUTORIAL"):
                    if r_info.room_type != "CLASSROOM":
                        continue
                else:
                    continue

                type_matched_rooms.append(r_info)
                if s.session_type != "PRACTICAL" and required_cap is not None:
                    if r_info.capacity is None or r_info.capacity < required_cap:
                        continue
                candidate_rooms.append(r_info)

            if not candidate_rooms:
                expected_type = "LABORATORY" if s.session_type == "PRACTICAL" else "CLASSROOM"
                if type_matched_rooms and required_cap is not None:
                    err_msg = (
                        f"Session {s.id} (Type: {s.session_type}) has no available {expected_type} "
                        f"with sufficient capacity (required: {required_cap})."
                    )
                    errors.append(err_msg)
                    conflicts.append(f"INSUFFICIENT_CAPACITY: {err_msg}")
                else:
                    err_msg = (
                        f"Session {s.id} (Type: {s.session_type}) has no available matching "
                        f"{expected_type} resources."
                    )
                    errors.append(err_msg)
                    conflicts.append(f"RESOURCE_UNAVAILABLE: {err_msg}")
                continue

            # 3. Create decision variables for valid contiguous slot blocks
            d_slots = max(1, s.duration_slots)
            candidate_blocks = _get_contiguous_blocks(d_slots)
            for block_slots in candidate_blocks:
                start_slot = block_slots[0]

                # Check division / subject hard restrictions across every slot in the block
                if any(
                    constraint_map.is_assignment_banned(
                        teacher_id=None,
                        subject_id=s.subject_id,
                        division_id=s.division_id,
                        day=b_slot.day,
                        slot_start=b_slot.start_time,
                        slot_end=b_slot.end_time,
                    )
                    for b_slot in block_slots
                ):
                    continue

                for teacher in candidate_teachers:
                    # Teacher Leave Check across every slot in the block
                    if any(b_slot.day in teacher.leave_days for b_slot in block_slots):
                        continue

                    # Teacher Availability Check across every slot in the block
                    is_unavailable = False
                    for b_slot in block_slots:
                        for u_day, u_start, u_end in teacher.unavailable_slots:
                            if b_slot.day == u_day:
                                if not (b_slot.end_time <= u_start or b_slot.start_time >= u_end):
                                    is_unavailable = True
                                    break
                        if is_unavailable:
                            break
                    if is_unavailable:
                        continue

                    # Teacher Hard Natural-Language Constraints Check across every slot in the block
                    if any(
                        constraint_map.is_assignment_banned(
                            teacher_id=teacher.id,
                            subject_id=s.subject_id,
                            division_id=s.division_id,
                            day=b_slot.day,
                            slot_start=b_slot.start_time,
                            slot_end=b_slot.end_time,
                        )
                        for b_slot in block_slots
                    ):
                        continue

                    if s.session_type == "PRACTICAL":
                        if self.config.excluded_practical_days:
                            if block_slots[0].day in {d.upper() for d in self.config.excluded_practical_days}:
                                continue
                        if self.config.practical_time_window and self.config.practical_time_window.get("is_hard"):
                            pw_s = _normalize_time_str(self.config.practical_time_window["start_time"])
                            pw_e = _normalize_time_str(self.config.practical_time_window["end_time"])
                            b_s = _normalize_time_str(block_slots[0].start_time)
                            b_e = _normalize_time_str(block_slots[-1].end_time)
                            if not (b_s >= pw_s and b_e <= pw_e):
                                continue

                    for room in candidate_rooms:
                        var_name = f"x_{s.id}_{start_slot.slot_index}_{teacher.id[:8]}_{room.id[:8]}"
                        x_var = model.NewBoolVar(var_name)

                        session_var_map[s.id].append((x_var, block_slots, teacher.id, room.id))

                        for b_slot in block_slots:
                            # Record for teacher overlap on every slot in the block
                            teacher_key = (teacher.id, b_slot.slot_index)
                            teacher_slot_vars.setdefault(teacher_key, []).append(x_var)

                            # Record for room overlap on every slot in the block
                            room_key = (room.id, b_slot.slot_index)
                            room_slot_vars.setdefault(room_key, []).append(x_var)

                            # Record for division overlap on every slot in the block
                            div_key = (s.division_id, b_slot.slot_index)
                            division_slot_vars.setdefault(div_key, []).append(x_var)


        # If any session has 0 candidate variables, the model is immediately infeasible
        has_empty_candidates = False
        for s in sessions:
            if not session_var_map[s.id]:
                has_empty_candidates = True
                conflicts.append(f"UNSCHEDULEABLE_SESSION: Session {s.id} cannot be placed in any valid timeslot/resource combination.")
                qualified_for_s = [
                    t for t in teachers_by_id.values()
                    if (not s.allowed_teacher_ids or t.id in s.allowed_teacher_ids)
                    and s.subject_id in t.qualified_subject_ids
                ]
                if s.duration_slots > 1 and not _get_contiguous_blocks(s.duration_slots):
                    errors.append(
                        f"Session {s.id} requires {s.duration_slots} consecutive periods, "
                        f"but no day has {s.duration_slots} contiguous timeslots available."
                    )
                elif qualified_for_s and all(
                    all(slot.day in t.leave_days for slot in self.time_slots)
                    for t in qualified_for_s
                ):
                    errors.append(
                        f"Session {s.id} cannot be scheduled: all qualified teachers are on approved leave across all configured days."
                    )
                elif qualified_for_s:
                    errors.append(
                        f"Session {s.id} cannot be scheduled: no valid timeslot/resource combination satisfies all teacher leave, availability, duration, and constraint rules."
                    )

        if errors or has_empty_candidates:
            return {
                "status": self.STATUS_INFEASIBLE,
                "assignments": [],
                "conflicts": conflicts,
                "errors": errors,
            }

        # -------------------------------------------------------------
        # Constraints Application
        # -------------------------------------------------------------

        # 1. Exactly one assignment per session
        for s in sessions:
            vars_for_session = [item[0] for item in session_var_map[s.id]]
            model.AddExactlyOne(vars_for_session)

        # 2. Teacher no-overlap constraint
        for (t_id, slot_idx), vars_list in teacher_slot_vars.items():
            if len(vars_list) > 1:
                model.AddAtMostOne(vars_list)

        # 2b. Teacher daily and weekly workload targets (soft preference — never block required sessions)
        soft_workload_penalties: List[Any] = []
        for t_id, t_info in teachers_by_id.items():
            if t_info.max_periods_per_day is not None:
                by_day: Dict[str, List[Any]] = {}
                for entries in session_var_map.values():
                    for x_var, block_slots, tid, _ in entries:
                        if tid == t_id:
                            for b_sl in block_slots:
                                by_day.setdefault(b_sl.day, []).append(x_var)
                for d_name, day_vars in by_day.items():
                    excess_day = model.NewIntVar(0, len(day_vars), f"t_day_excess_{t_id}_{d_name}")
                    model.Add(sum(day_vars) - t_info.max_periods_per_day <= excess_day)
                    soft_workload_penalties.append(excess_day * 10)
            if t_info.max_periods_per_week is not None:
                week_vars = [
                    v
                    for (tid, _), vlist in teacher_slot_vars.items()
                    if tid == t_id
                    for v in vlist
                ]
                if week_vars:
                    excess_week = model.NewIntVar(0, len(week_vars), f"t_week_excess_{t_id}")
                    model.Add(sum(week_vars) - t_info.max_periods_per_week <= excess_week)
                    soft_workload_penalties.append(excess_week * 5)

        # 3. Room no-overlap constraint (classroom or laboratory)
        for (r_id, slot_idx), vars_list in room_slot_vars.items():
            if len(vars_list) > 1:
                model.AddAtMostOne(vars_list)

        # 4. Division and Batch no-overlap constraints
        for slot in self.time_slots:
            slot_idx = slot.slot_index
            for d_id, div_info in divisions_by_id.items():
                full_div_vars = division_slot_vars.get((d_id, slot_idx), [])
                if len(full_div_vars) > 1:
                    model.AddAtMostOne(full_div_vars)

        # -------------------------------------------------------------
        # Soft Constraints / Objective Formulation (Phase 8)
        # -------------------------------------------------------------
        # Organize timeslots by day in chronological order
        slots_by_day: Dict[str, List[TimeSlot]] = {}
        for slot in self.time_slots:
            slots_by_day.setdefault(slot.day, []).append(slot)
        for d in slots_by_day:
            slots_by_day[d].sort(key=lambda sl: sl.start_time)

        penalties: List[Any] = []
        penalty_terms: Dict[str, List[Any]] = {
            "subject_distribution": [],
            "consecutive_same_subject": [],
            "teacher_consecutive_classes": [],
            "division_gaps": [],
            "daily_load_balance": [],
            "natural_language_preferences": [],
            "early_period": [],
            "practical_distribution": [],
        }
        if self.config.max_practicals_per_day is not None and self.config.max_practicals_per_day >= 0:
            max_p = int(self.config.max_practicals_per_day)
            prac_div_ids = {s.division_id for s in sessions if s.session_type == "PRACTICAL"}
            for d_id in prac_div_ids:
                for day_name in slots_by_day:
                    prac_day_vars = [
                        x_var
                        for s in sessions
                        if s.division_id == d_id and s.session_type == "PRACTICAL"
                        for x_var, block_slots, _t_id, _r_id in session_var_map[s.id]
                        if block_slots[0].day == day_name
                    ]
                    if prac_day_vars:
                        model.Add(sum(prac_day_vars) <= max_p)

        opt = self.config.optimization

        if opt.enabled:
            # 1. SUBJECT_DISTRIBUTION
            # Penalize multiple sessions of the same subject on the same day for a division
            if opt.subject_distribution_weight > 0:
                div_subj_sessions: Dict[Tuple[str, str], List[SchedulingSession]] = {}
                for s in sessions:
                    div_subj_sessions.setdefault((s.division_id, s.subject_id), []).append(s)

                for (d_id, subj_id), s_list in div_subj_sessions.items():
                    if len(s_list) > 1:
                        for day, day_slots in slots_by_day.items():
                            day_slot_indices = {sl.slot_index for sl in day_slots}
                            day_vars = []
                            for s in s_list:
                                for x_var, block_slots, _, _ in session_var_map[s.id]:
                                    if block_slots[0].slot_index in day_slot_indices:
                                        day_vars.append(x_var)

                            if len(day_vars) > 1:
                                excess = model.NewIntVar(0, len(day_vars), f"excess_subj_{d_id[:8]}_{subj_id[:8]}_{day}")
                                model.Add(excess >= sum(day_vars) - 1)
                                model.Add(excess >= 0)
                                term = excess * opt.subject_distribution_weight
                                penalties.append(term)
                                penalty_terms["subject_distribution"].append(term)

            # 2. CONSECUTIVE_SAME_SUBJECT
            # Penalize consecutive sessions of the same subject for the same division/batch
            if opt.consecutive_subject_weight > 0:
                div_subj_sessions = {}
                for s in sessions:
                    div_subj_sessions.setdefault((s.division_id, s.subject_id), []).append(s)

                for (d_id, subj_id), s_list in div_subj_sessions.items():
                    if len(s_list) > 1:
                        for day, day_slots in slots_by_day.items():
                            for k in range(len(day_slots) - 1):
                                slot_k = day_slots[k]
                                slot_k1 = day_slots[k + 1]
                                if slot_k.end_time == slot_k1.start_time:
                                    vars_k = [
                                        x for s in s_list
                                        for x, block_slots, _, _ in session_var_map[s.id]
                                        if any(sl.slot_index == slot_k.slot_index for sl in block_slots)
                                    ]
                                    vars_k1 = [
                                        x for s in s_list
                                        for x, block_slots, _, _ in session_var_map[s.id]
                                        if any(sl.slot_index == slot_k1.slot_index for sl in block_slots)
                                    ]
                                    if vars_k and vars_k1:
                                        is_consec = model.NewBoolVar(f"consec_subj_{d_id[:8]}_{subj_id[:8]}_{day}_{k}")
                                        model.Add(sum(vars_k) + sum(vars_k1) <= 1 + is_consec)
                                        term = is_consec * opt.consecutive_subject_weight
                                        penalties.append(term)
                                        penalty_terms["consecutive_same_subject"].append(term)

            # 3. TEACHER_CONSECUTIVE_CLASSES
            # Penalize consecutive teaching blocks for the same teacher
            if opt.teacher_consecutive_weight > 0:
                for t_id in teachers_by_id:
                    for day, day_slots in slots_by_day.items():
                        for k in range(len(day_slots) - 1):
                            slot_k = day_slots[k]
                            slot_k1 = day_slots[k + 1]
                            if slot_k.end_time == slot_k1.start_time:
                                vars_k = teacher_slot_vars.get((t_id, slot_k.slot_index), [])
                                vars_k1 = teacher_slot_vars.get((t_id, slot_k1.slot_index), [])
                                # Exclude same multi-period session variables so a single practical block
                                # never penalizes itself as two consecutive teaching sessions.
                                shared_idx = {v.Index() for v in vars_k} & {v.Index() for v in vars_k1}
                                distinct_k = [v for v in vars_k if v.Index() not in shared_idx]
                                distinct_k1 = [v for v in vars_k1 if v.Index() not in shared_idx]
                                if distinct_k and distinct_k1:
                                    t_consec = model.NewBoolVar(f"t_consec_{t_id[:8]}_{day}_{k}")
                                    model.Add(sum(distinct_k) + sum(distinct_k1) <= 1 + t_consec)
                                    term = t_consec * opt.teacher_consecutive_weight
                                    penalties.append(term)
                                    penalty_terms["teacher_consecutive_classes"].append(term)

            # 4. DIVISION_GAPS
            # Penalize idle gap slots between classes for the same division on a day
            if opt.division_gap_weight > 0:
                for d_id, div_info in divisions_by_id.items():
                    for day, day_slots in slots_by_day.items():
                        m = len(day_slots)
                        if m >= 3:
                            occ_vars: List[Any] = []
                            for slot in day_slots:
                                all_slot_div_vars = division_slot_vars.get((d_id, slot.slot_index), [])
                                if not all_slot_div_vars:
                                    occ_k = model.NewBoolVar(f"occ_zero_{d_id[:8]}_{day}_{slot.slot_index}")
                                    model.Add(occ_k == 0)
                                    occ_vars.append(occ_k)
                                elif len(all_slot_div_vars) == 1:
                                    occ_vars.append(all_slot_div_vars[0])
                                else:
                                    occ_k = model.NewBoolVar(f"occ_{d_id[:8]}_{day}_{slot.slot_index}")
                                    model.Add(sum(all_slot_div_vars) >= 1).OnlyEnforceIf(occ_k)
                                    model.Add(sum(all_slot_div_vars) == 0).OnlyEnforceIf(occ_k.Not())
                                    occ_vars.append(occ_k)

                            prefix_active: List[Any] = [None] * m
                            prefix_active[0] = occ_vars[0]
                            for k in range(1, m):
                                p_var = model.NewBoolVar(f"pref_{d_id[:8]}_{day}_{k}")
                                model.AddMaxEquality(p_var, [prefix_active[k - 1], occ_vars[k]])
                                prefix_active[k] = p_var

                            suffix_active: List[Any] = [None] * m
                            suffix_active[m - 1] = occ_vars[m - 1]
                            for k in range(m - 2, -1, -1):
                                s_var = model.NewBoolVar(f"suff_{d_id[:8]}_{day}_{k}")
                                model.AddMaxEquality(s_var, [suffix_active[k + 1], occ_vars[k]])
                                suffix_active[k] = s_var

                            for k in range(1, m - 1):
                                is_gap = model.NewBoolVar(f"gap_{d_id[:8]}_{day}_{k}")
                                model.AddBoolAnd([prefix_active[k - 1], suffix_active[k + 1], occ_vars[k].Not()]).OnlyEnforceIf(is_gap)
                                model.AddBoolOr([prefix_active[k - 1].Not(), suffix_active[k + 1].Not(), occ_vars[k]]).OnlyEnforceIf(is_gap.Not())
                                term = is_gap * opt.division_gap_weight
                                penalties.append(term)
                                penalty_terms["division_gaps"].append(term)

            # 5. DAILY_LOAD_BALANCE
            # Penalize uneven number of sessions across days for the same division
            if opt.daily_load_balance_weight > 0 and len(slots_by_day) > 1:
                for d_id, div_info in divisions_by_id.items():
                    day_loads: List[Any] = []
                    max_possible = max(len(s_list) for s_list in slots_by_day.values())
                    for day, day_slots in slots_by_day.items():
                        day_div_vars = []
                        for slot in day_slots:
                            day_div_vars.extend(division_slot_vars.get((d_id, slot.slot_index), []))
                        day_loads.append(sum(day_div_vars))

                    max_load = model.NewIntVar(0, max_possible, f"max_load_{d_id[:8]}")
                    min_load = model.NewIntVar(0, max_possible, f"min_load_{d_id[:8]}")
                    for dl in day_loads:
                        model.Add(max_load >= dl)
                        model.Add(min_load <= dl)

                    load_diff = model.NewIntVar(0, max_possible, f"load_diff_{d_id[:8]}")
                    model.Add(load_diff == max_load - min_load)
                    term = load_diff * opt.daily_load_balance_weight
                    penalties.append(term)
                    penalty_terms["daily_load_balance"].append(term)

            # 6. NATURAL_LANGUAGE_PREFERENCES (Phase 9C Soft Constraints)
            if constraint_map.soft_preferences:
                for pref in constraint_map.soft_preferences:
                    for s in sessions:
                        match_session = True
                        if pref.constraint_type in ("SUBJECT_TIME_PREFERENCE", "SUBJECT_DAY_RESTRICTION"):
                            if pref.target_id and s.subject_id != pref.target_id:
                                match_session = False
                        elif pref.constraint_type == "SESSION_TIME_PREFERENCE":
                            if pref.session_type and s.session_type != pref.session_type:
                                match_session = False
                            if pref.target_id and s.subject_id != pref.target_id:
                                match_session = False
                        elif pref.constraint_type == "DIVISION_TIME_RESTRICTION":
                            if getattr(pref, "is_hard", False) or getattr(pref, "preferred_days", None):
                                continue
                            if pref.target_id and s.division_id != pref.target_id:
                                match_session = False

                        if not match_session:
                            continue

                        for x_var, block_slots, t_id, r_id in session_var_map[s.id]:
                            if pref.constraint_type in ("TEACHER_TIME_RESTRICTION", "TEACHER_DAY_RESTRICTION"):
                                if pref.target_id and t_id != pref.target_id:
                                    continue

                            in_preferred = True
                            if pref.preferred_day and block_slots[0].day != pref.preferred_day:
                                in_preferred = False

                            if pref.preferred_start_time and pref.preferred_end_time:
                                n_slot_start = _normalize_time_str(block_slots[0].start_time)
                                n_slot_end = _normalize_time_str(block_slots[-1].end_time)
                                n_pref_start = _normalize_time_str(pref.preferred_start_time)
                                n_pref_end = _normalize_time_str(pref.preferred_end_time)
                                if not (n_slot_start >= n_pref_start and n_slot_end <= n_pref_end):
                                    in_preferred = False

                            if not in_preferred:
                                term = x_var * pref.penalty_weight
                                penalties.append(term)
                                penalty_terms["natural_language_preferences"].append(term)

            # Hard DIVISION_TIME_RESTRICTION (e.g. ProgramScheduleConfig lunch & break intervals)
            for pref in (self.config.custom_constraints or []):
                if (
                    getattr(pref, "constraint_type", None) == "DIVISION_TIME_RESTRICTION"
                    and getattr(pref, "mode", None) == "AVOID"
                    and getattr(pref, "is_hard", False)
                ):
                    p_start = _normalize_time_str(pref.preferred_start_time) if pref.preferred_start_time else None
                    p_end = _normalize_time_str(pref.preferred_end_time) if pref.preferred_end_time else None
                    for s in sessions:
                        if pref.target_id and s.division_id != pref.target_id:
                            continue
                        for x_var, block_slots, _t_id, _r_id in session_var_map[s.id]:
                            if pref.preferred_day and block_slots[0].day != pref.preferred_day:
                                continue
                            if p_start and p_end:
                                b_start = _normalize_time_str(block_slots[0].start_time)
                                b_end = _normalize_time_str(block_slots[-1].end_time)
                                if b_start < p_end and b_end > p_start:
                                    model.Add(x_var == 0)

            # Hard Daily Occupied-Period Capacity per Division (Phase C6.4 / C6.5)
            if self.config.max_periods_per_day is not None or self.config.daily_period_limits:
                div_ids_in_sessions = {s.division_id for s in sessions}
                for d_id in div_ids_in_sessions:
                    for day_name in slots_by_day:
                        cap = (self.config.daily_period_limits or {}).get(day_name, self.config.max_periods_per_day)
                        if cap is None or cap <= 0:
                            continue
                        day_terms = []
                        for s in sessions:
                            if s.division_id != d_id:
                                continue
                            for x_var, block_slots, _t_id, _r_id in session_var_map[s.id]:
                                if block_slots[0].day == day_name:
                                    day_terms.append(x_var * len(block_slots))
                        if day_terms:
                            model.Add(sum(day_terms) <= cap)

            # Hard Exact Distinct Practical Days per Week per Division (Phase C6.5)
            if self.config.exact_practical_days is not None and self.config.exact_practical_days > 0:
                prac_div_ids = {s.division_id for s in sessions if s.session_type == "PRACTICAL"}
                for d_id in prac_div_ids:
                    day_bools = []
                    for day_name in slots_by_day:
                        prac_day_vars = [
                            x_var
                            for s in sessions
                            if s.division_id == d_id and s.session_type == "PRACTICAL"
                            for x_var, block_slots, _t_id, _r_id in session_var_map[s.id]
                            if block_slots[0].day == day_name
                        ]
                        b_var = model.NewBoolVar(f"prac_day_{d_id}_{day_name}")
                        if prac_day_vars:
                            model.AddMaxEquality(b_var, prac_day_vars)
                        else:
                            model.Add(b_var == 0)
                        day_bools.append(b_var)
                    model.Add(sum(day_bools) == self.config.exact_practical_days)

            # Hard Excluded Practical Days (Phase C7.2)
            if self.config.excluded_practical_days:
                excl_set = {d.upper() for d in self.config.excluded_practical_days}
                for s in sessions:
                    if s.session_type != "PRACTICAL":
                        continue
                    for x_var, block_slots, _t_id, _r_id in session_var_map[s.id]:
                        if block_slots[0].day in excl_set:
                            model.Add(x_var == 0)

            # 7. EXISTING_ASSIGNMENT_PRESERVATION (Phase A5)
            # Small tie-breaking penalty for changing an existing timetable assignment,
            # so valid assignments are preserved unless a higher-priority soft constraint improves quality.
            if opt.preservation_weight > 0:
                for s in sessions:
                    has_pref = any(
                        [
                            s.preferred_day,
                            s.preferred_start_time,
                            s.preferred_teacher_id,
                            s.preferred_room_id,
                        ]
                    )
                    if not has_pref:
                        continue
                    for x_var, block_slots, t_id, r_id in session_var_map[s.id]:
                        diff_cost = 0
                        if s.preferred_day and block_slots[0].day != s.preferred_day:
                            diff_cost += 1
                        elif s.preferred_start_time and _normalize_time_str(block_slots[0].start_time) != _normalize_time_str(s.preferred_start_time):
                            diff_cost += 1
                        if s.preferred_teacher_id and t_id != s.preferred_teacher_id:
                            diff_cost += 1
                        if s.preferred_room_id and r_id != s.preferred_room_id:
                            diff_cost += 1
                        if diff_cost > 0:
                            penalties.append(x_var * (diff_cost * max(opt.preservation_weight, 15)))
                        elif (
                            s.preferred_day
                            and s.preferred_start_time
                            and s.preferred_teacher_id
                            and s.preferred_room_id
                        ):
                            model.AddHint(x_var, 1)

        if penalties:
            # Practical Time Window: hard only when is_hard=True, otherwise soft preference
            if self.config.practical_time_window:
                pw_start = _normalize_time_str(self.config.practical_time_window["start_time"])
                pw_end = _normalize_time_str(self.config.practical_time_window["end_time"])
                is_hard_pw = bool(self.config.practical_time_window.get("is_hard"))
                for s in sessions:
                    if s.session_type != "PRACTICAL":
                        continue
                    for x_var, block_slots, _t_id, _r_id in session_var_map[s.id]:
                        b_s = _normalize_time_str(block_slots[0].start_time)
                        b_e = _normalize_time_str(block_slots[-1].end_time)
                        if not (b_s >= pw_start and b_e <= pw_end):
                            if is_hard_pw:
                                model.Add(x_var == 0)
                            else:
                                penalties.append(x_var * 25)

                if self.config.practical_first_lectures_after is not None and self.config.practical_first_lectures_after > 0:
                    req_lecs = int(self.config.practical_first_lectures_after)
                    prac_div_ids = {s.division_id for s in sessions if s.session_type == "PRACTICAL"}
                    for d_id in prac_div_ids:
                        for day_name in slots_by_day:
                            prac_day_vars = [
                                x_var
                                for s in sessions
                                if s.division_id == d_id and s.session_type == "PRACTICAL"
                                for x_var, block_slots, _t_id, _r_id in session_var_map[s.id]
                                if block_slots[0].day == day_name
                            ]
                            if not prac_day_vars:
                                continue
                            has_prac = model.NewBoolVar(f"pfirst_{d_id}_{day_name}")
                            model.AddMaxEquality(has_prac, prac_day_vars)
                            lec_after_vars = []
                            for s in sessions:
                                if s.division_id != d_id or s.session_type != "LECTURE":
                                    continue
                                for x_var, block_slots, _t_id, _r_id in session_var_map[s.id]:
                                    if block_slots[0].day != day_name:
                                        continue
                                    if _normalize_time_str(block_slots[0].start_time) < pw_end:
                                        model.Add(x_var == 0).OnlyEnforceIf(has_prac)
                                    else:
                                        lec_after_vars.append(x_var)
                            if lec_after_vars:
                                model.Add(sum(lec_after_vars) >= req_lecs).OnlyEnforceIf(has_prac)
                            else:
                                model.Add(has_prac == 0)

            # 8. PREFERRED_PRACTICAL_DAYS (Phase C7.5 soft preference)
            if self.config.preferred_practical_days:
                pref_prac_set = {d.upper() for d in self.config.preferred_practical_days}
                for s in sessions:
                    if s.session_type != "PRACTICAL":
                        continue
                    for x_var, block_slots, _t_id, _r_id in session_var_map[s.id]:
                        if block_slots[0].day not in pref_prac_set:
                            penalties.append(x_var * 25)

            # 9. Soft Morning Practical Preference
            per_day_rank = {}
            for _day, _d_slots in slots_by_day.items():
                for _rank, _ts in enumerate(sorted(_d_slots, key=lambda x: x.start_time)):
                    per_day_rank[_ts.slot_index] = _rank
            for s in sessions:
                if s.session_type == "PRACTICAL":
                    for x_var, block_slots, _t_id, _r_id in session_var_map[s.id]:
                        if _normalize_time_str(block_slots[0].start_time) >= "13:00:00":
                            penalties.append(x_var * 15)
                        first_slot_rank = per_day_rank.get(getattr(block_slots[0], "slot_index", 0), 0)
                        if first_slot_rank > 0:
                            penalties.append(x_var * (first_slot_rank * 4))

            # 10. Soft Multi-Day DIVISION_TIME_RESTRICTION (Phase T29: PREFER)
            for pref in (self.config.custom_constraints or []):
                if (
                    getattr(pref, "constraint_type", None) == "DIVISION_TIME_RESTRICTION"
                    and getattr(pref, "mode", None) == "PREFER"
                ):
                    pref_days = getattr(pref, "preferred_days", None) or (
                        [pref.preferred_day] if getattr(pref, "preferred_day", None) else []
                    )
                    p_start = _normalize_time_str(pref.preferred_start_time) if getattr(pref, "preferred_start_time", None) else None
                    p_end = _normalize_time_str(pref.preferred_end_time) if getattr(pref, "preferred_end_time", None) else None
                    for s in sessions:
                        if getattr(pref, "target_id", None) and s.division_id != pref.target_id:
                            continue
                        for x_var, block_slots, _t_id, _r_id in session_var_map[s.id]:
                            day_ok = not pref_days or block_slots[0].day in pref_days
                            time_ok = True
                            if p_start and p_end:
                                b_start = _normalize_time_str(block_slots[0].start_time)
                                b_end = _normalize_time_str(block_slots[-1].end_time)
                                time_ok = b_start >= p_start and b_end <= p_end
                            if not (day_ok and time_ok):
                                pref_weight = int(getattr(pref, "penalty_weight", None) or 25)
                                term = x_var * pref_weight
                                penalties.append(term)
                                if "natural_language_preferences" in penalty_terms:
                                    penalty_terms["natural_language_preferences"].append(term)

            # Soft practical-day spread: discourage >1 practical session per division on the same day
            if opt.enabled:
                for d_id in divisions_by_id:
                    for day in slots_by_day:
                        p_vars = [
                            x_var
                            for s in sessions
                            if s.session_type == "PRACTICAL" and s.division_id == d_id
                            for x_var, block_slots, _t_id, _r_id in session_var_map[s.id]
                            if block_slots[0].day == day
                        ]
                        if len(p_vars) > 1:
                            p_excess = model.NewIntVar(0, len(p_vars) - 1, f"prac_spread_{d_id[:6]}_{day[:3]}")
                            model.Add(sum(p_vars) - 1 <= p_excess)
                            p_term = p_excess * 15
                            penalties.append(p_term)
                            penalty_terms["practical_distribution"].append(p_term)

        if opt.enabled and not getattr(opt, "lexicographic", False):
            per_day_rank = {}
            for _day, _d_slots in slots_by_day.items():
                for _rank, _ts in enumerate(sorted(_d_slots, key=lambda x: x.start_time)):
                    per_day_rank[_ts.slot_index] = _rank
            for s in sessions:
                for x_var, block_slots, _t_id, _r_id in session_var_map[s.id]:
                    rank = per_day_rank.get(block_slots[0].slot_index, 0)
                    term = x_var * (1 + rank)
                    penalties.append(term)
                    penalty_terms["early_period"].append(term)
            model.Minimize(sum(penalties) + sum(soft_workload_penalties))

        # -------------------------------------------------------------
        # Solve Model (Single-Stage or 4-Stage Lexicographic)
        # -------------------------------------------------------------
        import time as _time
        solver = cp_model.CpSolver()
        solver.parameters.random_seed = self.config.random_seed
        solver.parameters.num_search_workers = (
            1 if self.config.deterministic else self.config.num_search_workers
        )

        if getattr(opt, "lexicographic", False) and opt.enabled:
            total_budget = max(5.0, float(self.config.time_limit_seconds))
            t_start = _time.monotonic()
            stage_reports = []
            all_optimal = True
            moved_terms = [
                x_var
                for s in sessions
                if any([s.preferred_day, s.preferred_start_time, s.preferred_teacher_id, s.preferred_room_id])
                for x_var, block_slots, t_id, r_id in session_var_map[s.id]
                if (
                    (s.preferred_day and block_slots[0].day != s.preferred_day)
                    or (s.preferred_start_time and _normalize_time_str(block_slots[0].start_time) != _normalize_time_str(s.preferred_start_time))
                    or (s.preferred_teacher_id and t_id != s.preferred_teacher_id)
                    or (s.preferred_room_id and r_id != s.preferred_room_id)
                )
            ]
            zero_gap_set = {(str(d_id), str(day).upper()) for (d_id, day) in (getattr(opt, "source_zero_gap_pairs", None) or [])}
            zero_gap_terms = [
                g_var
                for (d_id, day), g_var in locals().get("gap_vars_by_div_day", {}).items()
                if (str(d_id), str(day).upper()) in zero_gap_set
            ] if zero_gap_set else []
            stages = [
                ("compactness", locals().get("gap_penalty_terms", [])),
                ("zero_gap_preservation", zero_gap_terms),
                ("stability", moved_terms),
                ("natural_language_preferences", penalty_terms.get("natural_language_preferences", [])),
                ("soft_preferences", penalties + soft_workload_penalties),
            ]
            solver_status = cp_model.UNKNOWN
            for st_name, st_terms in stages:
                rem = max(1.0, total_budget - (_time.monotonic() - t_start))
                if not st_terms:
                    continue
                model.Minimize(sum(st_terms))
                stage_solver = cp_model.CpSolver()
                stage_solver.parameters.random_seed = self.config.random_seed
                stage_solver.parameters.num_search_workers = (
                    1 if self.config.deterministic else self.config.num_search_workers
                )
                stage_solver.parameters.max_time_in_seconds = rem
                st_status = stage_solver.Solve(model)
                if st_status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                    if solver_status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                        solver_status = st_status
                    all_optimal = False
                    break
                solver = stage_solver
                solver_status = st_status
                if st_status != cp_model.OPTIMAL:
                    all_optimal = False
                best_val = int(round(stage_solver.ObjectiveValue()))
                stage_reports.append({
                    "stage": st_name,
                    "status": "OPTIMAL" if st_status == cp_model.OPTIMAL else "FEASIBLE",
                    "objective": best_val,
                    "bound": stage_solver.BestObjectiveBound(),
                    "wall_time": round(stage_solver.WallTime(), 3),
                })
                model.Add(sum(st_terms) <= best_val)
            if solver_status == cp_model.OPTIMAL and not all_optimal:
                solver_status = cp_model.FEASIBLE
        else:
            solver.parameters.max_time_in_seconds = self.config.time_limit_seconds
            solver_status = solver.Solve(model)

        if solver_status == cp_model.OPTIMAL:
            status_str = self.STATUS_OPTIMAL
        elif solver_status == cp_model.FEASIBLE:
            status_str = self.STATUS_FEASIBLE
        elif solver_status == cp_model.INFEASIBLE:
            status_str = self.STATUS_INFEASIBLE
        elif solver_status == cp_model.MODEL_INVALID:
            status_str = self.STATUS_MODEL_INVALID
        else:
            status_str = self.STATUS_UNKNOWN

        if solver_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            assignments = []
            for s in sessions:
                for x_var, block_slots, teacher_id, room_id in session_var_map[s.id]:
                    if solver.Value(x_var) == 1:
                        room_info = rooms_by_id[room_id]
                        assignments.append(
                            {
                                "session_id": s.id,
                                "subject_id": s.subject_id,
                                "division_id": s.division_id,
                                "teacher_id": teacher_id,
                                "room_id": room_id,
                                "classroom_id": room_id if room_info.room_type == "CLASSROOM" else None,
                                "laboratory_id": room_id if room_info.room_type == "LABORATORY" else None,
                                "day": block_slots[0].day,
                                "start_time": block_slots[0].start_time,
                                "end_time": block_slots[-1].end_time,
                                "duration_slots": len(block_slots),
                                "session_type": s.session_type,
                            }
                        )
                        break

            q_score, q_breakdown = self._compute_quality_score(assignments)
            res: Dict[str, Any] = {
                "status": status_str,
                "assignments": assignments,
                "quality_score": q_score,
                "quality_breakdown": q_breakdown,
                "conflicts": [],
                "errors": [],
            }
            if opt.enabled:
                category_penalties = {
                    cat: sum(int(solver.Value(t)) for t in terms)
                    for cat, terms in penalty_terms.items()
                }
                total_penalty = sum(category_penalties.values())
                if penalties:
                    res["objective_value"] = float(total_penalty)
                res["quality_breakdown"] = {
                    "total_penalty": total_penalty,
                    "quality_score": round(100.0 / (1.0 + total_penalty / 100.0), 2),
                    "penalties": category_penalties,
                }
            return res
        elif solver_status == cp_model.INFEASIBLE:
            return {
                "status": self.STATUS_INFEASIBLE,
                "assignments": [],
                "conflicts": ["MODEL_INFEASIBLE: Constraints cannot be simultaneously satisfied."],
                "errors": ["Schedule generation is infeasible under current constraints."],
            }
        else:
            return {
                "status": self.STATUS_UNKNOWN,
                "assignments": [],
                "conflicts": ["SOLVER_LIMIT: Solver reached time limit or returned unknown state."],
                "errors": ["Unable to determine feasibility within time limit."],
            }

    @classmethod
    def build_input_from_models(
        cls,
        semester: Any,
        sessions_to_schedule: Optional[List[Dict[str, Any]]] = None,
        config: Optional[SolverConfig] = None,
    ) -> Dict[str, Any]:
        """
        Extracts structured solver input from existing Django database models for a given Semester.
        """
        from academics.models import (
            Classroom,
            Division,
            Laboratory,
            Subject,
            TeacherAvailability,
            TeacherLeave,
            TeacherSubject,
        )
        from accounts.models import StudentProfile, TeacherProfile

        # 1. Divisions (with configured capacities & active student counts)
        divisions = list(Division.objects.filter(semester=semester))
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

        # 2. Subjects
        subjects = list(Subject.objects.filter(program=semester.program))
        subject_ids = [s.id for s in subjects]

        # 3. Teachers with TeacherSubject qualification, Availabilities, and Approved Leaves
        teacher_subjects = list(
            TeacherSubject.objects.filter(subject_id__in=subject_ids).select_related("teacher", "teacher__user")
        )
        qualified_by_teacher: Dict[str, Set[str]] = {}
        teacher_profiles: Dict[str, TeacherProfile] = {}
        for ts in teacher_subjects:
            t_id = str(ts.teacher_id)
            qualified_by_teacher.setdefault(t_id, set()).add(str(ts.subject_id))
            teacher_profiles[t_id] = ts.teacher

        teachers_data = []
        for t_id, t_profile in teacher_profiles.items():
            availabilities = list(
                TeacherAvailability.objects.filter(teacher=t_profile, is_available=False)
            )
            leaves = list(
                TeacherLeave.objects.filter(teacher=t_profile, status=TeacherLeave.Status.APPROVED)
            )

            leave_days = extract_leave_days(
                leaves,
                effective_start_date=config.effective_start_date if config else None,
                effective_end_date=config.effective_end_date if config else None,
                academic_year=semester.academic_year,
            )

            teachers_data.append(
                {
                    "id": t_id,
                    "name": t_profile.user.get_full_name() or t_profile.user.username,
                    "employee_code": t_profile.employee_code,
                    "qualified_subject_ids": list(qualified_by_teacher.get(t_id, set())),
                    "unavailable_slots": [
                        {
                            "day": a.day,
                            "start_time": str(a.start_time),
                            "end_time": str(a.end_time),
                        }
                        for a in availabilities
                    ],
                    "leave_days": list(leave_days),
                }
            )

        # 4. Rooms: Classrooms & Laboratories
        rooms_data = []
        classrooms = Classroom.objects.filter(status=Classroom.Status.AVAILABLE)
        for cr in classrooms:
            rooms_data.append(
                {
                    "id": str(cr.id),
                    "name": f"{cr.building}-{cr.room_number}",
                    "room_type": "CLASSROOM",
                    "capacity": cr.capacity,
                    "status": cr.status,
                }
            )

        laboratories = Laboratory.objects.filter(status=Laboratory.Status.AVAILABLE)
        for lab in laboratories:
            rooms_data.append(
                {
                    "id": str(lab.id),
                    "name": f"{lab.building}-{lab.lab_number} ({lab.name})",
                    "room_type": "LABORATORY",
                    "capacity": lab.capacity,
                    "status": lab.status,
                }
            )

        return {
            "semester_id": str(semester.id),
            "academic_year": semester.academic_year,
            "divisions": divisions_data,
            "teachers": teachers_data,
            "rooms": rooms_data,
            "sessions_to_schedule": sessions_to_schedule or [],
        }

    def _compute_quality_score(self, assignments: List[Dict[str, Any]]):
        """Computes a deterministic 0-100 informational quality score from solved assignments."""
        opt = self.config.optimization
        if not assignments:
            return 100, {
                "subject_distribution": 30,
                "division_gaps": 25,
                "teacher_balance": 25,
                "practical_preferences": 20,
            }

        subj_score = 30
        if opt.enabled and opt.subject_distribution_weight > 0:
            by_div_day_subj = {}
            for a in assignments:
                k = (a["division_id"], a["day"], a["subject_id"])
                by_div_day_subj[k] = by_div_day_subj.get(k, 0) + 1
            clusters = sum(max(0, cnt - 1) for cnt in by_div_day_subj.values())
            subj_score = max(0, 30 - clusters * 10)

        gap_score = 25

        bal_score = 25
        if opt.enabled and opt.daily_load_balance_weight > 0:
            t_day_counts = {}
            for a in assignments:
                t_day_counts.setdefault(a["teacher_id"], {})
                t_day_counts[a["teacher_id"]][a["day"]] = t_day_counts[a["teacher_id"]].get(a["day"], 0) + a["duration_slots"]
            max_spread = 0
            for d_map in t_day_counts.values():
                if len(d_map) > 1:
                    max_spread = max(max_spread, max(d_map.values()) - min(d_map.values()))
            bal_score = max(0, 25 - max_spread * 5)

        prac_score = 20
        if self.config.preferred_practical_days:
            pref_set = {d.upper() for d in self.config.preferred_practical_days}
            pracs = [a for a in assignments if a["session_type"] == "PRACTICAL"]
            if pracs:
                outside = sum(1 for a in pracs if a["day"] not in pref_set)
                prac_score = max(0, round(20 * (1 - outside / len(pracs))))

        total = subj_score + gap_score + bal_score + prac_score
        return total, {
            "subject_distribution": subj_score,
            "division_gaps": gap_score,
            "teacher_balance": bal_score,
            "practical_preferences": prac_score,
        }
