"""
Platform API Client

Merges:
- nipt-daemon aws_client.py (fetch_full_order, download FASTQ, sequencing data)
- service-daemon platform_client.py (status update, output upload, notification)
"""

import os
import re
import logging
from typing import Optional, Dict, Any, List, Tuple
import httpx

from .config import settings
from .models import (
    NotificationResult, NotificationStatus, OutputFile,
    OrderDetailResponse, OrderDetailSubmit, SequencingRecord, FullOrder, SubmitOrderDto,
    ClientDetailResponse, PartnerClientResponse,
)
from .auth_client import auth_request
from .http_trace import trace_api_exchange

logger = logging.getLogger(__name__)


# ─── Order detail / sequencing data (from nipt-daemon aws_client) ──

async def get_order_detail(order_id: str) -> OrderDetailResponse:
    url = f"{settings.platform_api_base}/orders/{order_id}"
    resp = await auth_request("GET", url)
    resp.raise_for_status()
    data = resp.json()["body"]
    # Patient/report fields now live in the service-specific serviceData object.
    data = {**(data.get("serviceData") or {}), **data}
    if data.get("patientBirthDate") and not data.get("patientBirth"):
        data["patientBirth"] = data["patientBirthDate"]
    if data.get("sampleId") and not data.get("sampleBarcode"):
        data["sampleBarcode"] = data["sampleId"]
    if data.get("hospitalName") and not data.get("hospital"):
        data["hospital"] = {"name": data["hospitalName"]}
    return OrderDetailResponse(**data)


async def get_order_sequencing_data(order_id: str) -> List[SequencingRecord]:
    url = f"{settings.platform_api_base}/sequencing-data/orders/{order_id}"
    resp = await auth_request("GET", url)
    resp.raise_for_status()
    records = resp.json()["body"]
    return [SequencingRecord(
        id=r["id"], orderId=r.get("orderId") or order_id, clientId=r.get("clientId"),
        asset={"filename": r["filename"], "path": r["filename"]},
    ) for r in records]


def _read_pair_key(filename: str) -> Tuple[Optional[int], Optional[str]]:
    """Return read number and a mate-independent filename key."""
    for pattern in (
        re.compile(r"(^|[_.-])R([12])(?=[_.-])", re.IGNORECASE),
        re.compile(r"_([12])(?=\.(?:fastq|fq)\.gz$)", re.IGNORECASE),
    ):
        match = pattern.search(filename)
        if match:
            read_group = 2 if pattern.groups == 2 else 1
            read = int(match.group(read_group))
            start, end = match.span(read_group)
            return read, (filename[:start] + "{READ}" + filename[end:]).lower()
    return None, None


def _pair_sequencing_records(records: List[SequencingRecord]) -> Tuple[SequencingRecord, SequencingRecord]:
    """Match R1/R2 by filename. The platform list order is not a read order."""
    pairs: Dict[str, Dict[int, SequencingRecord]] = {}
    for record in records:
        name = record.asset.filename or record.asset.path or ""
        read, key = _read_pair_key(name)
        if read and key:
            pair = pairs.setdefault(key, {})
            pair.setdefault(read, record)
            if 1 in pair and 2 in pair:
                return pair[1], pair[2]
    names = [record.asset.filename for record in records]
    raise RuntimeError("Could not pair R1/R2 FASTQ files: " + ", ".join(names))


