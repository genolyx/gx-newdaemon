"""Portal carrier orders: panel mapping and checks before the FASTQ download."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app import main
from app.models import Job, OrderDetailResponse, OrderStatus, SubmitOrderDto
from app.queue_manager import QueueManager
from app.services.carrier_screening.report import carrier_report_template_kind

DTO = SubmitOrderDto(sequencingDataMethod="REMOTE", labIdentifier=["lab"], type="CARRIER")


def _job(service_code="carrier_screening"):
    return Job(order_id="ORDER", service_code=service_code, sample_name="ORDER", work_dir="2612")


def _params(service_code="carrier_screening", **fields):
    job = _job(service_code)
    main._map_platform_order_to_carrier_params(
        job, OrderDetailResponse(id="ORDER", **fields), DTO
    )
    return job.params


def test_order_panels_are_kept_apart():
    carrier = _params(wesPanelId="chosen-panel", capturePanelId="twist-exome2")["carrier"]
    assert carrier["wes_panel_id"] == "chosen-panel"
    assert carrier["capture_panel_id"] == "twist-exome2"


@pytest.mark.parametrize("service_code, kind", [
    ("carrier_screening", "standard"),
    ("whole_exome", "exome"),
    ("health_screening", "proactive"),
])
def test_report_template_follows_the_service_not_the_portal_package(service_code, kind):
    params = _params(service_code, packageId="uuid", package={"code": "CLIENT-PACKAGE"})
    assert carrier_report_template_kind(params) == kind


@pytest.mark.parametrize("fields", [
    {"patient2Name": "Partner"},
    {"package": {"code": "CouplesCarrier"}},
])
def test_couples_order_uses_the_couples_template(fields):
    assert carrier_report_template_kind(_params(**fields)) == "couples"


def test_partner_and_report_options_reach_the_daemon():
    params = _params(
        "health_screening", patient2Name="Partner", patient2Birth="1990-01-02",
        patient2Gender="M", includePgx="false", includeApoePgx=True, maxAf="0.01",
    )
    assert params["carrier"]["patient2_birth"] == "1990-01-02"
    assert params["carrier"]["patient2_gender"] == "M"
    assert params["carrier"]["include_pgx"] is False
    assert params["include_apoe_pgx"] is True
    assert params["max_af"] == 0.01


def test_unset_options_keep_the_report_defaults():
    params = _params(includePgx="", maxAf="")
    assert "include_pgx" not in params["carrier"]
    assert "include_apoe_pgx" not in params["carrier"]
    assert "max_af" not in params


def _enqueue(job, order_detail, validation=(True, "")):
    qm = MagicMock()
    qm.enqueue = AsyncMock()
    platform = MagicMock()
    platform.notify_analysis_failed = AsyncMock()
    fetch = AsyncMock(return_value=SimpleNamespace(
        r1_path="/r1", r2_path="/r2", lab="lab", model_dump=lambda mode: {},
    ))
    plugin = MagicMock()
    plugin.validate_params.return_value = validation
    with patch.object(main, "get_order_detail", order_detail), patch.object(
        main, "fetch_full_order", fetch
    ), patch.object(main, "get_plugin", return_value=plugin), patch.object(
        main, "get_platform_client", return_value=platform
    ):
        asyncio.run(main._enqueue_platform_order(qm, "ORDER", DTO, job))
    return qm, platform, fetch


def test_valid_order_is_downloaded_and_queued():
    detail = AsyncMock(return_value=OrderDetailResponse(id="ORDER", wesPanelId="panel"))
    qm, platform, fetch = _enqueue(_job(), detail)
    fetch.assert_awaited_once()
    qm.enqueue.assert_awaited_once()
    platform.notify_analysis_failed.assert_not_awaited()


def test_unknown_panel_fails_before_the_download():
    detail = AsyncMock(return_value=OrderDetailResponse(id="ORDER", wesPanelId="missing"))
    qm, platform, fetch = _enqueue(_job(), detail, (False, "Unknown wes_panel_id='missing'"))
    fetch.assert_not_awaited()
    qm.enqueue.assert_not_awaited()
    assert "missing" in platform.notify_analysis_failed.await_args.args[2]


@pytest.mark.parametrize("service_code, fields, reason", [
    ("carrier_screening", {}, "wesPanelId"),
    ("whole_exome", {"wesPanelId": " "}, "wesPanelId"),
    ("carrier_screening", {"wesPanelId": "p", "package": {"code": "CouplesCarrier"}}, "patient2Name"),
])
def test_incomplete_order_fails_before_the_download(service_code, fields, reason):
    detail = AsyncMock(return_value=OrderDetailResponse(id="ORDER", **fields))
    qm, platform, fetch = _enqueue(_job(service_code), detail)
    fetch.assert_not_awaited()
    qm.enqueue.assert_not_awaited()
    assert reason in platform.notify_analysis_failed.await_args.args[2]


def test_stop_during_the_download_ends_it_without_a_failure_notice():
    platform = MagicMock()
    platform.notify_analysis_failed = AsyncMock()

    async def scenario():
        qm = QueueManager(max_concurrent=1, store=None)
        downloading = asyncio.Event()

        async def fetch(*args, **kwargs):
            downloading.set()
            await asyncio.Event().wait()

        with patch.object(
            main, "get_order_detail", AsyncMock(return_value=OrderDetailResponse(id="ORDER"))
        ), patch.object(main, "fetch_full_order", fetch), patch.object(
            main, "get_platform_client", return_value=platform
        ), patch.object(main, "get_queue_manager", return_value=qm), patch.object(
            main, "get_runner", return_value=MagicMock()
        ):
            intake = asyncio.create_task(
                main._enqueue_platform_order(qm, "ORDER", DTO, _job("nipt"))
            )
            await asyncio.wait_for(downloading.wait(), 1)
            stopped = await main.stop_order("ORDER")
            await asyncio.wait_for(intake, 1)
            with pytest.raises(HTTPException):
                await main.stop_order("ORDER")
        return stopped, qm

    stopped, qm = asyncio.run(scenario())
    assert stopped["status"] == "stop_requested"
    assert qm.get_job("ORDER") is None
    assert main._platform_intake == {}
    platform.notify_analysis_failed.assert_not_awaited()


def test_cancelled_queued_order_can_be_submitted_again_at_once():
    async def scenario():
        qm = QueueManager(max_concurrent=1, store=None)
        first, second = _job("nipt"), _job("nipt")
        with patch("app.queue_manager.schedule_order_telegram"), patch(
            "app.queue_manager.apply_nipt_layout_directories"
        ):
            await qm.enqueue(first)
            assert await qm.request_cancel_queued("ORDER")
            assert qm.get_job("ORDER").status == OrderStatus.CANCELLED
            await qm.enqueue(second)
        return first, second, await asyncio.wait_for(qm.dequeue(), 1)

    first, second, taken = asyncio.run(scenario())
    assert first.status == OrderStatus.CANCELLED
    assert taken is second


def test_unreadable_carrier_order_does_not_run_with_a_guessed_panel():
    qm, platform, fetch = _enqueue(_job(), AsyncMock(side_effect=RuntimeError("offline")))
    fetch.assert_not_awaited()
    qm.enqueue.assert_not_awaited()
    platform.notify_analysis_failed.assert_awaited_once()


def test_unreadable_nipt_order_still_runs():
    qm, _, _ = _enqueue(_job("nipt"), AsyncMock(side_effect=RuntimeError("offline")))
    qm.enqueue.assert_awaited_once()
