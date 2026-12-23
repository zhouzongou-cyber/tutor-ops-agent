from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.exceptions import BillingError, ResourceNotFoundError
from app.models.domain import (
    ClassSession,
    SessionRecord,
    SettlementBill,
    Student,
    Teacher,
    TeacherPayout,
)

BILLABLE_ATTENDANCE_STATUSES = {"present", "late", "early_leave"}


def quantize_money(amount: Decimal) -> Decimal:
    """财务金额统一保留两位小数，使用四舍五入(ROUND_HALF_UP)，严禁使用 float"""
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class TeacherPayoutStrategy(ABC):
    @abstractmethod
    def calculate(self, class_mode: str, attended_count: int, config: dict) -> Decimal:
        ...


class FixedPerSessionStrategy(TeacherPayoutStrategy):
    """专业初中老师：按科目固定每节课酬（如 1000-1500 元/节）"""

    def calculate(self, class_mode: str, attended_count: int, config: dict) -> Decimal:
        if attended_count <= 0:
            return Decimal("0.00")
        fixed = Decimal(str(config.get("fixed", 1200)))
        return quantize_money(fixed)


class HeadcountTieredStrategy(TeacherPayoutStrategy):
    """
    兼职大学生老师：
    - 一对一默认 200 元/节
    - 小班默认 250 元/节，支持按实到人数阶梯浮动（人数多高一点、人少低一点）
    """

    def calculate(self, class_mode: str, attended_count: int, config: dict) -> Decimal:
        if attended_count <= 0:
            return Decimal("0.00")
        if class_mode == "one_on_one":
            return quantize_money(Decimal(str(config.get("one_on_one", 200))))

        tiers = config.get("tiers")
        if tiers:
            for tier in tiers:
                if tier["min"] <= attended_count <= tier["max"]:
                    return quantize_money(Decimal(str(tier["amount"])))
        base = Decimal(str(config.get("small_class_base", 250)))
        return quantize_money(base)


PAYOUT_STRATEGIES: dict[str, TeacherPayoutStrategy] = {
    "fixed_per_session": FixedPerSessionStrategy(),
    "headcount_tiered": HeadcountTieredStrategy(),
}


@dataclass(frozen=True)
class SessionBillingResult:
    attended_count: int
    teacher_payout: Decimal
    student_unit_fee: Decimal
    total_student_revenue: Decimal
    gross_margin: Decimal


def compute_session_bilateral_billing(
    class_mode: str,
    teacher_tier: str,
    payout_strategy_name: str,
    payout_config: dict,
    attended_count: int,
) -> SessionBillingResult:
    """
    根据真实教培规则计算单节课双边费用：
    - 兼职大学生 × 一对一：老师约 200，学生收 250
    - 兼职大学生 × 小班：老师约 250（支持人数阶梯），学生 150/人
    - 专业老师 × 一对一：老师固定课酬，学生收 1000
    - 专业老师 × 小班：老师固定课酬(1000-1500)，学生按 老师课酬 ÷ 实到人数 均摊
    - 若实到人数 = 0（全员请假）：双方费用均为 0，防止除零异常
    """
    if attended_count < 0:
        raise BillingError("实到人数不能为负数")
    if attended_count == 0:
        return SessionBillingResult(
            attended_count=0,
            teacher_payout=Decimal("0.00"),
            student_unit_fee=Decimal("0.00"),
            total_student_revenue=Decimal("0.00"),
            gross_margin=Decimal("0.00"),
        )

    strategy = PAYOUT_STRATEGIES.get(payout_strategy_name)
    if not strategy:
        raise BillingError(f"不支持的课酬策略: {payout_strategy_name}")

    teacher_payout = strategy.calculate(class_mode, attended_count, payout_config)

    if class_mode == "one_on_one":
        student_unit_fee = Decimal("250.00") if teacher_tier == "part_time" else Decimal("1000.00")
    elif class_mode == "small_class":
        if teacher_tier == "part_time":
            student_unit_fee = Decimal("150.00")
        else:
            student_unit_fee = quantize_money(teacher_payout / Decimal(attended_count))
    else:
        raise BillingError(f"未知班型: {class_mode}")

    total_revenue = quantize_money(student_unit_fee * Decimal(attended_count))
    gross_margin = quantize_money(total_revenue - teacher_payout)
    return SessionBillingResult(
        attended_count=attended_count,
        teacher_payout=teacher_payout,
        student_unit_fee=student_unit_fee,
        total_student_revenue=total_revenue,
        gross_margin=gross_margin,
    )


