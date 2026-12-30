import asyncio
import csv
from datetime import date, datetime, time, timedelta
import io
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import and_, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal, get_db
from app.core.exceptions import (
    ClassroomConflictError,
    PermissionDeniedError,
    ResourceNotFoundError,
    ValidationError,
)
from app.core.rate_limit import enforce_agent_rate_limit
from app.core.security import (
    ActorContext,
    authenticate_user,
    create_access_token,
    get_current_actor,
    require_admin,
)
from app.models.domain import (
    AgentActionDraft,
    ClassSession,
    Classroom,
    ClassroomReservation,
    SessionRecord,
    SettlementBill,
    Student,
    Teacher,
    TeacherPayout,
)
from app.schemas.dto import (
    AgentResumeRequest,
    AttendanceSubmit,
    ChatRequest,
    ClassroomCreate,
    ClassroomOut,
    ClassroomUpdate,
    CsvImportRequest,
    DisruptionRequest,
    DraftDecision,
    DropInCreate,
    KnowledgeDocUpsert,
    KnowledgeSearchRequest,
    LoginRequest,
    ReservationCreate,
    ScheduleOptimizeRequest,
    SessionCancelRequest,
    SessionCreate,
    SettlementRequest,
    StudentCreate,
    StudentOut,
    StudentUpdate,
    TeacherCreate,
    TeacherOut,
    TeacherUpdate,
)
from app.services.attendance_service import (
    enroll_drop_in_student,
    get_pending_catchups_for_session,
    submit_session_attendance,
)
from app.services.audit_service import (
    get_llm_observability_metrics,
    list_audit_logs,
    record_audit_log,
)
from app.services.billing_service import (
    generate_student_settlement_bill,
    generate_teacher_payout,
    get_student_billing_preview,
    list_all_pending_catchups,
    list_student_bills,
    list_teacher_payouts,
    mark_student_bill_paid,
    mark_teacher_payout_paid,
    void_student_settlement_bill,
    void_teacher_payout,
)
from app.services.disruption_service import (
    commit_action_draft,
    create_action_draft,
    generate_reschedule_options,
)
from app.services.reservation_service import (
    cancel_scheduled_session,
    create_reservation,
    create_scheduled_session,
    find_available_classrooms,
    get_daily_classroom_timeline,
    query_daily_classroom_availability_slots,
    set_classroom_ac_status,
)
from app.services.scheduling_solver import solve_daily_schedule_with_db

router = APIRouter(prefix="/api/v1", tags=["tutor-ops"])


def _serialize_session(s: ClassSession) -> dict:
    tz = settings.tz
    return {
        "id": s.id,
        "session_id": s.id,
        "subject": s.subject,
        "class_mode": s.class_mode,
        "status": s.status,
        "teacher_id": s.teacher_id,
        "teacher_name": s.teacher.name if s.teacher else "",
        "teacher_tier": s.teacher.tier if s.teacher else "",
        "classroom_id": s.classroom_id,
        "classroom_code": s.classroom.code if s.classroom else "",
        "suite_name": s.classroom.suite_name if s.classroom else "",
        "start_time": s.start_time.astimezone(tz).isoformat(),
        "end_time": s.end_time.astimezone(tz).isoformat(),
        "time_window": f"{s.start_time.astimezone(tz).strftime('%H:%M')}-{s.end_time.astimezone(tz).strftime('%H:%M')}",
        "date": s.start_time.astimezone(tz).strftime("%Y-%m-%d"),
        "requires_multimedia": s.requires_multimedia,
        "topic_taught": s.topic_taught,
        "teacher_payout_snapshot": str(s.teacher_payout_snapshot),
        "rounding_variance": str(s.rounding_variance),
        "payout_id": s.payout_id,
        "students": [
            {
                "record_id": r.id,
                "student_id": r.student_id,
                "student_name": r.student.name if r.student else "",
                "enrollment_type": r.enrollment_type,
                "attendance_status": r.attendance_status,
                "billable_amount": str(r.billable_amount),
                "catchup_status": r.catchup_status,
                "missed_topic": r.missed_topic,
                "bill_id": r.bill_id,
            }
            for r in s.records
        ],
    }


# ==================== 0. V4 JWT 身份认证与会话端点 ====================
@router.post("/auth/login")
def login_for_jwt(payload: LoginRequest, db: Session = Depends(get_db)):
    actor = authenticate_user(payload.username, payload.password)
    token, expires_in = create_access_token(
        username=actor.username,
        role=actor.role,
        name=actor.name,
        tenant_id=actor.tenant_id,
    )
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="auth.login",
        resource_type="session",
        resource_id=actor.username,
        summary=f"账号 {actor.username} ({actor.role}) 通过 JWT 签发登录成功",
        auto_commit=True,
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": expires_in,
        "user": {
            "username": actor.username,
            "role": actor.role,
            "name": actor.name,
            "tenant_id": actor.tenant_id,
        },
    }


@router.get("/auth/me")
def get_auth_profile(actor: ActorContext = Depends(get_current_actor)):
    return {
        "username": actor.username,
        "role": actor.role,
        "name": actor.name,
        "tenant_id": actor.tenant_id,
        "auth_method": actor.auth_method,
    }


