# QuantEdge Spot 0.18

## Testnet acceptance and exchange-journal restore

The Testnet verifier now checks both the terminal receipt and the trade ledger for the same ticket. It imports verified fills, reports their count and sums commissions by asset. A terminal receipt with zero executed quantity reports `execution_observed: false`. An accepted order with zero fills verifies the order path. A positive executed quantity with `ledger_verified: true` also verifies the fill path.

```sh
python quantedge.py --mode testnet verify-testnet --public-only
python quantedge.py --mode testnet verify-testnet
# Explicit virtual order exercise
python quantedge.py --mode testnet verify-testnet --exercise
# Recheck the same order after a timeout, delayed fill history or restart
python quantedge.py --mode testnet verify-testnet --ticket TICKET_ID
```

Run the public and signed validation checks in order. The signed validation uses `QE_TESTNET_KEY` and `QE_TESTNET_SECRET` from your local environment. Each `--exercise` invocation attempts one new virtual order. Keep the printed ticket ID and use `--ticket` for subsequent checks on that order.

New Testnet and live journal restores require an operator review before enabling submissions. Review exchange activity since the backup, resolve outstanding local orders, and verify their fills. Use `resume --confirm-restored` in the restored journal's mode after completing the review. QuantEdge checks the signed account identity and the restored journal's pending orders and fills before releasing the pause. The confirmation records your review. It does not reconstruct orders missing from the backup.

### Verification and remaining milestones

All 126 tests passed from the extracted release with pinned dependencies and PostgreSQL 16.2. New coverage checks delayed trade history recovery, zero-fill orders, and the restored-account review. The public Testnet clock responded in about 6.6 seconds and exceeded the existing timing guard. Signed Testnet acceptance requires credentials and a connection within that timing limit. Real-money execution remains unverified. Authenticated multi-user controls, distributed workers and cross-venue strategies remain outside the current single-operator release.

## Journal maintenance in 0.17

## Journal backup, restore and market retention

Each journal is a separate SQLite database. Create a backup of an existing journal and verify it before opening a restored copy. These commands use the same mode as the original journal.

```sh
python quantedge.py --mode paper journal-backup ./paper-backup.sqlite
python quantedge.py --mode paper journal-verify-backup ./paper-backup.sqlite
python quantedge.py --mode paper journal-restore ./paper-backup.sqlite ./paper-recovered
QE_STATE_DIR=./paper-recovered python quantedge.py --mode paper orders
```

Backup takes a consistent snapshot through SQLite, including committed changes still in the write-ahead log. It checks database integrity and publishes a single file to a new path. Restore requires a new directory and starts with submissions paused. It preserves order and account history, clears cached market data and invalidates unused previews. The recovered copy receives a new PostgreSQL export scope so new events cannot collide with IDs from the original journal. The backup contains local trading and balance records. Its file is private on filesystems that honor POSIX permissions.

A backup represents a point in time. Before resuming a restored exchange journal, compare it with exchange history for orders and funds changed after the backup. An older backup may omit orders and daily usage created after the snapshot. Use the restored state directory only after reviewing it. The backup excludes environment variables, the PostgreSQL archive and other databases in the state directory. File publication requires a destination filesystem that supports hard links, such as ext4 or NTFS.

When PostgreSQL export is configured, inspect a batch before applying retention.

```sh
python quantedge.py --mode paper prune-market --keep-days 7 --batch 1000
python quantedge.py --mode paper prune-market --keep-days 7 --batch 1000 --apply
```

Run the existing collector or `export-postgres` before pruning. Retention removes only local raw quote and depth rows older than the requested window and verified against their committed counterparts in the configured PostgreSQL archive. Missing or different archive rows abort the operation. For depth, the cutoff retains two older snapshots per symbol and the intervening deltas needed to bridge the newer snapshot. Symbols without two eligible snapshots retain their local depth history. The default invocation previews one bounded batch. Apply can be repeated to retire the next batch. SQLite reuses freed pages and may keep the same file size. Latest quotes, dashboard snapshots, journal state and paper liquidity consumption are preserved.

All 123 tests passed with the pinned dependencies and PostgreSQL 16.2. Tests verified backups with committed and uncommitted data, mode and overwrite guards, restore of pending orders, archive mismatch protection, and export and pruning across increasing cursors. Signed Testnet and live execution remain unverified.

## Execution preflight in 0.16

## Execution preflight and database concurrency

The order engine fetches exchange balances, market rules and the executable quote before opening the SQLite write transaction. Testnet receipt verification also performs its exchange reads outside the transaction. A slow REST response leaves the collector free to persist incoming market events. When an exchange buy needs full balances, a single signed account response supplies free cash, locked balances, account reconciliation and the inputs for exposure and loss checks.

At reservation time QuantEdge rechecks the ticket, pause, account identity, current wallet policy and daily usage. Paper submissions take the latest local cash and strategy allocations after obtaining the quote. Exchange submissions reject samples that overlap another local order reservation. If wallet requirements changed while preflight ran, the existing ticket can be submitted again while it is still a valid preview. Both the account and market samples must be at most five seconds old when reservation completes. The clock for each sample starts before its corresponding request. A slow request can therefore cause a preview to remain unsubmitted.

The journal commits the `SENDING` reservation before placing the exchange order. The retry rule for a preview only applies before that boundary. After reservation, use status or reconciliation to determine the outcome. The database is still the local coordination point and can contend with other local writers.

