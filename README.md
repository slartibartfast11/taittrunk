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
