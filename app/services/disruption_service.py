from datetime import date, datetime, time, timedelta
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import ResourceNotFoundError, ValidationError
from app.models.domain import AgentActionDraft, ClassSession, Teacher
from app.services.reservation_service import (
    create_reservation,
    find_available_classrooms,
    release_session_reservation,
)
from app.services.scheduling_solver import (
    STANDARD_SLOTS,
    get_person_daily_sessions,
    score_candidate_slot,
)


def _overlaps(s1: datetime, e1: datetime, s2: datetime, e2: datetime) -> bool:
    return s1 < e2 and e1 > s2


def generate_reschedule_options(
    db: Session,
    session_id: int,
    reason: str,
    preferred_period: str = "morning",
    target_date: date | None = None,
    now_override: datetime | None = None,
) -> dict:
    """
    三级应急重排引擎（老师看病请假 / 教室空调故障）：
    - 时间穿越防御：当日上午已过则自动顺延推荐明日上午
    - 方案 A：原时段平替空教室 或 原时段同科目代课老师（带换档次价格预警）
    - 方案 B：全员无冲突改期（按同半天紧凑度打分排序）
    - 方案 C：最小代价拆分（冲突学生免收费 + 挂起待补进度）
    """
    session = db.get(ClassSession, session_id)
    if not session:
        raise ResourceNotFoundError(f"课次 ID={session_id} 不存在")

    tz = settings.tz
    now = now_override or datetime.now(tz)
    base_date = target_date or session.start_time.astimezone(tz).date()
    student_ids = [r.student_id for r in session.records]
    student_name_map = {r.student_id: r.student.name for r in session.records}
    headcount = max(1, len(student_ids))

    warnings: list[str] = []
    options: list[dict] = []

    candidate_dates = [base_date]
    if preferred_period == "morning" and base_date == now.date() and now.hour >= 10:
        warnings.append(
            f"当前时间已为 {now.strftime('%H:%M')}，今日上午(08:00-12:00)已不足 2 小时完整课时，已自动补充明日上午备选方案。"
        )
        candidate_dates.append(base_date + timedelta(days=1))

    if "空调" in reason or "教室" in reason:
        alt_rooms = find_available_classrooms(
            db,
            session.start_time,
            session.end_time,
            min_capacity=headcount,
            requires_multimedia=session.requires_multimedia,
            exclude_session_id=session.id,
        )
        alt_rooms = [r for r in alt_rooms if r.id != session.classroom_id]
        if alt_rooms:
            best_room = alt_rooms[0]
            options.append(
                {
                    "tier": "A_ROOM_SWAP",
                    "title": f"方案 A（时间老师不变，平移至空教室 {best_room.code}）",
                    "action": "swap_classroom",
                    "new_classroom_id": best_room.id,
                    "new_classroom_code": best_room.code,
                    "new_teacher_id": session.teacher_id,
                    "new_start_time": session.start_time.isoformat(),
                    "new_end_time": session.end_time.isoformat(),
                    "conflicting_student_ids": [],
                    "price_alert": None,
                    "score": 150,
                    "notes": ["师生时间零扰动", f"容量 {best_room.capacity} 人满足 {headcount} 人需求"],
                }
            )

    if any(k in reason for k in ("老师", "看病", "有事", "请假")):
        same_subject_teachers = db.scalars(
            select(Teacher).where(
                Teacher.subject == session.subject,
                Teacher.id != session.teacher_id,
            )
        ).all()
        for sub_t in same_subject_teachers:
            busy = db.scalar(
                select(ClassSession).where(
                    and_(
                        ClassSession.teacher_id == sub_t.id,
                        ClassSession.status != "cancelled",
                        ClassSession.start_time < session.end_time,
                        ClassSession.end_time > session.start_time,
                    )
                )
            )
            if not busy:
                price_alert = None
                if sub_t.tier != session.teacher.tier:
                    price_alert = (
                        f"价格变动预警：原老师({session.teacher.name})为 {session.teacher.tier}，"
                        f"代课老师({sub_t.name})为 {sub_t.tier}，换老师会导致学生课时费变动！"
                    )
                options.append(
                    {
                        "tier": "A_TEACHER_SWAP",
                        "title": f"方案 A（原时段不变，由同科目 {sub_t.name} 老师代课）",
                        "action": "swap_teacher",
                        "new_classroom_id": session.classroom_id,
                        "new_classroom_code": session.classroom.code,
                        "new_teacher_id": sub_t.id,
                        "new_teacher_name": sub_t.name,
                        "new_start_time": session.start_time.isoformat(),
                        "new_end_time": session.end_time.isoformat(),
                        "conflicting_student_ids": [],
                        "price_alert": price_alert,
                        "score": 120 if not price_alert else 95,
                        "notes": ["学生无需调整时间", price_alert or "老师档次一致，费用无变化"],
                    }
                )

    for d in candidate_dates:
        daily = get_person_daily_sessions(
            db,
            target_date=d,
            teacher_id=session.teacher_id,
            student_ids=student_ids,
            exclude_session_id=session.id,
        )
        for sh, eh, period in STANDARD_SLOTS:
            if preferred_period != "any" and period != preferred_period:
                continue
            cand_start = datetime.combine(d, time(sh, 0), tzinfo=tz)
            cand_end = datetime.combine(d, time(eh, 0), tzinfo=tz)
            if cand_start <= now:
                continue

            if any(_overlaps(cand_start, cand_end, s.start_time, s.end_time) for s in daily["teacher"]):
                continue

            avail_rooms = find_available_classrooms(
                db,
                cand_start,
                cand_end,
                min_capacity=headcount,
                requires_multimedia=session.requires_multimedia,
                exclude_session_id=session.id,
            )
            if not avail_rooms:
                continue

            conflicting_sids = []
            student_intervals = []
            for sid in student_ids:
                stu_sessions = daily["students"].get(sid, [])
                if any(_overlaps(cand_start, cand_end, s.start_time, s.end_time) for s in stu_sessions):
                    conflicting_sids.append(sid)
                else:
                    for s in stu_sessions:
                        student_intervals.append(
                            (s.start_time.astimezone(tz).hour, s.end_time.astimezone(tz).hour)
                        )

            teacher_intervals = [
                (s.start_time.astimezone(tz).hour, s.end_time.astimezone(tz).hour)
                for s in daily["teacher"]
            ]
            score, score_notes = score_candidate_slot(sh, eh, teacher_intervals + student_intervals)
            best_room = avail_rooms[0]

            if not conflicting_sids:
                options.append(
                    {
                        "tier": "B_RESCHEDULE_ALL",
                        "title": f"方案 B（全员无冲突改期至 {d} {sh:02d}:00-{eh:02d}:00，教室 {best_room.code}）",
                        "action": "reschedule",
                        "new_classroom_id": best_room.id,
                        "new_classroom_code": best_room.code,
                        "new_teacher_id": session.teacher_id,
                        "new_start_time": cand_start.isoformat(),
                        "new_end_time": cand_end.isoformat(),
                        "conflicting_student_ids": [],
                        "price_alert": None,
                        "score": score + 20,
                        "notes": score_notes or ["全员时间无冲突"],
                    }
                )
            elif len(conflicting_sids) < len(student_ids):
                names = [student_name_map[sid] for sid in conflicting_sids]
                options.append(
                    {
                        "tier": "C_PARTIAL_SPLIT",
                        "title": (
                            f"方案 C（最小代价拆分：{d} {sh:02d}:00-{eh:02d}:00 教室 {best_room.code}，"
                            f"{'、'.join(names)} 自动标记请假免计费并挂起补进度）"
                        ),
                        "action": "reschedule_with_leave",
                        "new_classroom_id": best_room.id,
                        "new_classroom_code": best_room.code,
                        "new_teacher_id": session.teacher_id,
                        "new_start_time": cand_start.isoformat(),
                        "new_end_time": cand_end.isoformat(),
                        "conflicting_student_ids": conflicting_sids,
                        "conflicting_student_names": names,
                        "price_alert": (
                            "专业老师小班提示：请假人数变动将导致其余出勤学生均摊单价小幅上调"
                            if session.teacher.tier == "pro" and session.class_mode == "small_class"
                            else None
                        ),
                        "score": score - 15 * len(conflicting_sids),
                        "notes": [f"冲突学生: {'、'.join(names)}（免收费+下节补进度）"] + score_notes,
                    }
                )

    options.sort(key=lambda o: o["score"], reverse=True)
    return {
        "session_id": session.id,
        "subject": session.subject,
        "teacher_name": session.teacher.name,
        "original_time": f"{session.start_time.astimezone(tz).strftime('%Y-%m-%d %H:%M')}-{session.end_time.astimezone(tz).strftime('%H:%M')}",
        "original_classroom": session.classroom.code,
        "affected_students": [
            {"id": r.student_id, "name": r.student.name, "enrollment_type": r.enrollment_type}
            for r in session.records
        ],
        "warnings": warnings,
        "options": options[:4],
    }