All 118 tests passed from the extracted release with pinned dependencies and PostgreSQL 16.2. Tests verified that quotes could be written during account lookups, quote requests and Testnet receipt verification. They also exercised concurrent order invalidation, risk policy changes, a pause during preflight and stale data. These tests used simulated exchange responses. Signed Testnet and production latency remain unverified.

## Exchange account reconciliation in 0.15

## Exchange account reconciliation

Capture a signed Binance Spot balance baseline and compare later balances with what the journal predicts from verified fills. Reconciliation uses free plus locked balances and applies trade commissions in the asset in which they were charged. It reports exact differences in each asset's units without requiring current prices. [Binance Spot account and trade API](https://developers.binance.com/docs/binance-spot-api-docs/rest-api/account-endpoints)

```sh
python quantedge.py --mode testnet account-baseline
python quantedge.py --mode testnet account-audit
python quantedge.py --mode testnet account-audit-status
python quantedge.py --mode testnet account-audit-policy hold-buys
```

The baseline and audit commands use signed reads. The status command reads the local journal. The baseline is tied to the exchange account ID and includes holdings already present at capture. The runner reports `ledger_pending` for unfinished order or fill verification. If a submitted order is still outstanding, run the existing `reconcile` command, then rerun the audit. With a baseline set, the collector refreshes the comparison from its regular account snapshot and the dashboard displays the last comparison. A wallet fetch that overlaps a QuantEdge order cannot replace the audit result.

The default policy is `report-only`. Set `hold-buys` to require a fresh match before every new buy. This blocks buys when balances differ, the ledger is pending, or the account snapshot cannot be verified. The existing sell and submission rules still apply. A fresh match clears the hold. The policy is saved separately in each exchange journal.

A deposit, withdrawal, reward, trade placed outside QuantEdge or other account movement can change expected balances. Audit reports the net difference and does not classify the cause. After checking the exchange history, capture a new baseline with `account-baseline --replace --note "Reviewed account movement"`. Older baselines remain in the local journal. Rebaselining updates the reconciliation starting point and leaves portfolio accounting on its original cost basis. Matching balances show agreement at the time of a check. Offset movements between checks can leave the same totals.

All 111 tests passed from the extracted release with pinned dependencies and local PostgreSQL 16.2. Regression tests covered base, quote and third-asset fees, balance changes, pending fills, account identity, concurrent dispatch, policy persistence and rebaselining. Exchange behavior was tested using a simulated account. Signed Binance Testnet and real-money execution remain unverified.

## Paper strategy cash allocations in 0.14

## Paper strategy cash allocations

Allocate part of the simulated USDT wallet to a named strategy. The reserve applies across both markets and to any paper order tagged with that strategy, including submitted previews and automated orders. Profiles without an allocation and manual orders draw from the unallocated pool. Funding and releasing cash reassign existing USDT inside the paper wallet.

```sh
python quantedge.py strategy-fund breakout 20
python quantedge.py strategy-config BTCUSDT breakout --budget 8 --enable
python quantedge.py strategy-cash
python quantedge.py strategy-cash-history --limit 20
python quantedge.py strategy-release breakout 5
```

Use `strategy-release breakout all` to release the exact remaining USDT balance. An empty allocation remains dedicated and can be funded again. Releases affect cash only. Positions retain their existing strategy attribution, and subsequent sales credit the dedicated allocation. Orders previously attributed to the strategy retain their recorded fills and cost basis.

Paper buys check their available cash at preview and submission, including the fee reserve. Managed buys size down when the available cash falls below the configured order budget. Venue minimums and the existing risk checks still apply. An immediate-or-cancel order posts only executed notional and fees. A fill, its allocated cash posting, and any simulated depth consumption commit together. Two sessions drawing from the same pool see the latest committed balance.

The dashboard shows free USDT and bid-valued strategy equity where marks are fresh. The cash journal records funding, releases, and allocated trade cash flows. PostgreSQL exports the current allocations and the audit trail. The allocation applies to the paper wallet. Whole-wallet exposure and loss limits continue to evaluate aggregate balances.

The extracted release passed all 104 tests with pinned dependencies and local PostgreSQL 16.2. Verification covered partial fills, fees, sale proceeds, concurrent buys, migration from a journal without allocations, and rollback of both the wallet update and allocation when a runner exits mid-fill. Signed Binance execution remains unverified.

## Managed paper strategies in 0.13

## Managed paper strategies

Save a budget, fill model and enabled state for each BTCUSDT or ETHUSDT strategy. Profiles start disabled unless you pass `--enable`. Omitted settings keep their previous values. A strategy budget caps each order's notional, including exits. Strategies share the paper wallet's risk limits, with inventory tracked by strategy and asset. Cash can be dedicated using the allocation commands above.

```sh
python quantedge.py strategy-config BTCUSDT breakout --budget 8 --enable
python quantedge.py strategy-config ETHUSDT reversion --budget 8 --liquidity depth --enable
python quantedge.py strategy-list
python quantedge.py strategy-run --cycles 120 --interval 5
python quantedge.py strategy-history --limit 20
```

Start `python quantedge.py collect` in a separate terminal for profiles using depth. The runner polls from the terminal for the specified number of cycles. Each cycle requests closed candles once per enabled market and evaluates the latest one. A failed market request leaves that candle eligible for retry while it remains the latest closed candle. Intentional outcomes such as a risk rejection or insufficient order quantity are recorded once. Older missed candles are skipped. A profile can be disabled with `strategy-config SYMBOL STRATEGY --disable`. A disabled profile's open inventory can be reduced with a manual ticket using the same strategy tag.