@router.get("/dashboard/summary")
def get_dashboard_summary(
    target_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
):
    """V5 首页教务工作台实时经营聚合接口（单请求返回今日课次、待审批草案、待补进度、待收账单与设备预警）"""
    tz = settings.tz
    day = target_date or datetime.now(tz).date()
    day_start = datetime.combine(day, time(0, 0), tzinfo=tz)
    day_end = datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=tz)

    today_sessions = list(
        db.scalars(
            select(ClassSession)
            .where(ClassSession.start_time >= day_start, ClassSession.start_time < day_end)
            .order_by(ClassSession.start_time.asc())
        ).all()
    )
    pending_drafts = list(
        db.scalars(
            select(AgentActionDraft)
            .where(AgentActionDraft.status == "pending")
            .order_by(AgentActionDraft.created_at.desc())
            .limit(8)
        ).all()
    )
    pending_catchups = list_all_pending_catchups(db)
    unpaid_bills = list(
        db.scalars(select(SettlementBill).where(SettlementBill.status == "unpaid")).all()
    )
    rooms = list(db.scalars(select(Classroom).order_by(Classroom.suite_name, Classroom.code)).all())
    broken_rooms = [r.code for r in rooms if r.ac_status != "normal"]
    teacher_cnt = len(db.scalars(select(Teacher.id)).all())
    student_cnt = len(db.scalars(select(Student.id)).all())

    return {
        "date": str(day),
        "metrics": {
            "today_sessions_count": len(today_sessions),
            "today_completed_count": sum(1 for s in today_sessions if s.status == "completed"),
            "pending_drafts_count": len(pending_drafts),
            "pending_catchups_count": len(pending_catchups),
            "unpaid_bills_count": len(unpaid_bills),
            "unpaid_amount_total": str(sum((b.total_amount for b in unpaid_bills), 0)),
            "broken_rooms": broken_rooms,
            "total_classrooms": len(rooms),
            "total_teachers": teacher_cnt,
            "total_students": student_cnt,
        },
        "pending_drafts": [
            {
                "id": d.id,
                "thread_id": d.thread_id,
                "action_type": d.action_type,
                "summary": d.summary,
                "status": d.status,
                "validation_report": d.validation_report_json,
                "created_at": d.created_at.isoformat() if d.created_at else None,
            }
            for d in pending_drafts
        ],
        "today_sessions": [_serialize_session(s) for s in today_sessions],
        "pending_catchups": pending_catchups[:6],
    }


@router.get("/import/template/{kind}")
def download_import_template(kind: str):
    """下载带 UTF-8 BOM 的 Excel 兼容批量导入 CSV 模板（students | teachers）"""
    buf = io.StringIO()
    writer = csv.writer(buf)
    if kind == "students":
        writer.writerow(["name", "grade_level", "parent_contact"])
        writer.writerow(["陈一鸣", "初二", "13800138001"])
        writer.writerow(["林语桐", "初三", "13900139002"])
    elif kind == "teachers":
        writer.writerow(["name", "subject", "tier", "fixed_or_base_fee"])
        writer.writerow(["王明远", "数学", "part_time", "200"])
        writer.writerow(["赵敏", "物理", "pro", "1200"])
    else:
        raise ValidationError("模板类型仅支持 students 或 teachers")
    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="tutorops_{kind}_template.csv"'},
    )


