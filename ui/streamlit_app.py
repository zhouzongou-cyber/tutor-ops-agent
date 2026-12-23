from datetime import date
import os
import requests
import streamlit as st

API_BASE = os.getenv("TUTOR_API_BASE", "http://127.0.0.1:8000/api/v1")

st.set_page_config(page_title="TutorOps Agent 教务工作台", layout="wide")
st.title("TutorOps Agent — 教培排课、资源防撞与双边结算工作台")

left_col, right_col = st.columns([1.15, 1.0], gap="large")

with left_col:
    st.subheader("1. 智能教务对话 (DeepSeek + LangGraph)")
    if "chat_history" not in st.session_state:
        st.session_state.chat_history = []

    sample_prompts = [
        "李湘老师明天下午去看病了，下午三点的课给他换到早上来",
        "今天下午201-里能租给外人用吗？",
        "查一下今天有哪些带投屏或者能坐10人的空教室",
    ]
    st.caption("快捷指令示例（点击复制或直接输入）：")
    cols = st.columns(len(sample_prompts))
    for i, sp in enumerate(sample_prompts):
        if cols[i].button(f"示例 {i+1}", use_container_width=True):
            st.session_state["prefill"] = sp

    user_msg = st.text_input("输入教务指令", value=st.session_state.get("prefill", ""), placeholder="例如：李湘老师今天下午去看病了，下午三点的课换到早上来")
    if st.button("发送指令", type="primary") and user_msg.strip():
        st.session_state.chat_history.append(("user", user_msg))
        try:
            resp = requests.post(f"{API_BASE}/agent/chat", json={"message": user_msg}, timeout=60)
            data = resp.json()
            st.session_state.chat_history.append(("assistant", data.get("reply", str(data))))
        except Exception as exc:
            st.session_state.chat_history.append(("assistant", f"请求后端失败：{exc}"))

    for role, text in st.session_state.chat_history[-6:]:
        with st.chat_message(role):
            st.markdown(text)

    st.divider()
    st.subheader("2. 待人工审批草案 (Human-in-the-Loop)")
    try:
        drafts = requests.get(f"{API_BASE}/drafts?status=pending", timeout=10).json()
        if not drafts:
            st.info("当前没有待审批的写操作草案。")
        for d in drafts:
            with st.expander(f"[{d['action_type']}] {d['summary']} ({d['id'][:8]})", expanded=True):
                report = d.get("validation_report", {})
                options = report.get("options", [])
                if options:
                    choice = st.radio(
                        "选择执行方案",
                        options=list(range(len(options))),
                        format_func=lambda idx: options[idx]["title"],
                        key=f"radio_{d['id']}",
                    )
                    if options[choice].get("price_alert"):
                        st.warning(options[choice]["price_alert"])
                else:
                    choice = 0
                    st.json(report)
                c1, c2 = st.columns(2)
                if c1.button("确认执行并落库", key=f"ok_{d['id']}", type="primary"):
                    res = requests.post(
                        f"{API_BASE}/drafts/{d['id']}/confirm",
                        json={"selected_option_index": choice},
                        timeout=15,
                    ).json()
                    st.success("已原子落库！")
                    if res.get("wechat_notice"):
                        st.code(res["wechat_notice"], language="text")
                    st.rerun()
                if c2.button("驳回草案", key=f"rej_{d['id']}"):
                    requests.post(f"{API_BASE}/drafts/{d['id']}/reject", timeout=10)
                    st.rerun()
    except Exception as exc:
        st.warning(f"无法连接后端服务 ({API_BASE})：{exc}")

with right_col:
    st.subheader("3. 4套房 8教室 实时资源时间轴")
    target_d = st.date_input("查看日期", value=date.today())
    try:
        tl = requests.get(f"{API_BASE}/classrooms/timeline", params={"target_date": str(target_d)}, timeout=10).json()
        for room in tl.get("classrooms", []):
            badges = []
            if room["has_multimedia"]:
                badges.append("投屏")
            if room["ac_status"] != "normal":
                badges.append("空调故障")
            badge_str = f" | {' / '.join(badges)}" if badges else ""
            header = f"**{room['code']}** ({room['suite_name']} · {room['capacity']}人{badge_str})"
            slots_text = "、".join(
                f"`{r['start']}-{r['end']}` [{r['reserve_type']}] {r['note']}"
                for r in room["reservations"]
            ) or "全天可排/可外租"
            st.markdown(f"{header}\n\n> {slots_text}")
    except Exception as exc:
        st.info(f"请先启动 FastAPI 后端 (`uvicorn app.main:app --reload`)。详情：{exc}")