The runner commits a decision, any order receipt, wallet changes and consumed paper depth in a single SQLite transaction. A restart or a second runner cannot duplicate a committed signal for the same mode, symbol, strategy and candle. An interrupted transaction leaves the candle eligible for another evaluation. The runner honors legacy watch checkpoints. The `watch` command still accepts one strategy. It uses the saved settings when a profile exists and its own flags for an unconfigured strategy.

The dashboard shows saved settings and recent decisions. PostgreSQL export includes `qe_strategy_profiles` and `qe_strategy_events`. Only paper mode supports automated execution. Testnet and live order submission use the existing manually confirmed workflow.

The extracted release passed all 97 tests with the pinned dependencies and local PostgreSQL 16.2. Tests killed a runner after it changed the paper wallet and verified that the wallet, ticket and signal all rolled back. Competing runners were also verified to produce one committed ticket for one candle. An isolated paper smoke test read public BTCUSDT candles and recorded a HOLD decision.

## Historical backtesting in 0.12

## Historical backtesting

The offline backtester runs the existing breakout and reversion signals on complete one-minute candles. Each strategy gets its own starting cash and can hold one long position. A signal uses the closing price of a completed candle. Its simulated fill uses the following candle's open, adjusted by adverse slippage and a USDT commission. Both strategies share the same evaluation window and assumptions.

```sh
python quantedge.py backtest BTCUSDT --fixture
python quantedge.py backtest BTCUSDT --csv candles.csv --capital 100 --budget 10 --fee-bps 10 --slippage-bps 5 --curve
```

The CSV needs `open_time_ms,open,high,low,close` columns. Use UTC millisecond opening times and positive plain decimal prices. The importer rejects gaps, duplicates, unclosed candles and inconsistent high or low values. A run accepts up to 525,600 candles. It reserves at least 21 bars for signal history. Use `--start-ms` to start evaluation later at an exact candle opening timestamp. Earlier candles can warm the strategy while cash, positions and performance counters start at the evaluation boundary. A completed warm-up candle can supply the initial signal.

