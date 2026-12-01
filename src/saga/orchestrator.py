from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Dict, List, Optional, Tuple


class CommandType(str, Enum):
    RESERVE_QUOTA = "RESERVE_QUOTA"
    SUBMIT_APPLICATION = "SUBMIT_APPLICATION"
    RELEASE_QUOTA = "RELEASE_QUOTA"


class SagaStatus(str, Enum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    COMPENSATED = "COMPENSATED"
    COMPENSATION_PENDING = "COMPENSATION_PENDING"


@dataclass(frozen=True)
class SagaCommand:
    saga_id: str
    operation_id: str
    command_type: CommandType
    candidate_id: str
    application_id: str
    simulate_failure: bool = False


@dataclass(frozen=True)
class CommandReply:
    ok: bool
    message: str
    idempotent_replay: bool = False


class QuotaParticipant:
    """Власник стану денних квот кандидатів на подання відгуків."""

    def __init__(self, initial_quotas: Dict[str, int]) -> None:
        self._available: Dict[str, int] = dict(initial_quotas)
        self._reserved: Dict[str, Dict[str, int]] = {
            cid: {} for cid in initial_quotas
        }
        self._applied: Dict[Tuple[CommandType, str], CommandReply] = {}

    def get_state(self) -> dict:
        return {
            "available": dict(self._available),
            "reserved": {k: dict(v) for k, v in self._reserved.items()},
        }

    def execute(self, cmd: SagaCommand) -> CommandReply:
        key = (cmd.command_type, cmd.operation_id)
        if key in self._applied:
            prev = self._applied[key]
            return CommandReply(
                ok=prev.ok,
                message=f"Повтор команди ігноровано: {prev.message}",
                idempotent_replay=True,
            )

        if cmd.command_type == CommandType.RESERVE_QUOTA:
            if cmd.simulate_failure:
                reply = CommandReply(False, "Помилка резервування квоти")
                self._applied[key] = reply
                return reply

            current = self._available.get(cmd.candidate_id, 0)
            if current < 1:
                reply = CommandReply(False, "Недостатньо квоти для відгуку")
                self._applied[key] = reply
                return reply

            self._available[cmd.candidate_id] = current - 1
            cand_res = self._reserved.setdefault(cmd.candidate_id, {})
            cand_res[cmd.application_id] = cand_res.get(cmd.application_id, 0) + 1
            reply = CommandReply(
                True,
                f"Зарезервовано 1 квоту для candidate={cmd.candidate_id}, app={cmd.application_id}",
            )
            self._applied[key] = reply
            return reply

        if cmd.command_type == CommandType.RELEASE_QUOTA:
            if cmd.simulate_failure:
                # Тимчасова відмова компенсації: не фіксуємо у _applied, щоб дозволити повтор
                return CommandReply(False, "Тимчасова помилка звільнення квоти")

            cand_res = self._reserved.setdefault(cmd.candidate_id, {})
            reserved_amount = cand_res.pop(cmd.application_id, 0)
            if reserved_amount > 0:
                self._available[cmd.candidate_id] = (
                    self._available.get(cmd.candidate_id, 0) + reserved_amount
                )
                reply = CommandReply(
                    True,
                    f"Звільнено {reserved_amount} квоту для candidate={cmd.candidate_id}, app={cmd.application_id}",
                )
            else:
                reply = CommandReply(
                    True,
                    f"Активного резерву для app={cmd.application_id} не знайдено",
                )
            self._applied[key] = reply
            return reply

        return CommandReply(False, f"Непідтримувана команда: {cmd.command_type}")


class ApplicationParticipant:
    """Власник стану поданих заявок кандидатів."""

    def __init__(self) -> None:
        self._submitted: Dict[str, dict] = {}
        self._applied: Dict[Tuple[CommandType, str], CommandReply] = {}

    def get_state(self) -> dict:
        return {
            "submitted_ids": sorted(self._submitted.keys()),
            "count": len(self._submitted),
        }

    def execute(self, cmd: SagaCommand) -> CommandReply:
        key = (cmd.command_type, cmd.operation_id)
        if key in self._applied:
            prev = self._applied[key]
            return CommandReply(
                ok=prev.ok,
                message=f"Повтор команди ігноровано: {prev.message}",
                idempotent_replay=True,
            )

        if cmd.command_type == CommandType.SUBMIT_APPLICATION:
            if cmd.simulate_failure:
                reply = CommandReply(False, "Відмова фіксації подання заявки")
                self._applied[key] = reply
                return reply

            self._submitted[cmd.application_id] = {
                "candidate_id": cmd.candidate_id,
                "status": "SUBMITTED",
            }
            reply = CommandReply(
                True,
                f"Заявку app={cmd.application_id} зафіксовано як SUBMITTED",
            )
            self._applied[key] = reply
            return reply

        return CommandReply(False, f"Непідтримувана команда: {cmd.command_type}")


@dataclass
class SagaRecord:
    saga_id: str
    candidate_id: str
    application_id: str
    status: SagaStatus
    pending_compensation: Optional[SagaCommand] = None


class SubmitApplicationSagaOrchestrator:
    """Оркестратор Saga 'резервування квоти -> подання заявки'."""

    def __init__(
        self,
        quota_participant: QuotaParticipant,
        application_participant: ApplicationParticipant,
    ) -> None:
        self.quota = quota_participant
        self.applications = application_participant
        self.sagas: Dict[str, SagaRecord] = {}
        self.journal: List[str] = []

    def _log(self, saga_id: str, message: str) -> None:
        self.journal.append(f"[saga_id={saga_id}] {message}")

    def run(
        self,
        saga_id: str,
        candidate_id: str,
        application_id: str,
        fail_step_2: bool = False,
        fail_compensation: bool = False,
    ) -> SagaRecord:
        record = SagaRecord(
            saga_id=saga_id,
            candidate_id=candidate_id,
            application_id=application_id,
            status=SagaStatus.RUNNING,
        )
        self.sagas[saga_id] = record
        self._log(saga_id, f"Старт Saga (candidate={candidate_id}, app={application_id})")

        # Крок 1: резервування квоти
        cmd_reserve = SagaCommand(
            saga_id=saga_id,
            operation_id=f"{saga_id}:op-1-reserve",
            command_type=CommandType.RESERVE_QUOTA,
            candidate_id=candidate_id,
            application_id=application_id,
        )
        reply_1 = self.quota.execute(cmd_reserve)
        self._log(saga_id, f"Крок 1 ({cmd_reserve.operation_id}): ok={reply_1.ok} | {reply_1.message}")
        if not reply_1.ok:
            record.status = SagaStatus.FAILED
            self._log(saga_id, f"Завершення зі статусом {record.status.value}")
            return record

        # Крок 2: фіксація подання заявки
        cmd_submit = SagaCommand(
            saga_id=saga_id,
            operation_id=f"{saga_id}:op-2-submit",
            command_type=CommandType.SUBMIT_APPLICATION,
            candidate_id=candidate_id,
            application_id=application_id,
            simulate_failure=fail_step_2,
        )
        reply_2 = self.applications.execute(cmd_submit)
        self._log(saga_id, f"Крок 2 ({cmd_submit.operation_id}): ok={reply_2.ok} | {reply_2.message}")
        if reply_2.ok:
            record.status = SagaStatus.COMPLETED
            self._log(saga_id, f"Завершення зі статусом {record.status.value}")
            return record

        # Компенсація Кроку 1: звільнення зарезервованої квоти
        cmd_compensate = SagaCommand(
            saga_id=saga_id,
            operation_id=f"{saga_id}:comp-1-release",
            command_type=CommandType.RELEASE_QUOTA,
            candidate_id=candidate_id,
            application_id=application_id,
            simulate_failure=fail_compensation,
        )
        reply_comp = self.quota.execute(cmd_compensate)
        self._log(
            saga_id,
            f"Компенсація ({cmd_compensate.operation_id}): ok={reply_comp.ok} | {reply_comp.message}",
        )
        if reply_comp.ok:
            record.status = SagaStatus.COMPENSATED
        else:
            record.status = SagaStatus.COMPENSATION_PENDING
            record.pending_compensation = SagaCommand(
                saga_id=cmd_compensate.saga_id,
                operation_id=cmd_compensate.operation_id,
                command_type=cmd_compensate.command_type,
                candidate_id=cmd_compensate.candidate_id,
                application_id=cmd_compensate.application_id,
                simulate_failure=False,
            )
        self._log(saga_id, f"Поточний статус саги: {record.status.value}")
        return record

    def retry_pending_compensation(self, saga_id: str) -> SagaRecord:
        record = self.sagas[saga_id]
        if record.status != SagaStatus.COMPENSATION_PENDING or record.pending_compensation is None:
            self._log(saga_id, "Немає компенсації в очікуванні повтору")
            return record

        cmd = record.pending_compensation
        reply = self.quota.execute(cmd)
        self._log(
            saga_id,
            f"Повтор компенсації ({cmd.operation_id}): ok={reply.ok} | {reply.message}",
        )
        if reply.ok:
            record.status = SagaStatus.COMPENSATED
            record.pending_compensation = None
            self._log(saga_id, f"Завершення зі статусом {record.status.value}")
        return record