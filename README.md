# taittrunk

Standalone Linux bench tools for a TM8100 with CCDI/CCR and DSD-FME.
Receive only. The audio cable feeds the selected PulseAudio source independently
of serial control. No daemon or database required.

## First listen

Use Python 3.11+ and install DSD-FME separately. Select the radio input in
your mixer and park the receiver on a known channel.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp config.example.toml config.toml
python monitor.py
```

This leaves serial closed. Ctrl-C stops logging. If the terminal stays quiet,
check logs/<run>/decoder.log for sync and input errors. Adjust command in
config.toml to match your working DSD-FME invocation. Auto detection can
produce false sync. Look for repeated consistent system messages.

## Use serial control

Stop scanning and any other controller. Verify device and baud in config.toml.
Set frequencies to a list of integer Hz values within the receiver's range.
The following tuning example is illustrative.

```sh
python survey.py
python monitor.py --hz 453200000
```

Survey visits each configured frequency once. Monitor stays on one.
Entering CCR changes the radio state. Exiting CCR sends a software reset
and checks for normal CCDI. After an interrupted reset or uncertain entry,
power-cycle before using another controller. RSSI probing is optional and
reports raw units when supported. An ACK and pulse do not prove RF lock.

One decoder runs across the survey. Each dwell starts with fresh parser state
after the discard interval. Increase discard if audio latency carries old
frames across tunes. Decoder internal state may persist. Sync counts are
observations, not BER. A failed tune skips the dwell or aborts on timeout.

## Inspect a session

Each run under logs/ contains decoder.log, events.jsonl and, for serial
sessions, wire.log. Keep captures private. Replay works without hardware.

```sh
python monitor.py --replay logs/RUN/decoder.log
python -m unittest -v
```

Replace RUN with a session directory. Replay writes parsed JSON to stdout.
For a unique list of P25 control and neighbour candidates using optional jq:

```sh
jq -r 'select(.event=="control" or .event=="secondary" or .event=="neighbour") | .hz' logs/RUN/events.jsonl | sort -nu
```

tuned_hz is the receiver setting when known. hz in a broadcast is the
advertised frequency. Neighbours may be out of range. P25 group grants
and updates are logged as observations and never trigger retuning.
Repeated grants can belong to a single call. DMR support covers sync and
Connect Plus identity and neighbour announcements. Other messages remain
in the raw log. Parsing depends on the decoder's console format.

## Compare reception with and without RSSI polling

Use the same prior monitor capture for both runs. Replace RUN with its directory.

```sh
capture=logs/RUN/events.jsonl
python survey_log.py "$capture" --preview
python survey_log.py "$capture" --no-rssi
python survey_log.py "$capture" --rssi
```

The survey rechecks the first primary at the end. The switches override
probe_rssi for one run. One instantaneous raw sample is requested after
each accepted tune with a P response. Check rssi_status before comparing
values. A failed RSSI query can still leave a valid tune. No dBm calibration
is assumed. Compare summary.jsonl across runs, allowing for changing RF
conditions and the extra time spent polling before the dwell.

Times ending in _ms are host monotonic offsets from the R write, except
_rtt_ms which measures each command to its first matching checked response
(including rejections). serial_ms includes guards and optional RSSI polling.
dwell_start_ms includes the additional discard. Each channel's transition.jsonl
records pre-dwell output that may belong to the previous tune. transition_sync_ms
is the first sync in that window. dwell_sync_ms and dwell_site_ms are the
first sync and site report during the counted dwell, still measured from R.
Missing fields indicate no such event. first_site_seconds remains relative
to dwell start. Decoder timestamps reflect pipe arrival, including buffering
and broadcast cadence. These measurements cannot establish PLL lock time.

## Single-radio surveys and tracking

These experimental receive-only tools use the same config.toml and console
decoder as monitor.py. Stop other serial controllers first. Run one tool at
a time. Use Ctrl+C to stop. Each run writes a new directory under logs/.
The survey and discovery commands take MHz. The original two followers take integer Hz; the profile-driven multisite follower takes MHz.

| Tool | Purpose | Results |
|---|---|---|
| bandscan.py | Sweep an inclusive range, classifying repeated syncs | summary.csv and sync.jsonl |
| follow.py | Sample P25 group grants and updates for a fixed dwell, then check control reacquisition | follow.jsonl |
| dmr_discover.py | Correlate Connect Plus grants with observed slot, target and source | map.csv and discover.jsonl |
| tier3_follow.py | Follow logical group grants on a configured Tier III site | tier3.jsonl |
| tier3_follow_multi.py | Rotate a local Tier III network's control channels and follow eligible grants | tier3_multi.jsonl |

Use synthetic examples below as templates. Replace values with your own.
Remove --preview to tune. The original two followers require integer Hz.

```sh
python bandscan.py 400 401 --step 12500 --preview
python follow.py --hz 400000000 --low 400000000 --high 401000000 --count 5
python dmr_discover.py 400 --survey logs/RUN/summary.csv --site 7 8 --preview
python tier3_follow.py --hz 400000000 --preview
```

For Tier III append one section per control frequency to your ignored
config.toml. Copy SYS from the serving report as a hexadecimal integer.
The display numbering can change during startup. The raw SYS stays stable.
Colour filtering is optional. Use decimal LPCNs and integer Hz.

```toml
[tier3.400000000]
syscode = 0x3405
colour = 7
channels = { 7 = 400012500, 8 = 400025000 }
```

Repeat --map LPCN=HZ for temporary overrides and --tg ID to filter.
--audio restarts DSD-FME with PulseAudio on the granted slot for each probe.
Sound may start before identity or encryption is known. --skip-encrypted
returns on detected encrypted calls. The default is muted. A change of
speaker before initial confirmation can prevent a match.

For Connect Plus replace RUN with the bandscan session directory or supply
candidate frequencies after the control frequency in MHz. Short sweeps can
miss intermittent traffic. Verify tentative mappings independently.
Keep captures and local configuration private.

## Profile-driven Tier III / Capacity Max follower

The multisite follower has no built-in network, frequencies, site identities,
or channel map. Keep radio hardware and the DSD-FME command in config.toml,
and keep network definitions in ignored local files under networks/.

```sh
mkdir -p networks
cp network.example.json networks/my-network.json
# Edit the fictional example before using hardware.
python tier3_follow_multi.py --network networks/my-network.json --preview
python tier3_follow_multi.py --network networks/my-network.json
```

All profile and CLI frequencies, including the bandplan raster, are **MHz**.
Decimal strings preserve exact frequency values. A profile contains a name,
receive_range_mhz (inclusive pair), and a sites list. Each site supplies an
id (display label), control_mhz, syscode (hexadecimal serving SYS from DSD),
optional colour (0–15 or null), and optional lcn_map (logical physical channel
number to RX frequency, not timeslot-inclusive channel numbering).
An optional top-level lcn_map is shared across sites. Site entries override it.
Multiple alternative controls for a site may use the same id and SYS as long
as each control frequency is unique.

Optional bandplan contains base_mhz, step_mhz and infer. If infer is true,
an otherwise-unmapped logical channel resolves as base + LPCN * step. This is
a hypothesis, not proof of a mapping. Inference defaults to false; an absent
bandplan permits explicit maps and absolute grants only. CLI --no-infer
disables a profile's inference. --infer requires a bandplan.

For networks with noncontiguous frequency plans, replace the single base
and step with a list of named, bounded segments (see the fictional
network.split.example.json):

```json
"bandplan": {
  "infer": true,
  "segments": [
    {"name": "lower", "lpcn_range": [80, 160], "base_mhz": "450.000000", "step_mhz": "0.012500"},
    {"name": "upper", "lpcn_range": [280, 360], "base_mhz": "451.000000", "step_mhz": "0.012500"}
  ]
}
```

Each inclusive LPCN range must contain integers within 1–4094 and must
not overlap another segment. Names are optional (default: first-last)
and must be unique. Each segment uses its own base + LPCN * step; the
base is the intercept at LPCN zero, not the frequency of the first
channel. A grant outside all segments is logged as unmapped and never
causes an inferred retune. There is no fallback across gaps. Limit ranges
to evidence-backed bounds until further RF observations justify expansion.
The map method records the segment as inferred_bandplan:<name> in
grant logs and the terminal. The original single-base format remains
supported unchanged.
Resolution order: absolute on-air frequency; per-site CLI override; global
CLI override; site profile map; network profile map; inferred bandplan.
Known control frequencies (including those excluded by --site) and traffic
frequencies outside the receive range are never followed.

```sh
# Fictional examples, no hardware:
python tier3_follow_multi.py --network network.example.json --preview
python tier3_follow_multi.py --network network.split.example.json --preview
python tier3_follow_multi.py --network network.example.json --site 451.0 --preview
python tier3_follow_multi.py --network network.example.json --map 451.0:100=451.3 --preview
python tier3_follow_multi.py --self-test
python -m unittest -v test_network_profile
```

DCD must be wired to the serial port and asserted for RF busy. CCR tune ACK
and a 30 ms post-ACK guard precede the carrier check; missed weak carriers
remain possible. The follower rotates controls, waits for verified SYS and
a grant, then returns to the next control when the traffic ends or times
out. DSD-FME is persistent; audio defaults to pulse (both slots).
Use --mute for logging only, --no-follow-data for voice grants only,
--cc-dwell to change control dwell, or --visits and --count for bounded runs.
DSD console messages and tuning results are retained in the session log.
Audio can precede grant confirmation and both slots can be audible.
Use only for reception you are authorised to monitor; prevent TX.
The original follower remains available unchanged.

The included example is purely fictional. Keep real profiles, decoder logs
and monitored identities out of the repository.

### Terminal display and grant evidence

An interactive terminal starts the curses display automatically. The first
status line retains the current serving control frequency, site and SYS
while the second shows the granted talkgroup (or private/data target),
source, timeslot, traffic frequency, LPCN and grant type. The history shows
recent grant results and mapping provenance. Press q or Ctrl-C for normal
receiver shutdown; use --no-tui for the original scrolling line output
(or automatic line mode when stdout is redirected). --tui forces the display
when running in a suitable terminal.

Every attempted traffic-channel visit produces one row in
logs/RUN/grant_outcomes.csv, and the equivalent traffic_result event in
tier3_multi.jsonl. Rows contain the serving SYS/control/site, LPCN, attempted
frequency, slot, target/source, map method, outcome and raw acquisition
evidence. The outcomes are:

| Outcome | Evidence |
|---|---|
| confirmed | DCD seen after discard, granted slot active and matching target/source decoded |
| no_carrier | No DCD assertion observed during the post-discard acquisition |
| slot_activity | DCD and granted slot activity, but no matching identity |
| carrier_only | DCD without activity on the granted slot |
| other_call | Another target seen, without matching target/source |
| wrong_site | Inconsistent serving SYS or repeated control reports on traffic |
| tune_error / receiver_error / interrupted | Attempt did not finish; no negative mapping evidence |

A confirmed observation is useful evidence, not a permanent mapping change.
A no-carrier result may be an incorrect inferred frequency, a short call
that ended before tuning, a missed/weak carrier, or propagation. Repeated
misses are more informative than one miss. DCD at tune completion is logged
separately from DCD seen after discard to avoid counting a stale busy level
from the previous control. Data grants may only produce slot/carrier
evidence. The local JSON profile is never modified automatically.
The JSONL file also retains skipped grants and supporting decoder events.
`--skip-encrypted` only skips when a valid matching granted-slot voice link
control explicitly identifies encryption; ambiguous privacy indications
are deliberately not attributed to the current call.

For offline regression checks:
```sh
python -m unittest -v test_network_profile test_follower_display
```
