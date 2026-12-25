"""Runner output upload policy and callback/result propagation."""

import json
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models import Job, NotificationResult, NotificationStatus, OutputFile
from app.runner import PipelineRunner
from app.services.carrier_screening import plugin as carrier_plugin
from app.services.carrier_screening.plugin import CarrierScreeningPlugin
from app.services.health_screening import HealthScreeningPlugin
from app.services.nipt import NIPTPlugin
from app.services.sgnipt import SgNIPTPlugin
from app.services.whole_exome import WholeExomePlugin


def _result(status):
    return NotificationResult(status=status)


async def _run_job(
    tmp_path, upload_results, callback_url="https://callback.test/api", inputs_ready=True,
    stop_while_preparing=False,
    result_text=json.dumps({"NIPT": {"final_results": {"QC_result": "PASS"}}}),
):
    order_id = "ORDER"
    result_path = tmp_path / f"{order_id}.json"
    if result_text is not None:
        result_path.write_text(result_text, encoding="utf-8")
    job = Job(
        order_id=order_id,
        service_code="nipt",
        sample_name=order_id,
        work_dir="2610",
        output_dir=str(tmp_path),
        callback_url=callback_url,
    )
    runner = PipelineRunner()
    runner._queue_manager = MagicMock()
    for method in (
        "mark_running", "persist_job", "mark_completed", "mark_failed", "mark_cancelled",
    ):
        setattr(runner._queue_manager, method, AsyncMock())
    runner._platform_client = MagicMock()
    runner._platform_client.update_order_status = AsyncMock()
    runner._platform_client.upload_all_outputs = AsyncMock(return_value=upload_results)
    runner._platform_client.notify_analysis_started = AsyncMock()
    runner._platform_client.notify_analysis_result = AsyncMock()
    runner._platform_client.notify_analysis_failed = AsyncMock()
    runner._run_pipeline = AsyncMock(return_value=0)

    plugin = MagicMock()
    plugin.display_name = "NIPT"
    plugin.prepare_inputs = AsyncMock(return_value=inputs_ready)
    if stop_while_preparing:
        plugin.prepare_inputs.side_effect = lambda _: runner.record_stop_request(order_id) or True
    plugin.get_pipeline_command = AsyncMock(return_value="true")
    plugin.check_completion = AsyncMock(return_value=True)
    plugin.process_results = AsyncMock(return_value=True)
    plugin.result_json_path.return_value = str(result_path)
    plugin.get_output_files = AsyncMock(return_value=[
        OutputFile(file_path=str(tmp_path / f"{order_id}.json"), file_type="output_tar"),
    ])
    plugin.on_job_start = AsyncMock()
    plugin.on_job_complete = AsyncMock()
    plugin.on_job_failed = AsyncMock()
    plugin.cleanup = AsyncMock()

    with patch("app.runner.get_plugin", return_value=plugin), patch(
        "app.runner.schedule_order_telegram"
    ):
        await runner._execute_job(job, 0)
    return runner, plugin, job


def test_tar_upload_failure_is_soft_and_result_data_reaches_callback(tmp_path):
    runner, plugin, job = asyncio.run(_run_job(
        tmp_path, {"output_tar": _result(NotificationStatus.FAILED)}
    ))
    runner._queue_manager.mark_completed.assert_awaited_once_with(job)
    runner._queue_manager.mark_failed.assert_not_awaited()
    kwargs = runner._platform_client.notify_analysis_result.await_args.kwargs
    assert kwargs["callback_url"] == "https://callback.test/api"
    assert kwargs["result_data"]["NIPT"]["final_results"]["QC_result"] == "PASS"
    plugin.on_job_complete.assert_awaited_once_with(job)


@pytest.mark.parametrize("result_text", [None, "", "{}", "[]", "{broken"])
def test_order_without_a_result_fails_instead_of_completing(tmp_path, result_text):
    runner, plugin, _ = asyncio.run(_run_job(tmp_path, {}, result_text=result_text))
    runner._platform_client.notify_analysis_result.assert_not_awaited()
    runner._queue_manager.mark_completed.assert_not_awaited()
    runner._queue_manager.mark_failed.assert_awaited_once()
    runner._platform_client.notify_analysis_failed.assert_awaited_once()
    plugin.on_job_complete.assert_not_awaited()


def test_values_that_are_not_json_reach_the_portal_as_null(tmp_path):
    runner, _, _ = asyncio.run(_run_job(tmp_path, {}, result_text='{"variants": [{"af": NaN}]}'))
    kwargs = runner._platform_client.notify_analysis_result.await_args.kwargs
    assert kwargs["result_data"] == {"variants": [{"af": None}]}


@pytest.mark.parametrize("plugin", [
    CarrierScreeningPlugin(), WholeExomePlugin(), HealthScreeningPlugin(),
])
def test_exome_services_send_the_review_result(tmp_path, monkeypatch, plugin):
    report_dir = tmp_path / "report"
    report_dir.mkdir()
    (report_dir / "result.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(carrier_plugin, "carrier_report_output_dir", lambda _: str(report_dir))
    job = Job(
        order_id="ORDER", service_code=plugin.service_code, sample_name="ORDER",
        work_dir="2612", output_dir=str(tmp_path),
    )
    assert plugin.result_json_path(job) == str(report_dir / "result.json")


@pytest.mark.parametrize("plugin", [NIPTPlugin(), SgNIPTPlugin()])
def test_other_services_still_send_the_order_result(tmp_path, plugin):
    job = Job(
        order_id="ORDER", service_code=plugin.service_code, sample_name="ORDER",
        work_dir="2612", output_dir=str(tmp_path),
    )
    assert plugin.result_json_path(job) == str(tmp_path / "ORDER.json")


def test_start_is_reported_once_the_inputs_are_ready(tmp_path):
    runner, _, _ = asyncio.run(_run_job(tmp_path, {}))
    runner._platform_client.notify_analysis_started.assert_awaited_once_with(
        "ORDER", "nipt", callback_url="https://callback.test/api"
    )


def test_start_is_not_reported_when_the_inputs_fail(tmp_path):
    runner, _, _ = asyncio.run(_run_job(tmp_path, {}, inputs_ready=False))
    runner._platform_client.notify_analysis_started.assert_not_awaited()
    runner._run_pipeline.assert_not_awaited()
    runner._platform_client.notify_analysis_failed.assert_awaited_once()


def test_stop_while_preparing_inputs_never_starts_the_pipeline(tmp_path):
    runner, _, job = asyncio.run(_run_job(tmp_path, {}, stop_while_preparing=True))
    runner._run_pipeline.assert_not_awaited()
    runner._platform_client.notify_analysis_started.assert_not_awaited()
    runner._platform_client.notify_analysis_failed.assert_not_awaited()
    runner._queue_manager.mark_cancelled.assert_awaited_once_with(job)
    assert not runner.stop_requested("ORDER")


def test_pdf_upload_failure_is_hard_and_failure_uses_callback(tmp_path):
    runner, plugin, job = asyncio.run(_run_job(
        tmp_path, {"pdf": _result(NotificationStatus.FAILED)}
    ))
    runner._queue_manager.mark_completed.assert_not_awaited()
    runner._queue_manager.mark_failed.assert_awaited_once()
    runner._platform_client.notify_analysis_result.assert_not_awaited()
    kwargs = runner._platform_client.notify_analysis_failed.await_args.kwargs
    assert kwargs["callback_url"] == "https://callback.test/api"
    assert "Upload failed for: pdf" in runner._queue_manager.mark_failed.await_args.args[1]
    plugin.on_job_failed.assert_awaited_once()
