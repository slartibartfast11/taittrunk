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
The survey and discovery commands take MHz. Both followers take integer Hz.

| Tool | Purpose | Results |
|---|---|---|
| bandscan.py | Sweep an inclusive range, classifying repeated syncs | summary.csv and sync.jsonl |
| scan.py | Continuously scan a list of conventional DMR frequencies; stop only on voice | scan.jsonl |
| follow.py | Continuously follow P25 group grants and updates for a fixed dwell, then reacquire control | follow.jsonl |
| dmr_discover.py | Correlate Connect Plus grants with observed slot, target and source | map.csv and discover.jsonl |
| tier3_follow.py | Follow logical group grants on the two configured Capacity Max sites | tier3.jsonl |

Use synthetic examples below as templates. Replace values with your own.
Remove --preview to tune. Both followers require integer Hz.

```sh
python bandscan.py 400 401 --step 12500 --preview
python follow.py --hz 400000000 --low 400000000 --high 401000000
python dmr_discover.py 400 --survey logs/RUN/summary.csv --site 7 8 --preview
python tier3_follow.py --hz 400000000 --preview
```

### Conventional DMR voice scanner

Add a separate scan list to config.toml, in integer Hz:

```toml
[scan]
frequencies = [400000000, 400012500, 400025000]
```

```sh
python scan.py --preview
python scan.py
python scan.py 400.000 400.0125 400.025 --hold 4
```

Examples use illustrative frequencies. Positional frequencies are MHz and
override the configured list; if neither is supplied, the existing
top-level frequencies list is used. Repeated frequencies are removed.
Stop other serial controllers first. Scan continuously by default, or
add --passes 1 for a single round. Each tune observes the configured
settle and discard timing followed by a 0.6-second voice-detection dwell
(configurable via --dwell). A DMR VC1-VC6 or VOICE burst on either slot
starts a 4-second voice-idle hang timer (--hold or --hang). Each new
voice payload on either slot resets the deadline, so the scanner remains
on the channel while voice continues and for four seconds after the last
voice burst. Ordinary DMR sync, idle slots, CSBK, voice link-control
headers and GPS/data neither trigger a stop nor reset the hang timer. A short dwell can miss intermittent traffic.

The scanner uses a single console decoder in DMR-only mode and enables
normal audio on both slots (PulseAudio if the configured output is null).
It preserves input and gain options, removes decoder-owned tuning,
ncurses, and recording switches. Add --mute for metadata-only testing.
It does not record waveform/voice captures. The decoder is still attached
during tuning, so buffered or very brief audio may be heard during probes.
Encrypted voice bursts can trigger the hold even if the decoder mutes
them. No decryption or encryption override is needed.

Normal logging includes voice hits, a periodic heartbeat and stop/error
events. Add --debug for skipped-channel sync counts and live rolling
decoder/wire traces. Like follow.py, scan.jsonl is rotated and the normal
raw trace tails are written on shutdown. Ctrl+C or SIGTERM triggers the
normal verified CCR exit; a rejected tune or decoder exit is an error.

### Continuous P25 following

`follow.py` now runs until Ctrl+C or SIGTERM (including a service stop).
Add `--count 5` for the original finite test, which still checks that the
home control channel is reacquired after the fifth excursion. The default
`--count 0` is continuous. The `--hold` dwell is unchanged; this is still
single-radio fixed-dwell following, not a complete call-end detector.

Normal output and follow.jsonl contain startup, initial/recovered control
lock, a compact summary of each traffic visit, an idle heartbeat (roughly
every five minutes when waiting), timeout/retry, and exit/failure events.
The call summary counts observed P25 syncs/voice markers, not decoded audio.
Routine tuning and per-frame events are suppressed. Raw decoder and serial
output are kept as bounded in-memory tails (last 1024 writes per stream)
and saved to decoder.log and wire.log on orderly exit or failure. For live
raw traces and detailed JSON events, add `--debug`. All rolling logs keep the
current file and two backups (.1 and .2), targeting 1 MiB each. Earlier
session directories are not deleted automatically.

If no matching home-channel report is seen, continuous mode retunes and
tries again. The control timeout defaults to 60 seconds and can be set
using `--control-timeout`. Finite mode still fails on control timeout.
A changed system identity, failed tune or decoder exit causes an explicit
error and nonzero exit, rather than blindly following an unverified site.
The normal radio context attempts verified CCR exit on shutdown.
For unattended use with systemd, set Restart=on-failure and RestartSec=10;
check the session log before restarting after an uncertain CCR reset.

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
