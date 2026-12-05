# Gold Boy

금·나스닥·ETH·원유 차트 분석 공유 페이지 — https://oneweektoo.github.io

개인 매매 메모이며 투자 권유가 아닙니다. `data.json`은 분석이 갱신될 때 자동으로 바뀝니다.

## 옵션 감마 (GLD · QQQ)

CBOE 지연시세 페이지는 자동 요청에 403을 돌려주므로, GitHub Actions(`.github/workflows/options.yml`)가
미국 옵션 데이터가 바뀌는 때에 맞춰(07:40 마감값 · 21:40 새 미결제약정 · 00:15 장중, KST 평일) Yahoo Finance(yfinance)에서 45일 이내 옵션 체인을 받아
`options/GLD.json`, `options/QQQ.json`에 순감마 · 감마 플립 · 콜월/풋월 · 상위 노드 · 맥스페인 · P/C를 기록합니다.
페이지는 이 파일을 읽어 금·나스닥 탭의 옵션 섹션에 보여 줍니다.

- 가입·토큰 필요 없음. 미결제약정(OI)은 전일 기준, 감마는 내재변동성으로 Black-Scholes 계산.
- (선택) 저장소 Secret `TRADIER_TOKEN`이 있으면 Tradier 데이터를 대신 씁니다 (`TRADIER_BASE` Variable로 sandbox/실계좌 선택).
- 수동 실행: `gh workflow run options.yml`
- 계산: `scripts/options_gex.py`. GEX = 감마 × OI × 100 × 현물² × 1%, 콜 +, 풋 −, 단위 $M.
