# Agent Black Box

[![tests](https://github.com/PujaSridhar/agent-blackbox/actions/workflows/ci.yml/badge.svg)](https://github.com/PujaSridhar/agent-blackbox/actions/workflows/ci.yml)
[![python](https://img.shields.io/badge/python-3.10%E2%80%933.13-blue)](https://github.com/PujaSridhar/agent-blackbox)
[![license](https://img.shields.io/badge/license-MIT-green)](https://github.com/PujaSridhar/agent-blackbox/blob/main/LICENSE)

**Drop in one agent trace file. Get structured analytics out. No SDK, no vendor, no model calls.**

Checked against 5,763 agent runs whose waste a published study had labelled:
82% of the turns it flags were waste by the study's own judge (89.5% for retry
loops), from tool calls alone, in under six seconds.
[How that was measured.](https://github.com/PujaSridhar/agent-blackbox#scored-against-waste-someone-else-labelled)

Everyone is shipping agents. Almost nobody can say what their agent actually
did, what it cost, or where it went wrong — not after the fact, not cheaply,
and not in a form anyone else can check.

The usual answer is an observability vendor: a new SDK in your hot path, a
contract, and a dashboard you have to trust. But your agent already writes a
trace file. That file is enough.

```bash
blackbox                 # the latest run in this directory
```

```
AGENT BLACK BOX   1919 events from session.jsonl
  adapter claude_code · 384 tool calls · 14 failed · 6.7h active over 31.2h
  46min waiting on you · 2 calls you declined

COST  $319.28      rates as of 2026-11-10
  model                    msgs     output   cache read   1h writes        usd
  claude-fable-5            203    651,144   27,159,636   1,428,422       88.96
  claude-opus-4-8           568    748,144  196,595,856  11,385,828      230.33
  44.4% of spend was 1-hour cache writes  <- rebuilding a long cached prefix
                                             is where this run's money went
  at least $24.88 (7.8%) went to work that did not advance the task
    thrash $23.75, retry loop $1.13, error cluster $0.35

FINDINGS  50 total (7 high, 18 medium, 25 low)
  [HIGH] thrash  backend/physics.py written 9x in 70 tool calls   $5.06
         backend/physics.py was written 9 times inside a span of 70 tool
         calls. Edits that tightly packed usually mean each change was
         fixing the last one.
         · step 1204 line 1533  Edit: /repo/backend/physics.py
         · step 1211 line 1540  Edit: /repo/backend/physics.py
  ...

  payload digest 4b2f61f38c729c  ·  detectors ran with no model calls
```

Then prove it:

```bash
blackbox --verify
```

```
verify OK   50 findings replayed byte-identical from the event store,
            with no model calls
```

---

## The part that makes the numbers mean something

A trace file is a flat list of rows. Counting tool calls in file order is easy
and mostly useless, because a flat list cannot answer two questions:

**Which result belongs to which call?** When an assistant message issues
several tool calls at once, file order cannot say which result answers which
call. Every per-call duration computed from it is wrong, and "the agent
stalled here" becomes a coin flip. This tool re-parents each result onto its
own `tool_use` block, so the edge is causal rather than chronological.

**Whose cost is this?** A subagent's tokens are billed to the run but are not
the main thread's work. Smear them together and the expensive step looks cheap
while the main thread looks bloated. Sidechain events are resolved into their
own branches and costed separately.

Everything downstream — cost, detectors, reports — reads that graph, never the
raw file. Build the graph wrong and every number is confidently wrong.

### The cost detail nobody surfaces

Token totals hide where money goes. This splits the cache tiers, because they
are billed at different multiples of the input rate:

| tier | rate | why it matters |
|---|---|---|
| cache read | 0.1× input (lower where published) | nearly free; a high read share is healthy |
| cache write, 5 min | 1.25× input | costs *more* than fresh input |
| cache write, 1 hour | 2.0× input | the most expensive tokens in the run |

A run can look cheap per token and still be expensive. In the session above,
**44.4% of $319.28 went to 1-hour cache writes** — a long cached prefix being
rebuilt over and over. That is invisible in any flat token count.

### Findings cost money, and the report says how much

Every finding carries the cost of the model turns behind it, and the run
carries a total. On that session, **$24.88 — 7.8% of the bill — went to work
that did not advance the task**, nearly all of it rewriting the same files.

That figure is a floor, deliberately. It counts the turns that issued the
implicated calls; it does not try to price the downstream cost of carrying
their results in context, which cannot be attributed exactly. A number you can
defend beats a larger one you cannot.

---

## Findings

Six detectors, all pure functions of the graph. No model decides anything.

| detector | fires on | deliberately does not fire on |
|---|---|---|
| `retry_loop` | the same acting call repeated with identical input inside a sliding window | observation and progress tools — eight identical screenshots is polling, and advancing a task list ten times is bookkeeping |
| `stall` | wall-clock gap between a call and its result | interrupted calls; tools that exist to wait for a human; pauses long enough to be a person away, reported separately as idle gaps |
| `error_cluster` | failed calls grouped by normalised error shape, keyed by the program that ran | bare `Exit code 1` headers; calls a human declined |
| `contradiction` | the same *region* of a file re-read with different bytes and no write between; a file edited in place the agent has never seen | paging through a file with `offset`/`limit`; editing a file the agent created itself; editing a file it read through the shell |
| `thrash` | several writes to one file inside a sliding window | the same number of writes spread across a long session |
| `context_bloat` | a large tool result, priced by the turns that carried it afterwards | runs with no model price available — no rate, no claim |

**Every exclusion in the right-hand column is a false positive found by running
against real traces, not a hypothetical.** On the first real corpus the naive
versions produced 249 findings; the current ones produce 198, and the 51 that
disappeared were all wrong:

* 17 of 17 "blind edits" were files the agent had created itself with `Write`.
  Having authored a file is knowing its contents.
* The one "stale read" — the finding this README used to lead with — was an
  agent paging through `game.py` at `offset=95` then `offset=164`. Two regions
  of an unchanged file, reported as tampering.
* Seven unrelated shell failures collapsed into one `Exit code <n>` cluster,
  because the first line of a failed `Bash` result is a header, not an error.
* Four "stalls" were `AskUserQuestion` waiting for a human to type.
* Two "tool failures" were a human declining a call.
* Files were reported as thrashed for three edits across six hours.

Adding the second adapter found one more of exactly the same kind:

* 84 of 84 "blind edits" on the Codex corpus had a `sed -n '1,200p' <file>`
  before them. That agent inspects files through the shell rather than a file
  tool, and a shell read is a read. Counting it dropped contradictions across
  both corpora from 92 to 14.

Each of those has a regression test with the real-world case written into it.

---

## Why replay is the point

An analysis of an agent run that cannot itself be re-verified is just another
opinion. This one reproduces exactly:

* the parsed run is written to a **DuckDB** event store;
* the detectors re-derive every finding from that store — no trace file, no
  network, no model;
* thresholds are read back out of the store, so a moved default cannot let a
  replay quietly disagree with the original;
* the payload contains no wall-clock reads, so two runs serialise to identical
  bytes.

`tests/test_determinism.py` enforces all of it, including a test that
monkeypatches `socket` to prove the analysis path cannot open a connection.
Across 37 real transcripts from two different agents, all 37 replay
byte-identical.

Because the store is just DuckDB, it is also the query interface:

```sql
-- where did the time go?
select tool_name, count(*) calls, sum(length(tool_output)) output_bytes
from events where kind = 'tool_call' group by 1 order by 2 desc;

-- what did each branch cost?
select branch, sum(output_tokens) out, sum(cache_write_1h_tokens) writes_1h
from events group by 1;
```

---

## Install and use

Nothing to clone, nothing to configure:

```bash
uvx --from agent-blackbox-cli blackbox scan
```

```bash
pipx run --spec agent-blackbox-cli blackbox scan
```

It reads the transcripts already on your machine, offline, and prints what
your agents have been doing. Or install it properly:

```bash
pip install agent-blackbox-cli          # installs the `blackbox` command
pip install 'agent-blackbox-cli[store]'  # adds duckdb, for --db/--verify/--replay
pip install git+https://github.com/PujaSridhar/agent-blackbox   # or the latest from main
```

Nobody remembers a session UUID, so you never have to type one:

```bash
blackbox                         # latest run for the current directory
blackbox ls                      # recent sessions, newest first
blackbox scan                    # every local run, aggregated
blackbox ~/.claude/projects/app/ # every run for one project
blackbox run.jsonl               # one specific trace
```

Discovery covers both agents: Claude Code encodes the project into the
directory name, Codex records it inside the file, and `ls` and `scan` read
whichever applies. Symlinked paths are resolved both ways, because on macOS
`/tmp` and `/private/tmp` encode differently.

`scan` is the one to try first — it reads every transcript on the machine,
offline, and tells you what your agent gets wrong *habitually*:

```
AGENT BLACK BOX   every run on this machine
  37 run(s) · 3,811 tool calls · 300 findings · 34.7h active

SPEND  $1,029.85 across 37 run(s)
  at least $88.64 (8.6%) on work that did not advance the task
  cache hit rate 95.2% of billed input · 37,212,551 tokens of 1-hour cache writes
  tool failure rate 5.0% (190 failed)

MOST REWRITTEN FILES
   39x  /Users/me/reports/summary/main.tex
   16x  /Users/me/dataplane/loaders/get_datasets.py
```

### Did that change help?

Tuning a system prompt, swapping a model, adding an MCP server — the honest
answer has been a feeling. `diff` makes it a measurement, and because
everything upstream is deterministic, a difference is a difference in the
agent rather than in the measurement:

```bash
blackbox diff before.jsonl after/
```

```
AGENT BLACK BOX   diff
                            before       after      change
  cost                       $4.81      $12.40      +$7.58  worse
  wasted                     $1.93       $4.34      +$2.41  worse
  wasted share               40.1%       35.0%      -5.1pp  better
  cache hit rate             95.8%       91.4%      -4.5pp  worse
  tool failure rate           2.0%        2.5%      +0.5pp  worse

FINDINGS BY TYPE
  retry_loop                     4          12          +8  worse
  thrash                        13           9          -4  better
```

Either side can be one trace or a directory of them. When the run counts
differ — one run before a change, three after — totals are also reported per
run and the verdict follows those, because three runs costing more than one
is not a regression.

Outputs:

```bash
blackbox run.jsonl --html out.html    # self-contained page, no JS, no network
blackbox run.jsonl --json out.json    # canonical payload
blackbox run.jsonl --db run.duckdb    # queryable event store
blackbox run.jsonl --verify           # store, replay, compare digests
blackbox --replay run.duckdb          # re-derive from a stored run
```

Thresholds are flags, not magic numbers: `--stall-seconds`, `--idle-seconds`,
`--retry-min-repeats`, `--retry-window`, `--thrash-min-edits`,
`--thrash-window`, `--error-cluster-min`, `--bloat-min-tokens`,
`--bloat-min-usd`. Whatever you pass is recorded in the store and reused on
replay.

The HTML report is one file with no scripts and no network requests — it
renders from a USB stick in five years. A rendered example, built from the
synthetic fixture so every path in it is `/repo/...`, is checked in at
[`docs/example-report.html`](https://github.com/PujaSridhar/agent-blackbox/blob/main/docs/example-report.html) (and
[the Codex one](https://github.com/PujaSridhar/agent-blackbox/blob/main/docs/example-report-codex.html)). Reports from real sessions
stay out of git, because they embed the file paths of whatever produced them.

### As a library

The CLI is the usual way in, but the interesting questions are the ones
nobody anticipated:

```python
from blackbox import analyze

run = analyze("session.jsonl")
run.cost.total_usd                        # 319.28
run.wasted()["share_of_run"]              # 0.078
[f.title for f in run.findings if f.severity == "high"]
run.payload()                             # the whole canonical result
```

Ships with `py.typed`, so your type checker sees the annotations.

---

## Stop it while it happens

Everything above reads a run after it ends. That finds the waste; it does not
save any of it. `blackbox guard` runs the same two detectors that find most of
the waste, `retry_loop` and `thrash`, as a Claude Code hook, on every tool call
while the agent is working:

```bash
blackbox guard install                 # .claude/settings.json, for this project
blackbox guard install --scope local   # .claude/settings.local.json, just you
blackbox guard install --dry-run       # show the change, write nothing
blackbox guard uninstall
```

Nothing is written until you run `install`, and it leaves every other setting
and hook in the file alone. Before a call (`PreToolUse`) the guard can deny it;
after a call (`PostToolUse`) it can tell the agent what it is repeating. It
reads the transcript Claude Code already writes, makes no model call, opens no
socket, and answers in well under a second (about 0.2s on an 8 MB session).

Want to know what it would have done before installing it? Replay any finished
run through it:

```bash
blackbox guard replay tests/fixtures/guard_demo.jsonl
```

```
AGENT BLACK BOX   guard replay of guard_demo.jsonl
  28 tool calls · $1.57 run cost · warns at medium, blocks at high

  line 12    warn   retry_loop 3rd identical call  Bash: pytest tests/test_dates.py -x   $0.11 so far
  line 14    warn   retry_loop 4th identical call  Bash: pytest tests/test_dates.py -x   $0.17 so far
  line 16    BLOCK  retry_loop 5th identical call  Bash: pytest tests/test_dates.py -x   $0.22 so far
  line 18    warn   retry_loop 5th identical call  Bash: pytest tests/test_dates.py -x   $0.22 so far
  line 34    warn   thrash     5th write in 14 calls  Edit: /repo/src/dates.py   $0.22 so far
  ...
  line 46    BLOCK  thrash     8th write in 20 calls  Edit: /repo/src/dates.py   $0.39 so far

  what the agent would have read instead of running that call:

    [agent-blackbox guard] Blocked. This would be the 5th identical call in
    the last 5 tool calls, with nothing written in between: Bash: pytest
    tests/test_dates.py -x. The earlier ones cost about $0.22. Identical input
    will give the same result. Read the last output, change something, or try
    a different approach before running it again. (If you make this call again
    unchanged, it will be allowed.)

  2 block(s), 8 warning(s)
```

Point it at your own sessions (`blackbox ls` lists them) to see where it would
have spoken. It does not claim a saving: what the agent would have done
instead is unknown, so the replay reports what the guard stood in front of.

**Defaults, and why.** The guard uses the detectors' own severity scale. It
warns at medium and blocks at high, so a retry is mentioned on the 3rd
identical call and stopped on the 5th, and a file is mentioned on its 5th write
in a burst and stopped on its 8th. Change either with `--warn-at` and
`--block-at` (`high`, `medium`, `low`, `never`); `--block-at never` makes it
advisory only. The detector thresholds take the same flags as the report.

Three rules keep it out of the way of ordinary work. Each is a case where a
naive guard would be wrong, and a guard that is wrong gets uninstalled:

| rule | because |
|---|---|
| an edit to any file resets a retry streak | run tests, edit, run tests again is the loop working, not a retry |
| a streak is blocked once; the same call straight after goes through, with a warning | the agent has been told, and a guard that can trap an agent is worse than none |
| a call it cannot place is allowed | a subagent call not yet in the transcript cannot be put on the right branch |

It fails open: a malformed event, a missing transcript or any error means the
hook prints nothing and the call proceeds. `BLACKBOX_GUARD=off` turns it off
for one session. On long sessions it reads only the last few thousand rows of
the transcript, which holds any streak these windows can see.

---

## Two agents, one model

`blackbox/adapters/` is the only place that knows a vendor's log format. An
adapter exposes `NAME`, `sniff(path)` and `parse(path) -> Trace`, and emits
canonical `Event` objects.

That boundary was an assertion until a second format tested it. **Adding
OpenAI Codex CLI support took one adapter file and no change to the graph, the
cost engine, or any detector** — but it did force two genuine generalisations,
which is the point of doing it:

| Codex does this | so the canonical model gained |
|---|---|
| no parent pointers; a flat sequence | the spine is rebuilt from `call_id` and turn order, shared by both adapters |
| cumulative token counts (summing per-request usage over-counts by ~5%) | per-turn usage is the delta between readings |
| `input_tokens` already includes cached ones | fresh input is the difference, and no cache-write tier is invented |
| one `apply_patch` edits several files | file operations are a list of `(path, kind)`, so `thrash` and `contradiction` work on patch tools unchanged |
| records a compaction boundary | `context_bloat` stops counting there instead of over-estimating |

Both formats are undocumented and will drift. That is not a reason to avoid
reading them; it is a reason to put the churn behind one boundary.
Unrecognised row types degrade to `meta` events rather than crashing, so a new
row type upstream costs fidelity, never a run.

### Prices for models this build does not ship

Rates are only included where they could be verified. Rather than guess at
another vendor's pricing, supply it:

```bash
blackbox run.jsonl --prices rates.json
```

```json
{ "gpt-5.4-pro": { "input": 30.0, "output": 180.0, "cache_read": 3.0 } }
```

*(Illustrative values — put your own in.)* Supplied rates are stored with the
run and reapplied on replay, so a stored analysis prices identically forever.
Without them the tokens are still counted and the total is marked a floor.

---

## Scored against waste someone else labelled

A tool that says "this was wasted" should be checked against someone who
looked without it. *How Do AI Agents Waste Your Money?* (Zeng, Lu, Cai et al.,
2026, [arXiv 2611.07238](https://arxiv.org/abs/2611.07238)) released 5,763
agent trajectories from six models, several harnesses and four benchmarks
(τ²-bench, SWE-bench Verified, Claw-Eval, MCP-Atlas), with every deletable span
of output marked by an LLM judge that read the whole run and named the kind of
waste:

| label | meaning | can a model-free detector see it? |
|---|---|---|
| `duplicate-fetch` | a tool call fetching what the agent already had | yes: `retry_loop` |
| `detour` | work that looked reasonable but the task did not need | partly: `thrash`, `error_cluster`, `retry_loop` |
| `restated` | prose repeating what is already in context | no: it is in the prose, not the calls |
| `padding` | preambles, sign-offs, narration | no |

`blackbox bench` runs the detectors over those trajectories exactly as they run
on a Claude Code or Codex trace (a third adapter, `labelled-turns`, reads the
format; the detectors never see the labels), then asks two questions: of the
turns Agent Black Box flags, how many did the judge also call waste, and how
much of the judge's waste do the flags reach?

<!-- bench:start -->
On 5,763 labelled trajectories (85,877 judged turns), Agent Black Box flagged 1,741 turns as wasted work in 5.47 seconds, with no model calls. 82.0% of them were also marked as waste by the paper's judge (against 65.4% of all turns, 1.25x the rate for a turn picked at random). They reached 9.0% of the turns labelled duplicate-fetch and 4.6% of those labelled detour.

| detector | settings | turns flagged | also judged waste | lift | duplicate-fetch found | detour found | restated found | padding found |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| retry_loop | shipped | 1,027 | 89.5% | 1.37x | 8.1% | 3.5% | 0.1% | 0.2% |
| thrash | shipped | 155 | 61.3% | 0.94x | 0.0% | 0.2% | 0.0% | 0.2% |
| error_cluster | shipped | 722 | 79.4% | 1.21x | 2.1% | 1.6% | 0.5% | 0.8% |
| contradiction | shipped | 595 | 53.8% | 0.82x | 1.3% | 0.7% | 0.5% | 0.5% |
| waste detectors (combined) | shipped | 1,741 | 82.0% | 1.25x | 9.0% | 4.6% | 0.6% | 1.1% |
| retry_loop | retry at 2 repeats | 1,566 | 80.5% | 1.23x | 12.9% | 4.2% | 0.5% | 0.7% |
| waste detectors (combined) | retry at 2 repeats | 2,254 | 77.4% | 1.18x | 13.5% | 5.3% | 1.0% | 1.5% |

Judged turns: 85,877. Turns with any labelled waste: 56,171 (65.4%). Labelled turns per kind: duplicate-fetch 2,761, detour 19,309, restated 20,201, padding 38,379, unread 548.

| benchmark | trajectories | turns flagged | also judged waste | detour found |
|---|---:|---:|---:|---:|
| claw_eval | 902 | 116 | 98.3% | 4.5% |
| mcp_atlas | 1,402 | 142 | 99.3% | 1.6% |
| swe_bench | 2,107 | 1,441 | 79.4% | 6.0% |
| tau2-airline | 450 | 17 | 100.0% | 3.7% |
| tau2-retail | 902 | 25 | 44.0% | 1.6% |

Model calls: 0. Wall time: 5.47 s on one CPU core. Results digest: `8a9fd8b10ecbf494`.
<!-- bench:end -->

What the numbers say:

* **A flag is worth looking at.** Four in five flagged turns were waste by the
  judge's reading, against two in three for any turn. `retry_loop` is the
  strongest: 89.5% of its flags, 1.37x random.
* **Two detectors do not earn their place on this data.** `thrash` and
  `contradiction` score at or below random here, so on runs like these their
  findings are leads to read, not waste to count. (`contradiction` was never
  part of the waste total.)
* **It finds a small share of the waste.** 9% of the duplicate fetches and 5%
  of the detours. Most labelled waste is prose (`padding` and `restated` are
  nearly three quarters of the labels), which a detector that reads tool calls cannot see.
  This is a precise tool, not a complete one.
* **Small slices swing.** `tau2-retail` rests on 25 flagged turns and
  `tau2-airline` on 17.

How a finding becomes a flagged turn: for `retry_loop`, every repeat after the
first call (the first was a reasonable thing to do); for `thrash`, every write
after the first in a burst; for `error_cluster`, every failed call. Repeats the
tool already calls polling or bookkeeping are not claimed as waste, so they are
not counted. The combined row is the same three detectors the cost report
already treats as waste. "Lift" compares precision with the share of all judged
turns that carry any waste, which is what flagging turns at random would score.

What this benchmark can and cannot say:

* **The judge is a model, not ground truth.** A flagged turn the judge did not
  mark counts against precision here, though the judge may be the one that is
  wrong. The paper validates its labels by intervention, not by human agreement.
* **Prose waste is out of reach by design.** `restated` and `padding` live in
  what the agent wrote, not what it called. They are reported so the gap is
  visible, not to be claimed.
* **Two detectors cannot fire on this data.** It has no timestamps (`stall`)
  and no input-token counts (`context_bloat`), so neither is scored, and no
  dollar figure is reported.
* **One threshold differs.** The dataset counts a single repeat as
  `duplicate-fetch`; the shipped `retry_loop` waits for two. The table shows
  both settings rather than retuning the tool to the test.

Reproduce it (the data is CC BY 4.0 and downloads without signing in):

```bash
pip install -e . huggingface_hub
hf download huiminz3/How_Do_AI_Agents_Waste_Your_Money \
    --repo-type dataset --local-dir waste-data
blackbox bench waste-data/data --json bench.json --update-readme README.md
```

The scores and their digest are identical on every run; only the wall time
changes. Data: Zeng et al., *How Do AI Agents Waste Your Money?*, CC BY 4.0.
None of it is committed here; the tests run on a hand-written file in the same
format (`tests/fixtures/make_labelled_fixture.py`).

---

## Limitations

Stated plainly, because a tool that overclaims about trustworthiness has
defeated itself:

* **Two agent adapters.** Claude Code and OpenAI Codex CLI. A third,
  `labelled-turns`, reads a research dataset's format for the benchmark; it
  has no timestamps or input tokens, so stalls, context bloat and dollars are
  not available on it.
* **Two vendors' rates ship.** Anthropic's models and twenty of OpenAI's.
  Anything else -- another vendor, a model released since, or an OpenAI
  `-pro` tier, which publishes no cached-input rate -- is reported as
  unpriced unless you supply rates with `--prices`.
* **Shell reads are matched loosely.** A file read with `cat` or `sed` is
  matched to an edit by trailing path components, because one is usually
  relative and the other absolute. The bias is deliberate: over-matching
  suppresses a blind-edit report, under-matching invents one.
* **`context_bloat` is an estimate.** Token counts are derived from character
  length, and context editing or compaction would evict a result early. It is
  an upper bound on a context that is never cleared, and it is labelled as one
  everywhere it appears.
* **Stall timings are upper bounds.** The gap between a call and its result
  includes any wait for approval. The report says so where it reports one.
* **Prices are a table, not an API.** Rates in `blackbox/pricing.py` were
  verified by hand -- Anthropic's on 2026-11-10, OpenAI's on 2026-12-07 --
  and the report prints the earlier of the two, because a figure is only as
  fresh as the oldest number behind it. Tokens on a model missing from the
  table are counted and reported as unpriced, and the total is marked a
  floor.
* **OpenAI long-context turns are priced low.** OpenAI bills a prompt over
  272K input tokens at roughly twice its short-context rate, and the table
  holds one rate per model: the short-context one. A run that routinely
  exceeds that window costs more than this reports.
* **Waste attribution is a floor.** It counts the turns behind a finding, not
  the downstream context those turns created.
* **Blind-edit detection is per-trace.** A file read in an earlier session
  looks unread here.
* **The guard is Claude Code only.** Codex runs can be replayed through it,
  but only Claude Code has the hook it installs into. It judges streaks from
  the transcript, which Claude Code writes asynchronously, so a call made in
  the last moment may not be counted yet.
* **A resumed session may reference rows in another file.** Those parents are
  reported as orphan events rather than silently dropped.

---

## Development

```bash
pip install -e ".[dev]"
pytest -q
python tests/fixtures/make_fixture.py   # regenerate the synthetic trace
```

```bash
python tests/fixtures/make_codex_fixture.py   # and the Codex one
python tests/fixtures/make_labelled_fixture.py   # and the labelled-turns one
python -m tests.fixtures.make_guard_fixture   # and the run the guard demo replays
```

The fixtures are hand-written rather than copied from real sessions: every
detector has a case planted for it, *and every false positive has a negative
case planted next to it* — a file written then edited, a file read in two
regions, a file inspected with `sed`, a question a human took four minutes to
answer, a token count reported twice. A fixture nobody can read is a fixture
nobody trusts.

## License

MIT
