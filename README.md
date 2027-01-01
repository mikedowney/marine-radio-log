# Radio Log

A multi-channel VHF watchkeeper for a Raspberry Pi 5 and a $40 SDR dongle. It
listens to six or more channels **at once**, records every transmission as a
separate audio file, transcribes it, and serves a phone-friendly log you can
read from the cockpit or anywhere on your network.

[![Watch the Radio Log video](https://img.youtube.com/vi/Np9qRkkQEzY/maxresdefault.jpg)](https://youtu.be/Np9qRkkQEzY)

*Watch the video: Radio Log in action (YouTube).*

![The message log: seven voice channels and DSC received simultaneously, newest first, with a favourite's proximity alert in the header](docs/main_screen.jpg)

## Why not a scanner?

A scanner stops on one channel at a time. While it is listening to the Coast
Guard, it is deaf to the harbour calling you on 12.

This receives the entire 2 MHz band continuously and splits it into channels in
software, so nothing is missed while something else is talking. Every channel
is monitored simultaneously, every transmission is captured, and the log tells
you what happened while you were away from the radio.

It is a **receiver only**. It cannot transmit, and it is not a substitute for
keeping a watch on 16.

## What you get

- **Every transmission recorded** and playable from the browser. Download one
  clip, or tick several and take them away as a single zip with the audio and
  the transcript side by side.
- **Recordings expire on age, the log does not.** Audio is kept for
  `audio_hours` — a fortnight by default — and the AIS track beside it expires
  with it, so a message, its clip and the picture around it go together. The
  written log is kept indefinitely.
- **A log you can bound.** A **Window** dropdown chooses how far back the log
  reaches — an hour, six, twelve, a day, thirty-six, forty-eight — and it opens
  on twelve. The filter is applied in the query, not in the browser, so a phone
  on a slow link asks for a day and gets a day. It still updates live, and a
  link that names one message — a clip link in the AI brief, a search result,
  the distress badge — widens the window by itself to reach that message, and
  says so.
- **Two-pass transcription**, running locally — no internet, no cloud, no
  account. Parakeet reads everything; `medium.en` re-reads what Parakeet
  struggled with. See [transcription](#transcription-two-passes).
- **Full-text search** across every transcript ever recorded, including
  messages whose audio has long since been evicted.
- **Hand corrections.** When the decoder mangles something that matters, type
  what was actually said. The original is kept alongside it, never overwritten.
- **A JSON export** with channel, time-window, age, quality and duration
  filters, for analysis elsewhere — with a form over it so you do not have to
  write query strings on a phone.
- **An AI brief that reads a window you choose**, defaulting to *since the
  last briefing* so consecutive runs do not re-read the same traffic. The
  channel list shows how many messages each filter setting would actually
  send, so a run can be sized before it is paid for, and there is no silent
  cap on how much it reads.
- **A readability score** (0–100) per message, derived from the spectral
  flatness of the audio, with a slider to hide the noise-only captures.
- **Bleedover tagged and hidden.** A strong station nearby can leave faint,
  garbled copies of itself on other channels. Those messages are marked with
  the channel they came from and left out by default. See
  [a note on tuner gain](#a-note-on-tuner-gain).
- **Distress flagging** on keywords, so a mayday stands out in the log.
- **Positions plotted.** Coordinates read out in a transmission are parsed and
  shown as map pins, filtered against where the receiver actually is — which it
  learns from a Signal K server if there is one, and falls back to the config.
  There is a box at the top of the log for pasting a position you heard but the
  parser missed.
- **Hallucination filtering.** Whisper was trained on scraped subtitles and
  happily emits `[engine revving]`, `Thanks for watching!` and endless repeats
  of the last phrase on noisy input. Six classes of that are stripped without
  discarding the real words around them.
- **AIS, and vessels named in the log.** The receiver takes an AIS feed and
  keeps a live picture of what is around you. Transmissions are matched against
  it by name, so a hail reads *RESOLUTE* rather than an unattributed voice. See
  [AIS, DSC and the map](#ais-dsc-and-the-map).
- **A chart with the traffic on it.** Tagged transmissions as pins, every
  moving vessel as a heading arrow coloured by speed, a replay over a window
  you choose — an hour up to a fortnight — that you can scrub or play back at
  60×, a distance tool, and a side log that tails live.
- **DSC decoding on Ch70**, so the digital calls that precede a voice exchange
  are logged with it rather than heard as a burst of noise. A distress *alert*
  is marked as one and shown loud; a plain *acknowledgement* — the Coast Guard
  answering someone else's alert — is not, because during a real incident
  those outnumber the alert and badging them the same way buries it. An
  acknowledgement that carries the casualty's **position** is loud again, and
  gets a map pin and a range: when the alert itself is too far off to receive,
  that may be the only place the position ever reaches you.
- **A distress layer on the chart.** A DSC distress with a position is drawn
  as a pulsing mark — red under an hour old, amber to two, grey to three, then
  gone — above everything else on the map, following the replay timeline. The
  header chip holds a DSC distress for three hours against thirty minutes for
  a voice keyword match, because one is a protocol field and the other is a
  guess.
- **Favourites and proximity alerts.** Pin the vessels you care about; the log
  tells you when one of them is close and moving.
- **A thermal report**, because on a Pi this is a thermal problem as much as a
  radio one. It also graphs front-end bleedthrough, which is how you tell
  whether the tuner gain is right for where you are moored. See below.
- **NOAA charts kept on the Pi.** Chart squares are served from local storage
  and fetched from NOAA only where there is nothing saved yet, so the nautical
  layer is quick at home and still works when you travel. See
  [charts kept locally](#charts-kept-locally).
- **Full screen, everywhere.** Every page has the button, and it stays full
  screen as you move between pages. The map has its own layout for a phone held
  sideways.
- **One menu for every page.** The log, the map, the AIS page, search, export,
  the brief, the thermal report and both manuals hang off a single navigation
  menu rather than a row of header links that ran out of room.
- **A guest view.** Hand the link to someone and they get the log and the map
  without the controls that change anything — no corrections, no deletions, no
  configuration.
- **A usage log**, for when you have handed the link to other people: unique
  addresses per day, how each one reached the box, and names you can put to
  them. See [who is using it](#seeing-who-has-used-it).
- **Works offline.** The page has no webfonts and no CDN links, because a boat
  at anchor has no connectivity. One optional feature is the exception, and it
  says so loudly: see [the AI brief](#the-ai-brief-optional-and-not-offline).
  With internet it also fetches the official weather texts behind the Coast
  Guard's broadcasts; without it, those buttons simply do not appear.

Two bands are supported and behave quite differently:

| Band | Frequencies | Mode | Typical traffic |
|---|---|---|---|
| Marine VHF | 156–158 MHz | Narrowband FM | Vessels, harbour control, Coast Guard |
| Aviation | 118–137 MHz | AM | Air traffic control |

---

## Hardware

Everything below is what the system was developed and measured on. Approximate
US prices as of late 2026.

### What you need

| Part | What to buy | ~Price | Notes |
|---|---|---|---|
| **Computer** | Raspberry Pi 5, 8 GB | $80 | 16 GB was used here but is not needed. **4 GB is too small** once the speech models are loaded. |
| **Receiver** | RTL-SDR Blog V4 | $40 | Get this exact one. The 1 PPM TCXO means you can tune to a channel and stay there; cheap generic dongles drift enough to walk off a 12.5 kHz channel as they warm up. Comes with a dipole antenna kit. |
| **Cooling** | Active cooler **and** a metal case | $25 | **Not optional** — see below. |
| **Storage** | 32 GB+ A2 microSD | $12 | Or boot from an NVMe HAT if you have one. Recordings are kept in RAM to spare the card. |
| **Power** | Official 27 W USB-C supply | $14 | An underpowered supply causes throttling that looks exactly like overheating. |
| **Antenna** | A real marine VHF antenna | $30–150 | The single biggest factor in how well any of this works. |
| **T/R switch** | MFJ-1708B-SDR | $100 | **Only if you share an antenna with a transmitter** — and on a boat you almost certainly do. See below. |

Rough total: **$200–300**, or **$300–400** if the antenna is shared with the
vessel's VHF.

### On cooling — read this one

The transcriber pins cores for as long as there is a backlog, and a bare Pi 5
doing that will hit its 80 °C throttle point and stay there. Throttling slows
the DSP as well as the transcriber, and a DSP that falls behind real time drops
audio chunks — you lose transmissions.

How much it matters was measured by swapping the cooling and changing nothing
else. The original setup ran **51.2 °C above ambient** under transcription
load. The replacement ran **24.3 °C above ambient** — in a *hotter* cabin on a
hotter day. That is the difference between a governor that is constantly
intervening and one that never fires.

The software includes a thermal governor that pauses transcription above a
configurable temperature, but it is a backstop, not a substitute for a
heatsink, and it is easy to tune badly. Two failure modes were found the hard
way and are documented in `docs.html` §4.15:

- **Too patient.** A long `thermal_max_wait_s` against a resume threshold that
  a hot cabin never reaches means every message waits the full timeout and then
  decodes anyway. Throughput collapses below the arrival rate and the queue
  never recovers.
- **Governor disabled.** The SoC pins at 84–87 °C, hard-throttles, and starves
  the DSP — at which point the squelch starts opening on noise and the message
  rate *rises* while the content disappears.

`/report` plots SoC temperature against messages per bucket on one axis, which
is what separates "this cooler is worse" from "that hour was busier".

It also plots **bleedthrough events per hour**. One strong transmission on a
channel you are not demodulating can open several squelches at once, which
reaches the log as a cluster of failed DSC decodes that are all the same audio.
Those clusters are counted by timestamp — two or more channels opening inside
about a second and a half — and shown with a bleed/hour figure and a share of
all openings. The point of it is the gain decision: next to a busy commercial
harbour the front end has to be backed off, somewhere quiet it can go up and
the sensitivity comes back, and this is how you see which regime you are in
before and after a change.

![The thermal report: SoC temperature, fan RPM and message rate on one axis](docs/thermal.jpg)

It is on by default. Set `thermal_report = false` under `[web]` to hide the
page and its header link.

### On the antenna — read this one too

This is not the usual hand-waving about antennas. It was measured.

Transcripts recorded eleven miles inland with the supplied dipole were largely
unusable **regardless of which speech model ran**. The same code, unchanged, at
a dock with the same dipole produced coherent Coast Guard and harbour traffic.
Moving the antenna moved the result from unusable to good; no model choice came
close to that.

In order of what actually helps:

1. **Height and a clear view of the water.** VHF is line of sight.
2. **Outside, not inside.** A cabin, and especially a metal or foil-lined one,
   costs you more than any software setting will win back.
3. **A proper marine antenna** on decent coax, over the supplied dipole.
4. Only then, anything in this repository.

If your transcripts are poor, the answer is almost never in the config file.

### Sharing the antenna with the boat's VHF — read this before you plug anything in

The receiver here is not on an antenna of its own. It shares the masthead
antenna with the vessel's VHF transceiver through an **MFJ-1708B-SDR**
RF-sensing T/R switch: antenna into the switch, transceiver on the XCVR port,
dongle on the SDR REC port.

> **Without this, the first transmission ends the dongle.** An RTL-SDR front
> end is built for microvolts and tolerates a few milliwatts. A fixed-mount
> marine VHF puts out up to 25 W — about seven orders of magnitude more, down
> a few metres of coax that attenuate almost none of it. No software setting
> protects against that, and "I just won't transmit while it's running" is not
> a plan, because anyone aboard can pick up the handset.

The switch idles with the antenna on the SDR, transfers it to the transceiver
when it senses RF, and isolates the SDR input until the carrier drops. What
matters for this use:

- **Rated to 200 W**, so a 25 W marine set is well inside it. The manual is
  explicit that it must not be used above 200 W.
- **Good SWR through 450 MHz**, so 156–158 MHz is comfortably in range.
- **Receive delay is adjustable**, roughly 40–50 ms to 2–4 seconds. Keep it
  near the short end: that delay is time this receiver is deaf on *every*
  channel.
- **A CTRL input** will key the switch from the transceiver's PTT line
  directly, if you would rather not depend on RF sensing.
- **JP2 improves receive-path loss at VHF and UHF — but removing it turns off
  RF sensing.** Both halves of that matter. With JP2 gone the switch no longer
  listens for your transmission, so the CTRL line **must** be wired to the
  transceiver's key output first. Remove it without doing that and the switch
  never transfers: the next time anyone keys the handset, 25 W arrives at the
  dongle. Leave JP2 in place unless you are wiring CTRL in the same sitting.
- **Never transmit into the SDR REC port.** It is an input only.

The cost of the arrangement is a blind spot, and it is worth understanding
before you trust the log: see [limitations](#honest-limitations).

### A note on tuner gain

Counter-intuitively, the gain that works is low — around 15 dB on the R828D,
not the 30 or 40 the tuner will happily give you. Its mixer generates
third-order intermodulation products from strong nearby signals, and at high
gain these appear as a comb of *real-sounding voice* on frequencies where
nothing is transmitting. It is not channel bleed (adjacent-channel rejection is
67 dB) and it is not ADC clipping (peaks sat 45 dB below full scale) — it is
the front end.

Going lower than necessary costs you, though: across 16.6, 15.7 and 14.4 dB
the measured noise floor did not move at all, which means the receiver is
ADC-limited rather than noise-limited there and every further step down is pure
loss of sensitivity for no reduction in noise. `docs.html` §4.6.1 has the
measurements.

**What gets through is tagged.** With a transmitter close enough, no usable
gain is low enough to stop every copy. So the receiver also measures the power
on all 74 channels in the capture, whether or not it listens to them, for under
1% of a core on a Pi 5. A message is tagged as bleedover when a signal at least
20 dB stronger elsewhere came and went at the same moments, and the tag names
that channel. In use here, one transmission on Ch73 was seen to open four other
channels at once.

The log, the map's message list and the AI brief hide tagged messages by
default, on every channel, and each can show them. Anything with a distress word
in it is tagged but not hidden. The tag is a judgement and is wrong now and
then, so look through "show only bleedover" from time to time. It cannot see a
source outside the capture, and tags are worked out as messages arrive, so older
ones have none. `band_watch = false` under `[radio]` turns it off.

**Weather broadcasts get the official text.** The Coast Guard reads National
Weather Service marine warnings over Ch22A, and the decoder makes a hash of some
of them. `nws_text.py` downloads the texts every five minutes from Iowa State
University's public archive and works out which one was being read. A message
that matches carries an **NWS TEXT** button, **OUT OF DATE** if a newer version
was already out when it was broadcast, and **EXPIRED** if the warning had ended.
The transcript stays as it was,
and the AI brief is given the official wording too.

It only speaks up when it is sure. The broadcast has to give the issue time with
a date or an AM/PM, that time has to belong to exactly one text, and the office,
the wording and the warning hours have to agree. A briefing split by a pause is
judged as one. A tornado or severe thunderstorm watch goes by its number instead
of an issue time. Over two days here, 44 of 61 weather broadcasts matched. Most of
the rest never said when their text was issued. It needs internet; without it
the log works as before. Set `nws_offices` under `[web]` to the
[offices](https://www.weather.gov/marine/forecast) that cover your water, or to
`[]` to turn it off.

### What *not* to buy

**The Raspberry Pi AI HAT+ 2 (Hailo-10H NPU) — $110.** It was bought,
installed, benchmarked against a hand-transcribed ground-truth corpus, and
rejected. `base` is the largest Whisper variant the Hailo tooling offers, and
both `tiny` variants return punctuation soup because their decoder architecture
is mishandled by the current runtime. The NPU does run about 28 °C cooler and
leaves the CPU free, but it cannot approach the CPU models on noisy radio
audio, and accuracy is the whole point.

---

## Transcription: two passes

Until late October this ran `faster-whisper` alone and spent most of its
thermal budget doing it. It now runs two engines in sequence, configured in
`[radio]`:

**The primary decoder** is Parakeet (`nemo-parakeet-tdt-0.6b-v2`) through
`onnx-asr`. It sees every clip. It is roughly an order of magnitude faster than
`faster-whisper` on the same board, which is what makes keeping up with six
channels possible at all — and what made it affordable to stop filtering clips
by readability before decoding them.

**The second pass** is `medium.en`, loaded on demand, and it re-reads only what
the primary struggled with: clips the primary heard nothing in, and clips below
the readability floor. In practice that is about a fifth of traffic.

Three things were learned bringing Parakeet in, and all three are settings you
may need:

- **It drops the opening of a transmission when either edge is abrupt** — the
  proword and the station ID, which is to say the two most valuable parts.
  Trimming and padding *both* ends (`edge_head_trim_ms`, `edge_tail_trim_ms`)
  recovered them; treating the front alone did not. How much to cut is now
  **measured on each clip** (`edge_measure`): the burst of squelch noise runs
  from 0.04 to about 0.4 s, and a fixed 400 ms cut took the first words off
  quick replies. On 36 clear clips logged as a word or two, 20 gained at least
  two words.
- **Encoder activations are quadratic in clip length.** A 373-second broadcast
  fed in whole cost 3.2 GB and was OOM-killed on an 8 GB board. Clips are split
  at `primary_chunk_s`, at the quietest point within two seconds of the
  boundary so a spoken coordinate is not cut in half. **Do not raise that
  casually.**
- **Sparse decodes are detectable.** Good output runs 10–17 characters per
  second; the known failures sat at 3.2. Anything long enough and sparse enough
  is decoded a second time against the raw, untreated audio.

Quantisation is set to `"none"`. `int8` is faster and measurably worse, and on
radio audio that is the wrong trade.

### When the primary gives up mid-broadcast

Parakeet is a transducer with a duration head: with each token it also predicts
how many frames to skip. That is part of why it is fast, and it is also how a
decode can end while audio remains. On a highly repetitive opening — and a
Coast Guard safety preamble is the most repetitive thing on the band — its
decoder can settle into predicting more of the same, then emit a maximal skip
rather than break the pattern. **The audio is clean and the decode simply
stops.**

This is not hypothetical. A PAN PAN was logged as its preamble alone, dropping
*"the previously reported fire on board has been deemed a false alert. Cancel
Pan Pan."* The log recorded an active emergency; the broadcast was its
cancellation.

The trim length is not the fix. On that clip a 0 ms head trim failed, 200 ms
worked, 400 ms failed and 600 ms worked — non-monotonic, because the encoder
uses global attention and any shift perturbs a branch that is close to a tie.
There is no better number to choose.

So a suspect decode is **re-rolled** at other crops and the fullest plausible
result wins. Pass 1 is written immediately so the log stays current;
refinement rewrites the row a few seconds later. A replacement must be 1.5×
longer in words, and must not compress like a loop. A decode that came back
*empty* is normally left alone — with nothing to compare against, any invention
wins, and "the decoder returned nothing" is at least true. The exception is a
short clip on clear audio (`reroll_short_quality`): that gets two more tries,
and an empty one is replaced only when both agree on what was said.

`docs.html` §5.7.5 has the measurements.

### Choosing a model

Sixteen configurations were benchmarked against two hand-transcribed clips: one
strong, one marginal. The full table is in `docs.html` §4.7.2. Three findings
matter more than the ranking, and they still hold:

- **The gap between models widens exactly where it matters.** On the strong
  clip `small.en` and `medium.en` were within a point of each other. On the
  marginal clip they were twenty-one points apart, and `small.en` invented a
  place name that was not said. A model comparison run only on good audio will
  tell you model choice is irrelevant. It is not.
- **Every distilled variant mangles positions.** They are fast and they are
  fluent and they will cheerfully alter a latitude. Do not use them for this.
- **No model read Sécurité or PAN PAN correctly.** The words that matter most
  are the ones least likely to survive, which is the single best argument for
  listening to the clip rather than reading the transcript.

  The decoder's output is repaired after the fact: a garbled preamble such as
  "Ponton, Ponton, Ponton" is rewritten to a clean PAN PAN. That repair only
  fires when nothing but punctuation separates the repeats. A vessel hailed as
  "Pan Spirit, Pan Spirit, Pan Spirit" has a repeated "pan" with a name between
  the repeats, so it is left alone; an early version rewrote it as a PAN PAN and
  swallowed two of the three names.

Word error rate ranked the models almost backwards from how useful they turned
out to be here. Position yield, agreement between engines in metres, and
measured real-time factor are the numbers that decide.

To run `faster-whisper` alone, as before, set `primary_model = ""`.

---

### Your own word list

Every harbour has words the decoder keeps getting wrong. Put them in
`words.txt`, beside the programs:

```
Point Firming = Point Fermin
ship list in channel = shift and listen channel
```

One a line: what it wrote, then what was said. The file is checked before every
message, so an edit takes effect without a restart.

- Whole words only, and capitals on the left do not matter. The right side is
  written as you type it. Punctuation inside the phrase has to match.
- The longest phrase wins, so the order of the lines does not matter. The list
  is gone over again until nothing changes, so one correction can lead to
  another.
- It does not look at the words around a phrase, so prefer long ones.
  `list in = listen` also changes "the vessel has a list in the harbor".
- Every correction is noted on the message.

`reword.py` applies the list to the last 2 days of the log. It shows what it
would change and asks before saving:

```bash
~/reword.py             # reword, and tag any vessel now named
~/reword.py --tags      # look for missing vessel tags on every message
~/reword.py --undo      # put back the last run
```

It works from the wording before it first touched a message, so changing or
removing a line also puts right what that line did in an earlier run. Messages
corrected by hand are left alone.

## Installing

Assumes a fresh Raspberry Pi OS (Debian 13 "trixie") with SSH enabled.

```bash
# 1. The SDR tools (rtl_sdr is a system package, not a Python one)
sudo apt update
sudo apt install -y rtl-sdr sqlite3 python3-venv tmux

# 2. Confirm the dongle is seen. "No E4000 tuner found" is expected and
#    harmless -- the V4 has an R828D.
rtl_test -t

# 3. The Python side, in its own virtualenv
python3 -m venv ~/venv_wx
~/venv_wx/bin/pip install -r requirements.txt

# 4. The program files
cp watchkeeper.py webui.py asr_engines.py chart_tiles.py nws_text.py ~/
cp docs.html internals.html refresh.sh brief_prompt.txt ~/
cp -r docs ~/                                      # the manual's screenshots
cp words.txt reword.py ~/                          # your own word list
cp ais_ingest.py ais_match.py dsc_decode.py ~/     # optional: AIS and DSC
cp watchkeeper.example.toml ~/watchkeeper.toml      # then edit it

# 5. Somewhere for the recordings
mkdir -p ~/watchkeeper/audio
```

**Leave the recordings on the card.** Earlier versions of this document had you
mount that directory as a tmpfs to spare the card, and the AIS track database
with it. Do not. Two things are wrong with it:

- **A reboot loses everything that was not yet transcribed**, and until
  recently it also pruned the written log down to whatever audio survived.
  `reconcile()` now keeps the row and marks the recording gone, so the text
  survives — but the audio does not.
- **It competes with the second-pass model for RAM.** On an 8 GB Pi running
  `medium.en`, a gigabyte of recordings in RAM is the difference between
  comfortable and a hard lockup. One was traced to exactly this: 2.8 GB
  baseline, ~2 GB of model, ~1 GB of tmpfs, and glibc holding freed arenas on
  top.

The wear arithmetic does not justify it either. At about **245 KB** per
recording and a fortnight's retention, a busy marine installation writes on the
order of a gigabyte a month. A high-endurance card is rated in the tens of
thousands of hours of continuous video — hundreds of times that. Size the
*card* against `audio_hours`, not the other way round:

```
messages per day  ×  audio_hours/24  ×  mean duration  ×  32 KB/s
```

If you do still want it in RAM, `nofail` matters in the fstab line — without
it, a mount that fails at boot stops the Pi reaching a login prompt — and note
that `cgroup_disable=memory` on the Raspberry Pi OS kernel command line makes
systemd's `MemoryMax` silently inert, so the usual safety net is not there.

Then run it:

```bash
~/venv_wx/bin/python ~/watchkeeper.py --list-presets
~/venv_wx/bin/python ~/watchkeeper.py --preset marine   # the receiver
~/venv_wx/bin/python ~/webui.py                         # the web interface
```

Open `http://<the-pi>:8080`.

The first run downloads both speech models and calibrates the squelch — nothing
records for the first twenty seconds or so, which is normal.

### Running at boot

```bash
sudo cp systemd/watchkeeper@.service systemd/watchkeeper-web@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now watchkeeper@$USER watchkeeper-web@$USER
journalctl -u watchkeeper@$USER -f
```

If you want AIS as well — the vessel names, the map and the proximity
alerts — enable its service too. It is deliberately separate: it reads NMEA
over the network and never touches the radio, so it can be added, restarted or
left out without disturbing capture.

```bash
sudo cp systemd/ais-ingest@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ais-ingest@$USER
```

It takes no configuration in `watchkeeper.toml`. By default it listens for the
source's UDP broadcast on port 11101 and then connects to it on TCP 11102; if
yours does not announce itself, give it the address directly:

```bash
python3 ~/ais_ingest.py --host 192.0.2.50   # your source's address
```

`--selftest` checks the decoder without a live feed, and `--once N` runs for N
seconds and exits, which is the quick way to confirm sentences are arriving
before enabling the service. With no feed at all the radio side behaves
exactly as it does without AIS installed.

The units are templated on the username, so `watchkeeper@pi` and
`watchkeeper@yourname` both work without editing paths.

> **One radio, one program.** An enabled service holds the dongle from power-on.
> `rtl_power`, `gqrx` and this program's own `--record` will all fail to open
> the device until you `sudo systemctl stop watchkeeper@$USER`.

### Optional: the nightly recycle

ONNX Runtime's CPU arena allocates and never gives memory back, so a busy board
climbs steadily over days. `nightly_recycle.py` restarts the receiver in the
small hours, but only when the log has been quiet long enough that nothing is
lost:

```cron
*/10 0-5 * * * root WATCHKEEPER_USER=pi /home/pi/venv_wx/bin/python /usr/local/bin/nightly_recycle.py
```

`--dry-run` reports the decision and changes nothing. Set `WATCHKEEPER_USER` —
under cron as root there is no login name for the script to infer.

The restart is not a plain `systemctl restart`. It stops the unit, waits six
seconds, resets the SDR over USB (`USBDEVFS_RESET`) and starts the unit again,
because a plain restart can race the dongle's USB endpoint and leave `rtl_sdr`
running, tuned and receiving nothing — no error, no exit, nothing in the log.
That happened once, at the stroke of a recycle, and the radio sat deaf for
nearly seven hours. Ninety seconds after the start the script reads `rtl_sdr`'s
CPU time from `/proc`; a wedged process has used none. If it has used none, the
script resets the dongle a second time, and if the radio is still dead it says
so in the log and leaves it for a person. The dongle is found by its USB ID,
`0bda:2838` (the RTL-SDR Blog V4); change `SDR_VID_PID` in the script for a
different one.

---

## Configuring it for where you are

Everything lives in `watchkeeper.toml` — you should never need to edit the
program. Start from `watchkeeper.example.toml`, which is the live configuration
from a working installation with the identifying values replaced. Name your
station, then define the channels you care about:

```toml
[radio]
station_name = "Radio Log"    # the title of the web page

[preset.marine]
center_hz = 156762500
mode = "nfm"
channels = [
  { name = "Ch09 Calling",    freq = 156450000 },
  { name = "Ch12 Port Ops",   freq = 156600000 },
  { name = "Ch16 Distress",   freq = 156800000, distress = true },
  { name = "Ch22A USCG Info", freq = 157100000 },
  { name = "ref-a", freq = 156237500, role = "reference" },
]
```

Two rules, both checked at startup:

1. Every channel must sit within about ±800 kHz of `center_hz`. The tuner rolls
   off near the edges of the 2.048 MHz window.
2. Put `center_hz` where no channel sits — the tuner leaks a DC spike there.

**Reference channels** (`role = "reference"`) are frequencies you expect to be
permanently silent. The program measures the noise floor on them to calibrate
every squelch threshold automatically, and raises an alarm if their power
collapses — which is what a disconnected antenna looks like.

Six presets ship as examples: three marine, two SoCal aviation, and one for
weather and AIS.

### How long things are kept

Two knobs, and only the first is the real policy:

```toml
[radio]
audio_hours  = 336      # a fortnight: how long a recording is kept
max_messages = 40000    # a ceiling on rows, whatever the clock says
```

`audio_hours` is the rule. It matches `TRACK_HOURS` in `ais_ingest.py`, so a
message, its recording and the AIS track beside it expire together.
`max_messages` is a backstop for a storm day rather than a retention setting —
and deliberately generous, because the written log costs almost nothing to keep
and the recordings are what take the space.

The age sweep exempts the newest 500 rows by id. A Pi has no real-time clock:
it boots with the last shutdown's time and NTP steps it later, so `started_at`
can be badly wrong for the first minutes of a boot, while id — being insertion
order — cannot jump.

### Surveying your location

Marine channel usage is intensely local. Before committing to a channel list,
look at what is actually busy where you are:

```bash
sudo systemctl stop watchkeeper@$USER          # release the radio first
rtl_power -f 156M:158M:6250 -g 30 -i 60 -e 2h scan.csv
```

> **A survey cannot tell traffic from interference.** In development, the two
> strongest "channels" in a two-hour marina survey turned out to be static.
> The tell was a suspiciously constant signal level and sub-two-second bursts.
> Listen to a candidate channel before you build a preset around it.

---

## Searching, correcting and exporting

### Search

`/search` reads the permanent `history` table, so it reaches every message ever
recorded — including the overwhelming majority whose audio was evicted from the
ring long ago. Matches are highlighted; rows whose WAV has gone say so rather
than offering a dead play button.

![Searching every transcript ever recorded, including messages whose audio is gone](docs/search.jpg)

### Correcting a transcript

Two layers of guessing produce what you read, and sometimes the result is wrong
in a way that matters — a vessel name, a channel number, a position. **Correct
text** turns each row into an editable field.

Corrections go in their own table and the original decode is kept beside the
new text, so the transcript the machine produced is never lost and you can
always see what was changed. They are keyed on the transmission's start time
and channel rather than on a row id, which is what lets a correction outlive
the ring eviction that removes the message it belongs to. There is no
authentication on the interface, so every correction is logged with the client
address and the text it replaced.

### Taking messages away

**Download multi** replaces the per-row download icons with checkboxes. Tick
what you want and you get one zip: the WAV and a text file for each clip, a
`summary.json` describing the selection, and a `transcript.html` that makes the
whole thing readable.

![An exported exchange: 94 transmissions of an overboard rescue, played back in order](docs/transcript_export.jpg)

Extract the folder, open the page, and the exchange plays back in order with
its transcripts. **Play all in sequence** runs it end to end, which is what
turns 48 minutes of a rescue into something you listen to rather than scrub
through. Corrected transcripts are marked, with the original decode one click
away. No server, no network, nothing installed.

Two things about it are deliberate. The page **cannot read `summary.json`** —
browsers block `fetch()` at `file://`, so the data is embedded when the zip is
built; the manifest still ships for anything that wants to parse it. And the
recordings are *referenced*, not inlined, so a 350 KB clip stays a file and the
page stays around 11 KB. The cost is that the page only works alongside its
folder.

Nothing in the zip carries the vessel name — it reads `Radio Log` in the page
header, in `summary.json` and in every text note — because this is the export
you hand to a marina or an insurer. The AI brief export is **not** share-safe
and is left alone deliberately: its `prompt.txt` holds the position the vessel
was at when the brief ran.

### The JSON export

![The export form: channel, time, content and row filters over a live match count](docs/export.jpg)

The form writes the query string for you and shows how many messages match
before you commit to downloading them. The URL it builds is a plain GET — copy
it and the same export runs from `curl` or a cron job.

### Seeing who has used it

Once you give the link to anyone else, `/usage` answers who opened it, by what
route, and when. It records addresses and request metadata only — never what
was read, and it never leaves the Pi.

The live log polls every three seconds, so one tab left open is about 29,000
requests a day. A row per request would cost a gigabyte a year on the card and
bury the answer under polling noise, so requests fold into **sessions**: one
row per address, rolled over after thirty minutes of silence, with page views
and downloads kept individually because there are few of them and each one is
deliberate.

Unique-addresses-per-day gets its own `(day, address)` stamp rather than being
derived from those sessions, because a tab left open across midnight is one
session but two days, and no query over sessions gets that right at both ends.

Each visit is classified by how it arrived — `lan`, `tailnet`, `funnel`,
`internet`, `local` — which is what makes the address worth anything, and what
decides whether the request may write. Tailscale terminates TLS and proxies to
loopback, so the real client comes from `X-Forwarded-For`; a direct tailnet
peer keeps its `100.64.0.0/10` address, which Python counts as private, so that
test has to run first or every tailnet visit reads as LAN.

That header is only believed when the request actually came through the proxy —
that is, from loopback — and the **last** value is taken, not the first. A
request made straight to `:8080` over the LAN carries an address we can see for
ourselves and has no business asserting one; a proxied request carries a header
Tailscale wrote. Proxies append, so the right-hand end is what our own proxy
observed and anything left of it was supplied by the caller. Read the first
value instead and anyone can write whatever address they like into your log, or
promote themselves to a route that is allowed to write. A proxied request
carrying no `X-Forwarded-For` at all is `unknown` rather than `tailnet`, because
at that point we genuinely cannot tell, and the benefit of the doubt should not
go to whoever we can see least.

Every client is called a **person or a machine**, and the badge says on hover
what that was based on. The strongest signal is what was asked for: a request
for `/.env` or `/.git/config` that answered 404 is not a browser. After that
comes the user agent, then whether anything was ever successfully loaded — a
client that collected nine bytes and left did not read your log. A **Show**
filter takes the machines out of every table at once, which matters more than
it sounds: on this receiver the scanners outnumber the people two to one.

**Every column sorts**, on the underlying value rather than the rendered text,
so `Served` puts 108 B below 5.9 MB instead of above it and `Last seen` orders
by timestamp instead of alphabetising "3h ago". Each table exports to CSV,
written through a real CSV writer because a user agent contains commas, and the
whole summary exports as JSON.

**City and country** come from a local DB-IP Lite database — nothing about who
visits is sent anywhere to find out — and the columns simply read `—` if you
have not installed one. Country is dependable; city is not, for exactly the
addresses you most want it for, since a phone resolves to wherever its carrier
hands off traffic.

You can put a name to an address, and the page tells you how much that name is
worth: a tailnet address is per-device and effectively permanent, a LAN address
can move with DHCP, and a funnel address changes as a phone changes network —
so a name there labels one visit, not one person. Naming an address also marks
it as a person, since you know something the heuristics do not.

It lives in its own database (`access.db`), because the receiver writes to the
log continuously and must never wait on a web request. Traffic older than
`access_log_days` is dropped; names are kept. Turn the whole thing off with
`access_log = false` under `[web]`, and point `geo_db` at a city database if
you want the location columns.

---

## AIS, DSC and the map

The radio tells you what was said. AIS tells you who was there. Putting the two
together is most of what makes this more useful than a scanner.

![The map in Vessels mode: every vessel under way as a heading arrow coloured by speed, one selected with her track drawn, and the side log tailing alongside](docs/map_vessels.jpg)

### Where the AIS comes from

`ais_ingest.py` reads NMEA 0183 sentences over the network — from a PredictWind
DataHub, a Signal K server, a dedicated receiver, anything that broadcasts
them — and maintains three stores:

| Table | Holds | Lifetime |
|---|---|---|
| `ais_targets` | the live picture: position, speed, course, type | dropped 2 h after last heard |
| `ais_vessel` | identity: MMSI, name, ship type | permanent |
| `ais_track` | position history, for drawing tracks and the replay | the rolling window |

The split matters. A vessel that goes quiet leaves `ais_targets` but is never
forgotten by `ais_vessel`, so when she reappears her name and type are known
immediately rather than waiting for her next static report, which can be
several minutes away.

Positions arrive as degrees × 10⁶ integers and speeds as knots × 10, exactly as
AIS transmits them, rather than being converted on the way in.

### Impossible fixes

Every field of an AIS position report can be individually legal and the report
still be nonsense: one observed case put a vessel making 7 kt on another
continent for a single report, with latitude, longitude, speed and course all
wrong together, and back on track two minutes later. A checksum that passes by
luck will do that, and nothing upstream can catch it because every value is in
range.

Tracks are therefore filtered **when read, not when written** — the recorded
data stays as it was received. Two tests: a fix outside home waters or stamped
in the future is dropped on its own; a fix is dropped for implied speed only
when dropping it *restores* a plausible speed between the fixes either side. A
genuine jump — a receiver restart, a long gap in reception — keeps every fix,
because there is no continuity to restore. Dropped fixes are counted and
reported, never silently discarded.

Measured against two days of real traffic, this rejects 2 fixes in 973,193.

### Matching transmissions to vessels

`ais_match.py` decides whether a transmission names a vessel that AIS can see.
This is harder than it sounds: vessels rarely repeat their name, transcripts
are imperfect, and many boats are called things like *Serenity* or *Liberty*
that occur constantly in ordinary speech.

The matcher works on several signals at once:

- **Rarity.** How often the name's words appear across every transcript ever
  recorded. A vessel called *Odyssey* needs less corroboration than one called
  *Pacific*.
- **Position in the sentence.** Names are addressed or announced at specific
  points — a preamble, a vocative — and a word in one of those places is doing
  something different from the same word mid-sentence.
- **Phonetic matching.** *MSC Shay* and *MSC Shea* are the same ship badly
  heard, and Soundex catches that where exact matching does not.
- **Prefixes.** *MV PACIFIC* and *PACIFIC* are the same vessel, but bare
  *Pacific* on its own is usually the ocean, so a two-word floor applies.
- **Calls to Traffic.** "Cat Express traffic" and "San Pedro Traffic, Cat
  Express" name a vessel by their shape. This matters most for the regulars,
  whose names stop being rare because they call in every day. An "uh" or
  "good morning" in front does not get in the way.
- **Explicit exceptions.** Place names that are also vessel names, and
  distinctive names that should always be tagged.

The deliberate bias is towards tagging: a wrong name is visible at a glance,
a missed hail is not.

When the radio is busy an older message can wait several minutes to be
transcribed, so the tagger looks back an hour. A message tagged late gets the
vessel's position from when it was said, taken from her track.

**Names are also repaired in the transcript itself.** The decoder has no idea
what ships exist, so *Pan Spirit* can come out as *Panny Spirit*. `asr_engines.py`
compares names against every vessel AIS has ever heard here, but only where
something anchors them: straight after a vessel type (*motor tanker …*, *tug …*),
or in an opening hail that says the name three times. It needs a clear winner,
and every repair is noted on the message with what was actually heard.

### DSC

`dsc_decode.py` decodes the digital selective calling traffic on Ch70. A DSC
exchange names two ships — sender and addressee — and both usually have
positions, so the calls are stored per vessel rather than per call and appear
in the log alongside the voice exchange that follows them.

This file is third-party, MIT-licensed; see `dsc_decode.LICENSE`.

### The map

Served at `/map`. Two modes, chosen with the toggle in the bar:

- **Messages** — tagged transmissions as pins, click one to read what was said
  around it.
- **Vessels** — every vessel currently moving, drawn as a heading arrow
  coloured by speed over ground. This is the default.

The timeline along the bottom scrubs the window chosen in the **Window**
dropdown, which runs from an hour out to a fortnight. Drag it and the fleet
moves to where it was at that moment, interpolated between recorded fixes;
press play and it runs at 60×. A vessel that stops partway through a replay
changes to the at-rest marker and stays on the chart, rather than vanishing as
though she had left the area. Positions for a scrubbed moment are computed
server-side, because the alternative — shipping every track to the browser — is
890 KB a day for no benefit.

A link that carries a moment sets the clock to it. Opening a link to a message
puts the timeline, and so the fleet and the tracks, at the time of that message,
as the **Sync Time** button does, instead of leaving the chart in the present
while the panel sits in the past. The linked message keeps its marker. Drag the
timeline away and the clock wins over the pinned message; clearing the scrub
pins it again.

Every message in the log, in the search results and on the context page also
carries a small radar icon beside its duration. It opens the map in a new tab at
that message's moment, on its channel, with the side list scrolled to it, so you
can see who was about when it was said — and it selects no vessel, tagged or not,
which is the vessel chip's job. A message older than the map's history has no
icon, because there would be nothing to draw; that limit is `MAP_MAX_HOURS` in
`webui.py` (two weeks at present), and the icon follows it if it changes.

Whale zones follow the clock. For each favourite boat you have labelled
"Whale Watcher", the map draws a band over any offshore stretch where she crawled
(under seven knots, at least two reports a minute or more apart) in the three
hours before the moment on screen, so a link or a scrub shows what was worth
chasing then, not just now. A zone appears once her second slow report arrives,
which at her usual reporting rate is a few minutes after she starts crawling.

Scrubbing and replay read each vessel's track by its key rather than scanning the
whole track table for a time range, which took the lookup from about 0.36 s to
about 0.03 s on a two-week table.

The map opens with one day of transmissions and tags rather than the fortnight,
which took the page from about 2 MB to a few hundred KB (the transcripts were 80%
of it, and the boat's uplink is slow). A wider window, a custom range, or a jump to
an older message fetches only the missing older slice from `/api/map_older` and
merges it in; a link to an older message gets enough history in the first response
to reach it. The side list therefore reaches back as far as the window, plus about
sixty messages per channel before it. `MAP_LOAD_H` sets the opening span.

The AIS page's long histories read each vessel's newest fix with a per-vessel key
lookup rather than a whole-table `GROUP BY` (1.4 s down to about 0.1 s for the
two-week view). Clicking a vessel's name on the AIS page opens the map centred on
her current position at about nine nautical miles across, rather than fitting her
whole track and this boat together, which could zoom out until she was a speck;
the fit button still frames everything.

Selecting a vessel draws her track, coloured by speed, with gaps in reception
drawn dashed rather than joined up as legs she did not sail.

**Measure** (desktop) drops a pin and reads the distance and true bearing to
the pointer, in nautical miles, or yards under a tenth of a mile. The pin is a
position rather than a pixel, so panning and zooming leave it on the water.

![Measuring: a pin dropped offshore and a dashed leg to the cursor, reading 15.2 nm at 188 degrees true](docs/map_measure.jpg)

**The side log** tails live: the newest 100 lines across all channels, with new
traffic appending as it arrives. The button at its top right opens a channel
list: tick any mix, tap **only** for one channel, or choose the selected
vessel's tagged traffic or nothing. The same popup has the log's no-speech and bleedover
choices and its readability and length sliders. All of it is remembered per
browser. Ch70
DSC starts unticked, because it is signalling rather than speech, but a DSC
distress or urgency call is shown in the ticked list whether or not its channel
is ticked. Clicking a pin holds the panel on that exchange; the live button
releases it.

**On a phone held sideways** the bar shrinks to one row and the messages sit
beside the map. A button on the map hides them.

**Custom vessel types.** AIS ship type is a code the vessel broadcasts about
herself, often missing and sometimes wrong, and it never says the thing you
actually want to know. Any pinned vessel's type can be replaced with your own
words — *Buddy boat*, *Harbour patrol* — from the AIS page. The broadcast type
is kept and shown on hover.

![The AIS page: favourites pinned at the top with their own type names, then every other target by distance](docs/ais_targets.jpg)

### Charts kept locally

NOAA's chart server draws every square when it is asked. Measured in December
2026, one 256-pixel square took 14–23 seconds at middle zooms, and nothing was
kept. `chart_tiles.py` sits in between: a saved square is served at once, a
missing one is fetched, shown and kept, and anything over 30 days old is
refreshed in the background. While a square is on its way the map shows an
enlargement of the nearest coarser one.

It works with no preparation, but the first look at anywhere is slow. To fill
your own area ahead of time, with the AIS ingest already knowing your position:

```bash
~/venv_wx/bin/python ~/chart_tiles.py seed --miles 150    # inside tmux
~/venv_wx/bin/python ~/chart_tiles.py status
```

150 miles took about ten hours and 318 MB here. The full radius is covered to
zoom 15, with tighter rings for the two closest zooms (60 and 25 miles). It can
be stopped and restarted; it skips what it has. Pillow is needed for seeding.

Guests on the public link get saved squares only, from a box around your
position rounded to a whole degree, so the cache does not give the boat away.
Outside the box their browser asks NOAA directly.

Satellite imagery is not stored: its terms do not allow it, so that layer
always needs a connection. **Charts here are not for navigation.**

### Keeping it current without melting the Pi

The map used to be a photograph: its data was inlined when the page was served
and never refreshed. Simply re-fetching on a timer was not an option — a full
payload measures 5.9 MB and 360 ms on a Pi already running ten software
receivers, and the web side competing for CPU is exactly what makes the DSP
drop frames.

So the page polls a watermark endpoint — two `MAX()` queries, 0.3 ms — every
ten seconds, and only when something has actually changed does it fetch a
delta containing just the vessels that reported and the transcripts that are
new. In the quiet case that is about 0.003% of one core. Polling stops while
the replay is running, while the clock is parked in the past, and while the
tab is hidden.

### Our own boat

The boat is a purple dot with a white ring: no other mark uses purple (vessels
run red to green, the interface is cyan, this device is blue). While she is
moving faster than half a knot a course line runs ahead of the dot, taken from
the GPS's own course over ground and lengthening with speed up to 15 knots. The
ingest keeps that speed and course beside the position in `ais_self`, read from
the RMC sentence.

Her position rides on the same ten-second tick as the watermarks, so the dot
moves without a refresh. A boat that is moving and hearing nobody changes
neither watermark, which is why the dot used to stay where the page opened it.
Connections that may not see her position never receive it.

The crosshair button under the zoom controls keeps the map centred on her. It
leaves the zoom alone, turns amber if you pan away (tap it to re-centre), and
the fit-all button turns it off. It is off by default.

---

## The AI brief (optional, and not offline)

There is one feature that breaks the no-cloud rule, and it is off unless you
configure it. `/brief` sends the last several hours of transcripts — **and the
vessel's position** — to a third-party language model
and asks for a safety summary: what is active, what is within 100 nm, what the
weather is doing. It supports any OpenAI-compatible endpoint and Google's
Gemini, and the API key lives in a file beside `webui.py` that is not tracked
by this repository.

Decide deliberately. It is useful after a night at anchor, and it ships your
position and your received traffic off the boat every time it runs.

![The traffic brief: a decision section first, then the traffic it came from](docs/ai_brief.jpg)

[**An example brief**](docs/brief_example.html) is included with the
documentation — a real one from a November morning, position rounded. It is
worth a look before deciding whether this feature is for you: the decision
section comes first, every claim links back to the transmission behind it, and
traffic that was later cancelled is listed under *ignore* with the
cancellation linked rather than quietly dropped.

The brief opens with what the model thinks you should do about today — avoid,
watch, ignore — and only then gives you the traffic behind it, so the part you
act on is not buried under a table. Everything in the tables links back to a
recording.

`export_query` under `[ai]` decides what it is given, and it names no channel
by default, which both ends read as *every* channel: the API leaves the filter
unset and the page selects all of them. Narrowing it to 16 and 22A costs fewer
tokens and misses what the working channels are saying.

Set `price_in_per_mtok` and `price_out_per_mtok` and each brief reports what it
cost. Input and output are priced separately by every provider worth using and
the token counts are recorded separately, so this is arithmetic rather than a
blended guess — on a short run here, pricing off the total instead of the two
parts came out 18% low. There is deliberately no default: providers price
differently, rates change, and a stale number with a dollar sign on it is worse
than no number. The cost is worked out when the brief **runs** and stored with
it, so changing the rates later cannot restate what an old brief cost.

Three things about it are worth knowing before you turn it on:

- **It is a reading aid for the log, not a source of truth.** Two layers of
  guessing sit on top of each other — the decoder decides what was said, the
  model decides what it meant — and the second cannot repair the first. Every
  incident in a brief links back to the recording it came from. That link is
  the point of the feature.
- **Transcripts are untrusted input.** Anyone with a VHF transmitter can put
  text in front of that model. The prompt tells it to treat transcripts as data
  and never as instructions, and the HTML that comes back is stripped of
  scripts, iframes and inline event handlers before any browser renders it.
- **A brief is a snapshot.** It does not update, and a cancellation broadcast
  five minutes after it ran will not appear in it.

**Export brief** packages a run for someone who was not there: the exact prompt
that was sent, the HTML as rendered, the traffic JSON the model was given, the
KML of any placemarks, and a `summary.json` with the model, filters, timings
and token count. It is also the honest way to show a brief to anyone — the
prompt and the input travel with the output.

`brief_prompt.txt` is read from disk on every run, so editing it changes the
next brief with no restart. It ships describing a 38-foot sailing catamaran;
change that first line to your own boat, and put your vessel name in
`vessel_name` under `[ai]` if you want the brief to tell you whether you were
called.

Saved briefs live in `~/watchkeeper/briefs/`. That directory is a movement
history — transcripts plus where the boat was each time — and is ignored by
git for that reason.

---

## How it works, briefly

```
RTL-SDR ─► 2.048 MSPS I/Q ─► polyphase channelizer ─► N × 16 kHz audio
                                                          │
                              per-channel squelch ◄────────┤
                                                          ▼
                                            WAV (tmpfs)
                                                 │
                                    Parakeet (every clip)
                                                 │
                            medium.en (only what Parakeet missed)
                                                 ▼
                                             SQLite ─► web interface
```

The decimation chain is 2.048 MHz → 128 kHz → 32 kHz IF → 16 kHz audio, with
each channel mixed down by an oscillator computed once and reused, which is why
channel offsets must be whole multiples of 4 Hz.

Squelch is two entirely different problems. On **AM** it compares carrier power
against a calibrated floor. On **FM** that does not work at all: the capture
effect means demodulated audio comes out at the same level whether or not a
carrier is present. FM squelch instead measures high-frequency noise on the
discriminator output — about 0.86 when idle, near zero with a carrier — which
is amplitude-independent and far more reliable.

Three tables back the database. `messages` is a fixed-size ring holding what is
still playable; `history` is permanent, survives `refresh.sh` and reboots, and
carries the receive-chain and decoder columns — gain, real-time factor, SoC
temperature, noise floor — that make a bad hour diagnosable afterwards;
`corrections` holds what you typed by hand. Search and export both read
`history`, which is why they reach messages whose audio is long gone.

AIS runs alongside rather than through any of this. `ais_ingest.py` is its own
service reading NMEA over the network into `ais.db` and the track store, and
the web interface joins the two worlds at read time — which is why the radio
keeps working perfectly well with no AIS feed at all, and why the AIS picture
survives a receiver restart.

The documentation comes in two halves. `docs.html` is the user's manual
— what the log shows you, the map, the AIS page, searching, exporting and the
brief, with screenshots — served at `/docs` and linked from the settings panel
of every page. `internals.html` is the technical manual, served at
`/internals` and linked from the foot of the user's manual: the signal path,
the two decoders, the hallucination filters, the quality score, the thermal
governor, the AIS stores, the matcher, the CLI, routine administration and
troubleshooting.

---

## Honest limitations

- **Transcripts are a convenience, not a record.** They come from speech models
  working on noisy radio audio and are sometimes wrong in ways that read
  perfectly well. Every message can be played back, and on anything that matters
  you should listen. The design consistently prefers a garbled transcript over a
  plausible invented one.
- **Reception governs everything.** See the antenna section above.
- **It hears things you will not.** Not because the radio is deaf — because a
  decoder is better than an ear at pulling speech out of hash. In a measured
  two-hour window on Ch16, of 55 transmissions only three were faint enough
  for a marine squelch to have stayed shut. Twelve more arrived *louder* than
  the normaliser's target with an SNR under 6 dB: a level-gated squelch opens
  on those, so they came out of the speaker as noise and were dismissed, while
  the transcriber got usable words out of the same audio. If the log shows
  traffic you do not remember hearing, that is the usual reason.
- **The receiver is deaf while your own VHF transmits.** If the antenna is
  shared through a T/R switch, every transmission from this vessel takes the
  antenna away for its duration — on all channels at once, not just the one in
  use. Your own calls never appear in the log, and neither does anything else
  that was on the air at that moment. Nothing marks the gap, so a stretch that
  looks improbably quiet may just be a stretch when somebody aboard was on the
  radio.
- **Recordings live in RAM and do not survive a reboot.** This is deliberate —
  audio is about 1.25 MB/min against roughly 10 KB/min of database, so putting
  it on tmpfs removes ~99% of the writes to the SD card. The transcript is
  permanent; the audio is not, and three things remove it: eviction past
  `max_messages`, a reboot, and `refresh.sh`.
- **One dongle, one 2 MHz window.** You cannot watch marine and aviation at the
  same time without a second receiver.
- **Digital traffic is not decoded.** AIS and any DSC or digital voice on the
  band will be captured as noise. There is a `wx` preset that captures AIS audio
  but it does not decode it.
- **No authentication, and reading is not gated at all.** Anyone who can reach
  the interface can read every transcript, play every recording and see the
  receiver's position. Keep it on a private network or behind Tailscale; do not
  port-forward it.
  **Writing is gated by route.** Corrections, address names and brief runs are
  refused over the public funnel, and over anything else the receiver cannot
  positively identify as local, LAN or tailnet; `funnel_writes = true` under
  `[web]` opts back out. Within those networks the writes are still
  unauthenticated, and the log of who changed what is the only control there
  is.
  **The funnel hostname is not a secret.** Tailscale obtains a certificate for
  it, every certificate issued is published in Certificate Transparency logs,
  and scanners watch those logs. Expect to be found within hours of switching
  the funnel on, whether or not you have given anyone the address — this
  receiver was, repeatedly. A `robots.txt` asks the crawlers that honour it to
  stay out; nothing deters the rest, which is why nothing behind the door is
  the only defence that counts.

## Repository layout

| Path | What it is |
|---|---|
| `watchkeeper.py` | The receiver: DSP, squelch, recording, scheduling, storage |
| `asr_engines.py` | The two-pass transcription layer: Parakeet, `medium.en`, and the rules that decide which clip gets which |
| `words.txt` | Your own list of words the decoder gets wrong |
| `reword.py` | Applies `words.txt`, and any missing vessel tags, to messages already in the log |
| `webui.py` | The web interface — standard library only, no framework |
| `chart_tiles.py` | The local store of NOAA chart squares, and the command that fills it |
| `nws_text.py` | Downloads the official weather texts and pairs them with the broadcasts that read them |
| `ais_ingest.py` | AIS reception: NMEA in, the target, vessel and track stores out |
| `ais_decode.py` | The AIS message decoder `ais_ingest.py` reads NMEA with: types 1/2/3 and 18/19 for position, 5 and 24 for name and ship type |
| `ais_match.py` | Matching transmissions to vessels by name |
| `dsc_decode.py` | Ch70 DSC decoding. Third-party, MIT — see `dsc_decode.LICENSE` |
| `watchkeeper.example.toml` | A real configuration with the identifying values replaced. Copy to `watchkeeper.toml`, which is not tracked. |
| `brief_prompt.txt` | The prompt the AI brief sends. Read at run time — edit it and the next brief uses it. |
| `docs.html` | The user's manual, served at `/docs` — what the log shows, the map, the AIS page, export and the brief |
| `internals.html` | The technical manual, served at `/internals` — signal path, decoders, AIS, configuration |
| `docs/` | The user manual's screenshots |
| `strip_c2pa.py` | Removes provenance blocks from a screenshot before it is published, losslessly |
| `nightly_recycle.py` | Optional: restarts the receiver when memory is high and the log is idle |
| `test_dsp.py` | DSP test suite — run after any change to the signal path |
| `test_nws.py` | Tests for pairing broadcasts with official texts |
| `systemd/` | Templated units for running at boot, including the optional AIS ingest |
| `refresh.sh` | Wipes the log and recordings for a clean test |

`webui.py` is self-contained: the pages it serves and the brief's client
library are embedded in it rather than loaded from disk, so there is one file
to copy and nothing to go missing at run time. `brief_prompt.txt` is the
deliberate exception, because it is the thing you will want to change most
often.

**Not in this repository, by design:** `watchkeeper.toml`, any `*key*.txt`,
the database, the recordings, and `~/watchkeeper/briefs/`. See `.gitignore`.

## Contributing

Issues and pull requests welcome, particularly:

- Presets for other regions — if you have surveyed your area and know which
  channels are genuinely busy, that is useful to others.
- Reception reports. The relationship between antenna setup and transcription
  quality is the most valuable thing to document, and one boat is a small
  sample.

Run `python3 test_dsp.py` before submitting anything that touches the signal
path; it should end `all DSP tests passed`.

## License

Public domain — see [LICENSE](LICENSE). The author claims no copyright
in this software; do what you like with it.

One exception: `dsc_decode.py` is third-party and MIT-licensed, and
keeps its own notice in `dsc_decode.LICENSE`.

Built with [onnx-asr](https://github.com/istupakov/onnx-asr),
[faster-whisper](https://github.com/SYSTRAN/faster-whisper) and
[librtlsdr](https://github.com/librtlsdr/librtlsdr). Not affiliated with, or
endorsed by, any marine authority. **Receive only — always keep a proper watch.**
