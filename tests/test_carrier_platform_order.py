"""Portal carrier orders: panel mapping and checks before the FASTQ download."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app import main
from app.config import settings
from app.models import Job, OrderDetailResponse, SubmitOrderDto

DTO = SubmitOrderDto(sequencingDataMethod="REMOTE", labIdentifier=["lab"], type="CARRIER")


def _job(service_code="carrier_screening"):
    return Job(order_id="ORDER", service_code=service_code, sample_name="ORDER", work_dir="2612")


def _mapped(**fields):
    job = _job()
    with patch.object(settings, "carrier_default_wes_panel_id", "default-panel"):
        main._map_platform_order_to_carrier_params(
            job, OrderDetailResponse(id="ORDER", **fields), DTO
        )
    return job.params["carrier"]


def test_order_panels_are_kept_apart():
    carrier = _mapped(wesPanelId="chosen-panel", capturePanelId="twist-exome2")
    assert carrier["wes_panel_id"] == "chosen-panel"
    assert carrier["capture_panel_id"] == "twist-exome2"


def test_default_panel_is_used_only_without_an_order_panel():
    carrier = _mapped()
    assert carrier["wes_panel_id"] == "default-panel"
    assert carrier["capture_panel_id"] == ""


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


def test_unreadable_carrier_order_does_not_run_with_a_guessed_panel():
    qm, platform, fetch = _enqueue(_job(), AsyncMock(side_effect=RuntimeError("offline")))
    fetch.assert_not_awaited()
    qm.enqueue.assert_not_awaited()
    platform.notify_analysis_failed.assert_awaited_once()


def test_unreadable_nipt_order_still_runs():
    qm, _, _ = _enqueue(_job("nipt"), AsyncMock(side_effect=RuntimeError("offline")))
    qm.enqueue.assert_awaited_once()