async def resolve_portal_submit(order_id: str, service_type: str, payload: dict) -> SubmitOrderDto:
    """Adapt the Portal wire payload to the baseline daemon submit DTO.

    Clinical fields are intentionally not part of the returned DTO. The shared
    enqueue path fetches the complete order later, before preparing the job.
    """
    data = dict(payload)
    required = ("sequencingDataMethod", "labIdentifier")
    if any(data.get(key) is None for key in required):
        if not (settings.api_username or "").strip() or not (settings.api_password or "").strip():
            raise RuntimeError("Configure API_USERNAME and API_PASSWORD to resolve order metadata")
        response = await auth_request("GET", f"{settings.platform_api_base}/orders/{order_id}")
        order = response.json()["body"]
        fields = order.get("serviceData") or {}
        if not isinstance(fields, dict):
            raise ValueError("Order serviceData must be an object")
        if data.get("labIdentifier") is None:
            data["labIdentifier"] = fields.get("labIdentifier")
        if data.get("sequencingDataMethod") is None:
            data["sequencingDataMethod"] = fields.get("sequencingDataMethod")
        if data.get("sequencingDataMethod") is None or data.get("labIdentifier") is None:
            client = None
            if order.get("clientId"):
                response = await auth_request("GET", f"{settings.platform_api_base}/organization/clients/{order['clientId']}")
                client = response.json()["body"]
            elif order.get("partnerId"):
                response = await auth_request("GET", f"{settings.platform_api_base}/organization/partners/{order['partnerId']}/client")
                client = response.json()["body"]
            if client:
                if data.get("sequencingDataMethod") is None:
                    data["sequencingDataMethod"] = client.get("sequencingDataMethod")
                if data.get("labIdentifier") is None:
                    response = await auth_request("GET", f"{settings.platform_api_base}/organization/clients/{client['id']}/labs")
                    data["labIdentifier"] = [lab["identifier"] for lab in response.json()["body"] if lab.get("identifier")]
    missing = [key for key in required if data.get(key) is None]
    if missing:
        raise ValueError("Order metadata is missing: " + ", ".join(missing))
    if data["sequencingDataMethod"].lower() not in {"remote", "local"}:
        raise ValueError("sequencingDataMethod must be REMOTE or LOCAL")
    return SubmitOrderDto(
        sequencingDataMethod=data["sequencingDataMethod"],
        labIdentifier=data["labIdentifier"],
        type=service_type,
        analysisMode=data.get("analysisMode"),
    )


def extract_work_dir(order_id: str) -> str:
    """Extract YYMM from an order ID with a variable-length Portal prefix."""
    match = re.search(r"(\d{4})\d{4}$", order_id)
    if match:
        return match.group(1)
    return order_id


async def download_fastqs(
    order: FullOrder, fastq_base: Optional[str] = None
) -> Tuple[str, str]:
    work_dir = extract_work_dir(order.orderId)
    local_dir = os.path.join(fastq_base or settings.fastq_base_dir, work_dir, order.orderId)
    os.makedirs(local_dir, exist_ok=True)
    local_r1 = await _download_single_fastq(order.r1_id, order.r1_path, local_dir)
    local_r2 = await _download_single_fastq(order.r2_id, order.r2_path, local_dir)
    return local_r1, local_r2


async def _download_single_fastq(file_id: str, file_path: str, local_dir: str) -> str:
    url = f"{settings.platform_api_base}/sequencing-data/{file_id}"
    resp = await auth_request("GET", url)
    resp.raise_for_status()
    file_url = resp.json()["body"]["url"]
    name = os.path.basename(file_path)
    logger.info("Downloading FASTQ from storage: %s", name)
    local_path = os.path.join(local_dir, name)
    # An unfinished file must not look like a FASTQ to check_local_fastq_exist.
    part_path = f"{local_path}.part"
    try:
        # The timeout applies to each read, not to the whole transfer.
        async with httpx.AsyncClient(timeout=60.0) as client:
            async with client.stream("GET", file_url) as file_resp:
                trace_api_exchange(
                    "GET", file_url, {}, None,
                    httpx.Response(file_resp.status_code, headers=file_resp.headers),
                    direction="Daemon ---------> Storage",
                )
                if file_resp.status_code != 200:
                    # raise_for_status() would put the signed URL in the error.
                    raise RuntimeError(f"FASTQ download failed ({file_resp.status_code}): {name}")
                expected = file_resp.headers.get("content-length")
                size = 0
                with open(part_path, "wb") as f:
                    async for chunk in file_resp.aiter_raw():
                        f.write(chunk)
                        size += len(chunk)
        if size == 0 or (expected is not None and size != int(expected)):
            raise RuntimeError(f"FASTQ download is incomplete ({size} of {expected} bytes): {name}")
        os.replace(part_path, local_path)
    finally:
        if os.path.exists(part_path):
            os.remove(part_path)
    logger.info(f"Downloaded: {local_path} ({size} bytes)")
    return local_path


