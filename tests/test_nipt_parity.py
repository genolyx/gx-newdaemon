"""Focused gx-nipt command, completion, and result-enrichment parity."""

import json

from app.models import Job
from app.services.nipt import NIPTPlugin


def _job(tmp_path, params=None):
    return Job(
        order_id="GNPR26100001",
        service_code="nipt",
        sample_name="GNPR26100001",
        work_dir="2610",
        output_dir=str(tmp_path),
        params=params or {"labcode": "lab", "patient_age": 35},
    )


def test_algorithm_only_uses_no_resume_and_force_without_fresh(tmp_path):
    parts = NIPTPlugin()._cli_parts(_job(tmp_path, {
        "labcode": "lab",
        "patient_age": 35,
        "algorithm_only": True,
        "_pipeline_no_resume": True,
        "_force": True,
    }))
    assert "--algorithm-only" in parts
    assert "--no-resume" in parts
    assert "--force" in parts
    assert "--fresh" not in parts


def test_resource_gxcnv_and_wisecondor_flags_are_forwarded(tmp_path):
    parts = NIPTPlugin()._cli_parts(_job(tmp_path, {
        "labcode": "lab",
        "patient_age": 35,
        "max_cpus": 24,
        "samtools_threads": 8,
        "samtools_memory": "6G",
        "picard_memory": "12G",
        "gxcnv_model": "/refs/gxcnv",
        "run_gxcnv": False,
        "run_gxcnv1": True,
        "run_gxcnv2": False,
        "run_wcx": False,
        "run_wc": False,
    }))
    assert parts[parts.index("--max-cpus") + 1] == "24"
    assert parts[parts.index("--samtools-threads") + 1] == "8"
    assert parts[parts.index("--samtools-memory") + 1] == "6G"
    assert parts[parts.index("--picard-memory") + 1] == "12G"
    assert parts[parts.index("--gxcnv-reference") + 1] == "/refs/gxcnv"
    for flag in ("--no-gxcnv", "--run-gxcnv1", "--no-gxcnv2", "--no-wcx", "--no-wc"):
        assert flag in parts


def test_sync_failed_marker_wins_over_all_success_markers(tmp_path):
    job = _job(tmp_path)
    for suffix in (".json", ".output.tar", ".completed", ".failed"):
        (tmp_path / f"{job.order_id}{suffix}").write_text("{}", encoding="utf-8")
    assert NIPTPlugin().sync_is_complete(job) is False


def test_sync_accepts_completed_plus_json_or_json_plus_tar(tmp_path):
    job = _job(tmp_path)
    result = tmp_path / f"{job.order_id}.json"
    result.write_text("{}", encoding="utf-8")
    assert NIPTPlugin().sync_is_complete(job) is False

    completed = tmp_path / f"{job.order_id}.completed"
    completed.touch()
    assert NIPTPlugin().sync_is_complete(job) is True

    completed.unlink()
    (tmp_path / f"{job.order_id}.output.tar").touch()
    assert NIPTPlugin().sync_is_complete(job) is True


def test_result_enrichment_rounds_ff_and_applies_qc_failure(tmp_path):
    order_id = "GNPR26100001"
    result = tmp_path / f"{order_id}.json"
    result.write_text(json.dumps({
        "NIPT": {
            "final_results": {
                "fetal_fraction_yff": 7.126,
                "fetal_fraction_seqff": 3.456,
                "QC_result": "PASS",
            },
            "quality_control": {},
        }
    }), encoding="utf-8")
    qc_dir = tmp_path / "Output_QC"
    qc_dir.mkdir()
    (qc_dir / f"{order_id}.qc.filter.txt").write_text(
        "mapping_rate\t80\t>85%\tFAIL\n"
        "overall\tFAIL\n",
        encoding="utf-8",
    )

    NIPTPlugin()._enrich_result_json(str(result), order_id, _job(tmp_path))
    data = json.loads(result.read_text(encoding="utf-8"))["NIPT"]
    assert data["final_results"]["fetal_fraction_yff"] == 7.13
    assert data["final_results"]["fetal_fraction_seqff"] == 3.46
    assert data["final_results"]["QC_result"] == "FAIL"
    assert data["quality_control"]["sequencing_metrics"]["mapping_rate"]["status"] == "FAIL"
    assert data["review"]["reviewer1"]["Trisomy_result"] == "No call"
