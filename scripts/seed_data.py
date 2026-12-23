"""一键初始化 4套房8教室、师生档案、今日/明日排课与外部出租测试数据"""
from datetime import date, datetime, time, timedelta
from sqlalchemy import select

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.domain import ClassSession, Classroom, SessionRecord, Student, Teacher
from app.services.reservation_service import create_reservation


def seed():
    db = SessionLocal()
    tz = settings.tz
    today = date.today()
    tomorrow = today + timedelta(days=1)

    try:
        if db.scalar(select(Classroom).limit(1)):
            print("数据库已有初始数据，跳过重复灌入。")
            return

        # 1. 4套房 8教室（1间唯一投屏大教室 102-外，4间容量>=10，每间最少6人，全有空调）
        rooms_spec = [
            ("101-外", "1栋101", "outer", 12, False, "normal"),
            ("101-里", "1栋101", "inner", 6, False, "normal"),
            ("102-外", "1栋102", "outer", 12, True, "normal"),   # 唯一多媒体投屏教室
            ("102-里", "1栋102", "inner", 6, False, "normal"),
            ("201-外", "2栋201", "outer", 10, False, "normal"),
            ("201-里", "2栋201", "inner", 8, False, "normal"),
            ("202-外", "2栋202", "outer", 10, False, "normal"),
            ("202-里", "2栋202", "inner", 6, False, "normal"),
        ]
        rooms = {}
        for code, suite, pos, cap, mm, ac in rooms_spec:
            c = Classroom(code=code, suite_name=suite, room_position=pos, capacity=cap, has_multimedia=mm, ac_status=ac)
            db.add(c)
            rooms[code] = c
        db.flush()

        # 2. 老师（兼职大学生 + 专业初中老师）
        teachers_spec = [
            ("李湘", "数学", "part_time", "headcount_tiered", {"one_on_one": 200, "small_class_base": 250, "tiers": [{"min": 1, "max": 4, "amount": 250}, {"min": 5, "max": 8, "amount": 300}]}),
            ("王明", "数学", "pro", "fixed_per_session", {"fixed": 1200}),
            ("陈雪", "英语", "part_time", "headcount_tiered", {"one_on_one": 200, "small_class_base": 250}),
            ("周强", "物理", "pro", "fixed_per_session", {"fixed": 1500}),
        ]
        teachers = {}
        for name, subj, tier, strat, cfg in teachers_spec:
            t = Teacher(name=name, subject=subj, tier=tier, payout_strategy=strat, payout_config=cfg)
            db.add(t)
            teachers[name] = t
        db.flush()

        # 3. 学生
        students_spec = [
            ("小明", "初二"), ("小红", "初二"), ("小刚", "初二"), ("王五", "初二"),
            ("张三", "初三"), ("李四", "初三"), ("赵六", "初三"), ("钱七", "初三"),
        ]
        students = {}
        for name, grade in students_spec:
            s = Student(name=name, grade_level=grade, parent_contact=f"{name}家长微信")
            db.add(s)
            students[name] = s
        db.flush()

        def add_session(subject, mode, t_name, r_code, d, sh, eh, stu_names, mm=False):
            st = datetime.combine(d, time(sh, 0), tzinfo=tz)
            et = datetime.combine(d, time(eh, 0), tzinfo=tz)
            sess = ClassSession(
                subject=subject,
                class_mode=mode,
                teacher_id=teachers[t_name].id,
                classroom_id=rooms[r_code].id,
                start_time=st,
                end_time=et,
                requires_multimedia=mm,
            )
            db.add(sess)
            db.flush()
            create_reservation(
                db,
                classroom_id=rooms[r_code].id,
                reserve_type="session",
                start_time=st,
                end_time=et,
                session_id=sess.id,
                note=f"{subject}({t_name})",
                auto_commit=False,
            )
            for sn in stu_names:
                db.add(SessionRecord(session_id=sess.id, student_id=students[sn].id))
            return sess

        # 4. 核心演示排课：包含李湘老师今天/明天下午 15:00-17:00 数学小班 + 小明上午已有英语课（测试冲突与拆分）
        add_session("数学", "small_class", "李湘", "101-外", today, 15, 17, ["小明", "小红", "小刚", "王五"])
        add_session("英语", "small_class", "陈雪", "102-里", today, 10, 12, ["小明", "小红", "小刚", "王五"])
        add_session("物理", "small_class", "周强", "102-外", today, 13, 15, ["张三", "李四", "赵六"], mm=True)
        add_session("数学", "small_class", "李湘", "101-外", tomorrow, 15, 17, ["小明", "小红", "小刚", "王五"])
        add_session("英语", "one_on_one", "陈雪", "101-里", tomorrow, 8, 10, ["小明"])  # 故意制造小明明日 8-10 冲突，方便演示方案 C

        # 5. 外部出租占用（201-里 今日下午 13:00-17:00 外租给棋社）
        create_reservation(
            db,
            classroom_id=rooms["201-里"].id,
            reserve_type="external_rental",
            start_time=datetime.combine(today, time(13, 0), tzinfo=tz),
            end_time=datetime.combine(today, time(17, 0), tzinfo=tz),
            note="外部整段出租-围棋兴趣班",
            auto_commit=False,
        )

        db.commit()
        print("种子数据初始化完成：4套房8教室、4位老师、8位学生、5节示范课、1条外租记录。")
    finally:
        db.close()


if __name__ == "__main__":
    seed()
