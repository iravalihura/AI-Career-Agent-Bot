from src.saga.orchestrator import (
    ApplicationParticipant,
    CommandType,
    QuotaParticipant,
    SagaCommand,
    SagaStatus,
    SubmitApplicationSagaOrchestrator,
)


def _print_report(title: str, init_state: dict, end_state: dict, journal: list[str]) -> None:
    print(f"\n=== {title} ===")
    print("Початковий стан:", init_state)
    print("Журнал виконання:")
    for line in journal:
        print(" ", line)
    print("Кінцевий стан:", end_state)


def test_1_successful_saga() -> None:
    quota = QuotaParticipant({"cand-1": 3})
    apps = ApplicationParticipant()
    orchestrator = SubmitApplicationSagaOrchestrator(quota, apps)

    init_state = {"quota": quota.get_state(), "applications": apps.get_state()}
    record = orchestrator.run("saga-101", "cand-1", "app-01")
    end_state = {
        "saga_status": record.status.value,
        "quota": quota.get_state(),
        "applications": apps.get_state(),
    }

    _print_report("Перевірка 1: Успішний процес", init_state, end_state, orchestrator.journal)

    assert record.status == SagaStatus.COMPLETED
    assert quota.get_state() == {"available": {"cand-1": 2}, "reserved": {"cand-1": {"app-01": 1}}}
    assert apps.get_state() == {"submitted_ids": ["app-01"], "count": 1}


def test_2_step2_failure_with_compensation() -> None:
    quota = QuotaParticipant({"cand-1": 3})
    apps = ApplicationParticipant()
    orchestrator = SubmitApplicationSagaOrchestrator(quota, apps)

    init_state = {"quota": quota.get_state(), "applications": apps.get_state()}
    record = orchestrator.run("saga-102", "cand-1", "app-02", fail_step_2=True)
    end_state = {
        "saga_status": record.status.value,
        "quota": quota.get_state(),
        "applications": apps.get_state(),
    }

    _print_report("Перевірка 2: Відмова другого кроку з компенсацією", init_state, end_state, orchestrator.journal)

    assert record.status == SagaStatus.COMPENSATED
    assert quota.get_state() == {"available": {"cand-1": 3}, "reserved": {"cand-1": {}}}
    assert apps.get_state() == {"submitted_ids": [], "count": 0}


def test_3_idempotent_command_replay() -> None:
    quota = QuotaParticipant({"cand-1": 3})
    apps = ApplicationParticipant()
    orchestrator = SubmitApplicationSagaOrchestrator(quota, apps)

    orchestrator.run("saga-103", "cand-1", "app-03")
    state_before_replay = {"quota": quota.get_state(), "applications": apps.get_state()}

    dup_reserve = SagaCommand(
        saga_id="saga-103",
        operation_id="saga-103:op-1-reserve",
        command_type=CommandType.RESERVE_QUOTA,
        candidate_id="cand-1",
        application_id="app-03",
    )
    dup_submit = SagaCommand(
        saga_id="saga-103",
        operation_id="saga-103:op-2-submit",
        command_type=CommandType.SUBMIT_APPLICATION,
        candidate_id="cand-1",
        application_id="app-03",
    )

    rep_1 = quota.execute(dup_reserve)
    rep_2 = apps.execute(dup_submit)
    state_after_replay = {"quota": quota.get_state(), "applications": apps.get_state()}

    _print_report(
        "Перевірка 3: Повтор команд без повторного ефекту",
        state_before_replay,
        state_after_replay,
        [rep_1.message, rep_2.message],
    )

    assert rep_1.ok and rep_1.idempotent_replay is True
    assert rep_2.ok and rep_2.idempotent_replay is True
    assert state_after_replay == state_before_replay


def test_4_compensation_failure_and_retry() -> None:
    quota = QuotaParticipant({"cand-1": 3})
    apps = ApplicationParticipant()
    orchestrator = SubmitApplicationSagaOrchestrator(quota, apps)

    init_state = {"quota": quota.get_state(), "applications": apps.get_state()}
    record_pending = orchestrator.run(
        "saga-104",
        "cand-1",
        "app-04",
        fail_step_2=True,
        fail_compensation=True,
    )

    assert record_pending.status == SagaStatus.COMPENSATION_PENDING
    assert quota.get_state() == {"available": {"cand-1": 2}, "reserved": {"cand-1": {"app-04": 1}}}

    record_compensated = orchestrator.retry_pending_compensation("saga-104")
    end_state = {
        "saga_status": record_compensated.status.value,
        "quota": quota.get_state(),
        "applications": apps.get_state(),
    }

    _print_report(
        "Перевірка 4: Помилка компенсації з подальшим повтором",
        init_state,
        end_state,
        orchestrator.journal,
    )

    assert record_compensated.status == SagaStatus.COMPENSATED
    assert quota.get_state() == {"available": {"cand-1": 3}, "reserved": {"cand-1": {}}}
    assert apps.get_state() == {"submitted_ids": [], "count": 0}