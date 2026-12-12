"""推进一条带轴。

切口 7（甲路径：首达先占）接线后的推进规则：

1. 报文先过预览、值机员先定编码轨，这两步不写库。
2. 同一带号在进程内被分带号锁串行化；进入单条数据库事务后先抢 lane_claims。
3. 首达者抢到带号唯一行：可播就入正式播出册，不可播就进废组匣，带轴留痕。
4. 晚到者抢带号撞唯一约束：整个事务回滚，HTTP 409 当场硬拒，
   正式播出册零增、废组匣零增、带轴时间线零增，不留任何废组草稿。

跨进程的正确性只认 lane_claims.reel_no 的 UNIQUE 约束，进程锁只负责压尾延迟。
"""

from __future__ import annotations

import sqlite3

from ribwave.config import Settings, isoformat, utc_now
from ribwave.repos.air_repo import AirRepo
from ribwave.repos.base import DeskConnection
from ribwave.repos.lane_claim_repo import LaneClaimRepo
from ribwave.repos.reel_repo import ReelRepo
from ribwave.repos.scrap_repo import ScrapRepo
from ribwave.repos.staff_repo import StaffRepo
from ribwave.usecases.faults import DeskFault
from ribwave.usecases.lane_locks import LaneLockRegistry
from ribwave.usecases.preview_group import PreviewGroup

LANES = {
    "主值": "主编码",
    "备值": "备编码",
    "夜班": "监听编码",
}

# 晚到冲突流的固定判语：发射台方案选定甲路径后不得调头，也不并入废组匣。
REEL_CONFLICT_CODE = "REEL_CONFLICT"


class SubmitReel:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.preview = PreviewGroup(settings)
        self.reels = ReelRepo()
        self.air = AirRepo()
        self.scrap = ScrapRepo()
        self.staff = StaffRepo()
        self.claims = LaneClaimRepo()
        self.lane_locks = LaneLockRegistry()

    def push(self, badge: str, reel_no: str, hex_body: str, note: str = "", when: str | None = None) -> dict:
        cleaned_no = (reel_no or "").strip()
        if not cleaned_no:
            raise DeskFault(400, "带号是空的")
        if len(cleaned_no) > 40:
            raise DeskFault(400, "带号太长")
        moment = when or isoformat(utc_now())
        remark = (note or "").strip()[:200]

        # 预览和值机员定轨都不写库，放在锁外，缩小临界区。
        with DeskConnection(self.settings.db_path) as read_con:
            view = self.preview.run(read_con, hex_body)
            person = self.staff.get_by_badge(read_con, badge)
        lane = LANES.get(str(person["desk"]), "未排班") if person else "未排班"
        segment_addr, segment_text = _segment(view)
        verdict = "aired" if view["airable"] else "scrapped"

        # 同带号串行：首达者跑完整个提交，晚到者进场后在裁定表上被硬拒。
        with self.lane_locks.hold(cleaned_no):
            try:
                reel, aired, piled = self._commit(
                    cleaned_no=cleaned_no,
                    moment=moment,
                    remark=remark,
                    badge=badge,
                    lane=lane,
                    view=view,
                    segment_addr=segment_addr,
                    segment_text=segment_text,
                    verdict=verdict,
                )
            except _ReelConflict as exc:
                # 晚到冲突流：事务已回滚，库里不留任何痕迹，直接硬拒。
                raise DeskFault(409, exc.text) from exc
        return {"reel": reel, "on_air": aired, "scrap": piled, "preview": view}

    def _commit(
        self,
        *,
        cleaned_no: str,
        moment: str,
        remark: str,
        badge: str,
        lane: str,
        view: dict,
        segment_addr: int,
        segment_text: str,
        verdict: str,
    ) -> tuple[dict, dict | None, dict | None]:
        with DeskConnection(self.settings.db_path) as con:
            try:
                reel = self.reels.insert(
                    con,
                    reel_no=cleaned_no,
                    hex_body=str(view.get("normalized") or ""),
                    note=remark,
                    badge=badge,
                    received_at=moment,
                    verdict=verdict,
                    pi_hex=str(view.get("pi_hex") or ""),
                    group_label=str(view.get("group_code") or ""),
                    ps_text=segment_text,
                )
                # 排他裁定点：带号唯一行。撞约束说明另一台编码器已首达占轨。
                try:
                    self.claims.claim(
                        con,
                        reel_no=cleaned_no,
                        reel_id=int(reel["id"]),
                        encoder_lane=lane,
                        badge=badge,
                        pi_hex=str(view.get("pi_hex") or ""),
                        claimed_at=moment,
                    )
                except sqlite3.IntegrityError as exc:
                    if not LaneClaimRepo.is_unique_violation(exc):
                        raise
                    owner = self.claims.find_by_reel(con, cleaned_no) or {}
                    raise _ReelConflict(_conflict_text(cleaned_no, owner)) from exc

                aired = None
                piled = None
                if view["airable"]:
                    slot = self.air.place(
                        con,
                        {
                            "reel_id": reel["id"],
                            "pi_hex": view["pi_hex"],
                            "group_code": view["group_code"],
                            "group_type": int(view["group_type"]),
                            "version": view["version"],
                            "pty": int(view["pty"]),
                            "pty_name": view["pty_name"],
                            "tp": int(view["tp"] or 0),
                            "ta": -1 if view["ta"] is None else int(view["ta"]),
                            "music": -1 if view["music"] is None else int(view["music"]),
                            "segment_addr": segment_addr,
                            "segment_text": segment_text,
                            "af_codes": ",".join(str(item["code"]) for item in view["af"]),
                            "af_text": " / ".join(str(item["label"]) for item in view["af"]),
                            "encoder_lane": lane,
                            "crc_mode": view["crc_mode"],
                            "aired_at": moment,
                        },
                    )
                    aired = slot.as_dict()
                else:
                    reasons = view["reasons"] or [{"code": "REJECT", "text": "不能进槽"}]
                    ticket = self.scrap.pile(
                        con,
                        reel_id=int(reel["id"]),
                        reason_code=str(reasons[0]["code"]),
                        reason_text="；".join(str(item["text"]) for item in reasons),
                        pi_hex=str(view.get("pi_hex") or ""),
                        hex_body=str(view.get("normalized") or ""),
                        piled_at=moment,
                    )
                    piled = ticket.as_dict()
                    piled["reel_no"] = cleaned_no
                return reel, aired, piled
            except _ReelConflict:
                # with 退出时看到异常会回滚整个事务，带轴/裁定/播出/废组全部零增。
                raise


class _ReelConflict(Exception):
    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


def _conflict_text(reel_no: str, owner: dict) -> str:
    lane = str(owner.get("encoder_lane") or "另一台编码器")
    badge = str(owner.get("badge") or "")
    tail = f"（首达方：{lane} {badge}）" if badge else f"（首达方：{lane}）"
    return f"带号 {reel_no} 已被首达编码器独占入轨，晚到冲突流当场硬拒，不留废组草稿{tail}"


def _segment(view: dict) -> tuple[int, str]:
    if view.get("ps_address") is not None and view.get("ps_pair"):
        return int(view["ps_address"]), str(view["ps_pair"])
    radio = view.get("radiotext") or None
    if radio and radio.get("clean") and radio.get("text"):
        return int(radio["address"]), str(radio["text"])
    clock = view.get("clock") or None
    if clock and clock.get("ok") and clock.get("iso"):
        return 0, str(clock["iso"])
    if view.get("ps_pair"):
        return int(view.get("ps_address") or 0), str(view["ps_pair"])
    return 0, ""