def _pick_r1_r2(
    files: List[str], order_id: str, barcode: str = ""
) -> Tuple[Optional[str], Optional[str]]:
    """Select a read pair by filename, never by directory/list order."""
    candidates = [
        filename for filename in files
        if filename.startswith(order_id) or (barcode and filename.startswith(barcode))
    ] or files
    pairs: Dict[str, Dict[int, str]] = {}
    for filename in candidates:
        read, key = _read_pair_key(filename)
        if read and key:
            pair = pairs.setdefault(key, {})
            pair.setdefault(read, filename)
            if 1 in pair and 2 in pair:
                return pair[1], pair[2]
    return None, None


async def check_local_fastq_exist(
    order_id: str,
    dto: SubmitOrderDto,
    fastq_base: Optional[str] = None,
    sample_barcode: Optional[str] = None,
) -> bool:
    try:
        work_dir = extract_work_dir(order_id)
        fastq_dir = os.path.join(
            fastq_base or settings.fastq_base_dir, work_dir, order_id
        )
        if not os.path.isdir(fastq_dir):
            return False
        files = sorted(f for f in os.listdir(fastq_dir) if f.endswith(".fastq.gz"))
        if len(files) < 2:
            return False
        barcode = (sample_barcode or "").strip()
        r1, r2 = _pick_r1_r2(files, order_id, barcode)
        return r1 is not None and r2 is not None
    except Exception as e:
        logger.warning(f"check_local_fastq_exist error for {order_id}: {e}")
        return False


async def handle_download_fastq_order(
    order_id: str,
    dto: SubmitOrderDto,
    patient_age: int,
    lab_identifiers: List[str],
    fastq_base: Optional[str] = None,
) -> FullOrder:
    seqs = await get_order_sequencing_data(order_id)
    if len(seqs) < 2:
        error_msg = f"Insufficient sequencing data for {order_id}"
        logger.error(error_msg)
        await notify_platform_failure(order_id, error_msg)
        raise RuntimeError(error_msg)

    r1, r2 = _pair_sequencing_records(seqs)
    lab_name = lab_identifiers[0] if lab_identifiers else None
    order = FullOrder(
        orderId=order_id,
        clientId="",
        sequencingDataMethod=dto.sequencingDataMethod,
        lab=lab_name,
        age=patient_age,
        r1_id=r1.id,
        r2_id=r2.id,
        r1_path=r1.asset.path,
        r2_path=r2.asset.path,
    )
    local_r1, local_r2 = await download_fastqs(order, fastq_base=fastq_base)
    order.r1_path = local_r1
    order.r2_path = local_r2
    return order


async def handle_local_fastq_order(
    order_id: str,
    dto: SubmitOrderDto,
    patient_age: int,
    lab_identifiers: List[str],
    fastq_base: Optional[str] = None,
    sample_barcode: Optional[str] = None,
) -> FullOrder:
    work_dir = extract_work_dir(order_id)
    fastq_dir = os.path.join(
        fastq_base or settings.fastq_base_dir, work_dir, order_id
    )
    if not os.path.isdir(fastq_dir):
        error_msg = f"Local FASTQ directory not found: {fastq_dir}"
        await notify_platform_failure(order_id, error_msg)
        raise FileNotFoundError(error_msg)

    files = sorted(f for f in os.listdir(fastq_dir) if f.endswith(".fastq.gz"))
    if len(files) < 2:
        error_msg = f"Not enough FASTQ files in {fastq_dir}"
        await notify_platform_failure(order_id, "Insufficient sequencing data")
        raise RuntimeError(error_msg)

    barcode = (sample_barcode or "").strip()
    r1_name, r2_name = _pick_r1_r2(files, order_id, barcode)
    if not r1_name or not r2_name:
        error_msg = f"Could not identify R1/R2 FASTQ pair in {fastq_dir}"
        await notify_platform_failure(order_id, "Insufficient sequencing data")
        raise RuntimeError(error_msg)

    r1_path = os.path.join(fastq_dir, r1_name)
    r2_path = os.path.join(fastq_dir, r2_name)
    lab_name = lab_identifiers[0] if lab_identifiers else "default"

    return FullOrder(
        orderId=order_id,
        clientId="",
        sequencingDataMethod=dto.sequencingDataMethod,
        lab=lab_name,
        age=patient_age,
        r1_id="",
        r2_id="",
        r1_path=r1_path,
        r2_path=r2_path,
    )