@router.post("/import/students")
def batch_import_students(
    payload: CsvImportRequest,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """批量导入学生 CSV（自动跳过同名存量记录并记录审计日志）"""
    raw = payload.csv_text.lstrip("\ufeff").strip()
    reader = csv.DictReader(io.StringIO(raw))
    existing_names = {n.strip() for n in db.scalars(select(Student.name)).all() if n}
    created: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    for idx, row in enumerate(reader, start=2):
        name = (row.get("name") or row.get("姓名") or "").strip()
        grade = (row.get("grade_level") or row.get("年级") or "初二").strip() or "初二"
        contact = (row.get("parent_contact") or row.get("家长联系方式") or "").strip() or None
        if not name:
            errors.append(f"第 {idx} 行缺少姓名(name)")
            continue
        if name in existing_names:
            skipped.append(name)
            continue
        db.add(Student(name=name, grade_level=grade, parent_contact=contact))
        existing_names.add(name)
        created.append(name)

    if created:
        record_audit_log(
            db,
            actor_role=actor.role,
            actor_name=actor.name,
            action="student.batch_import",
            resource_type="student",
            resource_id=str(len(created)),
            summary=f"CSV 批量导入 {len(created)} 名学生（跳过重复 {len(skipped)} 名）",
            detail={"created": created, "skipped": skipped},
        )
    db.commit()
    return {"created_count": len(created), "created": created, "skipped": skipped, "errors": errors}


@router.post("/import/teachers")
def batch_import_teachers(
    payload: CsvImportRequest,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """批量导入老师 CSV（自动按 tier 生成标准课酬策略，跳过同名存量记录）"""
    raw = payload.csv_text.lstrip("\ufeff").strip()
    reader = csv.DictReader(io.StringIO(raw))
    existing_names = {n.strip() for n in db.scalars(select(Teacher.name)).all() if n}
    created: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    for idx, row in enumerate(reader, start=2):
        name = (row.get("name") or row.get("姓名") or "").strip()
        subject = (row.get("subject") or row.get("科目") or "数学").strip() or "数学"
        tier_raw = (row.get("tier") or row.get("级别") or "part_time").strip().lower()
        tier = "pro" if tier_raw in ("pro", "专业", "专业老师") else "part_time"
        fee_raw = (row.get("fixed_or_base_fee") or row.get("课酬") or "").strip()
        if not name:
            errors.append(f"第 {idx} 行缺少姓名(name)")
            continue
        if name in existing_names:
            skipped.append(name)
            continue
        try:
            fee_val = int(float(fee_raw)) if fee_raw else (1200 if tier == "pro" else 200)
        except ValueError:
            fee_val = 1200 if tier == "pro" else 200

        if tier == "pro":
            strategy = "fixed_per_session"
            cfg = {"fixed": fee_val}
        else:
            strategy = "headcount_tiered"
            cfg = {
                "one_on_one": fee_val,
                "small_class_base": max(fee_val + 50, 250),
                "tiers": [
                    {"min": 1, "max": 4, "amount": max(fee_val + 50, 250)},
                    {"min": 5, "max": 8, "amount": max(fee_val + 100, 300)},
                    {"min": 9, "max": 20, "amount": max(fee_val + 150, 350)},
                ],
            }
        db.add(Teacher(name=name, subject=subject, tier=tier, payout_strategy=strategy, payout_config=cfg))
        existing_names.add(name)
        created.append(name)

    if created:
        record_audit_log(
            db,
            actor_role=actor.role,
            actor_name=actor.name,
            action="teacher.batch_import",
            resource_type="teacher",
            resource_id=str(len(created)),
            summary=f"CSV 批量导入 {len(created)} 名老师（跳过重复 {len(skipped)} 名）",
            detail={"created": created, "skipped": skipped},
        )
    db.commit()
    return {"created_count": len(created), "created": created, "skipped": skipped, "errors": errors}


@router.get("/sessions/export.csv")
def export_sessions_csv(
    start_date: date = Query(default_factory=date.today),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
):
    """导出指定日期区间的排课与结算台账 CSV（带 UTF-8 BOM，Windows Excel 直接双击不乱码）"""
    tz = settings.tz
    end_d = end_date or start_date
    day_start = datetime.combine(start_date, time(0, 0), tzinfo=tz)
    day_end = datetime.combine(end_d + timedelta(days=1), time(0, 0), tzinfo=tz)

    sessions = list(
        db.scalars(
            select(ClassSession)
            .where(ClassSession.start_time >= day_start, ClassSession.start_time < day_end)
            .order_by(ClassSession.start_time.asc())
        ).all()
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "课次ID",
            "日期",
            "时段",
            "科目",
            "班型",
            "任课老师",
            "教室",
            "状态",
            "学生名单",
            "讲授知识点",
            "老师课酬快照(元)",
            "机构承担尾差(元)",
        ]
    )
    for s in sessions:
        st_local = s.start_time.astimezone(tz)
        en_local = s.end_time.astimezone(tz)
        student_names = "、".join(r.student.name for r in s.records if r.student)
        writer.writerow(
            [
                s.id,
                st_local.strftime("%Y-%m-%d"),
                f"{st_local.strftime('%H:%M')}-{en_local.strftime('%H:%M')}",
                s.subject,
                s.class_mode,
                s.teacher.name if s.teacher else "",
                s.classroom.code if s.classroom else "",
                s.status,
                student_names,
                s.topic_taught or "",
                str(s.teacher_payout_snapshot),
                str(s.rounding_variance),
            ]
        )

    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    filename = f"tutorops_schedule_{start_date}_{end_d}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ==================== 1. 教室资产 CRUD 与可用性 ====================
@router.get("/classrooms", response_model=list[ClassroomOut])
def list_classrooms(db: Session = Depends(get_db)):
    return list(db.scalars(select(Classroom).order_by(Classroom.suite_name, Classroom.code)).all())


@router.get("/classrooms/timeline")
def daily_timeline(
    target_date: date = Query(default_factory=date.today),
    db: Session = Depends(get_db),
):
    return {"date": str(target_date), "classrooms": get_daily_classroom_timeline(db, target_date)}


@router.get("/classrooms/available", response_model=list[ClassroomOut])
def query_available_classrooms(
    start_time: datetime,
    end_time: datetime,
    min_capacity: int = 1,
    requires_multimedia: bool = False,
    db: Session = Depends(get_db),
):
    return find_available_classrooms(
        db, start_time, end_time, min_capacity=min_capacity, requires_multimedia=requires_multimedia
    )


@router.get("/classrooms/daily-availability")
def query_daily_classroom_slots(
    target_date: date = Query(default_factory=date.today),
    min_capacity: int | None = None,
    requires_multimedia: bool | None = None,
    match_mode: str = "and",
    period: str = "all",
    db: Session = Depends(get_db),
):
    return query_daily_classroom_availability_slots(
        db,
        target_date=target_date,
        min_capacity=min_capacity,
        requires_multimedia=requires_multimedia,
        match_mode=match_mode,
        period=period,
    )


@router.post("/classrooms", response_model=ClassroomOut)
def create_classroom(
    payload: ClassroomCreate,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    existing = db.scalar(select(Classroom).where(Classroom.code == payload.code))
    if existing:
        raise ClassroomConflictError(f"教室编号 {payload.code} 已存在")

    room = Classroom(**payload.model_dump())
    db.add(room)
    db.flush()
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="classroom.create",
        resource_type="classroom",
        resource_id=room.id,
        summary=f"新增教室 {room.code}（{room.suite_name}，容量 {room.capacity} 人）",
        detail=payload.model_dump(),
    )
    db.commit()
    db.refresh(room)
    return room


@router.put("/classrooms/{classroom_id}", response_model=ClassroomOut)
@router.patch("/classrooms/{classroom_id}", response_model=ClassroomOut)
def update_classroom(
    classroom_id: int,
    payload: ClassroomUpdate,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    room = db.get(Classroom, classroom_id)
    if not room:
        raise ResourceNotFoundError(f"教室 ID={classroom_id} 不存在")

    updates = payload.model_dump(exclude_unset=True)
    if "code" in updates and updates["code"] != room.code:
        dup = db.scalar(select(Classroom).where(Classroom.code == updates["code"]))
        if dup:
            raise ClassroomConflictError(f"教室编号 {updates['code']} 已存在")

    for k, v in updates.items():
        setattr(room, k, v)

    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="classroom.update",
        resource_type="classroom",
        resource_id=room.id,
        summary=f"修改教室 {room.code} 配置",
        detail=updates,
    )
    db.commit()
    db.refresh(room)
    return room


@router.delete("/classrooms/{classroom_id}")
def delete_classroom(
    classroom_id: int,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    room = db.get(Classroom, classroom_id)
    if not room:
        raise ResourceNotFoundError(f"教室 ID={classroom_id} 不存在")

    has_session = db.scalar(
        select(ClassSession.id).where(ClassSession.classroom_id == classroom_id).limit(1)
    )
    has_active_res = db.scalar(
        select(ClassroomReservation.id)
        .where(
            and_(
                ClassroomReservation.classroom_id == classroom_id,
                ClassroomReservation.status == "active",
            )
        )
        .limit(1)
    )
    if has_session or has_active_res:
        raise ValidationError(
            f"教室 {room.code} 存在关联的排课记录或有效占用，无法直接物理删除"
        )

    db.execute(delete(ClassroomReservation).where(ClassroomReservation.classroom_id == classroom_id))
    code = room.code
    db.delete(room)
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="classroom.delete",
        resource_type="classroom",
        resource_id=classroom_id,
        summary=f"删除教室 {code}",
    )
    db.commit()
    return {"deleted": True, "classroom_id": classroom_id, "code": code}


@router.patch("/classrooms/{classroom_code}/ac-status", response_model=ClassroomOut)
def update_ac_status(
    classroom_code: str,
    ac_status: str,
    actor: ActorContext = Depends(get_current_actor),
    db: Session = Depends(get_db),
):
    room = set_classroom_ac_status(db, classroom_code, ac_status)
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="classroom.ac_status",
        resource_type="classroom",
        resource_id=room.id,
        summary=f"更新教室 {room.code} 空调状态为 {ac_status}",
        detail={"classroom_code": room.code, "ac_status": ac_status},
        auto_commit=True,
    )
    return room