For Binance data, download the BTCUSDT or ETHUSDT Spot 1m kline ZIP files and their published checksums. Pass the unchanged ZIP files in chronological order. The reader handles millisecond and microsecond timestamps and requires consecutive candles across files. [Binance Public Data](https://github.com/binance/binance-public-data)

```sh
python quantedge.py backtest BTCUSDT --binance-zip BTCUSDT-1m-2024-12-31.zip BTCUSDT-1m-2025-01-01.zip --start-ms 1735689600000
```

The JSON report includes the evaluation window, order fills, commissions, estimated slippage cost, realized and unrealized P&L, win rate and maximum drawdown measured at candle closes. Open positions are valued at the last close. The buy-and-hold benchmark invests the full starting balance on the first evaluation bar with the same entry costs. The strategy budget limits each entry's notional before fees. Add `--curve` to include each closing equity observation.

Execution assumes the simulated order fills at the modeled price. This model omits order book liquidity, partial fills, market impact, exchange filters, asset increments and the live risk controls. The command reads local input independently of account credentials and trading journals. Signed exchange execution remains unverified.

### Verification

The extracted release passed all 89 tests with the pinned dependencies and PostgreSQL 16.2. The BTCUSDT example was also run on both public ZIPs after verifying their checksums. It evaluated 1,440 January 1 candles after loading 1,440 December 31 candles as prior history.

## Risk engine in 0.11

## Daily loss and drawdown controls

The risk engine measures whole-wallet equity in USDT. It values BTC and ETH at fresh bids and includes both free and locked exchange balances. Each mode stores its own thresholds, last equity sample, daily reference and high-water mark. Paper execution also records equity immediately after settlement, including estimated fees and spread.

The following examples configure paper-mode limits. Choose values for your own test journal.

```sh
python quantedge.py --mode paper risk-config --daily-loss 2 --drawdown-pct 5
python quantedge.py --mode paper collect
python quantedge.py --mode paper risk-status
```

| Control | Trigger | How it clears |
| --- | --- | --- |
| UTC daily loss | Equity falls by the configured USDT amount from the first valid sample of the UTC day | At the next UTC day |
| Peak drawdown | Equity falls by the configured percentage from the highest sampled equity | After an explicit `risk-reset-drawdown` |

Where both limits are configured, either one can stop buys. A price recovery or restart leaves a triggered hold in place until its reset condition is met. A sell can still proceed if it passes existing checks including order limits, inventory ownership, the manual pause and exchange reconciliation. Missing or stale prices for held assets block buys until the wallet can be valued. Run the collector for regular observations. If the process is offline at midnight, the daily reference starts with the first valid sample after it returns.

`risk-status` and the dashboard show the latest valid observations and active holds. The existing `risk` command shows exposure caps. Use `risk-reset-drawdown` in the intended mode to clear the peak and drawdown hold, with the next valid sample setting the new peak. The UTC daily reference and hold keep their own schedule. `risk-clear --loss-controls` removes both loss controls and their state. Both controls are opt-in. Extending an existing configuration leaves prior holdings and orders in their journal.

Equity is sampled and includes all account movements. Withdrawals and external trades can affect triggers, and deposits can affect peak and daily references. Intraday gaps, existing exposure, fees, price changes and fills after submission can take losses past a threshold. These controls stop new buys and do not send liquidation orders. Account flows and fee-token valuation remain separate work.

Release verification ran all 83 tests from the extracted source with the pinned dependencies and local PostgreSQL 16.2. Tests cover UTC rollover, restart persistence, post-fill fees, missing prices, exchange-account identity, locked balances, a concurrent snapshot and export. Signed exchange execution remains unverified.

## Order recovery in 0.10

## Recovering an interrupted order

When the exchange accepts an order and the terminal loses its response, QuantEdge retains the original ticket and blocks further submissions in that mode. The collector now checks outstanding tickets at startup and on each portfolio refresh. A one-shot command performs the same read-only exchange check and lists outstanding tickets, last lookup details and retry times (Unix seconds UTC).

```sh
python quantedge.py --mode testnet reconcile
python quantedge.py --mode testnet portfolio
```

The first command checks exchange order status. The second verifies fill history and prints a portfolio snapshot. To keep both up to date, run `python quantedge.py --mode testnet collect` in its own terminal. Use the same journal directory and account as the original submission. The dashboard displays holds across the entire journal.

The durable SENDING transaction authorizes one outbound placement. A pause affects subsequent dispatch decisions. An already authorized request may reach the exchange after a pause. A crash immediately before network transmission can also leave a SENDING ticket. An absent lookup can keep the hold in place indefinitely. Review the exchange order history for that account and ticket before making any decision. Recovery never submits a replacement.

Receipts must match the account-bound ticket, exchange order identity, quantity, price, side and order instructions. A FILLED receipt must cover the full order. Later receipts cannot reduce confirmed execution totals. Ambiguous exchange errors retain the trading hold. Automatic lookup failures back off across restarts, respecting numeric Retry-After delays on rate-limited recovery queries. On first open, existing exchange journals are reviewed for inconsistent receipts and ambiguous legacy -2010 rejections. Affected tickets can reappear as UNKNOWN.

Exchange fills are fetched in ascending trade-ID pages and committed per order after identity, quantity and available quote-total checks. A failed page leaves that order's previous ledger intact. Routine portfolio refreshes skip previously verified terminal receipts. The portfolio command explicitly rechecks history. Wallet equity and recorded trading results have separate inputs. An unresolved order suppresses the tracked P&L in a new exchange snapshot. The account may still have external trades and transfers outside the journal.

### Reproduce the recovery test

Run from the extracted QuantEdge directory.

```sh
python -m pip install -r requirements.txt
python -m unittest test_execution_recovery -v
python -m unittest discover -v
```

The crash test uses a loopback exchange simulator and temporary journals. It kills the submitting CLI after the server accepts a request, starts a second CLI to recover the ticket, and verifies a single order, fill and commission through repeated recovery. Other cases cover incorrect receipts, stale responses, a 1,024-fill order, rollback, legacy journals and throttled lookups.

Release verification used Python 3.12, websockets 15.0.1, psycopg 3.3.9 and a local PostgreSQL 16.2 server. All 76 tests passed with PostgreSQL enabled. The Compose configuration targets PostgreSQL 17, which still requires separate validation. Public Testnet time checks exceeded the latency guard in this environment. Signed Testnet acceptance and production execution remain unverified.

## Earlier releases

## Strategy attribution and exposure limits
Each new ticket records a strategy tag. Direct previews default to manual; paper watch runs automatically use their strategy name (breakout or reversion). Untagged legacy orders are reported under manual. Recorded fills produce per-strategy quantities, average acquisition cost, fees and tracked P&L using the existing accounting engine. Strategy accounting excludes external trades, transfers and unknown opening cost basis.

```powershell
python quantedge.py strategies
python quantedge.py risk
python quantedge.py risk-config --total-cap 50 --asset-cap 30 --strategy-cap 20
python quantedge.py preview BTCUSDT BUY 0.0001 90000 --strategy breakout
```

The preview example demonstrates command syntax; use a current price and a quantity satisfying the venue filters. Named strategy tags must begin with a lowercase letter and contain at most 32 lowercase letters, digits, underscores or hyphens. Preview records the tag. Submission evaluates the configured limits against the latest state. A preview can therefore succeed before a later submission is rejected.

Exposure caps are opt-in and persist per mode. Existing order and daily submitted-notional limits remain active. Total cap bounds projected non-USDT wallet exposure. Asset cap bounds projected exposure for the traded base asset. Strategy cap bounds projected market value of inventory attributed to that strategy's recorded fills. These use fresh ask marks with the proposed buy valued at the greater of its limit price and current ask. Testnet/live wallet exposure includes free plus locked balances and checks account identity. Fresh valuation is required for every held asset relevant to a configured limit. Unsupported assets block evaluation when needed for that limit. Evaluation taking more than two seconds is rejected.

Buys are checked inside the same SQLite submission transaction that reserves/submits the order, so concurrent processes share the configured allowance. The persistent unresolved-order hold prevents new orders after an uncertain exchange result. Sells may reduce exposure when caps are already exceeded. A named strategy can sell only its recorded inventory, and manual sales cannot consume inventory attributed to another named strategy. Missing exchange fill records must be reconciled before strategy limits or inventory ownership can be relied on. Run portfolio to refresh exchange fills. The paper watch runner now reads its strategy's inventory rather than the whole wallet.

```powershell
python quantedge.py --mode paper watch BTCUSDT breakout --budget 8 --cycles 30 --liquidity depth
python quantedge.py --mode paper strategies
python quantedge.py --mode paper risk-clear
```

risk-clear explicitly removes these optional exposure caps for the selected mode. Changing or clearing them affects subsequent submission checks. Strategy tags and cap configuration are included in PostgreSQL export. The dashboard shows strategy tags, recorded positions, realized P&L and current cap settings.

Version 0.9 verification completed 64 tests successfully with one PostgreSQL integration check skipped. New checks cover strategy inventory isolation, legacy attribution, persisted cap changes, competing submissions, valuation gaps, invalid configuration and exposure-reducing sales. PostgreSQL, exchange execution and visual layout remain unverified. The tests use the runtime's preinstalled websockets 16.0; pinned dependencies remain unverified.

Daily loss limits, drawdown circuit breakers, strategy-specific cash accounts, authenticated controls and automatic reconciliation of external account activity remain future work. Strategy caps cover recorded inventory and do not allocate separate cash balances or impose a maximum loss.

## Portable test and dashboard startup fixes
The test fixtures now use the system temporary directory. Version 0.8 depended on a sibling work directory that was absent from the distributed ZIP. This release fixes that packaging defect and includes actual local HTTP and WebSocket transport checks.

The dashboard accepts --port to avoid collisions with other applications. Its default remains 8765. Use `python quantedge.py dashboard --port 0` to select an available local port, then open the URL printed in the terminal. Host-header validation follows the actual bound port, and the server continues to bind only to 127.0.0.1.

The local WebSocket integration check sends synthetic Binance-shaped frames through a real socket and the actual asyncio receive loop, checks snapshot/diff handoff, and verifies persisted synchronized books. Its REST snapshot is supplied by a fixture. The HTTP check starts the normal dashboard CLI twice, validates page content and security headers, and checks rejection of an unexpected Host header.

Verification on Linux with Python 3.12 and the runtime's preinstalled websockets 16.0 completed 56 checks successfully, with the PostgreSQL integration check skipped. The extracted release passed the same suite from a clean directory. Installing the pinned requirements timed out at files.pythonhosted.org, so the pinned websockets 15.0.1 and psycopg 3.3.9 environment remains unverified. PostgreSQL is unavailable here. The cloud browser could not connect to the local dashboard, so visual verification remains outstanding. The public Binance Testnet verification command returned HTTP 451. Exchange depth streaming and signed exchange execution remain unverified.

## Liquidity estimates and depth-based paper orders
With the collector running in another terminal, estimate how a quantity would fill within your chosen limit using the recorded top 20 levels. Enter quantities and prices as positive plain decimals including the leading zero. The limit is USDT per base asset.

```powershell
$quantity = Read-Host 'Base asset quantity'
$price = Read-Host 'Maximum BUY price in USDT'
python quantedge.py estimate BTCUSDT BUY $quantity $price
python quantedge.py preview BTCUSDT BUY $quantity $price --liquidity depth
$ticket = Read-Host 'Reviewed paper ticket ID'
python quantedge.py submit $ticket
python quantedge.py status $ticket
```

The estimate command reads local depth and performs no exchange request. It reports fillable and unfilled quantity, weighted-average execution price, hypothetical commissions and slippage in basis points relative to the best recorded price on that side. This estimate does not validate venue filters, available wallet funds or local order caps. The normal preview and submit paths perform those checks.

Choose --liquidity depth when previewing a paper order to persist that simulation model with the ticket. Submission rechecks depth freshness and simulates an immediate-or-cancel order across eligible price levels. It uses the current book at submission, which can differ from the preview. Depth older than two seconds or a disconnected feed prevents the simulation. Cash, inventory, the order receipt and consumed simulated liquidity are committed atomically. Two paper orders using the same published symbol/update ID share its remaining simulated liquidity, including after restart. A new published update ID supplies new observed market liquidity. This model does not simulate how your orders would change future real market events or compete with other traders.

The default top-of-book model and legacy tickets remain supported. To evaluate an existing paper strategy with depth fills use:

```powershell
python quantedge.py watch BTCUSDT breakout --cycles 30 --budget 8 --liquidity depth
```

Per-level paper fills are imported into the portfolio ledger with stable synthetic IDs. Existing aggregate legacy fills remain aggregate records. Commission remains the existing paper assumption of 0.10% in USDT. The dashboard shows average execution price, simulated slippage and fill source for new paper receipts. PostgreSQL exports also retain the chosen ticket simulation model.

Depth estimates are hypothetical and limited to published top-20 coverage. A residual quantity can remain even when the real exchange has liquidity at deeper levels. The depth simulation option is available only for paper execution. Testnet and live orders continue through the existing exchange submission path. Real transport, PostgreSQL integration, signed Testnet checks and visual browser verification remain outstanding in this environment.

## Synchronized depth collection
The collector subscribes to BTCUSDT and ETHUSDT diff-depth streams at 100ms alongside best bid/ask streams. After receiving the first depth update for a symbol, it buffers events while a dedicated thread fetches a 5000-level REST snapshot. Buffered events already covered by the snapshot are discarded. Remaining updates must bridge the next required update ID, and any sequence gap rebuilds the connection and its books. Duplicate/overlapping ranges are handled, quantities replace existing quantities, and a zero quantity removes a level.

Only prices within the initial snapshot's bid/ask coverage are retained. Exhausting a known side, a crossed book, invalid numeric data or a level bound triggers resynchronization. Snapshot buffers are capped at 2000 events and 8 MiB per symbol. Each side is limited to 20000 tracked levels. Snapshot HTTP requests run in a separate two-thread pool. Persistent reconnect failures back off to 30 seconds plus jitter, including connections that fail shortly after opening. A connection must remain stable for 30 seconds before the retry delay resets.

Raw depth deltas and REST snapshots are retained in local depth_events and exported transactionally to PostgreSQL qe_depth_events with a separate committed qe_depth_cursors checkpoint. A sampled top-20 view is published at most every 500ms and used by the dashboard, which displays ten levels per side. Books are hidden when stale, disconnected or awaiting a bridging update. A restart obtains new snapshots. Disk retention remains an operator responsibility.

```powershell
python quantedge.py collect
python quantedge.py depth
python quantedge.py dashboard
```

Run the collector in its own terminal. Use --mode testnet consistently for Testnet. Existing databases gain the additional tables automatically, and subsequent PostgreSQL exports create the new depth tables. Order submissions continue to obtain fresh REST quote and order-risk checks. Paper tickets can additionally choose the depth simulation described above. Automatic liquidity-based position sizing remains future work.

The 0.7 suite has 45 passing checks and one optional PostgreSQL integration check skipped in the development environment. Mocked snapshot handoff, overlapping sequence ranges, deletion, gap recovery, malformed/crossed books and collector routing are covered. Package installation still fails in this environment, Docker's database engine is unavailable, and Binance's public check fails DNS resolution. Live depth synchronization, PostgreSQL export and signed Testnet execution remain unverified. Browser layout verification is also outstanding.

## Collector and recovery improvements
Portfolio reconciliation, exchange balance fetches and PostgreSQL export run on a dedicated background thread with its own SQLite connection. Refresh requests coalesce to at most one pending refresh. A slow persistence operation therefore does not run inside the WebSocket receive loop. Exchange balance requests also complete before the portfolio transaction acquires the local write lock. Local quote persistence is still synchronous and remains subject to SQLite or disk contention.

The dashboard now shows tracked position quantities and cost, the latest exchange account snapshot balances, and the last reported health of the stream, background worker, portfolio calculation and PostgreSQL export. Run `python quantedge.py health` to inspect these states and current per-symbol quote ages in the terminal. Component states are historical reports with timestamps; check their age when diagnosing a stopped process. The collector clears the stream state on a clean shutdown and invalidates quote valuations immediately when a disconnect is detected. The configured --stale-seconds value is also used by portfolio snapshots and the dashboard.

On shutdown the worker is asked to stop and is given ten seconds to finish the current operation. If an exchange or database request takes longer, the process can exit while that daemon thread is pending. Incomplete PostgreSQL transactions roll back and are retried from the committed cursor after restart. Local events remain buffered.

## Market data and portfolio foundation
Install Python 3.11+ dependencies in a virtual environment. Network access to PyPI is required.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python quantedge.py collect
```

In a second terminal, activate the same environment and run `python quantedge.py dashboard`. The collector streams BTCUSDT and ETHUSDT best bid/ask quotes, records events durably, imports journal fills, and produces portfolio snapshots approximately every ten seconds. The dashboard updates every five seconds. Run `python quantedge.py portfolio` for a fresh accounting snapshot using the latest collected quotes. It needs fresh quotes to value BTC and ETH. Use --mode testnet consistently in both terminals for Testnet data and credentials. Live market collection uses production public data.

Connections use exponential reconnect delay capped at 30 seconds plus jitter. Missing symbol updates for ten seconds cause reconnection. Server shutdown events and scheduled 23-hour rotations also reconnect. Server pings are handled by the WebSocket client library. Each new connection clears cached quotes until new events arrive. Out-of-order or duplicate update IDs are ignored within a connection. Last prices remain visible with a stale label, and dashboard valuations are hidden when quotes or the snapshot are stale.

Paper fills, including existing 0.4.1 fills, are imported from the durable order history. Testnet/live fills are retrieved by exchange order ID from signed myTrades history, checked against executed quantity, and deduplicated by symbol and exchange trade ID. The collector binds to the journal's account UID. The collector now reconciles UNKNOWN/SENDING tickets automatically. The reconcile command runs the same check on demand. A mismatch stops that portfolio update and logs portfolio_error. Existing order submission paths still obtain a fresh REST quote independently.

Accounting uses Decimal arithmetic and weighted-average acquisition cost. Quote-asset commissions adjust cost/proceeds. Base-asset commissions adjust inventory. Third-asset commissions leave P&L unavailable until historical fee conversion is implemented. Wallet equity uses fresh midpoint marks and includes free plus locked exchange balances. Unsupported nonzero assets make equity unavailable. Live tracked P&L covers QuantEdge-recorded fills. Opening inventory, external trades and transfers are outside this cost basis, and sales exceeding known inventory make P&L unavailable. This release provides per-asset position quantities and cost, realized/unrealized tracked P&L, fee totals, balances and snapshots. It does not establish strategy profitability.

## PostgreSQL storage and restart recovery
The existing SQLite execution journal also acts as the durable collection buffer. PostgreSQL receives market events, orders, fills, balances and portfolio snapshots in a single transaction. An export cursor advances only when that PostgreSQL transaction commits. The collector retries export during subsequent updates while local records remain available. Each local journal has a stable export identity. Keep its database and WAL files together during normal operation and use SQLite backup tooling for backups.

Start Docker Desktop, choose a database password in your terminal, then start PostgreSQL. The Compose service binds only to 127.0.0.1 and keeps data in a named volume.

```powershell
$env:QE_POSTGRES_PASSWORD = Read-Host 'Local PostgreSQL password'
docker compose up -d
$env:QE_POSTGRES_DSN = Read-Host 'PostgreSQL connection string'
python quantedge.py export-postgres
python quantedge.py collect
```

The connection-string format is `postgresql://quantedge:PASSWORD@127.0.0.1:5432/quantedge`. Percent-encode special characters in URL passwords or use psycopg's supported keyword connection-string format. Keep this credential in your own environment. Use the same QE_POSTGRES_DSN in any collector terminal that should export. schema.sql creates the qe_market_events, qe_orders, qe_fills, qe_balances, qe_snapshots and qe_cursors tables. Export is idempotent for the same journal identity. Local data is retained after export. Plan disk retention before sustained collection, because this release does not prune events.

```powershell
python -m unittest -v
$env:QE_TEST_POSTGRES_DSN = $env:QE_POSTGRES_DSN
python -m unittest test_foundation.PostgresIntegration -v
python quantedge.py --mode testnet verify-testnet --public-only
python quantedge.py --mode testnet verify-testnet
```

The PostgreSQL integration check exports twice, reopens the journal and verifies row counts and cursor stability. The normal test suite exercises simulated disconnect/reconnect, stale streams, duplicate events across restarts, partial-fill replay, accounting and commission cases. Mocked coroutine tests avoid Windows event-loop socket creation, which is blocked in this environment. Actual network scheduling and WebSocket transport therefore remain unverified here. Real PostgreSQL integration requires the running service and driver. Signed Testnet verification requires local credentials. Development in this environment was blocked by DNS access to PyPI/Binance and a stopped Docker engine, so these external checks remain outstanding. The dashboard has also not been visually verified in a browser.

The collector is intended for two symbols on one machine. Its background worker isolates network reconciliation and PostgreSQL export from stream reads. Measured latency targets, a distributed event bus and multi-worker scaling remain future work.
A single-operator Python trading terminal with a local dashboard, two paper strategies and an explicit real-money order path. Windows, macOS or Linux, Python 3.11+. Core terminal commands use the standard library; the foundation collector and PostgreSQL export require requirements.txt. Extract the whole ZIP and open a terminal in the folder containing quantedge.py.

## First run
```powershell
python -m unittest -v
python quantedge.py replay
python quantedge.py balance
python quantedge.py dashboard
```
Open http://127.0.0.1:8765 in your browser. Ctrl+C closes the monitor. Use another terminal in the same folder for commands. The monitor reads the last 100 tickets for the selected mode every five seconds. Exchange balances and order statuses are refreshed explicitly with balance and status. Paper starts with 100 virtual USDT, 0 BTC and 0 ETH. Replay uses synthetic minute bars and its own virtual balance. It works offline and does not write orders.

## Modes and data
| Mode | Market data | Execution |
| --- | --- | --- |
| paper (default) | Binance public Spot REST; no keys | Local wallet, IOC simulations, configurable order and daily caps |
| testnet | Binance Spot Testnet | Signed Spot IOC orders using test assets |
| live | Binance production Spot | Signed Spot IOC orders using available account funds |

Each mode has a separate SQLite journal under ~/.quantedge. Keep the same state directory for all terminals. QE_STATE_DIR can override it. Use a private, persistent local disk. Restoring an older copy, deleting the journal, running multiple independent installations or trading outside the tool can bypass local caps. Bind one account to each mode journal. A change of keys for the same UID works. The first exchange submission binds the UID. In live mode the dashboard is a monitor, with orders entered through the terminal.

## Paper strategies
```powershell
python quantedge.py quote BTCUSDT
python quantedge.py signal BTCUSDT breakout
python quantedge.py watch BTCUSDT breakout --cycles 30 --budget 8
python quantedge.py orders
```
watch evaluates on the latest completed one-minute candle and sleeps 60 seconds between cycles. Current versions use the durable evaluation journal described above. Each strategy tracks its own recorded inventory while sharing wallet cash and configured exposure limits. An entry targets the budget; sells are capped at the same approximate notional and the strategy's available units. An order below the venue minimum is skipped with the rejection reason.

Breakout compares the close with the previous 20 closes' range. Reversion buys below 99% of the preceding 20-close mean and signals sell at or above that mean. Offline replay fills the previous bar's signal at the next open and charges 0.10% per side. Paper IOC uses available top-of-book size and a 0.10% quote-currency fee. Actual liquidity and account fees can differ. Neither replay nor these example signals establish profitability.

## Verify Binance Spot Testnet
Run the following from the extracted project directory. The first command needs only internet access. The second and third use the Testnet credentials described below. Each command returns a nonzero exit code on failure.

```powershell
python quantedge.py --mode testnet verify-testnet --public-only
python quantedge.py --mode testnet verify-testnet
python quantedge.py --mode testnet verify-testnet --exercise
```

The public check measures server-clock offset and round-trip time and checks the current quote against order filters. The default signed check verifies account access, previews a ticket, and calls the Testnet order-validation endpoint. The optional exercise submits one immediate-or-cancel BUY using virtual funds and independently looks up its execution receipt. Each new exercise invocation is a new virtual order. The default pair is BTCUSDT with an 8 test-USDT budget. You can override these with --symbol and --budget. A venue minimum or local cap can prevent the example from running.

If submission succeeds but lookup fails, use the ticket printed at the preview stage. Run `python quantedge.py --mode testnet verify-testnet --ticket TICKET_ID` to retry just the lookup. This also works after a restart. A terminal EXPIRED result verifies exchange acceptance and reconciliation; check executed_qty to see whether any virtual assets changed hands. The original execution receipt, including any reported fill commissions, is retained when verifying an already-final order.

## Connect an exchange account
Use a Binance **HMAC** key for the chosen environment with account-read and Spot trade access. Use an IP allowlist when available. Leave withdrawals, transfers and margin permissions disabled. For production, check that your account can use Binance Spot in your location, then fund it directly at the exchange. QuantEdge uses available USDT for buys and the available base asset for sells. It does not accept deposits, convert INR or request bank details.

In PowerShell, this helper reads a credential without showing it or putting the literal in command history. It remains available to child processes for the terminal session. Enter secrets only on your own machine.
```powershell
function Set-SessionCredential([string]$Name) {
    $value = Read-Host $Name -AsSecureString
    $credential = [System.Net.NetworkCredential]::new('', $value)
    [Environment]::SetEnvironmentVariable($Name, $credential.Password, 'Process')
}
Set-SessionCredential QE_TESTNET_KEY
Set-SessionCredential QE_TESTNET_SECRET
python quantedge.py --mode testnet balance
python quantedge.py --mode testnet quote BTCUSDT
```
Keep your computer clock synchronized for signed requests. Production uses separate QE_LIVE_KEY and QE_LIVE_SECRET environment variables. On Linux/macOS use your secret manager or a hidden shell prompt to set equivalent session variables.

## Preview, submit and verify
Prices are in USDT per coin. Quantity is BTC or ETH, depending on the selected pair. Preview checks tick size, quantity increment, notional, spread, available balance and distance to the current executable quote. If a filter fails, use the reported increment or exchange rules to adjust the ticket. The price entered for a buy is the highest price you accept; for a sell it is the lowest. The order attempts to fill immediately. The unfilled portion expires. Commission may be charged separately.

Testnet walkthrough in PowerShell:
```powershell
$qty = Read-Host 'BTC quantity'
$price = Read-Host 'Maximum USDT per BTC'
python quantedge.py --mode testnet preview BTCUSDT BUY $qty $price
$id = Read-Host 'Ticket ID from preview'
python quantedge.py --mode testnet submit $id
python quantedge.py --mode testnet status $id
python quantedge.py --mode testnet balance
```
Review the price, quantity, total and mode in the preview. Submit within 60 seconds. FILLED means the entire amount executed. EXPIRED can include a partial fill. Inspect executedQty and cummulativeQuoteQty in the result. A final status command reads the terminal receipt previously stored. Check the exchange's order and trade history for independent verification and exact commissions.

## Real-money orders
Complete a Testnet preview, submission and status lookup from your own machine first. For real orders, use an eligible, funded Spot account. Use only money you can afford to lose. Choose your own asset, size and price.

```powershell
Set-SessionCredential QE_LIVE_KEY
Set-SessionCredential QE_LIVE_SECRET
python quantedge.py --mode live balance
python quantedge.py --mode live quote BTCUSDT
$qty = Read-Host 'BTC quantity'
$price = Read-Host 'Maximum USDT per BTC'
python quantedge.py --mode live preview BTCUSDT BUY $qty $price
$id = Read-Host 'Reviewed LIVE ticket ID'
$env:QE_ENABLE_LIVE = 'YES'
python quantedge.py --mode live submit $id --confirm-live $id
Remove-Item Env:QE_ENABLE_LIVE
python quantedge.py --mode live status $id
```
For a sale use SELL in the preview and enter a minimum price. BTCUSDT and ETHUSDT are the supported symbols. Testnet IDs do not work in live mode. Preview and balance are read-only at the exchange. The submit command sends the real order. Clean up credentials by closing the terminal. Strategy signals are informational in live mode.

## Controls and recovery
- QE_ORDER_CAP defaults to 10 USDT per submitted ticket. QE_DAILY_CAP defaults to 30 USDT of submitted limit notional across buys and sells from midnight UTC. These are local gross order-size limits before fees. They do not cap investment losses or bound sell proceeds from a favorable fill. Rejections after dispatch and expired orders continue to consume this conservative allowance. Previewed orders do not.
- Wider than 0.5% bid/ask spread, limit over 1% away from the executable quote, market requests taking over five seconds, or expired preview all block submission. Binance remains authoritative for dynamic filters, order availability and commission.
- Run python quantedge.py --mode live pause to block subsequent submissions or resume to allow them. An order already dispatched can execute. Check its status.
- UNKNOWN / SENDING can mean Binance accepted the order even when the response was lost. Keep the journal. Run status with the same mode and ID, which issues a signed lookup for pending orders. A timeout, temporary lookup failure or missing order leaves the hold in place. Confirm order history and fills at Binance before any further action. If a crash occurred between journal commit and network send, an operator may need to investigate an unresolved hold. There is no automatic resubmit or force-clear command.
- Back up the journal using SQLite's backup API or a clean shutdown of all QuantEdge processes. Do not operate two separate journals on the same account. The desk is intended for a single trusted OS user.
- A declined key or clock error needs corrected permissions/credentials or synchronized time. HTTP 429/418 requires stopping and respecting the venue's rate limit. If DNS or exchange access fails, replay and tests remain available offline.

## Implementation and verification scope
exchange.py signs fixed-host HTTPS requests. engine.py runs risk checks, atomic paper fills and durable live intent reservation. signals.py implements candle evaluation and replay. dashboard.py serves a loopback-only read-only view. quantedge.py exposes those paths through the CLI.

This is a standalone implementation of the execution and collection slice of the QuantEdge blueprint. It uses a local SQLite execution journal, WebSocket book tickers, synchronized depth within snapshot coverage and transactional PostgreSQL export. The original v0.1 source could not be retrieved for integration testing. Redis worker distribution, triangular and cross-exchange strategies, and authenticated multi-user UI remain future work. A signed remote acceptance check is still outstanding.

Official API references:
- https://developers.binance.com/docs/binance-spot-api-docs/rest-api/trading-endpoints
- https://developers.binance.com/docs/binance-spot-api-docs/rest-api/request-security
- https://developers.binance.com/docs/binance-spot-api-docs/filters
- https://developers.binance.com/docs/binance-spot-api-docs/testnet/rest-api