async def fetch_full_order(
    order_id: str,
    od: OrderDetailSubmit,
    dto: SubmitOrderDto,
    fastq_base: Optional[str] = None,
    sample_barcode: Optional[str] = None,
) -> FullOrder:
    patient_age = od.age
    lab_identifiers = od.labIdentifier if od.labIdentifier else dto.labIdentifier
    barcode = sample_barcode if sample_barcode is not None else od.sampleBarcode

    if dto.is_remotedata_client():
        if await check_local_fastq_exist(
            order_id, dto, fastq_base=fastq_base, sample_barcode=barcode
        ):
            return await handle_local_fastq_order(
                order_id, dto, patient_age, lab_identifiers,
                fastq_base=fastq_base, sample_barcode=barcode,
            )
        else:
            return await handle_download_fastq_order(
                order_id, dto, patient_age, lab_identifiers,
                fastq_base=fastq_base,
            )
    elif dto.is_localdata_client():
        return await handle_local_fastq_order(
            order_id, dto, patient_age, lab_identifiers,
            fastq_base=fastq_base, sample_barcode=barcode,
        )
    else:
        raise RuntimeError(f"Unknown sequencingDataMethod: {dto.sequencingDataMethod}")


# ─── Client info helpers ──────────────────────────────────────

async def get_client_detail(client_id: str) -> Optional[ClientDetailResponse]:
    try:
        url = f"{settings.platform_api_base}/organization/clients/{client_id}"
        response = await auth_request(method="GET", url=url)
        if response.status_code != 200:
            return None
        data = response.json()["body"]
        return ClientDetailResponse(**{**data, "identifier": data.get("prefix")})
    except Exception as e:
        logger.error(f"Error getting client details for {client_id}: {e}")
        return None


async def get_client_by_partner(partner_id: str) -> Optional[PartnerClientResponse]:
    try:
        url = f"{settings.platform_api_base}/organization/partners/{partner_id}/client"
        response = await auth_request(method="GET", url=url)
        if response.status_code != 200:
            return None
        data = response.json()["body"]
        return PartnerClientResponse(**{**data, "identifier": data.get("prefix")})
    except Exception as e:
        logger.error(f"Error getting client by partner {partner_id}: {e}")
        return None


async def get_client_info(order) -> Optional[ClientDetailResponse]:
    if hasattr(order, 'clientId') and order.clientId is not None:
        client = await get_client_detail(order.clientId)
        if client:
            return client

    if hasattr(order, 'partnerId') and order.partnerId is not None:
        partner_client = await get_client_by_partner(order.partnerId)
        if partner_client:
            return ClientDetailResponse(
                id=partner_client.id,
                name=partner_client.name,
                address=partner_client.address,
                phoneNumber=partner_client.phoneNumber,
                email=partner_client.email,
                identifier=partner_client.identifier,
                createdAt=partner_client.createdAt,
                updatedAt=partner_client.updatedAt,
            )

    if hasattr(order, 'package') and order.package and isinstance(order.package, dict):
        pkg_client_id = order.package.get('clientId')
        if pkg_client_id:
            client = await get_client_detail(pkg_client_id)
            if client:
                return client

    return None


# ─── Platform notification (from service-daemon platform_client) ──