def create_action_draft(
    db: Session,
    action_type: str,
    summary: str,
    payload: dict,
    validation_report: dict,
) -> AgentActionDraft:
    """将 Agent 拟执行的写操作冻结为待审批草案，强制 Human-in-the-Loop"""
    draft = AgentActionDraft(
        action_type=action_type,
        summary=summary,
        payload_json=payload,
        validation_report_json=validation_report,
        status="pending",
    )
    db.add(draft)
    db.commit()
    db.refresh(draft)
    return draft


def commit_action_draft(db: Session, draft_id: str, selected_option_index: int = 0) -> dict:
    """管理员确认草案后，在单一数据库事务内原子落库并生成微信通知文案"""
    draft = db.scalar(
        select(AgentActionDraft).where(AgentActionDraft.id == draft_id).with_for_update()
    )
    if not draft:
        raise ResourceNotFoundError(f"草案 ID={draft_id} 不存在")
    if draft.status != "pending":
        raise ValidationError(f"草案当前状态为 {draft.status}，无法重复执行")

    if draft.action_type == "reschedule":
        options = draft.validation_report_json.get("options", [])
        if not options or selected_option_index >= len(options):
            raise ValidationError("所选重排方案索引无效")
        chosen = options[selected_option_index]
        session_id = draft.payload_json["session_id"]
        session = db.scalar(
            select(ClassSession).where(ClassSession.id == session_id).with_for_update()
        )
        if not session:
            raise ResourceNotFoundError(f"课次 ID={session_id} 不存在")

        new_start = datetime.fromisoformat(chosen["new_start_time"])
        new_end = datetime.fromisoformat(chosen["new_end_time"])

        release_session_reservation(db, session.id)
        create_reservation(
            db,
            classroom_id=chosen["new_classroom_id"],
            reserve_type="session",
            start_time=new_start,
            end_time=new_end,
            session_id=session.id,
            note=f"{session.subject} ({session.teacher.name})",
            auto_commit=False,
        )

        session.classroom_id = chosen["new_classroom_id"]
        session.teacher_id = chosen["new_teacher_id"]
        session.start_time = new_start
        session.end_time = new_end

        conflict_ids = set(chosen.get("conflicting_student_ids", []))
        if conflict_ids:
            for rec in session.records:
                if rec.student_id in conflict_ids:
                    rec.attendance_status = "leave"
                    rec.catchup_status = "pending"
                    rec.missed_topic = f"调课冲突待补({session.subject})"

        draft.status = "confirmed"
        db.commit()

        tz = settings.tz
        notice = (
            f"【调课通知】各位家长好，原定 {draft.validation_report_json.get('original_time')} "
            f"的 {session.subject} 课因突发情况调整至 "
            f"{new_start.astimezone(tz).strftime('%Y-%m-%d %H:%M')}-{new_end.astimezone(tz).strftime('%H:%M')}，"
            f"上课教室：{chosen['new_classroom_code']}。"
        )
        if chosen.get("conflicting_student_names"):
            notice += (
                f" {'、'.join(chosen['conflicting_student_names'])} 同学因时间冲突本次免计费，"
                "下节课将由老师抽空补齐进度，请知悉！"
            )
        return {"draft_id": draft.id, "status": "confirmed", "chosen_option": chosen, "wechat_notice": notice}

    elif draft.action_type == "external_rental":
        p = draft.payload_json
        res = create_reservation(
            db,
            classroom_id=p["classroom_id"],
            reserve_type="external_rental",
            start_time=datetime.fromisoformat(p["start_time"]),
            end_time=datetime.fromisoformat(p["end_time"]),
            note=p.get("note", "外部出租"),
            auto_commit=False,
        )
        draft.status = "confirmed"
        db.commit()
        return {"draft_id": draft.id, "status": "confirmed", "reservation_id": res.id}

    elif draft.action_type == "attendance":
        from app.services.attendance_service import submit_session_attendance

        p = draft.payload_json
        result = submit_session_attendance(
            db,
            session_id=p["session_id"],
            topic_taught=p["topic_taught"],
            entries=p["entries"],
            caught_up_record_ids=p.get("caught_up_record_ids", []),
            idempotency_key=f"draft-{draft.id}",
        )
        draft.status = "confirmed"
        db.commit()
        return {"draft_id": draft.id, "status": "confirmed", "attendance_result": result}

    raise ValidationError(f"暂不支持自动提交草案类型: {draft.action_type}")
