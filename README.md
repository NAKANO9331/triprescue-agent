<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/logo-horizontal-dark.svg">
  <img src=".github/assets/logo-horizontal.svg" alt="TripRescue" height="88">
</picture>

[![CI](https://img.shields.io/github/actions/workflow/status/NAKANO9331/triprescue-agent/ci.yml?branch=main&label=CI&logo=githubactions&logoColor=white)](https://github.com/NAKANO9331/triprescue-agent/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.168%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-1.x-1C3C3C?logo=langgraph&logoColor=white)](https://www.langchain.com/langgraph)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)

把散落各處的訂單整理成一份行程，並在班機取消時提出改搭方案、於使用者確認後完成訂位與行程更新。

![選擇方案](.github/assets/options.png)

## 功能

- **訂單整理**：匯入機票、住宿、火車、巴士、門票、餐廳的確認信（貼上文字，或 `.eml`、`.ics`、`.pdf`、`.html`），確認後依類別歸檔，可編輯與匯出行事曆。
- **行程檢查**：時間重疊、銜接過短、缺少住宿、免費取消期限將至。
- **行程助理**：以工具查詢訂單、花費、航班狀態、改搭方案、天氣與匯率，並列出查了什麼；記得使用者說過的習慣，可隨時查看與刪除。
- **班機異動處理**：找出受影響的後續訂單，提出最多三個方案，處理訂位、補償與通知。

![訂單整理](.github/assets/orders.png)

## 技術

| 領域 | 採用 | 用途 |
|---|---|---|
| Agent | LangGraph、LangChain | 工具呼叫流程；以環境變數切換模型供應商 |
| 協定 | MCP | 供外部 AI 助理查詢訂單、行程檢查與方案，唯讀 |
| 訂單解析 | schema.org JSON-LD、iCalendar、pypdf | 結構化資料優先，其次規則，最後才用模型 |
| 即時資料 | 桃園機場、Open-Meteo、ExchangeRate-API | 航班、天氣、匯率，不需金鑰；另可接 TDX、Duffel |
| 後端 | Python 3.13、FastAPI、Pydantic | API、SSE 即時更新、資料驗證 |
| 資料與任務 | PostgreSQL 16 | 業務資料，以及具租約與步驟紀錄的任務佇列 |
| 限流與推送 | Redis 7 | 全域模型額度、跨行程通知 |
| 可觀測性 | OpenTelemetry、Prometheus | 跨佇列的單一 trace、指標 |
| 工程 | uv、Ruff、Docker、GitHub Actions | 套件鎖定、程式碼檢查、部署 |

## 架構

```mermaid
flowchart LR
  F[航班事件<br/>webhook／輪詢] --> P[(PostgreSQL<br/>資料＋任務佇列)]
  U[使用者] <-->|HTTP／SSE| B[FastAPI] <--> P
  M[外部 AI 助理] -->|MCP 唯讀| B
  B -->|行程助理| C[上下文組裝<br/>習慣、摘要、最近對話] --> L
  P -.->|記憶與摘要| C
  B --> X[天氣、匯率]
  P --> W[core worker<br/>規劃、訂位、通知] -->|冪等鍵、補償| O[航空公司]
  P --> G[agent worker<br/>調整方案、整理摘要] --> L[LLM]
  W & G --> R[(Redis)] --> B
```

- **模型只做取捨。** 時間、金額與可行性由規劃器計算，再經獨立驗證器檢查；agent 沒有訂位工具。
- **回答要有依據。** 模型擷取的欄位須附原文；助理回答中的數字與編號若不在工具結果內，改回傳查到的原始資料。
- **記憶要有原話。** 長期習慣須附使用者原文才寫入；較早的對話在背景整理成摘要，每次輸入控制在 token 預算內。
- **模型不在等待路徑上。** 規則引擎先給出方案，模型在背景調整順序；模型失效時功能不中斷。
- **故障可恢復。** worker 中止後，任務由其他 worker 從已完成的步驟接續。
- **不重複訂位。** 以冪等鍵、條件式更新與資料庫約束保證；結果不明時不自動重送。

### 上下文與分層記憶

```mermaid
flowchart LR
  Q[使用者的問題] --> A
  K[核心：規則、行程名稱與日期] --> A
  H[(長期：習慣與限制)] --> A
  Z[(工作：較早對話的摘要)] --> A
  N[(近期：最近的對話原文)] --> A
  A[組裝<br/>控制 token 預算] --> L[LLM]
  L <-->|每次重新查| T[訂單、航班、天氣]
  L -->|要記下或刪除| V[程式檢查<br/>有原話、不是問句、不是敏感資料]
  V --> W[(寫入長期記憶)]
  L -->|回答後，背景整理| X[(更新摘要)]
```

| 層級 | 內容 | 帶入多久 |
|---|---|---|
| 核心 | 規則、行程名稱、日期、人數 | 固定 |
| 長期 | 忌口、座位偏好、同行者需要 | 跨行程，或只限這一趟；使用者可查看與刪除 |
| 工作 | 較早對話的摘要 | 到清除對話為止 |
| 近期 | 最近的對話原文 | 整理成摘要後不再帶入 |
| 事實 | 訂單、航班、天氣、匯率 | 不記憶，每次重新查詢 |

超過預算時，依序捨去較早的工具結果、最舊的對話、摘要；規則、習慣與這次的問題一定保留。細節見 [上下文與記憶](docs/memory.md)。

## 快速開始

```bash
docker compose -f deploy/compose.yml up --build    # http://localhost:8000
```

預設使用示範行程與模擬模型，不需要金鑰；天氣、匯率與桃園機場航班為公開資料，需要網路。模擬模型只聽得懂常見問法，完整對話請設定真實模型。

接真實服務時，將 `deploy/.env.example` 複製為 `deploy/.env` 並填入設定，例如 `LLM_MODEL=openai:gpt-6-luna`；自架模型（Ollama、vLLM）另設 `LLM_BASE_URL`。Google 需先 `uv sync --extra google`。

MCP 端點為 `/mcp/`，以畫面「通知」中取得的唯讀權杖連線。

<details><summary>本機開發</summary>

需要 Python 3.13、[uv](https://docs.astral.sh/uv/)、PostgreSQL 16、Redis 7。

```bash
uv sync
createdb -h 127.0.0.1 -U postgres triprescue
uv run python -m app.worker &
uv run uvicorn app.api:app --port 8000
```
</details>

## 壓力測試

2 核心單機，壓測程式與所有服務同機執行；模型與航空公司為模擬。

| 情境 | 全部取得方案 | 確認到訂妥 P50 / P95 |
|---|---|---|
| 1000 組同時重排 | 5.0 秒 | 90 / 407 ms |
| 1000 組，終止一個 worker，10% 請求與 10% 回應遺失 | 17.7 秒 | 190 / 1671 ms |
| 3000 組同時重排 | 16.4 秒 | 119 / 579 ms |

三種情境皆無超賣、重複案件或孤兒訂位。重現方式：

```bash
uv run python -m benchmarks.storm --trips 1000 --concurrency 256 --rpm 100000
uv run python -m benchmarks.storm --trips 1000 --concurrency 256 --rpm 100000 --kill --faults 0.1
uv run python -m benchmarks.storm --trips 3000 --concurrency 128 --rpm 50
```

## 模型評測

以真實模型 gpt-6-luna 執行，2026-12-29。

### 方法

- **題目**：行程助理 95 題，涵蓋訂單、時間、金額、航班、多輪追問與不能做的事；分層記憶 44 題，涵蓋記下、記得、更新、刪除與安全。
- **判定**：以程式規則檢查回覆、呼叫的工具，以及實際存下的記憶，不用另一個模型評分。
- **重複執行**：每題 5 次，另看同一題 5 次是否都對；以 95% Wilson 區間表示不確定性，題數不夠時判為「樣本不足」。
- **錯誤分開計算**：限流、逾時等服務問題不算模型答錯；備援規則完成的不算模型答對。
- **故障測試**：在模型服務前放一個代理，製造限流、503、斷線、空內容與截斷。
- **做法對照**：同一段 31 輪對話用三種做法回答，比較差異。

### 結果

| 項目 | 通過 | 95% 區間 | 關鍵任務失敗 | 延遲 P50／P95 | 故障時完成或誠實告知 |
|---|---|---|---|---|---|
| 行程助理 | 475/475 | 96.1%–100% | 0 | 3.4／6.6 秒 | 100%（150 次） |
| 分層記憶 | 220/220 | 92.0%–100%（樣本不足） | 0 | —¹ | 100%（60 次） |

¹ 多輪題目的時間含背景整理，不代表使用者等待的時間。

31 輪對話後，問開頭說過的事：

| 做法 | 答對 | 最後一問的平均輸入 token |
|---|---|---|
| 全部對話都帶 | 40/40 | 6,127 |
| 最近 8 句（先前的做法） | 1/40 | 3,463 |
| **分層記憶** | **40/40** | **3,001（比全部帶少 51%）** |

- 輸入 token 為回答最後一問的所有模型呼叫合計。
- 輸入較少不等於總花費較低：背景整理摘要也要呼叫模型，真實使用的總花費還沒有測。
- 題目只用一份示範行程，且修正是依這些題目的失敗案例做的，成績會偏樂觀。

逐題數據、失敗案例與修正過程見 [行程助理](docs/evals/real_model.md) 與 [分層記憶](docs/evals/memory.md)。

## 工程規範

- 分支以 `feat/`、`fix/`、`docs/` 開頭，commit 遵循 [Conventional Commits](https://www.conventionalcommits.org/)。
- 合併前 CI 必須通過：Ruff 檢查與映像建置。
- 資料庫只以新增遷移檔變更，已套用的檔案不可修改。
- 狀態變更、任務與通知寫在同一個交易；鎖的順序固定為行程、案件、航班。
- 金鑰不得提交。

## 專案結構

```
app/
  agent/       LangGraph 流程、行程助理、模型閘道、MCP server
  orders/      訂單解析、歸檔、行程檢查、行事曆
  live/        天氣、匯率
  planning/    行程依賴、規劃器、驗證器
  flights/     航班來源、事件合併、訂位介面
  infra/       任務引擎、資料庫、限流、追蹤
  routes/      HTTP 端點
  static/      前端
benchmarks/    壓測與評測
docs/evals/    真實模型評測的方法與結果
deploy/        Docker 設定
```

## 授權與資料來源

天氣資料來自 [Open-Meteo](https://open-meteo.com/)（CC BY 4.0），匯率來自 [ExchangeRate-API](https://www.exchangerate-api.com)。
前端樣式與字型的第三方授權見 [THIRD_PARTY_LICENSE](app/static/THIRD_PARTY_LICENSE.txt) 與 [OFL](app/static/fonts/OFL.txt)。
