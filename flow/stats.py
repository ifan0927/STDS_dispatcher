"""How often each rule took effect, and how the one checkout spent its time.

Counting never influences a decision. The names here are the complete list, so a rule that never
fired is visible as 0. Guards are expected to stay at 0 and are listed apart.
"""

from datetime import datetime, timedelta, timezone

FLOW = {
    "start": "新單開工",
    "impact-zero": "分析 0 分，直接放行",
    "impact-low": "低分直接放行",
    "impact-score": "影響達閾值",
    "impact-hard": "碰到硬規則",
    "hold": "扣住別張單",
    "unhold": "解除扣住",
    "ask-ask": "實作端提問，等 Ifan 決定",
    "answer": "提問由文件回答",
    "resume-decision": "決定後續做",
    "resume-revise": "決議要求修改 PR",
    "unclear": "決議沒有說要不要修改，已請對方選",
    "gate-tests": "測試先審通過",
    "gate-prototype": "原型先審通過",
    "resume-changes": "Ifan 退回修改",
    "resume-ci": "CI 失敗送回修正",
    "resume-conflict": "和主分支衝突，送回解決",
    "resume-respec": "工作單更新後送回",
    "resume-moved": "PR 被別處更新後送回",
    "described": "PR 說明改過，重新分析",
    "done": "合併結案",
    "closed": "PR 被關閉",
    "redo": "用新分支重做",
    "cancel": "工作單取消",
    "preview": "原型預覽",
    "unheard": "你的回覆沒有生效，已提醒",
    "backend": "原型通過但沒有後端單",
    "batch": "批次單無效",
    "invalid": "相依無法判讀",
    "removed": "已開工的單被移出批次",
    "weekly": "寄出每週摘要",
}
GUARD = {
    "impact-missing": "有一家評不出來",
    "impact-unclear": "材料不足以判斷影響",
    "quota-wait": "額度用盡，延後重評",
    "quota": "等額度超過 1 小時",
    "stuck": "影響分析沒有結果",
    "resume-missing": "漏報，提醒一次",
    "resume-errored": "agent 回合出錯，續派",
    "ask-silent": "提醒後仍沒有回報",
    "ask-fail": "實作端回報無法完成",
    "ask-ci": "CI 修三次仍失敗，或缺少檢查",
    "late": "已合併但還沒回報",
    "ask-unreported": "合併版本沒有對應回報",
    "ask-proof": "已合併但證據不完整",
    "ask-closed-issue": "工作單關了但 PR 還開著",
    "ask-untrusted": "工作單被其他人修改",
    "ask-lost": "執行紀錄或 session 不見",
    "ask-unsure": "無法確定是否送達",
    "ask-foreign": "被流程以外的 PR 合併",
    "ask-reopened": "結案後被重新開啟",
    "holdlost": "扣住被人移除，已補回",
    "offline": "連不到實作機超過 10 分鐘",
    "unsafe": "工作目錄無法交還",
    "busy": "回報後實作機仍有工作沒結束超過 10 分鐘",
    "long": "同一輪超過 2 小時沒有回報",
    "refused": "實作機連續拒絕開工",
    "fault": "同一步驟連續失敗",
    "still": "有批次但沒人在做、也沒在等 Ifan，超過 1 小時",
    "back": "故障恢復，已通知",
}
USE = {
    "work": "使用中",
    "owner": "空著，等 Ifan",
    "machine": "空著，等 CI、分析或相依",
    "empty": "沒有工作",
    "paused": "暫停派工",
    "offline": "連不到實作機",
}
ANSWER = "先回答提問，再審查"  # the reason of a finished pull request whose issue has an open question
GAP = 300  # a longer pause between two looks is downtime, not waiting


def hit(p, name, now):
    row = p["stats"].setdefault(name, [0, 0])
    row[0] += 1
    row[1] = now


def use(p, items, agent, now):
    """Add the time since the last look to what the checkout was doing then."""
    if p["use_now"] and 0 < now - p["last_tick"] <= GAP:
        p["use"][p["use_now"]] = p["use"].get(p["use_now"], 0) + now - p["last_tick"]
    phases = [
        "owner" if i.get("reason") == ANSWER else i["phase"]
        for i in items.values()
        if i["phase"] not in ("done", "cancelled")
    ]
    if p["owner"] is not None or p["preview"]:
        p["use_now"] = "work"
    elif p["paused"]:
        p["use_now"] = "paused"
    elif not agent:
        p["use_now"] = "offline"
    elif not phases:
        p["use_now"] = "empty"
    else:
        p["use_now"] = "owner" if {"owner", "review", "gate"} & set(phases) else "machine"


def show(p):
    zone = timezone(timedelta(hours=8))

    def rows(names):
        for name, label in names.items():
            count, last = p["stats"].get(name, (0, 0))
            when = datetime.fromtimestamp(last, zone).strftime("%m-%d %H:%M") if last else "—"
            yield f"{count:>5}  {when:<11}  {label}"

    total = sum(p["use"].values())
    used = [
        f"{seconds / 3600:>7.1f} 小時  {seconds * 100 // total:>3}%  {USE[k]}"
        for k, seconds in sorted(p["use"].items(), key=lambda x: -x[1])
    ]
    return "\n".join(
        ["工作目錄", *(used or ["尚無資料"]), "", "一般規則（次數、最近一次）", *rows(FLOW),
         "", "保護用（0 次是正常的）", *rows(GUARD)]
    )  # fmt: skip