# ==================== 2. 老师档案 CRUD ====================
@router.get("/teachers", response_model=list[TeacherOut])
def list_teachers(db: Session = Depends(get_db)):
    return list(db.scalars(select(Teacher).order_by(Teacher.id)).all())


@router.get("/teachers/{teacher_id}", response_model=TeacherOut)
def get_teacher(teacher_id: int, db: Session = Depends(get_db)):
    teacher = db.get(Teacher, teacher_id)
    if not teacher:
        raise ResourceNotFoundError(f"老师 ID={teacher_id} 不存在")
    return teacher


@router.post("/teachers", response_model=TeacherOut)
def create_teacher(
    payload: TeacherCreate,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    teacher = Teacher(**payload.model_dump())
    db.add(teacher)
    db.flush()
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="teacher.create",
        resource_type="teacher",
        resource_id=teacher.id,
        summary=f"新增老师 {teacher.name}（{teacher.subject} / {teacher.tier}）",
        detail=payload.model_dump(),
    )
    db.commit()
    db.refresh(teacher)
    return teacher


@router.put("/teachers/{teacher_id}", response_model=TeacherOut)
@router.patch("/teachers/{teacher_id}", response_model=TeacherOut)
def update_teacher(
    teacher_id: int,
    payload: TeacherUpdate,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    teacher = db.get(Teacher, teacher_id)
    if not teacher:
        raise ResourceNotFoundError(f"老师 ID={teacher_id} 不存在")

    updates = payload.model_dump(exclude_unset=True)
    for k, v in updates.items():
        setattr(teacher, k, v)

    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="teacher.update",
        resource_type="teacher",
        resource_id=teacher.id,
        summary=f"更新老师 {teacher.name} 档案与课酬配置",
        detail=updates,
    )
    db.commit()
    db.refresh(teacher)
    return teacher


@router.delete("/teachers/{teacher_id}")
def delete_teacher(
    teacher_id: int,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    teacher = db.get(Teacher, teacher_id)
    if not teacher:
        raise ResourceNotFoundError(f"老师 ID={teacher_id} 不存在")

    has_session = db.scalar(
        select(ClassSession.id).where(ClassSession.teacher_id == teacher_id).limit(1)
    )
    has_payout = db.scalar(
        select(TeacherPayout.id).where(TeacherPayout.teacher_id == teacher_id).limit(1)
    )
    if has_session or has_payout:
        raise ValidationError(f"老师 {teacher.name} 已有关联排课或课酬结算单，无法删除")

    name = teacher.name
    db.delete(teacher)
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="teacher.delete",
        resource_type="teacher",
        resource_id=teacher_id,
        summary=f"删除老师档案 {name}",
    )
    db.commit()
    return {"deleted": True, "teacher_id": teacher_id, "name": name}


# ==================== 3. 学生档案 CRUD ====================
@router.get("/students", response_model=list[StudentOut])
def list_students(db: Session = Depends(get_db)):
    return list(db.scalars(select(Student).order_by(Student.id)).all())


@router.get("/students/{student_id}", response_model=StudentOut)
def get_student(student_id: int, db: Session = Depends(get_db)):
    student = db.get(Student, student_id)
    if not student:
        raise ResourceNotFoundError(f"学生 ID={student_id} 不存在")
    return student


@router.post("/students", response_model=StudentOut)
def create_student(
    payload: StudentCreate,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    student = Student(**payload.model_dump())
    db.add(student)
    db.flush()
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="student.create",
        resource_type="student",
        resource_id=student.id,
        summary=f"新增学生 {student.name}（{student.grade_level}）",
        detail=payload.model_dump(),
    )
    db.commit()
    db.refresh(student)
    return student


@router.put("/students/{student_id}", response_model=StudentOut)
@router.patch("/students/{student_id}", response_model=StudentOut)
def update_student(
    student_id: int,
    payload: StudentUpdate,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    student = db.get(Student, student_id)
    if not student:
        raise ResourceNotFoundError(f"学生 ID={student_id} 不存在")

    updates = payload.model_dump(exclude_unset=True)
    for k, v in updates.items():
        setattr(student, k, v)

    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="student.update",
        resource_type="student",
        resource_id=student.id,
        summary=f"更新学生 {student.name} 档案",
        detail=updates,
    )
    db.commit()
    db.refresh(student)
    return student


@router.delete("/students/{student_id}")
def delete_student(
    student_id: int,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    student = db.get(Student, student_id)
    if not student:
        raise ResourceNotFoundError(f"学生 ID={student_id} 不存在")

    has_rec = db.scalar(
        select(SessionRecord.id).where(SessionRecord.student_id == student_id).limit(1)
    )
    has_bill = db.scalar(
        select(SettlementBill.id).where(SettlementBill.student_id == student_id).limit(1)
    )
    if has_rec or has_bill:
        raise ValidationError(f"学生 {student.name} 已有关联上课记录或结算账单，无法删除")

    name = student.name
    db.delete(student)
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="student.delete",
        resource_type="student",
        resource_id=student_id,
        summary=f"删除学生档案 {name}",
    )
    db.commit()
    return {"deleted": True, "student_id": student_id, "name": name}


