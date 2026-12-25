"""Reports of reviewed carrier-like orders: one PDF for the Portal, and a matching preview."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pypdf import PdfReader, PdfWriter

from app import main
from app.models import Job, ReportGenerateRequest
from app.services.carrier_screening.plugin import carrier_report_people


def _job(**carrier):
    return Job(
        order_id="ORDER", service_code="carrier_screening", sample_name="ORDER", work_dir="2612",
        params={"carrier": {"package_code": "CarrierScreening", **carrier}},
    )


def _pdf(path, width):
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=100)
    with open(path, "wb") as f:
        writer.write(f)
    return str(path)


def _deliver(files, status="SUCCESS", languages=("EN", "CN", "KO")):
    """Runs the Portal report endpoint with a plugin that made `files`."""
    queue = MagicMock(get_job=MagicMock(return_value=_job()), mark_report_ready=AsyncMock())
    plugin = SimpleNamespace(generate_report=AsyncMock(return_value=files))
    result = SimpleNamespace(status=SimpleNamespace(value=status), message="refused")
    client = SimpleNamespace(upload_pdf_report=AsyncMock(return_value=result))
    request = SimpleNamespace(
        query_params={},
        json=AsyncMock(return_value={"confirmed_variants": [], "languages": list(languages)}),
    )
    with patch.object(main, "get_queue_manager", return_value=queue), \
            patch.object(main, "get_plugin", return_value=plugin), \
            patch.object(main, "get_platform_client", return_value=client):
        try:
            asyncio.run(main.platform_generate_report("ORDER", request))
            error = None
        except HTTPException as exc:
            error = exc
    return queue, client, error


def test_languages_are_delivered_as_one_pdf(tmp_path):
    files = [
        str(tmp_path / "report.json"),
        _pdf(tmp_path / "Report_ORDER_Kim_EN.pdf", 200),
        _pdf(tmp_path / "Report_ORDER_Kim_CN.pdf", 201),
        _pdf(tmp_path / "Report_ORDER_Kim_KO.pdf", 202),
        str(tmp_path / "Report_ORDER_Kim_EN.html"),
    ]
    queue, client, error = _deliver(files)

    assert error is None
    client.upload_pdf_report.assert_awaited_once()
    order_id, path = client.upload_pdf_report.await_args.args
    assert order_id == "ORDER"
    assert {int(page.mediabox.width) for page in PdfReader(path).pages} == {200, 201, 202}
    queue.mark_report_ready.assert_awaited_once()


def test_a_single_language_is_sent_as_it_is(tmp_path):
    pdf = _pdf(tmp_path / "Report_ORDER_Kim_KO.pdf", 200)
    _, client, error = _deliver([pdf], languages=["KO"])

    assert error is None
    assert client.upload_pdf_report.await_args.args == ("ORDER", pdf)


def test_a_missing_language_stops_the_delivery(tmp_path):
    queue, client, error = _deliver([_pdf(tmp_path / "Report_ORDER_Kim_EN.pdf", 200)])

    assert error.status_code == 500
    assert "CN, KO" in error.detail
    client.upload_pdf_report.assert_not_awaited()
    queue.mark_report_ready.assert_not_awaited()


def test_a_refused_upload_is_an_error(tmp_path):
    pdf = _pdf(tmp_path / "Report_ORDER_Kim_EN.pdf", 200)
    queue, _, error = _deliver([pdf], status="FAILED", languages=["EN"])

    assert error.status_code == 502
    queue.mark_report_ready.assert_not_awaited()


def test_order_fills_in_patient_and_partner():
    job = _job(
        patient_name="Kim", patient_birth="1990-01-02", patient_gender="F",
        patient2_name="Lee", patient2_birth="1989-03-04",
    )
    patient, partner = carrier_report_people(job, "couples")

    assert patient == {"name": "Kim", "dob": "1990-01-02", "gender": "F"}
    assert partner == {"name": "Lee", "dob": "1989-03-04"}
    assert carrier_report_people(job, "standard", {"name": "Park"})[0]["name"] == "Park"
    assert carrier_report_people(job, "standard")[1] is None


def test_couples_report_needs_a_partner_name():
    with pytest.raises(RuntimeError, match="partner name"):
        carrier_report_people(_job(patient_name="Kim"), "couples")


@pytest.mark.parametrize("languages", [["EN"], ["EN", "KO"]])
def test_preview_uses_the_patient_and_text_sources_of_the_pdf(tmp_path, languages):
    from app.services import get_plugin, load_plugins
    from app.services.carrier_screening import plugin as carrier, report

    load_plugins(["carrier_screening"])
    job = _job(patient_name="Kim", patient_birth="1990-01-02")
    queue = MagicMock(get_job=MagicMock(return_value=job))
    made = {}

    def generate(**kwargs):
        made.update(kwargs)
        return report_json(**{**kwargs, "gene_knowledge_db": None, "gemini_api_key": None})

    report_json = report.generate_report_json
    request = ReportGenerateRequest(
        confirmed_variants=[{
            "variant_id": "1", "gene": "GJB2", "hgvsc": "c.35del", "reviewer_confirmed": True,
            "reviewer_classification": "Pathogenic",
        }],
        reviewer_info={"name": "Kwon"}, languages=languages,
    )
    with patch.object(main, "get_queue_manager", return_value=queue), \
            patch.object(carrier, "carrier_report_output_dir", return_value=str(tmp_path)), \
            patch.object(report, "generate_report_json", side_effect=generate), \
            patch.object(main.settings, "gemini_api_key", ""), \
            patch.object(main.settings, "gene_knowledge_db", ""):
        assert get_plugin("carrier_screening") is not None
        response = asyncio.run(main.preview_report_html("ORDER", request))

    assert response.status_code == 200
    assert b"c.35del" in response.body
    assert made["patient_info"] == {"name": "Kim", "dob": "1990-01-02"}
    assert made["gene_knowledge_enrich_on_report"] is main.settings.gene_knowledge_enrich_on_report


@pytest.mark.parametrize("sent, printed", [
    ({"hospital": "New Clinic", "doctor": "", "sample_id": "S2"}, ("New Clinic", "", "S2")),
    ({}, ("Old Clinic", "Dr. Old", "S1")),
])
def test_values_sent_by_the_portal_replace_the_submitted_order(tmp_path, sent, printed):
    import json
    from app.services.carrier_screening.report import generate_report_json

    params = _job(hospital_name="Old Clinic", doctor="Dr. Old", sample_id="S1").params
    path = generate_report_json(
        order_id="ORDER", sample_name="ORDER", confirmed_variants=[], reviewer_info={},
        qc_summary={}, output_dir=str(tmp_path), patient_info={"name": "Kim", **sent},
        order_params=params,
    )
    with open(path, encoding="utf-8") as f:
        report = json.load(f)
    metadata, patient = report["report_metadata"], report["primary_patient"]

    assert (metadata["hospital"], metadata["doctor"], patient["sample_id"]) == printed
    assert "hospital" not in patient