def generate_student_settlement_bill(
    db: Session,
    student_id: int,
    period_start: date,
    period_end: date,
) -> SettlementBill:
    """事务化生成学生周期结算单（SELECT ... FOR UPDATE 行锁 + bill_id IS NULL 防重复结算）"""
    student = db.get(Student, student_id)
    if not student:
        raise ResourceNotFoundError(f"学生 ID={student_id} 不存在")

    tz = settings.tz
    start_dt = datetime.combine(period_start, time(0, 0), tzinfo=tz)
    end_dt = datetime.combine(period_end + timedelta(days=1), time(0, 0), tzinfo=tz)

    stmt = (
        select(SessionRecord)
        .join(ClassSession, SessionRecord.session_id == ClassSession.id)
        .where(
            and_(
                SessionRecord.student_id == student_id,
                SessionRecord.bill_id.is_(None),
                ClassSession.status == "completed",
                ClassSession.start_time >= start_dt,
                ClassSession.start_time < end_dt,
            )
        )
        .with_for_update()
    )
    records = list(db.scalars(stmt).all())
    if not records:
        raise BillingError(
            f"学生 {student.name} 在 {period_start} 至 {period_end} 期间没有未结算的已完成课次"
        )

    attended_count = sum(1 for r in records if r.attendance_status in BILLABLE_ATTENDANCE_STATUSES)
    leave_count = sum(1 for r in records if r.attendance_status == "leave")
    total_amount = quantize_money(sum((r.billable_amount for r in records), Decimal("0.00")))

    bill = SettlementBill(
        student_id=student_id,
        period_start=period_start,
        period_end=period_end,
        attended_count=attended_count,
        leave_count=leave_count,
        total_amount=total_amount,
        status="unpaid",
    )
    db.add(bill)
    db.flush()

    for r in records:
        r.bill_id = bill.id

    db.commit()
    db.refresh(bill)
    return bill


def generate_teacher_payout(
    db: Session,
    teacher_id: int,
    period_start: date,
    period_end: date,
) -> TeacherPayout:
    """为指定老师生成防重复课酬结算单"""
    teacher = db.get(Teacher, teacher_id)
    if not teacher:
        raise ResourceNotFoundError(f"老师 ID={teacher_id} 不存在")

    tz = settings.tz
    start_dt = datetime.combine(period_start, time(0, 0), tzinfo=tz)
    end_dt = datetime.combine(period_end + timedelta(days=1), time(0, 0), tzinfo=tz)

    stmt = (
        select(ClassSession)
        .where(
            and_(
                ClassSession.teacher_id == teacher_id,
                ClassSession.payout_id.is_(None),
                ClassSession.status == "completed",
                ClassSession.start_time >= start_dt,
                ClassSession.start_time < end_dt,
            )
        )
        .with_for_update()
    )
    sessions = list(db.scalars(stmt).all())
    if not sessions:
        raise BillingError(
            f"老师 {teacher.name} 在 {period_start} 至 {period_end} 期间没有未结算的已完成课次"
        )

    total_payout = quantize_money(
        sum((s.teacher_payout_snapshot for s in sessions), Decimal("0.00"))
    )
    payout = TeacherPayout(
        teacher_id=teacher_id,
        period_start=period_start,
        period_end=period_end,
        session_count=len(sessions),
        total_payout=total_payout,
        status="unpaid",
    )
    db.add(payout)
    db.flush()

    for s in sessions:
        s.payout_id = payout.id

    db.commit()
    db.refresh(payout)
    return payout


def get_student_billing_preview(
    db: Session,
    student_id: int,
    period_start: date,
    period_end: date,
) -> dict:
    """只读对账明细：供 Agent 生成微信发给家长的对账文本"""
    student = db.get(Student, student_id)
    if not student:
        raise ResourceNotFoundError(f"学生 ID={student_id} 不存在")

    tz = settings.tz
    start_dt = datetime.combine(period_start, time(0, 0), tzinfo=tz)
    end_dt = datetime.combine(period_end + timedelta(days=1), time(0, 0), tzinfo=tz)

    stmt = (
        select(SessionRecord)
        .join(ClassSession, SessionRecord.session_id == ClassSession.id)
        .where(
            and_(
                SessionRecord.student_id == student_id,
                ClassSession.start_time >= start_dt,
                ClassSession.start_time < end_dt,
            )
        )
        .order_by(ClassSession.start_time)
    )
    records = list(db.scalars(stmt).all())
    items = []
    total = Decimal("0.00")
    unbilled_total = Decimal("0.00")
    pending_catchups = []

    for r in records:
        s = r.session
        total += r.billable_amount
        if r.bill_id is None and s.status == "completed":
            unbilled_total += r.billable_amount
        if r.catchup_status == "pending":
            pending_catchups.append(
                {
                    "record_id": r.id,
                    "subject": s.subject,
                    "date": s.start_time.astimezone(tz).strftime("%Y-%m-%d"),
                    "missed_topic": r.missed_topic,
                }
            )
        items.append(
            {
                "session_id": s.id,
                "date": s.start_time.astimezone(tz).strftime("%Y-%m-%d %H:%M"),
                "subject": s.subject,
                "teacher": s.teacher.name,
                "class_mode": s.class_mode,
                "enrollment_type": r.enrollment_type,
                "attendance_status": r.attendance_status,
                "billable_amount": str(r.billable_amount),
                "billed": r.bill_id is not None,
            }
        )

    return {
        "student_id": student.id,
        "student_name": student.name,
        "grade_level": student.grade_level,
        "period": f"{period_start} ~ {period_end}",
        "total_amount": str(quantize_money(total)),
        "unbilled_amount": str(quantize_money(unbilled_total)),
        "records": items,
        "pending_catchups": pending_catchups,
    }