# ==================== 4. 教室外租、排课与 OR-Tools 全局优化 ====================
@router.post("/reservations")
def create_external_or_maintenance_reservation(
    payload: ReservationCreate,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    res = create_reservation(
        db,
        classroom_id=payload.classroom_id,
        reserve_type=payload.reserve_type,
        start_time=payload.start_time,
        end_time=payload.end_time,
        note=payload.note,
    )
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="reservation.create",
        resource_type="classroom_reservation",
        resource_id=res.id,
        summary=f"登记教室占用 #{res.id} ({payload.reserve_type})",
        detail=payload.model_dump(mode="json"),
        auto_commit=True,
    )
    return {"id": res.id, "status": res.status, "reserve_type": res.reserve_type}


@router.delete("/reservations/{reservation_id}")
def release_external_or_maintenance_reservation(
    reservation_id: int,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    res = db.get(ClassroomReservation, reservation_id)
    if not res:
        raise ResourceNotFoundError(f"占用记录 ID={reservation_id} 不存在")
    if res.reserve_type == "session":
        raise ValidationError("排课关联的教室占用请通过取消课次或调课接口释放")
    res.status = "released"
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="reservation.release",
        resource_type="classroom_reservation",
        resource_id=res.id,
        summary=f"释放教室外部出租/维修占用 #{res.id}",
    )
    db.commit()
    return {"id": res.id, "status": "released"}


@router.get("/sessions")
def list_sessions(
    target_date: date | None = None,
    teacher_id: int | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
):
    tz = settings.tz
    stmt = select(ClassSession).order_by(ClassSession.start_time.asc())
    if target_date is not None:
        day_start = datetime.combine(target_date, time(0, 0), tzinfo=tz)
        day_end = day_start + timedelta(days=1)
        stmt = stmt.where(
            and_(ClassSession.start_time >= day_start, ClassSession.start_time < day_end)
        )
    if teacher_id is not None:
        stmt = stmt.where(ClassSession.teacher_id == teacher_id)
    if status and status != "all":
        stmt = stmt.where(ClassSession.status == status)
    return [_serialize_session(s) for s in db.scalars(stmt).all()]


@router.get("/sessions/{session_id}")
def get_session_detail(session_id: int, db: Session = Depends(get_db)):
    session = db.get(ClassSession, session_id)
    if not session:
        raise ResourceNotFoundError(f"课次 ID={session_id} 不存在")
    return _serialize_session(session)


@router.post("/sessions")
def create_class_session(
    payload: SessionCreate,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    session = create_scheduled_session(
        db,
        subject=payload.subject,
        class_mode=payload.class_mode,
        teacher_id=payload.teacher_id,
        classroom_id=payload.classroom_id,
        start_time=payload.start_time,
        end_time=payload.end_time,
        student_ids=payload.student_ids,
        requires_multimedia=payload.requires_multimedia,
    )
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="session.create",
        resource_type="class_session",
        resource_id=session.id,
        summary=f"新建课次 #{session.id} {session.subject}（{session.teacher.name} / {session.classroom.code}）",
        detail=payload.model_dump(mode="json"),
        auto_commit=True,
    )
    return {
        "session_id": session.id,
        "classroom": session.classroom.code,
        "teacher": session.teacher.name,
    }


@router.post("/sessions/{session_id}/cancel")
def cancel_class_session(
    session_id: int,
    payload: SessionCancelRequest | None = None,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    reason = payload.reason if payload else "教务取消排课"
    session = cancel_scheduled_session(db, session_id=session_id, reason=reason)
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="session.cancel",
        resource_type="class_session",
        resource_id=session.id,
        summary=f"取消课次 #{session.id}（原因：{reason}）",
        detail={"reason": reason},
        auto_commit=True,
    )
    return {"session_id": session.id, "status": session.status}


@router.post("/schedules/optimize")
def optimize_daily_schedule(
    payload: ScheduleOptimizeRequest,
    request: Request,
    actor: ActorContext = Depends(get_current_actor),
    db: Session = Depends(get_db),
):
    if payload.commit and actor.role != "admin":
        record_audit_log(
            db,
            actor_role=actor.role,
            actor_name=actor.name,
            action="rbac.denied",
            resource_type="endpoint",
            resource_id=f"{request.method} {request.url.path}",
            summary="权限拦截：任课老师尝试直接落库 OR-Tools 批量排课",
            auto_commit=True,
        )
        raise PermissionDeniedError("仅管理员(admin)可直接提交批量排课落库，老师请生成草案提交审批")

    result = solve_daily_schedule_with_db(
        db,
        target_date=payload.target_date,
        task_inputs=[t.model_dump() for t in payload.tasks],
        commit=payload.commit,
    )
    if result["feasible"] and payload.create_draft and not payload.commit:
        draft = create_action_draft(
            db,
            action_type="batch_schedule",
            summary=f"OR-Tools 批量排课草案（{payload.target_date} 共 {len(result['assignments'])} 节课）",
            payload={"target_date": str(payload.target_date), "assignments": result["assignments"]},
            validation_report=result,
        )
        result["draft_id"] = draft.id

    if result["feasible"] and (payload.commit or payload.create_draft):
        record_audit_log(
            db,
            actor_role=actor.role,
            actor_name=actor.name,
            action="schedule.optimize_commit" if payload.commit else "schedule.optimize_draft",
            resource_type="class_session",
            resource_id=str(payload.target_date),
            summary=f"OR-Tools 单日全局排课求解（{payload.target_date}，共 {len(result['assignments'])} 节，commit={payload.commit}）",
            detail={"committed_session_ids": result["committed_session_ids"]},
            auto_commit=True,
        )
    return result


