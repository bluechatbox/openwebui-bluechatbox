"""Open WebUI's automations made in a BlueChatBox chat: their results arrive in that chat, and they show in the app's
Scheduled list, where the owner can pause, resume, move or delete them.

Automations made elsewhere in Open WebUI are left alone and never listed.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

from .owui import Answer, OwuiError
from .text import SILENT, cut

DAYS = {"MO": "Monday", "TU": "Tuesday", "WE": "Wednesday", "TH": "Thursday", "FR": "Friday", "SA": "Saturday", "SU": "Sunday"}
TOOL = "manage_automation"
JOBS_SECONDS = 10.0


def describe(data: dict[str, Any]) -> str:
    """A schedule in words ("Every Monday at 08:00")."""
    rule = next((str(t.get("rrule") or "") for t in (data or {}).get("triggers") or [] if t.get("type") == "schedule"), "")
    if not rule:
        return "Runs when asked"
    f = dict(re.findall(r"\b([A-Z]+)=([^;\s]+)", rule))
    start = re.search(r"DTSTART[^:]*:(\d{4})(\d\d)(\d\d)T(\d\d)(\d\d)", rule)
    hour, minute = f.get("BYHOUR"), f.get("BYMINUTE")
    if hour and "," not in hour:
        at = f" at {int(hour):02d}:{int((minute or '0').split(',')[0]):02d}"
    else:
        at = f" at {start.group(4)}:{start.group(5)}" if start else ""
    n = int(f.get("INTERVAL") or 1)
    if f.get("COUNT") == "1" and start:
        return f"Once on {start.group(1)}-{start.group(2)}-{start.group(3)}{at}"
    freq = f.get("FREQ", "")
    if freq in ("MINUTELY", "HOURLY"):
        unit = "minute" if freq == "MINUTELY" else "hour"
        return f"Every {unit}" if n == 1 else f"Every {n} {unit}s"
    if freq == "WEEKLY":
        days = [DAYS[d] for d in f.get("BYDAY", "").split(",") if d in DAYS]
        if days == list(DAYS.values())[:5]:
            days = ["weekday"]
        every = "Every" if n == 1 else f"Every {n} weeks on"
        return f"{every} {', '.join(days) or 'week'}{at}"
    unit = {"DAILY": "day", "MONTHLY": "month", "YEARLY": "year"}.get(freq)
    if not unit:
        return "Scheduled"
    return (f"Every {unit}" if n == 1 else f"Every {n} {unit}s") + at


def made_here(msg: dict[str, Any]) -> list[str]:
    """Automations an answer created, from the results of Open WebUI's own tool for them."""
    out = msg.get("output") if isinstance(msg.get("output"), list) else []
    calls = {x.get("call_id"): x for x in out if x.get("type") == "function_call" and x.get("name") == TOOL}
    ids = []
    for x in out:
        call = calls.get(x.get("call_id")) if x.get("type") == "function_call_output" else None
        if not call:
            continue
        try:
            args = json.loads(call.get("arguments") or "{}")
            body = x.get("output")
            res = json.loads("".join(p.get("text") or "" for p in body) if isinstance(body, list) else str(body))
        except (ValueError, AttributeError):
            continue
        if args.get("method") == "create" and isinstance(res, dict) and res.get("status") == "success" and res.get("id"):
            ids.append(str(res["id"]))
    return ids


