# Platform outbound routes

데몬이 `https://new-api.genolyx.com/api`로 보내는 아웃바운드 호출 목록이다.
`PLATFORM_API_BASE`의 `/api`까지가 base URL이다.

`POST /analysis-results/{orderId}`만 `API_ACCESS_KEY`를 `X-API-KEY`로 보낸다. 나머지 플랫폼 호출은 `API_USERNAME` / `API_PASSWORD`로 로그인한 뒤 `Authorization: Bearer`를 보낸다. Bearer 요청이 401이면 토큰을 갱신하고, 데몬 키 요청의 401은 갱신하지 않는다.

`DGNPR26120002` 제출(2026-12-08 15:16)에서 실제로 호출된 것은 시퀀싱 조회와 실패 통지 두 개다. 제출 `POST`는 200으로 끝났고, 그 직후 백그라운드에서 시퀀싱 조회가 401, 이어서 실패 통지도 401이었다.

## Routes

| 이번 호출 | 메서드 | 경로 | 언제 |
|---|---|---|---|
| | `POST` | `/auth/login` | 키가 없을 때만. body는 `username`, `password` |
| | `POST` | `/auth/refresh` | 키가 없을 때 401이면. body는 `refreshToken` |
| | `POST` | `/auth/logout` | 키가 없을 때 세션 종료. Bearer와 `refreshToken` |
| | `GET` | `/orders/{orderId}` | 제출 본문에 생년월일, 시퀀싱 방식, 랩 식별자가 빠졌을 때. 리포트 생성 때도 조회 |
| | `GET` | `/organization/clients/{clientId}` | 위 주문 조회 뒤 시퀀싱 방식이나 랩이 아직 없을 때. 리포트의 클라이언트 정보 |
| | `GET` | `/organization/partners/{partnerId}/client` | 주문에 `clientId` 대신 `partnerId`만 있을 때 |
| | `GET` | `/organization/clients/{clientId}/labs` | 랩 식별자가 아직 없을 때 |
| 예 | `GET` | `/sequencing-data/orders/{orderId}` | NIPT 제출 후 FASTQ 목록. 로컬에 FASTQ가 없을 때 |
| | `GET` | `/sequencing-data/{fileId}` | 목록의 파일마다 다운로드 URL을 받을 때 |
| | `POST` | `/analysis-results/{orderId}` | 분석 완료. body는 `success`, `log` |
| 예 | `PATCH` | `/orders/{orderId}/failed` | 큐 적재 실패나 분석 실패. body는 `failedReason` |
| | `POST` | `/analysis-results/{orderId}/tar` | 결과 TAR 업로드 URL 발급 |
| | `POST` | `/analysis-results/{orderId}/tar/complete` | 스토리지 PUT 이후 추출 요청 |
| | `POST` | `/orders/{orderId}/report-upload` | PDF 업로드 URL 발급. body는 파일명, content type, 크기, `signed` |
| | `POST` | `/orders/{orderId}/report` | PUT 이후 리포트 등록. 위 메타데이터에 `assetId`를 더함 |

진행률 갱신은 호출하지 않는다. 새 API에 대응 라우트가 없어서 로컬에서 `SKIPPED`로 끝낸다.

## Storage URLs

플랫폼이 돌려준 스토리지 URL로 가는 요청은 별도다. 플랫폼 토큰을 붙이지 않는다.

- FASTQ: `GET /sequencing-data/{fileId}` 응답의 `body.url`을 GET
- TAR: `/tar` 응답의 `url`을 PUT
- PDF: `/report-upload` 응답의 `uploadUrl`을 PUT