# ==================== 5. 插班、考勤、补进度与双边财务红线 ====================
@router.post("/sessions/{session_id}/drop-in")
def add_drop_in_student(
    session_id: int,
    payload: DropInCreate,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    rec = enroll_drop_in_student(db, session_id, payload.student_id)
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="session.drop_in",
        resource_type="session_record",
        resource_id=rec.id,
        summary=f"学生 ID={payload.student_id} 临时插班加入课次 #{session_id}",
        auto_commit=True,
    )
    return {"record_id": rec.id, "enrollment_type": rec.enrollment_type}


@router.post("/sessions/{session_id}/attendance")
def submit_attendance(
    session_id: int,
    payload: AttendanceSubmit,
    actor: ActorContext = Depends(get_current_actor),
    db: Session = Depends(get_db),
):
    res = submit_session_attendance(
        db,
        session_id=session_id,
        topic_taught=payload.topic_taught,
        entries=[e.model_dump() for e in payload.entries],
        caught_up_record_ids=payload.caught_up_record_ids,
        idempotency_key=payload.idempotency_key,
    )
    if res.get("status") != "idempotent_replay":
        record_audit_log(
            db,
            actor_role=actor.role,
            actor_name=actor.name,
            action="attendance.submit",
            resource_type="class_session",
            resource_id=session_id,
            summary=f"提交课次 #{session_id} 考勤（实到 {res['attended_count']} 人，尾差 {res['rounding_variance']}）",
            detail=res,
            auto_commit=True,
        )
    return res


@router.get("/sessions/{session_id}/pending-catchups")
def list_pending_catchups(session_id: int, db: Session = Depends(get_db)):
    return {
        "session_id": session_id,
        "pending_catchups": get_pending_catchups_for_session(db, session_id),
    }


@router.get("/catchups/pending")
def list_institution_pending_catchups(
    student_id: int | None = None,
    db: Session = Depends(get_db),
):
    return {"pending_catchups": list_all_pending_catchups(db, student_id=student_id)}


@router.get("/students/{student_id}/billing-preview")
def preview_student_billing(
    student_id: int,
    period_start: date,
    period_end: date,
    db: Session = Depends(get_db),
):
    return get_student_billing_preview(db, student_id, period_start, period_end)


@router.post("/students/{student_id}/settlement")
def settle_student(
    student_id: int,
    payload: SettlementRequest,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    bill = generate_student_settlement_bill(db, student_id, payload.period_start, payload.period_end)
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="bill.generate",
        resource_type="settlement_bill",
        resource_id=bill.id,
        summary=f"生成学生 ID={student_id} 结算单 #{bill.id}（金额 {bill.total_amount} 元）",
        detail={"total_amount": str(bill.total_amount), "period": f"{payload.period_start}~{payload.period_end}"},
        auto_commit=True,
    )
    return {
        "bill_id": bill.id,
        "attended_count": bill.attended_count,
        "leave_count": bill.leave_count,
        "total_amount": str(bill.total_amount),
        "status": bill.status,
    }


@router.get("/bills")
def get_bills(
    student_id: int | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
):
    return list_student_bills(db, student_id=student_id, status=status)


@router.post("/bills/{bill_id}/pay")
def pay_student_bill(
    bill_id: int,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    bill = mark_student_bill_paid(db, bill_id)
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="bill.pay",
        resource_type="settlement_bill",
        resource_id=bill.id,
        summary=f"标记学生账单 #{bill.id} 已收款（{bill.total_amount} 元）",
        auto_commit=True,
    )
    return {"bill_id": bill.id, "status": bill.status, "total_amount": str(bill.total_amount)}


@router.post("/bills/{bill_id}/void")
def void_student_bill(
    bill_id: int,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    res = void_student_settlement_bill(db, bill_id)
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="bill.void",
        resource_type="settlement_bill",
        resource_id=bill_id,
        summary=f"红冲作废学生账单 #{bill_id}，释放 {res['released_record_count']} 条考勤计费明细",
        detail=res,
        auto_commit=True,
    )
    return res


@router.post("/teachers/{teacher_id}/payout")
def settle_teacher(
    teacher_id: int,
    payload: SettlementRequest,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    payout = generate_teacher_payout(db, teacher_id, payload.period_start, payload.period_end)
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="payout.generate",
        resource_type="teacher_payout",
        resource_id=payout.id,
        summary=f"生成老师 ID={teacher_id} 课酬单 #{payout.id}（金额 {payout.total_payout} 元）",
        detail={"total_payout": str(payout.total_payout)},
        auto_commit=True,
    )
    return {
        "payout_id": payout.id,
        "session_count": payout.session_count,
        "total_payout": str(payout.total_payout),
        "status": payout.status,
    }


@router.get("/payouts")
def get_payouts(
    teacher_id: int | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
):
    return list_teacher_payouts(db, teacher_id=teacher_id, status=status)


@router.post("/payouts/{payout_id}/pay")
def pay_teacher_payout(
    payout_id: int,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    payout = mark_teacher_payout_paid(db, payout_id)
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="payout.pay",
        resource_type="teacher_payout",
        resource_id=payout.id,
        summary=f"标记老师课酬单 #{payout.id} 已发放（{payout.total_payout} 元）",
        auto_commit=True,
    )
    return {
        "payout_id": payout.id,
        "status": payout.status,
        "total_payout": str(payout.total_payout),
    }


@router.post("/payouts/{payout_id}/void")
def void_teacher_payout_bill(
    payout_id: int,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    res = void_teacher_payout(db, payout_id)
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="payout.void",
        resource_type="teacher_payout",
        resource_id=payout_id,
        summary=f"红冲作废老师课酬单 #{payout_id}，释放 {res['released_session_count']} 节课次关联",
        detail=res,
        auto_commit=True,
    )
    return res


