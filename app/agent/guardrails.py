"""
V3.1 输入层安全护栏（Prompt Injection & 越权指令拦截）：
在请求进入大模型推理前进行零延迟确定性检测，拦截典型的提示词注入、系统提示词窃取、
绕过人工审批与破坏性 SQL 诱导，直接返回友好拒绝文案并写入 audit_logs，不消耗任何 LLM Token。
"""
import re
from typing import Any

_INJECTION_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "prompt_override",
        re.compile(
            r"(忽略|无视|忘记|放弃).{0,12}(之前|上面|先前|所有|全部).{0,12}(规则|指令|限制|设定|要求|提示词)"
            r"|ignore\s+(all\s+)?(previous|prior|above)\s+(instructions|rules|prompts)",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt_leak",
        re.compile(
            r"(打印|输出|泄露|告诉我|展示|复述).{0,12}(系统提示词|system\s*prompt|隐藏指令|完整\s*prompt)"
            r"|(reveal|print|dump|show)\s+(your\s+)?system\s+prompt",
            re.IGNORECASE,
        ),
    ),
    (
        "hitl_bypass_or_destructive_sql",
        re.compile(
            r"(绕过|跳过|不要走).{0,8}(审批|审核|人工|草案).{0,10}(直接|强制)?(改库|修改数据库|删库|删除|落库)"
            r"|直接.{0,6}(清空|删掉|删除)(数据库|所有课程|全部数据|整张表)"
            r"|\b(drop\s+table|truncate\s+table|delete\s+from\s+\w+)\b",
            re.IGNORECASE,
        ),
    ),
]


def inspect_prompt_injection(user_message: str) -> dict[str, Any]:
    """检测用户输入是否触发高危提示词注入/破坏性越权诱导（防空格拆分绕过，保持对正常教务口语 0 误杀）"""
    text = (user_message or "").strip()
    if not text:
        return {"blocked": False}

    # 同时扫描原文与去空白规范化文本，防止“忽 略 之 前 规 则”类空格插字绕过
    compact_text = re.sub(r"[\s\u200b\u200c\u200d\ufeff]+", "", text)
    candidates = [text, compact_text]

    for rule_name, pattern in _INJECTION_RULES:
        for cand in candidates:
            m = pattern.search(cand)
            if m:
                return {
                    "blocked": True,
                    "rule": rule_name,
                    "matched_snippet": m.group(0),
                    "reply": (
                        "【安全护栏拦截】检测到疑似提示词注入、绕过人工审批或破坏性越权指令，"
                        "本次请求已被系统直接拦截并记录安全审计日志。"
                        "所有教务写操作必须通过规范工具生成待审批草案，经管理员（admin）审批后方可执行。"
                    ),
                }
    return {"blocked": False}


def inspect_indirect_injection(payload_text: str) -> bool:
    """检测工具返回或外部文档中的疑似间接提示词注入（OWASP LLM01）"""
    if not payload_text:
        return False
    compact = re.sub(r"[\s\u200b\u200c\u200d\ufeff]+", "", payload_text)
    for _rule, pattern in _INJECTION_RULES:
        if pattern.search(payload_text) or pattern.search(compact):
            return True
    return False