class Jobs:
    """Part of Bridge (bridge.py)."""

    async def _jobs_loop(self) -> None:
        self._jobs_dirty = "jobs" in self._state  # the list may have changed while away
        while self._running:
            try:
                await self._check_jobs()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.info("scheduled jobs: {}", str(e)[:200])
            await asyncio.sleep(JOBS_SECONDS)

    def _jobs(self) -> dict[str, dict[str, Any]]:
        d = self._state.get("jobs")
        if not isinstance(d, dict):
            d = self._state["jobs"] = {}
        return d

    def _note_jobs(self, msg: dict[str, Any], chat: str) -> None:
        for i in made_here(msg):
            if i not in self._jobs():
                self._jobs()[i] = {"chat": chat, "seen": int(time.time()) - 5}
                self._jobs_dirty = True
        if self._jobs_dirty:
            self._save(self._state)

    async def _load_jobs(self) -> list[dict[str, Any]]:
        """The automations made here that still exist."""
        out = []
        for i in list(self._jobs()):
            try:
                out.append(await self.owui.automation(i))
            except OwuiError as e:
                if e.status == 404:  # deleted in Open WebUI
                    self._jobs().pop(i, None)
                    self._jobs_dirty = True
                    self._save(self._state)
                else:
                    raise
        return out

    async def _check_jobs(self, force: bool = False) -> None:
        """Deliver new results, and tell the app when the list changed."""
        async with self._jobs_lock:
            await self._look_at_jobs(force)

    async def _look_at_jobs(self, force: bool) -> None:
        if not self._jobs() and not self._jobs_sig and not force:
            return
        live = await self._load_jobs()
        for a in live:
            await self._deliver_runs(a)
        jobs = []
        for a in live:
            chat = self._jobs()[a["id"]]["chat"]
            due = a.get("next_run_at")
            timed = any(t.get("type") == "schedule" for t in (a.get("data") or {}).get("triggers") or [])
            if timed and a.get("is_active") and not due and a.get("last_run_at"):  # it ran for the last time
                if time.time() - _secs(a["last_run_at"]) > 86400:
                    self._jobs().pop(a["id"], None)
                continue
            item: dict[str, Any] = {"job_id": a["id"], "title": cut(a.get("name") or "Scheduled job", 200), "schedule": describe(a.get("data") or {})[:200],
                                    "paused": not a.get("is_active")}
            if a.get("is_active") and due:
                item["next_run_at"] = _iso_any(due)
            if chat != self._main():
                item["chat_id"] = chat
            jobs.append(item)
        sig = json.dumps(jobs, sort_keys=True)
        if not (force or self._jobs_dirty or sig != self._jobs_sig or (jobs and time.time() - self._jobs_sent_at > 1800)):
            return
        if not jobs and not self._jobs_sig and not self._jobs_dirty:
            return
        self._jobs_dirty = False
        try:
            await self._client.call("report_scheduled_jobs", {"jobs": jobs[:50]}, timeout=20)
            self._jobs_sig, self._jobs_sent_at = sig, time.time()
        except Exception as e:
            self._jobs_dirty = True
            self.logger.info("couldn't report scheduled jobs: {}", str(e)[:160])

    async def _deliver_runs(self, a: dict[str, Any]) -> None:
        job = self._jobs()[a["id"]]
        if not a.get("last_run_at") or _secs(a["last_run_at"]) + 600 < job["seen"]:
            return
        runs = sorted(await self.owui.automation_runs(a["id"]), key=lambda r: _secs(r.get("created_at")))
        new = [r for r in runs if _secs(r.get("created_at")) > job["seen"]]
        name = cut(a.get("name") or "Scheduled job", 80)
        for r in new[-5:]:
            job["seen"] = _secs(r.get("created_at"))
            self._save(self._state)  # before sending: a crash may lose a result, never repeats one
            if r.get("status") != "success":
                if not job.get("failing"):  # once per streak
                    job["failing"] = True
                    await self._send_text(job["chat"], f"⏰ *{name}* couldn't run: {cut(r.get('error') or 'something went wrong', 300)}")
                continue
            job.pop("failing", None)
            if not r.get("chat_id"):
                continue  # a check that found nothing to say
            c = await self.owui.chat(str(r["chat_id"]))
            msg = _answer_of(c, _secs(r["created_at"]), self._replies)
            if not msg:
                continue
            ans = Answer(msg)
            self._note_jobs(msg, job["chat"])
            if ans.text and not SILENT.match(ans.text):
                await self._send_text(job["chat"], f"⏰ *{name}*\n{ans.text}")
                if str(r["chat_id"]) != self._links().get(job["chat"]):
                    self._note(job["chat"], f"[Your scheduled job \"{name}\" just posted this here: {cut(ans.text, 800)}]")
            await self._send_answer_files(job["chat"], ans)

    async def _job_event(self, kind: str, job_id: str, move_to: Any) -> None:
        """Pause, resume or delete from the app's Scheduled list."""
        job = self._jobs().get(job_id)
        try:
            if job and kind == "job.delete":
                await self.owui.delete_automation(job_id)
                self._jobs().pop(job_id, None)
            elif job:
                if kind == "job.resume" and isinstance(move_to, str) and self._is_owner_chat(move_to):
                    job["chat"] = move_to
                a = await self.owui.automation(job_id)
                if bool(a.get("is_active")) != (kind == "job.resume"):
                    await self.owui.toggle_automation(job_id)
        except OwuiError as e:
            self.logger.warning("scheduled job {}: {}", kind, str(e)[:200])
        self._save(self._state)
        self._jobs_dirty = True
        await self._check_jobs(force=True)  # the app shows "Pausing…" until the new list arrives

    async def _pause_jobs_of(self, chat: str) -> None:
        """A chat was deleted: its jobs can't post there any more. Paused, to be moved or deleted in the app."""
        for i, job in list(self._jobs().items()):
            if job["chat"] == chat:
                try:
                    if (await self.owui.automation(i)).get("is_active"):
                        await self.owui.toggle_automation(i)
                except OwuiError as e:
                    self.logger.info("couldn't pause a job: {}", str(e)[:160])
        self._jobs_dirty = True


def _secs(t: Any) -> int:
    """Open WebUI's times are in seconds or nanoseconds, depending on the table."""
    t = int(t or 0)
    while t > 100_000_000_000:
        t //= 1000
    return t


def _iso_any(t: Any) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(_secs(t), tz=timezone.utc).isoformat()


def _answer_of(chat: dict[str, Any] | None, at: int, ours: Any = ()) -> dict[str, Any] | None:
    """The answer a run wrote: the last one in the chat that was there when the run ended."""
    h = ((chat or {}).get("chat") or {}).get("history") or {}
    msgs = h.get("messages") or {}
    m = msgs.get(h.get("currentId"))
    while m:
        if m.get("role") == "assistant" and m.get("done") and _secs(m.get("timestamp")) <= at + 2 and m.get("id") not in ours:
            return m
        m = msgs.get(m.get("parentId"))
    return None