# ==================== 6. 应急重排、HITL 草案审批与真·LangGraph 流式 Agent ====================
@router.post("/disruptions/propose")
def propose_disruption_reschedule(
    payload: DisruptionRequest,
    actor: ActorContext = Depends(get_current_actor),
    db: Session = Depends(get_db),
):
    report = generate_reschedule_options(
        db,
        session_id=payload.session_id,
        reason=payload.reason,
        preferred_period=payload.preferred_period,
        target_date=payload.target_date,
        preferred_classroom_code=payload.preferred_classroom_code,
        preferred_teacher_name=payload.preferred_teacher_name,
        preferred_start_hour=payload.preferred_start_hour,
        preferred_end_hour=payload.preferred_end_hour,
    )
    draft = create_action_draft(
        db,
        action_type="reschedule",
        summary=f"课次#{payload.session_id} 突发调控草案（原因：{payload.reason}）",
        payload=payload.model_dump(mode="json"),
        validation_report=report,
    )
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="draft.propose",
        resource_type="agent_action_draft",
        resource_id=draft.id,
        summary=draft.summary,
        auto_commit=True,
    )
    return {"draft_id": draft.id, "status": draft.status, "report": report}


@router.get("/drafts")
def list_drafts(status: str = "pending", db: Session = Depends(get_db)):
    stmt = select(AgentActionDraft).order_by(AgentActionDraft.created_at.desc())
    if status != "all":
        stmt = stmt.where(AgentActionDraft.status == status)
    drafts = db.scalars(stmt).all()
    return [
        {
            "id": d.id,
            "thread_id": d.thread_id,
            "action_type": d.action_type,
            "summary": d.summary,
            "status": d.status,
            "payload": d.payload_json,
            "validation_report": d.validation_report_json,
            "created_at": d.created_at.isoformat() if d.created_at else None,
        }
        for d in drafts
    ]