class PlatformClient:
    """Unified platform client for status updates, uploads, notifications."""

    def __init__(self):
        self.base_url = settings.platform_api_base.rstrip("/")

    def _resolve_base(self, callback_url: Optional[str] = None) -> str:
        return (callback_url or self.base_url).rstrip("/")

    @staticmethod
    def _skipped(msg: str = "Platform API disabled") -> NotificationResult:
        return NotificationResult(status=NotificationStatus.SKIPPED, message=msg)

    async def update_order_status(
        self, order_id: str, service_code: str, status: str, progress: int = 0,
        message: str = "", callback_url: Optional[str] = None,
    ) -> NotificationResult:
        # The new OpenAPI has no daemon progress/status mutation endpoint.
        # Order lifecycle transitions are owned by submit/result/report APIs.
        return self._skipped("Platform API does not expose daemon progress updates")

    async def notify_analysis_result(
        self, order_id: str, service_code: str, success: bool = True, log: str = "",
        callback_url: Optional[str] = None,
        result_data: Optional[Dict[str, Any]] = None,
    ) -> NotificationResult:
        try:
            if not settings.platform_api_enabled:
                return self._skipped()
            url = f"{self._resolve_base(callback_url)}/analysis-results/{order_id}"
            # Preserve the baseline daemon contract: the result JSON is the
            # analysis-result request body, with completion metadata added.
            # The TAR remains an auxiliary downloadable archive, so a failed
            # archive upload must not discard the review/result payload.
            payload = dict(result_data) if result_data else {}
            payload["success"] = success
            payload["log"] = log
            response = await auth_request(method="POST", url=url, json=payload, timeout=30.0)
            return NotificationResult(
                status=NotificationStatus.SUCCESS, response_code=response.status_code
            )
        except Exception as e:
            logger.error(f"notify_analysis_result failed for {order_id}: {e}")
            return NotificationResult(status=NotificationStatus.FAILED, message=str(e))

    async def notify_analysis_started(
        self, order_id: str, service_code: str, callback_url: Optional[str] = None,
    ) -> NotificationResult:
        """Move the Portal order into analysis. The pipeline runs even if this fails."""
        try:
            if not settings.platform_api_enabled:
                return self._skipped()
            url = f"{self._resolve_base(callback_url)}/orders/{order_id}/in-analysis"
            response = await auth_request(method="PATCH", url=url, timeout=10.0)
            return NotificationResult(
                status=NotificationStatus.SUCCESS, response_code=response.status_code
            )
        except Exception as e:
            logger.error(f"notify_analysis_started failed for {order_id}: {e}")
            return NotificationResult(status=NotificationStatus.FAILED, message=str(e))

    async def notify_analysis_failed(
        self, order_id: str, service_code: str, error: str,
        callback_url: Optional[str] = None,
    ) -> NotificationResult:
        try:
            if not settings.platform_api_enabled:
                return self._skipped()
            url = f"{self._resolve_base(callback_url)}/orders/{order_id}/failed"
            payload = {"failedReason": error}
            response = await auth_request(method="PATCH", url=url, json=payload, timeout=10.0)
            return NotificationResult(
                status=NotificationStatus.SUCCESS, response_code=response.status_code
            )
        except Exception as e:
            logger.error(f"notify_analysis_failed for {order_id}: {e}")
            return NotificationResult(status=NotificationStatus.FAILED, message=str(e))

    async def upload_analysis_file(
        self, order_id: str, tar_path: str,
        callback_url: Optional[str] = None,
    ) -> NotificationResult:
        try:
            if not settings.platform_api_enabled:
                return self._skipped()
            if not os.path.exists(tar_path):
                return NotificationResult(status=NotificationStatus.NOT_FOUND, message=f"File not found: {tar_path}")

            url = f"{self._resolve_base(callback_url)}/analysis-results/{order_id}/tar"
            for attempt in range(3):
                try:
                    ticket = await auth_request(method="POST", url=url, timeout=30.0)
                    upload = ticket.json()["body"]
                    await self._put_file(upload["url"], tar_path, "application/octet-stream")
                    response = await auth_request(method="POST", url=f"{url}/complete", timeout=30.0)
                    return NotificationResult(
                        status=NotificationStatus.SUCCESS, response_code=response.status_code
                    )
                except Exception:
                    if attempt == 2:
                        raise
                    import asyncio
                    await asyncio.sleep(2)
        except Exception as e:
            logger.error(f"upload_analysis_file failed for {order_id}: {e}")
            return NotificationResult(status=NotificationStatus.FAILED, message=str(e))

    async def upload_pdf_report(
        self, order_id: str, pdf_path: str, *, signed: bool = False,
        callback_url: Optional[str] = None,
    ) -> NotificationResult:
        try:
            if not settings.platform_api_enabled:
                return self._skipped()
            if not os.path.exists(pdf_path):
                return NotificationResult(status=NotificationStatus.NOT_FOUND, message=f"PDF not found: {pdf_path}")

            url = f"{self._resolve_base(callback_url)}/orders/{order_id}"
            metadata = {
                "filename": os.path.basename(pdf_path),
                "contentType": "application/pdf",
                "size": os.path.getsize(pdf_path),
                "signed": signed,
            }
            ticket = await auth_request(
                method="POST", url=f"{url}/report-upload", json=metadata, timeout=30.0
            )
            upload = ticket.json()["body"]
            await self._put_file(upload["uploadUrl"], pdf_path, upload["contentType"])
            response = await auth_request(
                method="POST", url=f"{url}/report",
                json={**metadata, "assetId": upload["assetId"]}, timeout=120.0,
            )
            return NotificationResult(
                status=NotificationStatus.SUCCESS, response_code=response.status_code
            )
        except Exception as e:
            logger.error(f"upload_pdf_report failed for {order_id}: {e}")
            return NotificationResult(status=NotificationStatus.FAILED, message=str(e))

    @staticmethod
    async def _put_file(url: str, path: str, content_type: str) -> None:
        # Signed storage URLs must not receive the platform Authorization header.
        async def chunks():
            with open(path, "rb") as source:
                while chunk := source.read(1024 * 1024):
                    yield chunk

        put_headers = {
            "Content-Type": content_type,
            "Content-Length": str(os.path.getsize(path)),
        }
        async def _strip_expect(request: httpx.Request) -> None:
            request.headers.pop("Expect", None)

        async with httpx.AsyncClient(
            timeout=300.0,
            event_hooks={"request": [_strip_expect]},
        ) as client:
            response = await client.put(url, content=chunks(), headers=put_headers)
            trace_api_exchange("PUT", url, put_headers, f"<{os.path.getsize(path)} bytes>", response, direction="Daemon ---------> Storage")
            response.raise_for_status()

    async def upload_all_outputs(
        self, order_id: str, service_code: str, output_files: List[OutputFile],
        callback_url: Optional[str] = None,
    ) -> Dict[str, NotificationResult]:
        results = {}
        for of in output_files:
            ft = of.file_type.lower()
            if ft in ("tar", "output_tar"):
                results[of.file_type] = await self.upload_analysis_file(
                    order_id, of.file_path, callback_url=callback_url
                )
            elif ft == "pdf":
                results[of.file_type] = await self.upload_pdf_report(
                    order_id, of.file_path, callback_url=callback_url
                )
            elif ft == "signed_pdf":
                results[of.file_type] = await self.upload_pdf_report(
                    order_id, of.file_path, signed=True,
                    callback_url=callback_url,
                )
            else:
                logger.debug(f"Skipping upload for file_type: {of.file_type}")
        return results


# Global instance
_platform_client: Optional[PlatformClient] = None


def get_platform_client() -> PlatformClient:
    global _platform_client
    if _platform_client is None:
        _platform_client = PlatformClient()
    return _platform_client


async def notify_platform_failure(order_id: str, error_msg: str):
    try:
        client = get_platform_client()
        await client.notify_analysis_failed(order_id, "carrier_screening", error_msg)
    except Exception as e:
        logger.error(f"Failed to notify platform: {e}")