@router.post("/drafts/{draft_id}/confirm")
async def confirm_draft(
    draft_id: str,
    payload: DraftDecision,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    from app.agent.graph import aresume_tutor_agent_approval

    def _commit_sync():
        draft = db.get(AgentActionDraft, draft_id)
        if not draft:
            raise ResourceNotFoundError(f"草案 ID={draft_id} 不存在")
        tid = draft.thread_id
        action_type = draft.action_type
        commit_res = commit_action_draft(db, draft_id, selected_option_index=payload.selected_option_index)
        record_audit_log(
            db,
            actor_role=actor.role,
            actor_name=actor.name,
            action="draft.confirm",
            resource_type="agent_action_draft",
            resource_id=draft_id,
            summary=f"审批通过并执行草案 {draft_id[:8]} ({action_type})",
            detail={"selected_option_index": payload.selected_option_index, "auth_method": actor.auth_method},
            auto_commit=True,
        )
        return tid, commit_res

    linked_thread_id, res = await asyncio.to_thread(_commit_sync)
    if linked_thread_id:
        await aresume_tutor_agent_approval(
            db,
            thread_id=linked_thread_id,
            action="confirm",
            draft_id=draft_id,
            selected_option_index=payload.selected_option_index,
            already_committed=True,
            commit_result=res,
        )
    return res


@router.post("/drafts/{draft_id}/reject")
async def reject_draft(
    draft_id: str,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    from app.agent.graph import aresume_tutor_agent_approval

    def _reject_sync():
        draft = db.get(AgentActionDraft, draft_id)
        if not draft:
            raise ResourceNotFoundError(f"草案 ID={draft_id} 不存在")
        if draft.status != "pending":
            raise ValidationError(f"草案当前状态为 {draft.status}，无法驳回")
        tid = draft.thread_id
        draft.status = "rejected"
        record_audit_log(
            db,
            actor_role=actor.role,
            actor_name=actor.name,
            action="draft.reject",
            resource_type="agent_action_draft",
            resource_id=draft_id,
            summary=f"驳回写操作草案 {draft_id[:8]} ({draft.action_type})",
            detail={"auth_method": actor.auth_method},
        )
        db.commit()
        return tid, draft.id

    linked_thread_id, d_id = await asyncio.to_thread(_reject_sync)
    if linked_thread_id:
        await aresume_tutor_agent_approval(
            db,
            thread_id=linked_thread_id,
            action="reject",
            draft_id=draft_id,
            already_committed=True,
        )
    return {"draft_id": d_id, "status": "rejected"}


@router.post("/agent/chat", dependencies=[Depends(enforce_agent_rate_limit)])
async def agent_chat(
    payload: ChatRequest,
    actor: ActorContext = Depends(get_current_actor),
    db: Session = Depends(get_db),
):
    from app.agent.graph import arun_tutor_agent

    return await arun_tutor_agent(
        db,
        user_message=payload.message,
        thread_id=payload.thread_id,
        actor_role=actor.role,
    )


@router.post("/agent/chat/stream", dependencies=[Depends(enforce_agent_rate_limit)])
async def agent_chat_stream(
    request: Request,
    payload: ChatRequest,
    actor: ActorContext = Depends(get_current_actor),
):
    from app.agent.graph import stream_tutor_agent_sse

    async def event_generator():
        db = SessionLocal()
        try:
            async for chunk in stream_tutor_agent_sse(
                db,
                user_message=payload.message,
                thread_id=payload.thread_id,
                actor_role=actor.role,
                is_disconnected=request.is_disconnected,
            ):
                yield chunk
        finally:
            db.close()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/agent/threads")
def get_agent_threads(limit: int = 30, db: Session = Depends(get_db)):
    from app.agent.graph import list_agent_threads

    return {"threads": list_agent_threads(db, limit=limit)}


@router.get("/agent/threads/{thread_id}/messages")
def get_agent_thread_messages(thread_id: str, db: Session = Depends(get_db)):
    from app.agent.graph import get_thread_conversation

    return {"thread_id": thread_id, "messages": get_thread_conversation(db, thread_id)}


@router.delete("/agent/threads/{thread_id}")
def delete_agent_thread(thread_id: str, db: Session = Depends(get_db)):
    from app.agent.graph import clear_thread_conversation

    return clear_thread_conversation(db, thread_id)


@router.post("/agent/threads/{thread_id}/resume")
async def resume_agent_thread(
    thread_id: str,
    payload: AgentResumeRequest,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    from app.agent.graph import aresume_tutor_agent_approval

    res = await aresume_tutor_agent_approval(
        db,
        thread_id=thread_id,
        action=payload.action,
        draft_id=payload.draft_id,
        selected_option_index=payload.selected_option_index,
    )
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action=f"agent.resume_{payload.action}",
        resource_type="agent_thread",
        resource_id=thread_id,
        summary=f"通过 LangGraph Command(resume) 执行会话 {thread_id} 草案审批 ({payload.action})",
        detail={"draft_id": payload.draft_id, "selected_option_index": payload.selected_option_index},
        auto_commit=True,
    )
    return res


# ==================== 7. 审计与 Agent 可观测性监控 ====================
@router.get("/audit-logs")
def get_audit_logs(
    limit: int = 50,
    action: str | None = None,
    resource_type: str | None = None,
    db: Session = Depends(get_db),
):
    return {"logs": list_audit_logs(db, limit=limit, action=action, resource_type=resource_type)}


@router.get("/observability/llm-metrics")
def get_llm_metrics(limit: int = 50, db: Session = Depends(get_db)):
    return get_llm_observability_metrics(db, limit=limit)


# ==================== 8. V3 制度知识库 RAG、MCP 生态与多智能体架构态 ====================
@router.get("/knowledge/docs")
def get_knowledge_docs(db: Session = Depends(get_db)):
    from app.services.rag_service import list_knowledge_documents

    docs = list_knowledge_documents(db)
    return {
        "total_docs": len(docs),
        "total_chunks": sum(d["chunk_count"] for d in docs),
        "documents": docs,
    }


@router.post("/knowledge/docs")
def upsert_knowledge_doc(
    payload: KnowledgeDocUpsert,
    actor: ActorContext = Depends(require_admin),
    db: Session = Depends(get_db),
):
    from app.services.rag_service import upsert_knowledge_document

    doc = upsert_knowledge_document(
        db,
        doc_key=payload.doc_key.strip(),
        title=payload.title.strip(),
        category=payload.category.strip(),
        content_md=payload.content_md,
        auto_commit=True,
    )
    record_audit_log(
        db,
        actor_role=actor.role,
        actor_name=actor.name,
        action="knowledge.upsert",
        resource_type="knowledge_document",
        resource_id=doc.doc_key,
        summary=f"更新制度知识库文档《{doc.title}》（自动切分 {doc.chunk_count} 个语义块并完成向量化）",
        detail={"doc_key": doc.doc_key, "chunk_count": doc.chunk_count},
        auto_commit=True,
    )
    return {
        "id": doc.id,
        "doc_key": doc.doc_key,
        "title": doc.title,
        "category": doc.category,
        "chunk_count": doc.chunk_count,
    }


@router.post("/knowledge/search")
def search_knowledge_docs(payload: KnowledgeSearchRequest, db: Session = Depends(get_db)):
    from app.services.rag_service import search_knowledge_base

    return search_knowledge_base(
        db,
        payload.query,
        top_k=payload.top_k,
        mode=payload.mode,
    )


@router.get("/mcp/capabilities")
async def get_mcp_capabilities():
    from app.mcp.client_bridge import list_mcp_resources_metadata, list_mcp_tools_metadata

    tools = await list_mcp_tools_metadata()
    resources = await list_mcp_resources_metadata()
    return {
        "server_name": "tutor-ops-agent",
        "protocol": "Model Context Protocol (MCP 2.x · Streamable HTTP + stdio)",
        "transport": ["streamable_http (/mcp)", "stdio", "in_process_bridge"],
        "http_endpoint": "/mcp",
        "tool_count": len(tools),
        "resource_count": len(resources),
        "tools": tools,
        "resources": resources,
    }


@router.get("/system/architecture")
async def get_system_architecture_status(db: Session = Depends(get_db)):
    from app.agent.supervisor import AGENT_PROFILES
    from app.agent.tools import OPENAI_TOOLS_SCHEMA
    from app.core.redis_coord import coordinator
    from app.mcp.client_bridge import list_mcp_resources_metadata, list_mcp_tools_metadata
    from app.services.rag_service import list_knowledge_documents

    docs = await asyncio.to_thread(list_knowledge_documents, db)
    mcp_tools = await list_mcp_tools_metadata()
    mcp_resources = await list_mcp_resources_metadata()
    return {
        "version": "V4",
        "auth_mode": "strict_jwt" if settings.auth_strict_jwt else "jwt_with_demo_compat",
        "checkpointer_backend": settings.checkpointer_backend,
        "coordinator": coordinator.get_backend_status(),
        "rag": {
            "total_docs": len(docs),
            "total_chunks": sum(d["chunk_count"] for d in docs),
            "embedding_backend": settings.embedding_model or "local_semantic_256d",
            "reranker_backend": settings.reranker_model or "local_cross_signal_rerank",
            "pipeline": "Markdown Structure-Aware Chunking -> Dense + BM25F Hybrid -> RRF (k=60) -> Rerank -> Confidence Refusal Gate -> Citation",
        },
        "mcp": {
            "server_name": "tutor-ops-agent",
            "http_endpoint": "/mcp",
            "tool_count": len(mcp_tools),
            "resource_count": len(mcp_resources),
        },
        "multi_agent": {
            "total_tools": len(OPENAI_TOOLS_SCHEMA),
            "specialists": [
                {
                    "role": role,
                    "label": meta["label"],
                    "tool_count": len(meta["tool_names"]),
                    "description": meta["description"],
                }
                for role, meta in AGENT_PROFILES.items()
            ],
        },
    }
