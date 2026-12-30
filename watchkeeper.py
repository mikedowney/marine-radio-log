#!/usr/bin/env python3
"""
Watchkeeper
===========

Receives several VHF/UHF channels simultaneously from a single RTL-SDR capture,
gates each one on carrier presence, segments transmissions into discrete
messages, transcribes them with faster-whisper, and stores each message as a
row in SQLite alongside a WAV file of exactly that transmission.

Design notes
------------
* No scanning. One wide capture (default 2.048 MSPS) covers every channel in
  the preset, so a Ch 16 hail is never missed because we were parked on 22A.
* Audio is the source of truth. The WAV and the database row are written the
  moment a transmission ends. Transcription happens afterwards and updates the
  row. If the transcriber falls behind, crashes, or produces garbage, you still
  have the recording and an entry in the list.
* Demodulation is a property of the preset, not of the program. Aviation
  channels are AM, marine and weather are narrowband FM, and each mode brings
  its own squelch discriminator. Moving from one band to another is a config
  change.
* Squelch is never done on audio level. In AM it is carrier power; in FM it is
  high-frequency noise in the discriminator, because an unsquelched FM
  discriminator outputs *loud* hiss when no carrier is present.
* Timestamps come from a sample counter, not wall clock at processing time, so
  they reflect when the transmission actually happened.

Dependencies: numpy, scipy, soundfile, faster-whisper
External:     rtl_sdr (rtl-sdr package)
"""

import argparse
import json
import collections
import concurrent.futures
import glob
import logging
import os
import queue
import math
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import tomllib
import time
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta

import numpy as np
import soundfile as sf
from scipy.fft import fft as _fft
from scipy.ndimage import minimum_filter1d, uniform_filter1d
from scipy.signal import firwin, lfilter, lfilter_zi, upfirdn

# ============================== Configuration ==============================

BASE_DIR = os.path.expanduser("~/watchkeeper")
AUDIO_DIR = os.path.join(BASE_DIR, "audio")
DB_PATH = os.path.join(BASE_DIR, "watchkeeper.db")

# Shown as the title of the web interface and at the head of exported
# transcripts. Set station_name in [radio] to your vessel or station name.
STATION_NAME = "Radio Log"

# Where the receiver is, in decimal degrees, used to decide which positions
# mentioned in a transcript are near enough to be worth a map link. Leave at
# None to disable position links entirely.
HOME_LAT = None
HOME_LON = None
COORD_MAX_NM = 500.0

# A URL returning the vessel's position as JSON, polled in the background so
# the figures above track the boat instead of being edited by hand. Signal K
# serves exactly this shape:
#
#   http://<cerbo>:3000/signalk/v1/api/vessels/self/navigation/position
#
# A live fix always wins over HOME_LAT/HOME_LON, which stay as the fallback
# for when the source is unreachable.
HOME_SOURCE = None
HOME_REFRESH_S = 300.0

SDR_SAMPLE_RATE = 2_048_000      # Hz, complex
SDR_GAIN = "36.4"                # dB; "0" selects the tuner's own AGC
SDR_PPM = "0"                    # crystal error correction
SDR_DEVICE_INDEX = "0"

CHUNK_SECONDS = 0.25             # capture granularity

# Decimation chain: 2.048 MHz -> /16 -> 128 kHz -> /4 -> 32 kHz -> /2 -> 16 kHz
DECIM_STAGE1 = 16
DECIM_STAGE2 = 4
IF_RATE = SDR_SAMPLE_RATE // (DECIM_STAGE1 * DECIM_STAGE2)   # 32000
AUDIO_RATE = IF_RATE // 2                                     # 16000

FM_MAX_DEVIATION = 5000.0        # Hz, narrowband FM
DEEMPHASIS_TAU = 75e-6           # seconds; see note in README section below

# --- AM squelch ---
# AM channels are keyed only while someone is talking, so carrier power is the
# right discriminator and the continuous-carrier problem that forced the FM
# noise squelch does not arise here.
#
# AM_SQUELCH_DBFS is an absolute floor in this program's own dBFS scale, which
# is NOT the same scale gqrx reports: different filter bandwidth and gain
# staging. Treat it as a guard rail. The threshold that normally decides is
# AM_OPEN_MARGIN_DB above the noise floor measured on the reference channels.
AM_SQUELCH_DBFS = -50.0
AM_OPEN_MARGIN_DB = 8.0
AM_CLOSE_MARGIN_DB = 5.0
AM_HANG_S = 0.6                  # ride through a brief unkey or dropout
# The AM detector divides the envelope by a tracked carrier level. That tracker
# must rise almost instantly when a transmitter keys up and fall slowly
# afterwards: a symmetric time constant leaves the divisor at the noise floor
# for its whole duration after the carrier appears, producing a loud click at
# the start of every message.
# Measured against a carrier keying up 20 dB above the floor: a symmetric 30 ms
# tracker leaves a +18.6 dB click, 2 ms attack leaves +8.5 dB, 0.5 ms leaves
# +3.3 dB. Faster than that buys almost nothing and starts to cost tracker
# resolution.
AM_ATTACK_S = 0.0005             # rise to meet a new carrier
AM_RELEASE_S = 0.060             # fall back afterwards
AM_TRACK_MS = 0.5                # tracker resolution
# Carrier detection is near instantaneous, so AM needs far less lead-in than a
# speech gate does. Every millisecond of preroll or tail is un-modulated
# carrier-free noise that the AGC amplifies to full scale.
AM_PREROLL_S = 0.12
AM_TAIL_KEEP_S = 0.12
# Never let the AGC divide by less than this multiple of the measured noise
# amplitude. Without a floor, a segment containing only noise is normalised to
# full scale, which is exactly what a squelch tail sounds like.
AM_AGC_FLOOR_MULT = 2.5
FADE_MS = 40                     # raised-cosine fade at both ends of a clip
# Top of the AM audio passband. Measured S/N on real airband captures is flat
# with frequency, so narrowing this removes noise and speech in equal measure:
# it sounds much cleaner without recovering any words. Purely a taste and
# hiss-tolerance setting, and the quieter settings are not the better ones:
# intelligibility keeps improving above 2000 Hz because that is where the
# consonants live. gqrx AM "narrow" is roughly equivalent to 1500.
AM_AUDIO_HI = 2700
# Same setting for the FM path. FM noise before de-emphasis rises with
# frequency, so narrowing here can help more than it does in AM -- though on
# this receiver the measured noise came out flat, meaning de-emphasis is
# already matched and the gain from narrowing is only proportional to
# bandwidth.
FM_AUDIO_HI = 3600

# --- Squelch / segmentation ---
# Carrier detection uses the classic FM noise squelch: an unmodulated
# discriminator fed no carrier outputs random phase, which is broadband hiss.
# Measuring energy ABOVE the voice band gives a metric that is near 1.2 with no
# carrier and collapses toward 0 when one appears -- and, crucially, is an
# absolute figure independent of signal strength or tuner gain. Comparing power
# to a tracked noise floor cannot work for a continuously-keyed transmitter
# such as NOAA, because the floor primes itself at carrier level.
GATE_FRAME_MS = 10
NOISE_BAND_HZ = 5000             # discriminator energy above this = no carrier
CARRIER_OPEN_NOISE = 0.55        # below this: carrier present
CARRIER_CLOSE_NOISE = 0.75       # above this: carrier gone (hysteresis)
CARRIER_HANG_S = 0.5             # ride through brief dropouts
# Audio kept after the carrier is lost. The hang above is for DECIDING when a
# transmission has ended; this is what ends up in the recording. They are not
# the same thing: an FM discriminator with no carrier outputs full-scale noise,
# so every millisecond of hang that reaches the file is a burst of static --
# which Whisper duly transcribes as "BANG!".
CARRIER_TAIL_KEEP_S = 0.05

# Second stage. Within a carrier, split on silence so a continuously-keyed
# station is broken at natural pauses instead of running to MAX_MESSAGE_S.
# The threshold is anchored to an absolute level rather than being primed from
# the signal, because on marine VHF the carrier and the speech arrive in the
# same frame -- a self-priming floor would calibrate itself to the voice it is
# supposed to detect. Demodulated audio is scaled so full deviation is 1.0, so
# an absolute floor is meaningful independent of RF signal strength.
# Measured against a live NOAA broadcast: speech sits near -13 dB and pauses
# fall to -28..-38 dB, so the boundary belongs around -23 dB. That puts the
# open threshold at -22.9 dB and close at -27.0 dB.
SPEECH_ABS_THRESHOLD = 0.025
SPEECH_OPEN_MARGIN_DB = 9.0
SPEECH_CLOSE_MARGIN_DB = 5.0
# Long enough to ride through pauses inside a sentence, short enough to split a
# continuously-keyed station at section boundaries. Run --monitor and read the
# reported gap percentiles to check this against your own stations.
SPLIT_SILENCE_S = 1.2            # quiet time that ends a message
# Whisper pads every clip to a 30 s encoder window, so a 2 s message costs as
# much CPU as a 12 s one and transcribes far worse for lack of context. Never
# split a continuous station below this length: wait for the first pause after
# it instead. A transmission that ends on its own (carrier drops) is unaffected.
TARGET_MESSAGE_S = 10.0

# --- Automatic squelch calibration ---
# Reference channels are parked on unallocated interstitial frequencies, so
# they see the same front end and the same band conditions as the real
# channels but should never contain a signal. Their idle noise reading gives a
# measured baseline for the carrier thresholds, replacing a hardcoded constant.
CALIBRATION_SECONDS = 20.0
NOMINAL_IDLE_NOISE = 0.86        # what the metric reads on pure noise

# Spectral flatness endpoints for the readability score. Measured, not
# guessed: clean aviation voice reads 0.108, marine voice under heavy noise
# 0.29-0.32, and white noise 0.565.
FLATNESS_SPEECH = 0.05
FLATNESS_NOISE = 0.55

# Pre-transcription gate. The encoder always processes one padded 30-second
# window, so a 1-second clip costs nearly as much to decode as a 25-second one
# -- which makes skipping the hopeless ones worth real CPU and real heat.
#
# Both are OFF at 0. The audio and the database row are kept either way; only
# the decode is skipped, so nothing disappears from the log and a gated clip
# can still be played back or re-transcribed later.
#
# Set from listening, not from statistics: on this boat, clips scoring below
# about 55 are unintelligible on replay, so any text Whisper produces for them
# is invention rather than transcription. Discarding that is the point of the
# gate, not its cost.
# Thermal time series. 0 in either disables that half.
#
# 10 s because the SoC moves faster than that: the governor polls every 2 s,
# a single decode runs 10-30 s, and at 30 s a burst that drove the chip from
# 65 to 80 and back could land entirely between two samples. The cost is one
# small INSERT every ten seconds -- about 8,600 rows a day, 60,000 and roughly
# 3 MB a week -- which is negligible beside the database writes already
# happening, and nothing beside the audio that tmpfs is keeping off the card.
BAND_WATCH = True                # measure every channel's power; see BandWatch
THERMAL_SAMPLE_S = 10.0          # seconds between temperature samples
THERMAL_HISTORY_DAYS = 7.0       # samples older than this are dropped

MIN_TRANSCRIBE_QUALITY = 0.0     # readability below which the decode is skipped
MIN_TRANSCRIBE_S = 0.0           # clips shorter than this are mic pops
# Channel names exempt from both gates, for a channel where a hopeless decode
# is still worth attempting. Empty by default: the recording is kept
# regardless, and an unintelligible clip does not become intelligible by being
# fed to Whisper.
ALWAYS_TRANSCRIBE = []

# Channels eligible for the decoder at all. Empty means every voice channel,
# which is the original behaviour. Naming channels here is the blunt
# instrument for heat: on 3 Oct, Ch09 and Ch12 were 87% of messages and the
# two channels actually watched -- Ch16 and Ch22A -- were 13%. Spending the
# whole decode budget on the 13% is the better trade while the thermal
# ceiling is the binding constraint.
#
# NOTHING IS LOST BY EXCLUDING A CHANNEL. The message is still recorded,
# still in the log, still playable; it shows as "not transcribed" with the
# reason. Re-add a channel and new traffic decodes again immediately.
TRANSCRIBE_CHANNELS = []

# Readability above which a transcript is never discarded outright, only
# trimmed. Repetition heuristics work on text and cannot tell a Coast Guard
# station identifying itself three times -- which is correct radio procedure --
# from a decoder stuck on a phrase. The audio can.
#
# 65 came from aviation clips, where real speech scored 72-95 and invented text
# 47-52. On marine FM the whole scale is compressed -- nothing scores below
# about 40, because discriminator noise is less spectrally flat than the white
# noise FLATNESS_NOISE was calibrated against -- so 65 sits far higher in the
# real distribution than it did there.
#
# On 27 Sep a naval securite broadcast scored 64 and was discarded by one
# point: audible, correctly decoded, and thrown away because the speaker
# repeated himself three times as the procedure requires. 60 keeps a margin
# over min_transcribe_quality, which listening has put at 55.
#
# This must stay ABOVE min_transcribe_quality. Below it the guard is dead
# code: nothing that fails it ever reaches the decoder to be guarded.
KEEP_ABOVE_QUALITY = 60.0
# Thresholds are stored as fractions of the measured idle value so they scale
# with whatever the reference actually reports.
OPEN_FRACTION = CARRIER_OPEN_NOISE / NOMINAL_IDLE_NOISE
CLOSE_FRACTION = CARRIER_CLOSE_NOISE / NOMINAL_IDLE_NOISE
# A reference reading outside this range means the reference is not seeing
# clean noise -- something is transmitting on it, or the front end is broken.
# Calibrating from that would deafen the receiver, so we refuse and keep the
# defaults.
REF_NOISE_SANE = (0.45, 1.60)
# Change in reference noise power that suggests the antenna path changed.
ANTENNA_ALARM_DB = 6.0

PREROLL_S = 0.4                  # audio kept before the gate opened
TAIL_KEEP_S = 0.3                # audio kept after the signal drops
MIN_MESSAGE_S = 0.7              # shorter bursts are discarded as clicks
# Discard a completed message whose mean carrier-to-noise over its whole
# duration falls below this, in dB. 0 disables the check.
#
# This is a better filter than raising open_margin_db, which judges the entire
# transmission on the instant of key-up: a strong onset followed by a weak,
# garbled body passes that test and fails this one. It also leaves the squelch
# free to catch weak signals, which matters if the same code is ever pointed at
# a distress channel.
MIN_SNR_DB = 0.0
# Matches Whisper's 30 s encoder window. A longer clip needs a second full
# encoder pass for no gain in accuracy: measured 22-32 s to decode a 60 s clip
# against 7-13 s for a 20-25 s one.
MAX_MESSAGE_S = 30.0             # force-close a stuck or continuous transmitter

# Output level. RMS targeting rather than peak, because a single static crack
# at the start of a transmission would otherwise set the scale for the whole
# message and leave the speech too quiet. The gain cap stops a near-silent clip
# from being amplified into noise.
TARGET_RMS = 0.1                 # about -20 dBFS
# Raising TARGET_RMS without raising this too makes quiet clips WORSE, not
# better: they are the ones already pinned at the cap, so a higher target
# simply moves further out of their reach while loud clips all get louder.
# Move the two together unless you specifically mean to widen the spread.
MAX_NORM_GAIN_DB = 20.0
# Output ceiling, expressed as a crest factor over TARGET_RMS rather than as a
# fraction of full scale. Measured speech crest after normalisation is about
# 3.6, so 4.0 sits just above real speech peaks: transients are pulled down to
# roughly +5 dB over the body while nothing spoken is touched. A ceiling set
# against full scale instead leaves the transient 12 dB up, which still bangs.
LIMITER_CREST = 4.0
LIMITER_LOOKAHEAD_S = 0.005      # gain starts easing down before the peak lands

# --- Decoders ---
# The primary decoder is a transducer run through onnx-asr: variable-length
# input, so a 3 s clip costs 3 s of encoder rather than a padded 30 s window,
# and no mechanism for generating text after the audio ends.
PRIMARY_MODEL = "nemo-parakeet-tdt-0.6b-v2"
PRIMARY_QUANT = "int8"
# A plain directory holding the model and its external .data file. Needed for
# the unquantised weights, which the Hugging Face cache cannot serve directly.
# Empty means the normal cache path, which is correct for int8.
PRIMARY_MODEL_PATH = ""
# Cut this much off each end of a clip and pad each end with silence
# before decoding. Parakeet drops the opening of a transmission when
# either edge is abrupt; treating both ends recovered the proword and
# all three station IDs on row 19454, where the front alone did not.
# Head and tail are separate: a squelch burst at the start, a cut-off
# decay at the end. Set any to 0 to disable. Evidence is one clip.
# Measure the squelch noise at each end of every recording and cut just that.
# The fixed trims below are used only when this is off.
EDGE_MEASURE = True
EDGE_HEAD_TRIM_MS = 400.0
EDGE_HEAD_PAD_MS = 1000.0
EDGE_TAIL_TRIM_MS = 400.0
EDGE_TAIL_PAD_MS = 1000.0
# The edge treatment helps most clips and collapses a few. When a
# decode comes back implausibly sparse -- under RETRY_MIN_CPS
# characters per second, on a clip at least RETRY_MIN_S long -- the
# raw audio is decoded too and kept if it is RETRY_GAIN times longer.
# Good decodes run 10-17 chars/s; the known failures sat at 3.2.
# Set RETRY_MIN_CPS to 0 to disable.
RETRY_MIN_S = 12.0
RETRY_MIN_CPS = 6.0
RETRY_GAIN = 1.5

# Staged re-rolling of a suspect primary decode. See patch_reroll.py.
REROLL = True
REROLL_MIN_CPS = 10.0        # below this many chars/s, re-roll
REROLL_MARGIN = 1.5          # an alternative must be this much longer, in words
REROLL_MAX_COMPRESS = 3.0    # above this it is a loop, not a transcript
REROLL_MIN_S = 4.0           # short clips are legitimately sparse
REROLL_SHORT_QUALITY = 75.0  # clear clips that gave a word or nothing: look again
# Encoder activations are quadratic in input length: a 373 s broadcast cost
# 3.2 GB and was OOM-killed on an 8 GB Pi. Longer clips are split at the
# quietest point near the boundary so a spoken coordinate is not cut in half.
PRIMARY_CHUNK_S = 30.0

# The second pass. Better than the primary at coordinate digits -- 4 clear
# wins to 1 over the clips with hand transcripts -- and worse at everything
# else, so it supplies the coordinate and never the transcript, except where
# the primary returned nothing at all.
SECOND_MODEL = ""                # "" means fall back to MODEL_SIZE
SECOND_IDLE_RELEASE_S = 900.0    # unload after this long unused; 0 keeps it
SECOND_PASS_ON_EMPTY = True      # also run it when the primary heard nothing
# Readability floor for that empty-result pass, NOT the discard threshold.
# KEEP_ABOVE_QUALITY is 60, and real traffic on this receiver scores below
# it -- a Securite broadcast measured 47.6, two clips in the bench set 58.1
# and 49.2 -- so gating on it would skip the second pass on exactly the
# transmissions worth recovering. The pass costs about 290 s across 80
# clips, so the default is 0: always look. Its output is still marked low.
SECOND_PASS_MIN_QUALITY = 0.0

# --- Whisper (the second pass) ---
MODEL_SIZE = "small.en"
CPU_THREADS = 2
# Decoder cost, not encoder cost, is what varies between clips: the encoder
# always processes one padded 30 s window, so a 2 s message costs the same
# there as a 25 s one. These two settings are what make a bad clip expensive.
#
# beam_size 1 is greedy decoding, roughly half the decoder work of 2.
#
# Each extra temperature is a COMPLETE re-decode, triggered when the
# compression-ratio or log-prob check fails. On noisy audio that happens often,
# so a three-entry ladder means a bad clip can cost three full passes. Keep the
# ladder short when messages arrive faster than they can be transcribed.
BEAM_SIZE = 2
WHISPER_TEMPERATURES = [0.0, 0.2, 0.4]

# Used ONLY to re-decode a clip whose first pass collapsed into a repetition
# loop ("ATCG ATCG ATCG ATCG"). The ladder above is what normally escapes a
# loop -- a looping transcript always fails the compression-ratio check, which
# triggers the next temperature -- so a preset that sets temperatures = [0.0]
# to cap decode time has no way out and loses the transmission entirely.
#
# Retrying here instead costs a second pass only on clips that would otherwise
# be discarded whole, rather than on every marginal clip, which is what made
# the full ladder expensive. Set to [] to disable the salvage.
LOOP_RETRY_TEMPERATURES = [0.4, 0.6, 0.8]
COMPRESSION_RATIO_THRESHOLD = 2.4
# Prompts are per preset. A prompt primes the decoder's vocabulary, so the
# weather-radio terms below would actively mislead it on Ch 16, where nobody
# says "coastal flood advisory" and half the traffic is procedure words.
WX_PROMPT = (
    "National Weather Service coastal waters forecast, NOAA weather radio "
    "station KWO37, small craft advisory, coastal flood advisory, high surf "
    "advisory, rip current risk, surf heights, south swell, west swell, "
    "high tide, low tide, feet, Pacific Daylight Time, sea temperature, "
    "air temperature, watches warnings and advisories, knots, wave height."
)

MARINE_PROMPT = (
    "Securite securite securite, pan pan, mayday, this is the United States "
    "Coast Guard Sector Los Angeles Long Beach, Coast Guard Sector San "
    "Diego, all stations all stations, "
    "vessel traffic service, motor vessel, sailing vessel, tug and tow, "
    "switch and answer channel one six, channel two two alpha, channel "
    "one three, bridge to bridge, inbound, outbound, Angels Gate, Queens "
    "Gate, Long Beach Pilot, over, out, roger, wilco, say again, standing by."
)

# Default used by the benchmark harness when no preset is in play.
INITIAL_PROMPT = WX_PROMPT

# Confidence thresholds for flagging a transcript as unreliable. These are the
# defence against confidently-wrong output: Whisper reports how certain it was,
# and anything past these is shown as "(unclear)" rather than presented as
# fact. Tighten them (a less negative logprob, a lower no-speech figure) to
# have more marginal transcripts flagged.
LOW_CONF_AVG_LOGPROB = -1.0
LOW_CONF_NO_SPEECH = 0.60

# Whisper's own gatekeepers. VAD_FILTER runs Silero ahead of the decoder and
# drops anything it does not consider speech; on weak or noisy audio it rejects
# real transmissions outright, which surfaces as "no speech found" on a clip a
# person can hear voice in. The carrier squelch has already established that
# something was transmitting, so on a gated channel the VAD is largely
# redundant and mostly costs recall.
# Cap on decoder output, in tokens per second of audio. Speech runs about
# three words a second, so four or five tokens; eight leaves generous headroom.
# Without a cap a decoder that starts looping on noise runs to Whisper's
# 448-token ceiling, which on a four-second clip means a real-time factor near
# 50 -- and with a temperature ladder it does that once per temperature.
WHISPER_WINDOW_S = 30.0          # Whisper encoder window. max_new_tokens is
                                 # applied per window, not per clip, so the cap
                                 # must be sized to the window: beyond 54 s the
                                 # clip-sized value exceeded the model's 448-token
                                 # ceiling and faster-whisper raised instead of
                                 # clamping, failing every long bulletin.
MAX_TOKENS_PER_SECOND = 8

# Optional phrase list generated by fetch_hallucinations.py. Absent by default;
# the built-in filters cover the common cases without it.
HALLUCINATION_LIST_PATH = ""

# Thermal governor. Transcription is the hottest thing this program does, and
# on a Pi with a HAT fitted it can hold the SoC at the soft limit indefinitely.
# Waiting between clips when hot costs latency, which is nearly free here --
# traffic is sparse and the log is read after the fact -- and avoids
# throttling, which slows everything including the DSP. Set
# thermal_pause_above to 0 to disable.
THERMAL_PAUSE_ABOVE = 0.0        # degrees C; 0 disables
THERMAL_RESUME_BELOW = 0.0       # resume once back under this
THERMAL_MAX_WAIT_S = 45.0        # never stall longer than this on one clip
VAD_FILTER = True
NO_SPEECH_THRESHOLD = 0.6        # segments above this are discarded
LOG_PROB_THRESHOLD = -1.0        # decodes below this are discarded

# Standard maritime and aeronautical triple calls. A repeated word is the
# signature of a decoder loop, but these are exactly how the most urgent
# transmissions are formatted -- suppressing "mayday mayday mayday" as a
# hallucination would be the single worst failure this program could have.
# How many times a standard call may repeat before it stops being
# phraseology and starts being a decoder loop.
MAX_CALL_REPEATS = 3

TRIPLE_CALLS = {"mayday", "pan", "panpan", "securite", "seelonce",
                "mayonnaise",          # what Whisper often makes of "mayday"
                "secure", "security",  # and of "securite"
                "all", "stations",     # "all stations, all stations, all
                                       # stations" opens every broadcast
                "say", "again", "over", "out"}


def collapse_single_token(text: str):
    """One NUMBER repeated over and over: keep a single instance.

    Short numeric transmissions do this constantly -- "75" comes back as
    "75 75 75 75 75" -- and the number was really said, so discarding it loses
    real content. Restricted to numbers on purpose: a repeated word on noisy
    audio is the ordinary hallucination, and "Gun, gun, gun" collapsing to
    "Gun" would promote junk into something that reads like a report.

    How many times it was said is not recoverable, so the caller marks the
    result unclear rather than presenting it as fact.
    """
    words = re.findall(r"[A-Za-z0-9']+", text)
    if len(words) < 3 or len({w.lower() for w in words}) != 1:
        return None
    return words[0] if words[0].isdigit() else None


def numeric_with_repeats(text: str) -> bool:
    """All numbers, at least one of them repeated.

    Which number was actually said is not recoverable from "200. 100. 200.
    200. 200", so the text stands as decoded but is flagged unreliable rather
    than guessed at.
    """
    words = re.findall(r"[A-Za-z0-9']+", text)
    if len(words) < 3 or not all(w.isdigit() for w in words):
        return False
    return len(set(words)) < len(words)


ELLIPSIS_TAIL = re.compile(r"(?:\s*(?:\.\s*\.\s*\.|\u2026)\s*){2,}\s*$")


def trim_ellipsis_tail(text: str):
    """Drop a run of trailing ellipses.

    Whisper pads with these when it runs out of audio but not out of decoding.
    A single trailing "..." is ordinary punctuation and is left alone; two or
    more in a row are filler.
    """
    cut = ELLIPSIS_TAIL.sub("", text).rstrip(" ,;:-\u2014\u2013")
    return (cut, True) if cut != text else (text, False)


def trim_trailing_loop(text: str):
    """Cut a repetition that runs to the end, keeping what came before it.

    Discarding the whole transcript throws away real content: a transmission
    that decoded as "Islander traffic, K-104 K-104 K-104 K-104" contained two
    real words and a loop on the noise burst that followed. Truncating keeps
    the two words.
    """
    toks = list(re.finditer(r"[A-Za-z0-9'\-]+", text))
    words = [m.group(0).lower() for m in toks]
    if len(words) < 3:
        return text, False
    cut_at = None
    for n in (1, 2, 3, 4):
        if len(words) < 3 * n:
            continue
        gram = words[-n:]
        k = 1
        while len(words) >= (k + 1) * n and words[-(k + 1) * n:-k * n] == gram:
            k += 1
        if k < 3:
            continue
        # A standard call is said three times -- "mayday mayday mayday",
        # "securite securite securite" -- so a short run of call words is
        # phraseology, not a fault. A long one is the decoder stuck: a USCG
        # broadcast ended "...megahertz out Out Out Out Out Out Out Out Out
        # Out Out", and blanket-exempting "out" threw away the whole
        # transmission rather than the eleven stray words at the end.
        if set(gram).issubset(TRIPLE_CALLS) and k <= MAX_CALL_REPEATS:
            continue
        start = len(words) - k * n
        cut_at = start if cut_at is None else min(cut_at, start)
    if cut_at is None:
        return text, False
    if cut_at == 0:
        return "", True          # the whole transcript was the loop
    return text[:toks[cut_at].start()].rstrip(" ,.;:-\u2014\u2013"), True


def trim_repetitive_tail(text: str):
    """Cut a run of sentences at the end that all start the same way.

    A decoder that drifts does not always repeat exactly. It latches onto an
    opening and keeps reaching for new endings: "We'll be right back. We'll be
    back. We'll be waiting for you. We'll be ready." Exact n-gram matching sees
    nothing repeated there, so the earlier trimmer leaves it alone and the
    whole transcript gets discarded -- including the real broadcast in front
    of it.

    Only the TAIL is trimmed. A repeated opening at the start is how urgent
    traffic is formatted: "Securite securite securite", "Mayday mayday mayday".
    """
    parts = [p for p in re.split(r"(?<=[.!?])\s+", text) if p.strip()]
    if len(parts) < 4:
        return text, False

    def opening(s, n=2):
        w = re.findall(r"[a-z']+", s.lower())
        return tuple(w[:n]) if len(w) >= n else None

    tail = opening(parts[-1])
    if not tail:
        return text, False
    run = 0
    for p in reversed(parts):
        if opening(p) == tail:
            run += 1
        else:
            break
    # Three sentences opening identically at the end of a transmission is not
    # how people talk; it is how a decoder drifts.
    if run < 3 or run == len(parts):
        return text, False
    kept = " ".join(parts[:len(parts) - run]).strip()
    return kept, True


def looks_like_loop(text: str) -> bool:
    """Detect a decoder repetition loop.

    Two shapes, because they fail differently. A single word repeated over and
    over shows up as a low unique-word ratio. A repeated PHRASE does not --
    "thanks guys, thanks guys, nice to see you, thanks guys" has a perfectly
    ordinary word ratio while being obviously a loop -- so short n-grams are
    counted as well.

    Both checks exempt repetition made entirely of standard calls, because
    "mayday mayday mayday" and "pan pan, pan pan, pan pan" are exactly how the
    most urgent transmissions are formatted.
    """
    words = re.findall(r"[a-z0-9']+", text.lower())
    if len(words) < 3:
        return False

    uniq = set(words)
    if len(uniq) / len(words) < 0.5 and not uniq.issubset(TRIPLE_CALLS):
        return True

    for n in (2, 3, 4):
        if len(words) < n * 3:
            continue
        counts = {}
        for i in range(len(words) - n + 1):
            gram = tuple(words[i:i + n])
            counts[gram] = counts.get(gram, 0) + 1
        for gram, c in counts.items():
            if c >= 3 and not set(gram).issubset(TRIPLE_CALLS):
                return True
    return False


# Whisper learned subtitle conventions from its training data, so on
# non-speech audio it narrates: "[sound of a plane taking off]", "(gunshots)",
# "*static*", "♪♪". These are always structurally marked, which makes them
# removable with certainty rather than by guesswork.
ANNOTATION_RE = re.compile(
    r"[\[\(\{<][^\]\)\}>]*[\]\)\}>]"     # bracketed spans
    r"|[A-Za-z]*\*{2,}[A-Za-z]*"              # censored words: F***, s**t
    r"|\*[^*]*\*"                            # *asterisk* spans
    r"|[\[\(\{<][^\]\)\}>]*$"               # unclosed, running to the end
    r"|[\u266a\u266b\u2669\u266c]+"          # musical notes
)


# Whisper also narrates in plain prose, with no bracket or marker at all:
# "Sound of a fire crackling.", "Indistinct chatter." Nothing structural
# identifies these, but the opening does -- no operator says "Sound of a".
# Anchored to a sentence start so a place name like "the Sound of Mull" read
# mid-sentence is left alone.
NARRATION_RE = re.compile(
    r"(?:(?<=^)|(?<=[.!?])|(?<=\n))\s*"
    r"(?:the\s+)?"
    r"(?:sounds?\s+of\b"
    r"|noises?\s+of\b"
    r"|indistinct\b|inaudible\b|unintelligible\b"
    r"|(?:music|static|silence|chatter)\s+(?:playing|continues|in the background)\b"
    r")[^.!?]*[.!?]?",
    re.I)


# Whisper also writes sound effects bare, without brackets: "BANG! BANG!",
# "CRASH!", "Beep beep". Caps plus an exclamation mark is the reliable tell --
# no radio operator is transcribed that way, while genuine acronyms like USCG,
# LAX, VTS and DSC never carry one.
ONOMATOPOEIA = {
    "bang", "boom", "crash", "thud", "beep", "honk", "click", "clack", "pop",
    "whoosh", "splash", "screech", "rumble", "buzz", "ding", "dong", "knock",
    "tap", "hiss", "roar", "siren", "horn", "whistle", "clang", "sizzle",
    "crackle", "applause", "laughter", "gunshot", "gunshots", "explosion",
    "squeak", "rustle", "thump", "slam", "ping", "chime", "ring",
    "bam", "blam", "wham", "whack", "smack", "clunk", "rattle", "crack",
    "zap", "bleep", "boop", "brr", "swoosh", "plop", "clap", "tick", "tock",
}
# Never stripped, whatever the punctuation.
SHOUTED_EXEMPT = {"sos", "mayday", "pan", "securite", "help", "fire"}

ONOMATOPOEIA_RE = re.compile(
    r"\b([A-Za-z]{3,})\b[!]+"          # any word with an exclamation mark
    r"|\b([A-Z]{3,})\b",               # or a bare all-caps word
)


def _drop_sound_word(m):
    low = (m.group(1) or m.group(2) or "").lower()
    if low in SHOUTED_EXEMPT:
        return m.group(0)
    # Bare all-caps words are kept -- those are acronyms like USCG or VTS.
    return " " if low in ONOMATOPOEIA else m.group(0)


def strip_annotations(text: str) -> str:
    cleaned = ANNOTATION_RE.sub(" ", text)
    cleaned = NARRATION_RE.sub(" ", cleaned)
    cleaned = ELLIPSIS_TAIL.sub("", cleaned)
    cleaned = ONOMATOPOEIA_RE.sub(_drop_sound_word, cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.;:-\u2014\u2013")
    # "Beep beep!" loses only the marked word above, leaving a bare "Beep".
    # If nothing but sound words remains, there was no speech in it.
    words = re.findall(r"[A-Za-z']+", cleaned.lower())
    if words and all(w in ONOMATOPOEIA for w in words):
        return ""
    return cleaned


# Phrases from Whisper's subtitle training data. Unlike the blocklist below,
# which only matches a whole transcript, the presence of any of these ANYWHERE
# condemns the entire output: no aviation or marine transmission contains them,
# so one appearing means the decoder stopped transcribing and started reciting
# YouTube outros.
SUBTITLE_CORPUS = re.compile(
    # The object is a list, not a word. Whisper varies it freely -- one real
    # broadcast on 9 Oct ended with watching, watching, reading and listening
    # in four consecutive outros -- and a pattern naming only "watching"
    # removes three of the four and leaves the rest looking like traffic.
    #
    # Every object here is one that essentially never occurs in marine voice.
    # "your assistance", "the information", "your time" and "your attention"
    # are deliberately ABSENT: real stations say those, and swallowing them
    # would truncate genuine transmissions.
    r"thank(?:s| you)?(?: you)? for "
    r"(?:watching|viewing|reading|listening|subscribing"
    r"|joining us|being with us|being here|tuning in|stopping by"
    r"|your support|the support)"
    r"|please\s+subscribe|subscribe to (?:my|the|this|these|our) channel"
    r"|subscribe to (?:this|these|the) videos?"
    r"|(?:like|hit) (?:and|the) (?:subscribe|like button|bell)"
    r"|like (?:and share )?(?:this|the|my) video"
    r"|share (?:this|the) video|comment below"
    r"|subscribe and like|don'?t forget to subscribe"
    r"|see you (?:next time|next week|in the next)"
    r"|subtitles? (?:by|and corrections)|captions? by|transcription by"
    # Sponsor and public-service tags, matched by the clause that leads into
    # the address rather than by the address. The decoder habitually puts a
    # full stop after "visit", which splits the sentence before the URL and
    # leaves the leader standing on its own with nothing in it for a URL
    # pattern to find. Observed on a 2.6 s Ch16 clip, stored as "For more
    # information, visit".
    #
    # The web verb is required. "contact" and "call" are deliberately absent:
    # "for more information contact Coast Guard Sector Los Angeles on channel
    # one six" is real traffic, and common.
    r"|for (?:more|further) info(?:rmation)?,?\s+(?:please\s+)?"
    r"(?:visit|go to|log ?on to|see our|check out)"
    r"|to learn more,?\s+(?:please\s+)?visit"
    r"|visit (?:us at|our website|our site)"
    # Toll-free numbers. The VERB is not matched here -- "for more
    # information, call the Captain of the Port" is real traffic -- but a
    # 1-800 number never crosses a marine channel. Hyphens are required, so
    # the time group "180800 to 200900" seen in the same traffic is not a
    # match. Letters allowed, and the groups are 3-4 then 4-7 characters,
    # for 1-800-FEMA-LIVE.
    r"|\b1[-\s]?8(?:00|33|44|55|66|77|88)[-\s]"
    r"(?:[0-9]{3,4}[-\s][0-9]{4}"
    r"|(?-i:[A-Z0-9]{3,4}[-\s][A-Z0-9]{4,7}))\b"
    # A clause may sit between "information" and the web verb: "for more
    # information ON THE NATIONAL WEATHER SERVICE, visit ...". Bounded and
    # lazy, and [^.!?] keeps the match inside one sentence. The web verb is
    # still required, so "for more information contact Coast Guard sector
    # Los Angeles" is still untouched.
    r"|for (?:more|further) info(?:rmation)?\b[^.!?]{0,60}?"
    r"\b(?:visit|go to|log ?on to)\b"
    # The decoder renders addresses as "www .fema.org", or truncates before
    # the dot entirely. Neither contains "www." so neither matched.
    r"|\bvisit\s+www\b|\bwww\s+\."
    r"|amara\.org|www\.|\.com\b",
    re.I)

# Words that make a transcript safety-relevant. Their presence is never
# trusted as fact: a real distress call and a hallucinated one look identical
# in text, and both need a human to listen. Logged loudly and flagged in the
# web interface.
DISTRESS_RE = re.compile(
    r"\bmay ?day\b|\bpan[ -]?pan\b|\bsecurit[ae]\b|\bseelonce\b"
    r"|\bdistress\b|\bsinking\b|\babandon(?:ing)? ship\b"
    r"|\bman overboard\b|\btaking on water\b|\bemergency\b", re.I)

# See webui.py's CH16_ADMONISH: the Coast Guard telling a mariner that
# channel 16 is for hailing and distress only is a description of the
# channel, not a report of an emergency. Kept in step with the badge so the
# journal and the web interface agree about what is worth looking at.
CH16_ADMONISH_RE = re.compile(
    r"\bhailing\b[^.]{0,30}\bdistress\b"
    r"|\bdistress\b[^.]{0,15}\bonly\b"
    r"|\bradio check\b[^.]{0,90}\bworking (?:frequency|channel)\b", re.I)

# The distress vocabulary MINUS the bare word, so a real emergency mentioned
# alongside the admonishment is still raised.
HARD_DISTRESS_RE = re.compile(
    r"\bmay ?day\b|\bseelonce\b|\bsinking\b|\babandon(?:ing)? ship\b"
    r"|\bman overboard\b|\btaking on water\b|\bemergency\b"
    r"|\bdisabled\b|\bassistance\b", re.I)


def ch16_admonishment(text):
    """A radio-check reply, not an incident."""
    return (bool(CH16_ADMONISH_RE.search(text or ""))
            and not HARD_DISTRESS_RE.search(text or ""))


def all_boilerplate(text):
    """True when every sentence left is a phrase Whisper is known to invent.

    HALLUCINATION_BLOCKLIST matches a whole transcript against one known
    phrase. That misses two cases which are the same thing with punctuation:
    a remainder left by the subtitle trim, and a phrase the decoder repeated
    ("Thank you. Thank you").

    Deliberately strict about what counts: every sentence must be in the
    blocklist, so one real clause anywhere keeps the whole transcript.
    """
    parts = [p for p in re.split(r"(?<=[.!?])\s+|\n+", text or "") if p.strip()]
    if not parts:
        return True
    return all(p.lower().strip(" .!?\u2026,-") in HALLUCINATION_BLOCKLIST
               for p in parts)


def load_hallucination_list(path):
    """Merge a generated phrase list into the built-in filters.

    Written by fetch_hallucinations.py from the public whisper-hallucinations
    dataset, with anything resembling real radio traffic already removed. The
    built-in lists work unchanged if the file is absent.
    """
    global SUBTITLE_CORPUS
    try:
        with open(os.path.expanduser(path)) as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        # A warning, not a debug line. The config named a file, so not having
        # it is a thing the operator asked for and did not get -- and a
        # silently absent list is indistinguishable from a loaded one.
        log.warning("hallucination list %s could not be read (%s). The "
                    "built-in filters still apply; run "
                    "fetch_hallucinations.py to build it, or remove "
                    "hallucination_list from the config.",
                    path, e.__class__.__name__)
        return 0, 0

    exact = [p.strip().lower() for p in data.get("exact", []) if p.strip()]
    HALLUCINATION_BLOCKLIST.update(exact)

    contains = [p.strip() for p in data.get("contains", []) if p.strip()]
    if contains:
        # Whitespace in the stored phrases is normalised, so allow any run of
        # spaces or punctuation between words when matching a real transcript.
        parts = [r"\s*[^a-z0-9]*\s*".join(re.escape(w) for w in p.split())
                 for p in sorted(contains, key=len, reverse=True)]
        SUBTITLE_CORPUS = re.compile(
            SUBTITLE_CORPUS.pattern + "|" + "|".join(parts), re.I)
    log.info("hallucination list: %d exact-match phrase(s), %d blocked "
             "anywhere (from %s)", len(exact), len(contains),
             os.path.basename(path))
    return len(exact), len(contains)


def strip_subtitle_corpus(text: str):
    """Remove subtitle boilerplate, sentence by sentence, keeping the rest.

    The outro is appended AFTER real speech, so condemning the whole transcript
    throws away the transmission. A 21-second VTS report about a
    non-participating vessel was discarded whole because "Thanks for watching"
    followed it.
    """
    parts = re.split(r"(?<=[.!?])\s+", text)
    kept, changed = [], False
    for p in parts:
        m = SUBTITLE_CORPUS.search(p)
        if m is None:
            kept.append(p)
            continue
        changed = True
        # Whisper often omits the sentence break before the outro, so the
        # boilerplate lands INSIDE a part that also holds real speech:
        #
        #   '... going channel 16, over Thank you for watching! you you you'
        #
        # Dropping the whole part then discards the transmission and keeps
        # the trailing loop -- the worst available outcome, and what happened
        # to a Ch16 safety call on 3 Oct. So cut AT the match and keep the
        # head. Two words is the floor the caller uses too: radio traffic is
        # terse and "Roger, standing by" is a complete transmission.
        head = p[:m.start()].strip(" ,;:-\u2013\u2014")
        if len(re.findall(r"[A-Za-z0-9']+", head)) >= 2:
            kept.append(head)
    if not changed:
        return text, False
    return " ".join(kept).strip(), True


# Readability floor applied to the always_transcribe channels. Separate from
# MIN_TRANSCRIBE_QUALITY and far lower: those channels exist to be decoded
# below the ordinary bar, and the only clips worth refusing are the ones with
# no recoverable speech in them at all. 0 disables, restoring the behaviour
# where always_transcribe bypassed every quality check.
#
# Measured on this receiver over 7 days: a real Securite broadcast scored
# 47.6, so anything at or above 50 is unsafe here. See quality_floor.sql.
ALWAYS_MIN_QUALITY = 0.0


def trim_trailing_boilerplate(text, min_run=2):
    """Drop a run of known-hallucination sentences from the end.

    The exact-match blocklist is only ever tested against a whole transcript,
    so it never sees a hallucinated tail that follows real speech. Measured
    case, Ch16, 2.6 s, 99% readability: 'Federal traffic, San Pedro. Thank
    you. Thank you.' -- the first sentence is the transmission, the rest is
    the decoder filling time.

    Two or more in a row is required before anything is removed. A human says
    "thank you" once; repeating it is the decoder's signature. That keeps
    "...switching to one six. Thank you." intact, which is real radio.

    Returns (text, number of sentences removed).
    """
    if not text:
        return text, 0
    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    n = 0
    # Stops at len-1 so a transcript that is nothing BUT boilerplate is left
    # for the whole-transcript blocklist to reject outright, rather than being
    # quietly reduced to its first sentence.
    while len(parts) - n > 1 and parts[len(parts) - n - 1].lower().strip(
            " .!?…,-") in HALLUCINATION_BLOCKLIST:
        n += 1
    if n < min_run:
        return text, 0
    kept = " ".join(parts[:len(parts) - n]).strip()
    if len(re.findall(r"[a-z0-9']+", kept.lower())) < 2:
        return text, 0
    return kept, n


# "Out" is a proword, not a word: it declares the transmission finished. A
# sentence-final one with text after it means the decoder carried on past the
# end of the transmission. \b keeps "outbound to Los Angeles" out of it.
OUT_SENTENCE = re.compile(r"\bout\b\s*[.!?…]", re.I)

# Diagnostic trace of decoder segment timing. Nothing reads this; see
# patch_out_proword.py for why it exists. Delete the file when done.
SEGMENT_TRACE_PATH = os.path.expanduser("~/segment_trace.jsonl")
SEGMENT_TRACE_MAX_MB = 50.0


def split_after_out(text):
    """Split a transcript at the LAST sentence-final "out" proword.

    Returns (transmission, tail). The tail is "" when there is no proword or
    nothing follows it, which is the overwhelmingly common case.
    """
    last = None
    for last in OUT_SENTENCE.finditer(text or ""):
        pass
    if last is None:
        return text, ""
    tail = (text[last.end():] or "").strip()
    return (text[:last.end()].strip(), tail) if tail else (text, "")


_SEG_TRACE_ANNOUNCED = False
_SEG_TRACE_COMPLAINED = False

def log_segment_trace(row_id, path, segs):
    """Append one line of per-segment timing to the diagnostic trace.

    Measurement only. Every failure mode here -- unwritable path, a segment
    object missing an attribute, a full disk -- is swallowed, because a
    diagnostic that can break a transcription is worse than no diagnostic.
    """
    global _SEG_TRACE_ANNOUNCED, _SEG_TRACE_COMPLAINED
    if not _SEG_TRACE_ANNOUNCED:
        # Proof that this line is reached at all. Without it, "no file" and
        # "never called" are indistinguishable from outside the process.
        _SEG_TRACE_ANNOUNCED = True
        log.info("segment trace active -> %s", SEGMENT_TRACE_PATH)
    try:
        if (os.path.exists(SEGMENT_TRACE_PATH)
                and os.path.getsize(SEGMENT_TRACE_PATH)
                > SEGMENT_TRACE_MAX_MB * 1e6):
            return
        rows, prev_end, after_out = [], None, False
        for i, s in enumerate(segs):
            txt = (s.text or "").strip()
            words = len(re.findall(r"[A-Za-z0-9']+", txt))
            start, end = float(s.start), float(s.end)
            span = max(end - start, 1e-6)
            rows.append({
                "i": i,
                "start": round(start, 2),
                "end": round(end, 2),
                "gap": None if prev_end is None else round(start - prev_end, 2),
                "words": words,
                "wps": round(words / span, 2),
                "nsp": round(float(s.no_speech_prob), 3),
                "alp": round(float(s.avg_logprob), 3),
                "after_out": after_out,
                "text": txt,
            })
            prev_end = end
            if OUT_SENTENCE.search(txt):
                after_out = True
        with open(SEGMENT_TRACE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "row_id": row_id,
                "clip": os.path.basename(path),
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "segs": rows,
            }, ensure_ascii=False) + "\n")
    except Exception:
        # Loud once, then quiet. A diagnostic that fails silently is worse
        # than no diagnostic: it looks exactly like "nothing to report".
        if not _SEG_TRACE_COMPLAINED:
            _SEG_TRACE_COMPLAINED = True
            log.warning("segment trace could not be written to %s; giving up "
                        "quietly after this one. Transcription is unaffected.",
                        SEGMENT_TRACE_PATH, exc_info=True)


# How far past the end of a recording a segment may end before it is treated
# as describing padding rather than audio. Whisper quantises long segments to
# whole seconds, so this has to clear rounding; the measured overrun was 25.7
# seconds, so there is a lot of room between the two.
SEGMENT_OVERRUN_S = 1.0


def drop_segments_past_audio(segs, duration_s, row_id=None):
    """Discard segments the recording cannot account for.

    The encoder window is zero-padded to 30 s, so a decoder that runs out of
    audio can keep producing text and stamp it beyond the end of the file. A
    58.3 s broadcast on 11 October produced segments out to 83.98 s; the audio
    had stopped mid-sentence-boundary at 58.0 s with no trailing silence.

    Tested on the END time: the first bad segment in that case STARTED at
    58.00, still inside the audio. Everything from the first offender onward
    goes, because the decoder does not recover once it is past the end.

    Returns (segments, number dropped).
    """
    if not segs or duration_s <= 0:
        return segs, 0
    limit = duration_s + SEGMENT_OVERRUN_S
    for i, s in enumerate(segs):
        try:
            end = float(s.end)
        except (TypeError, ValueError):
            continue
        if end > limit:
            if row_id is not None:
                log.info("row %d: dropped %d segment(s) ending past the "
                         "%.1fs recording (first %.1f-%.1fs): %r",
                         row_id, len(segs) - i, duration_s,
                         float(s.start), end, (s.text or "").strip()[:60])
            return segs[:i], len(segs) - i
    return segs, 0

# Text that Whisper reliably invents when fed noise
HALLUCINATION_BLOCKLIST = {
    "", ".", "you", "thank you", "thank you.", "thanks for watching",
    "thanks for watching!", "bye", "bye.", "bye bye", "please subscribe",
    "subtitles by the amara.org community", "www.mooji.org", "[blank_audio]",
    "silence", "music", "[music]",
    # Seen in practice on short clips from this receiver:
    "we'll see you tomorrow", "we'll see you next time", "see you next time",
    "i'll see you next time", "okay", "so", "the end",
}

# --- Retention ---
# How long a recording is kept. Matches TRACK_HOURS in ais_ingest.py so the
# audio and the AIS track for the same afternoon fall off together, which is
# the only sensible answer when you are scrubbing one against the other.
AUDIO_HOURS = 336                # 14 days
MAX_MESSAGES = 100               # ceiling on rows, whatever the clock says
# Never aged out, however old they look. This box has no battery-backed
# clock: it boots with whatever the last shutdown left behind and NTP steps
# it once the network is up, so a row written in that window can carry a
# started_at that is wildly wrong. Row id is insertion order and cannot
# jump, so the newest few hundred are safe from the age rule no matter what
# the clock says about them.
PRUNE_FLOOR = 500

# Raw I/Q is 4.1 MB/s at 2.048 MSPS, so about 15 GB per hour. The cap stops a
# forgotten recording from filling the card.
MAX_RECORD_GB = 8.0

# Capture chunks buffered ahead of the DSP. Each is CHUNK_SECONDS of raw I/Q,
# about 1 MB at 2.048 MSPS. A deep queue costs almost nothing in memory and
# absorbs a burst of slow transcriptions that would otherwise cost real audio.
QUEUE_DEPTH = 40                 # 10 seconds of slack

# How many messages may wait for transcription. Kept short deliberately: the
# queue is served newest-first, so a deep backlog would only hold entries that
# will never be reached before newer traffic displaces them. Anything evicted
# keeps its audio and is marked so the log says so honestly.
TRANSCRIBE_BACKLOG = 12

# ============================== Channel presets ==============================
# Every channel in a preset must sit inside center +/- (SDR_SAMPLE_RATE * 0.4),
# and every offset from center must be a whole multiple of 12.5 kHz so the
# mixer oscillator repeats exactly once per chunk (see Channelizer.__init__).


@dataclass
class ChannelSpec:
    name: str
    freq_hz: int
    voice: bool = True          # False = recorded but never transcribed
    role: str = "voice"         # "voice" | "diagnostic" | "reference"


AIRBAND_PROMPT = (
    "Southern California Approach, Los Angeles Center, LAX Tower, Hawthorne "
    "Ground, Burbank Terminal Radar, Orange County Approach, Palm Springs "
    "Approach, cleared for takeoff, cleared to land, runway two five left, "
    "runway seven right, line up and wait, contact departure, squawk, ident, "
    "heavy, descend and maintain, climb and maintain, flight level, turn left "
    "heading, traffic in sight, altimeter, wind two seven zero at one zero, "
    "niner, tree, fife, roger, wilco, say again, radar contact, good day."
)


PRESETS = {
    # --- Aviation AM. Development band: constant discrete transmissions.
    "socal_low": {
        "center_hz": 125_200_000,
        "mode": "am",
        "prompt": AIRBAND_PROMPT,
        "channels": [
            ChannelSpec("Coastal Intermediate", 124_300_000),
            ChannelSpec("LAX West Arrivals", 124_500_000),
            ChannelSpec("Burbank Terminal Radar", 124_600_000),
            ChannelSpec("LAX South Arrivals", 124_900_000),
            ChannelSpec("HHR Ground", 125_100_000),
            ChannelSpec("Palm Springs Approach", 125_250_000),
            ChannelSpec("Orange County Approach", 125_350_000),
            ChannelSpec("Joshua Control Approach", 126_100_000),
            # 12.5 kHz off the 25 kHz airband grid, and clear of the known
            # 125.001 MHz oscillator spur.
            ChannelSpec("ref-a", 124_712_500, voice=False, role="reference"),
            ChannelSpec("ref-b", 125_787_500, voice=False, role="reference"),
        ],
    },
    "socal_high": {
        "center_hz": 133_600_000,
        "mode": "am",
        "prompt": AIRBAND_PROMPT,
        "channels": [
            ChannelSpec("High Altitude Center", 132_850_000),
            ChannelSpec("LAX Tower North", 133_900_000),
            ChannelSpec("Inland Transition Sector", 134_350_000),
            ChannelSpec("ref-a", 133_312_500, voice=False, role="reference"),
            ChannelSpec("ref-b", 134_112_500, voice=False, role="reference"),
        ],
    },
    # --- Narrowband FM. The eventual target.
    # Development preset. NOAA gives a strong continuous signal to exercise the
    # pipeline; the two AIS channels are a propagation meter -- if AIS bursts
    # start appearing, ship-borne VHF is reaching the antenna.
    "wx": {
        "center_hz": 162_262_500,
        "mode": "nfm",
        "prompt": WX_PROMPT,
        "channels": [
            ChannelSpec("AIS-A", 161_975_000, voice=False, role="diagnostic"),
            ChannelSpec("AIS-B", 162_025_000, voice=False, role="diagnostic"),
            ChannelSpec("WX2", 162_400_000),
            ChannelSpec("WX1", 162_550_000),
            # Interstitial, 12.5 kHz off the NOAA grid: nothing transmits here.
            ChannelSpec("ref-a", 162_337_500, voice=False, role="reference"),
            ChannelSpec("ref-b", 162_487_500, voice=False, role="reference"),
        ],
    },
    # Operational preset. Everything from Ch 68 to Ch 22A fits in one capture.
    "marine": {
        "center_hz": 156_762_500,
        "mode": "nfm",
        "prompt": MARINE_PROMPT,
        "channels": [
            ChannelSpec("Ch68", 156_425_000),
            ChannelSpec("Ch09", 156_450_000),
            ChannelSpec("Ch69", 156_475_000),
            ChannelSpec("Ch12", 156_600_000),
            ChannelSpec("Ch13", 156_650_000),
            ChannelSpec("Ch14", 156_700_000),
            ChannelSpec("Ch16", 156_800_000),
            ChannelSpec("Ch22A", 157_100_000),
            # Interstitial, 12.5 kHz off the marine 25 kHz grid.
            ChannelSpec("ref-a", 156_537_500, voice=False, role="reference"),
            ChannelSpec("ref-b", 156_737_500, voice=False, role="reference"),
        ],
    },
}

log = logging.getLogger("watchkeeper")


# ============================== Positions ==============================
# The Coast Guard reads positions as degrees and decimal minutes:
#
#     "position 33-01.923 north, 117-22.636 west"
#
# Whisper renders that several different ways depending on how clearly it came
# through -- as digits, as spoken words ("three-four hyphen zero one decimal
# seven five zero north"), with "hyphen" misheard as "hypin", and with the
# decimal point arriving as a second hyphen ("34-01-75 north"). All of those
# are normalised to the same thing here.
#
# The decoder mishears the hemisphere too ("west" as "Texas"), so a group with
# no hemisphere is resolved against the home position rather than guessed.


_NUM_WORDS = {
    "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "niner": "9",
}
_HYPHEN_WORDS = (r"hyphens?|hypins?|hypens?|hyph\s*ins?|dash(?:es)?"
                 # What USCG and Navy stations actually say for
                 # the separator: "32 tack 26 north". Needs
                 # numbers either side, so "starboard tack" and
                 # "tack upwind" are untouched.
                 r"|tacks?|tac")
_DECIMAL_WORDS = r"decimal\s*points?|decimals?"


# Spelled-out numbers above nine, for coordinates read out in words.
# Joined rather than summed: "thirty three" -> "3"+"3" -> 33, which equals
# 30+3, and the same holds for every tens-plus-unit pair.
_TEEN_WORDS = {
    "ten": "10", "eleven": "11", "twelve": "12", "thirteen": "13",
    "fourteen": "14", "fifteen": "15", "sixteen": "16", "seventeen": "17",
    "eighteen": "18", "nineteen": "19",
}
_TENS_WORDS = {
    "twenty": "2", "thirty": "3", "forty": "4", "fourty": "4", "fifty": "5",
    "sixty": "6", "seventy": "7", "eighty": "8", "ninety": "9",
}
_TENS_THEN_UNIT = re.compile(
    r"\b(%s)[\s-]+(%s)\b" % ("|".join(_TENS_WORDS),
                              "|".join(k for k in _NUM_WORDS
                                       if k not in ("zero", "oh"))))
_TENS_THEN_DIGIT = re.compile(r"\b(%s)[\s-]+(\d)\b" % "|".join(_TENS_WORDS))
_TENS_ALONE = re.compile(r"\b(%s)\b" % "|".join(_TENS_WORDS))
_TEENS_RE = re.compile(r"\b(%s)\b" % "|".join(_TEEN_WORDS))


def expand_number_words(s):
    """Rewrite ten..ninety-nine as digits, ahead of the single-digit pass.

    Runs before _normalise's own number handling, which only knows single
    digits and would leave "thirty three" as prose -- costing the position
    its degrees value and so the whole group.
    """
    s = _TENS_THEN_UNIT.sub(
        lambda m: _TENS_WORDS[m.group(1)] + _NUM_WORDS[m.group(2)], s)
    s = _TENS_THEN_DIGIT.sub(
        lambda m: _TENS_WORDS[m.group(1)] + m.group(2), s)
    s = _TENS_ALONE.sub(lambda m: _TENS_WORDS[m.group(1)] + "0", s)
    return _TEENS_RE.sub(lambda m: _TEEN_WORDS[m.group(1)], s)


def _normalise(text):
    """Rewrite a spoken position into digits without disturbing prose.

    Two traps, both taken from real traffic on this receiver. "Point" alone is
    an ordinary word -- "Point Conception", "the highest point of the vessel"
    -- so only "decimal" introduces a fraction. And a lone number word is
    usually prose ("one meter above water"), so number words are only read as
    digits in a run of two or more, or next to a separator that a position
    would have.
    """
    s = (text or "").lower()
    for d in "‐‑–—":
        s = s.replace(d, "-")
    # "two niner" glued to its digit: the decoder writes 29er, and with no
    # standalone word there is nothing for _NUM_WORDS to match. Logged 27 Oct
    # on an EPIRB position that was lost entirely because of it. Only a 9
    # immediately before "er" is touched, so "number" and "October" are safe.
    s = re.sub(r"\b(\d*9)er\b", r"\1", s)
    s = expand_number_words(s)
    # Word hyphenation ("three-four") is not the degree separator; the spoken
    # word "hyphen" is. Split the former, leave a hyphen between digits alone.
    s = re.sub(r"(?<=[a-z])-(?=[a-z])", " ", s)
    s = re.sub(r"[,;:]", " ", s)
    s = re.sub(r"\b(?:%s)\b" % _DECIMAL_WORDS, " . ", s)
    s = re.sub(r"\b(?:%s)\b" % _HYPHEN_WORDS, " - ", s)
    # "34-hyphen 01" arrives with both a literal dash and the spoken word.
    s = re.sub(r"-[\s-]*-", " - ", s)
    # Keep a hyphen or period that sits between digits attached to them, so
    # tokenising does not lose it.
    s = re.sub(r"(?<=\d)\s*([-.])\s*(?=\d)", r"\1", s)

    toks = s.split()
    isnum = [t in _NUM_WORDS for t in toks]
    near = lambda i: (0 <= i < len(toks)
                      and (toks[i] in "-." or any(c.isdigit() for c in toks[i])))
    out, i = [], 0
    while i < len(toks):
        if isnum[i]:
            j = i
            while j < len(toks) and isnum[j]:
                j += 1
            run = toks[i:j]
            if len(run) >= 2 or near(i - 1) or near(j):
                out.extend(_NUM_WORDS[t] for t in run)
            else:
                out.extend(run)
            i = j
        else:
            out.append(toks[i])
            i += 1
    s = " ".join(out)

    # "9 or 23" is "923" misheard, not two numbers.
    s = re.sub(r"(?<=\d)\s+or\s+(?=\d)", " ", s)

    prev = None
    while prev != s:                      # "1 2 0" -> "120"
        prev = s
        s = re.sub(r"(?<=\d)\s+(?=\d)", "", s)
    s = re.sub(r"\s*([-.])\s*(?=\d)", r"\1", s)
    # "32 degrees 40.331 north" -- the word is doing the job a hyphen does
    # in "32-40.331", so make it one. Only between two numbers: "180 degrees
    # true", "68 degrees", "course 270 degrees, speed 8 knots" have nothing
    # numeric after the word and stay prose.
    s = re.sub(r"(?<=\d)\s*(?:degrees?|degs?\.?|[\u00b0\u00ba])\s*(?=\d)",
               "-", s)
    # "33-03.8667 minutes north": _POS_RE wants the hemisphere immediately
    # after the fraction, so the word in between costs the group its "north"
    # and the position is discarded. "ETA 20 minutes" loses the word too and
    # is still not a position, because a bare number never was one.
    s = re.sub(r"(?<=\d)\s*(?:minutes?|mins?\.?|[\u2032'])", "", s)

    # Digits of the fraction read out singly come back hyphenated -- "01
    # decimal 9-2-3". Past the decimal point a hyphen is never a separator.
    s = re.sub(r"(\d{1,3}-\d{1,2}\.)((?:\d+-)+\d+)",
               lambda m: m.group(1) + m.group(2).replace("-", ""), s)
    # "19.4.7" -- a number cannot have two decimal points, and the decoder
    # sprinkles them through a read-out coordinate. Taken as written the
    # minutes become 19.4 rather than 19.47, which is half a mile of error
    # that nothing downstream would flag. Looped because there can be more
    # than one.
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"(\d+\.\d+)\.(?=\d)", r"\1", s)
    # "33-19.47.N" -- _POS_RE wants the hemisphere immediately after the
    # fraction, so a full stop in between costs the group its hemisphere and
    # the position never pairs up. A hemisphere letter never needs a sentence
    # boundary before it, so removing one cannot invent a coordinate.
    s = re.sub(r"(?<=\d)\.(?=\s*(?:north|south|east|west|[nsew])\b)", "", s)

    # "3212N by 11843W" -- degrees and minutes run together with the
    # hemisphere attached. Eight broadcasts in the history use this and none
    # parsed. The hemisphere letter is what makes splitting it safe: a bare
    # four-digit number is a time, a frequency or a channel, and none of those
    # is followed by north, south, east or west.
    # The fraction is optional: "11708.4 west" is 117 degrees 08.4 minutes,
    # and requiring the hemisphere directly after the digits missed every one
    # of those. (?<![\d-]) keeps the rule out of a group that already has its
    # separator -- without it "32-39, 909N" normalises to "32-39909n" and
    # gets split as "399-09n", damaging a coordinate instead of rescuing one.
    s = re.sub(r"(?<![\d-])(\d{2,3})(\d{2})(\.\d{1,4})?"
               r"(?=\s*(?:north|south|east|west|[nsew])\b)",
               lambda m: "%s-%s%s" % (m.group(1), m.group(2), m.group(3) or ""),
               s)
    # "32 degrees, 34, decimal, minor, north" -- the same broadcast reads
    # "34 decimal niner north" in other transcripts, so "minor" here is the
    # decoder mishearing "niner". Only directly after the decimal point:
    # "minor to moderate flooding of sea water" must stay prose.
    s = re.sub(r"(?<=\.)\s*minor\b", "9", s)
    # The spacing cleanup earlier in this function has already run, so a
    # fraction recovered here still has a space in front of it: "34 .9".
    # _POS_RE is compiled with re.X and ignores whitespace in the PATTERN,
    # which means it will not cross whitespace in the TEXT -- the fraction
    # would be silently dropped and the position reported nine tenths of a
    # mile out. Close the gap again.
    s = re.sub(r"\s*([-.])\s*(?=\d)", r"\1", s)

    # "32 degrees, 4-0, decimal 3-3-1" -- the station reads the minutes out
    # digit by digit and the decoder hyphenates them. The fraction is already
    # repaired above; this does the same for the minutes, which otherwise
    # leave "32-4-0.331" and stop the pattern at "32-4".
    #
    # Only a run where every element is a SINGLE digit, and only straight
    # after a degrees group. "10-22" and "33-19-47" have two-digit elements
    # and are untouched, and a bare "0-0-0-1" or "1-5-7" is not preceded by a
    # degrees group so it is never a candidate.
    s = re.sub(r"(?<!\d)(\d{1,3})-(\d(?:-\d){1,3})(?=[.\s]|$)",
               lambda m: "%s-%s" % (m.group(1), m.group(2).replace("-", "")),
               s)
    # "33-1947N" is 33-19.47N: the decimal point in the minutes is missing
    # altogether. The hemisphere letter has to follow, which is what keeps
    # this away from times, channels and frequencies.
    s = re.sub(r"(?<!\d)(\d{1,3})-(\d{2})(\d{2})"
               r"(?=\s*(?:north|south|east|west|[nsew])\b)",
               lambda m: "%s-%s.%s" % (m.group(1), m.group(2), m.group(3)), s)

    return re.sub(r"\s+", " ", s).strip()


_HEM = r"north|south|east|west|[nsew]"
_POS_RE = re.compile(r"""
    (?P<deg>\d{1,3}) - (?P<min>\d{1,2})
    (?: \. (?P<frac>\d{1,4}) | - (?P<frac2>\d{1,4}) )?
    (?: \s* (?P<hem>%s) (?![a-z]) )?
""" % _HEM, re.X)


def _value(m):
    deg, mn = int(m.group("deg")), int(m.group("min"))
    frac = m.group("frac") or m.group("frac2")
    minutes = mn + (int(frac) / 10 ** len(frac) if frac else 0.0)
    if minutes >= 60:
        return None
    return deg + minutes / 60.0


def haversine_nm(a_lat, a_lon, b_lat, b_lon):
    """Great-circle distance in nautical miles.

    Nautical, not statute: the broadcasts themselves are in nautical miles
    ("5 nautical miles west of Encinitas"), and so is every chart aboard.
    """
    r = 3440.065
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    h = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2)
         * math.sin(math.radians(b_lon - a_lon) / 2) ** 2)
    return 2 * r * math.asin(min(1.0, math.sqrt(h)))


def format_position(lat, lon):
    def part(v, pos, neg):
        d = int(abs(v))
        return f"{d:02d}-{(abs(v)-d)*60:06.3f}{pos if v >= 0 else neg}"
    return f"{part(lat,'N','S')} {part(lon,'E','W')}"


def maps_url(lat, lon):
    """A pin at the point. Google's documented form, but it opens zoomed in."""
    return f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}"


def maps_url_fit(lat, lon, from_lat, from_lon, nm=None):
    """A pin at the point, framed so where you are is on screen as well.

    The documented api=1 search form has no zoom parameter, so it always opens
    tight on the pin -- useless for judging whether something is close. This
    centres between the two points and sets a zoom that fits the separation
    into rather more than half the viewport.

    Web mercator: metres per pixel = 156543.03 * cos(lat) / 2**z. Solving that
    for a separation that should occupy FILL of a VIEWPORT-wide map gives the
    zoom. Both constants are guesses at a typical screen; the result only has
    to be close, since the point is the scale, not the framing.
    """
    VIEWPORT, FILL = 640.0, 0.55
    if nm is None:
        nm = haversine_nm(from_lat, from_lon, lat, lon)
    metres = max(float(nm), 0.05) * 1852.0
    per_px = metres / (FILL * VIEWPORT)
    z = math.log2(156543.03392 * math.cos(math.radians(lat)) / per_px)
    z = max(3.0, min(15.0, round(z, 1)))
    mid_lat = (lat + from_lat) / 2.0
    # Longitudes either side of the antimeridian would need wrapping; nothing
    # inside a 500 nm radius of anywhere we run does, so the mean is fine.
    mid_lon = (lon + from_lon) / 2.0
    return (f"https://www.google.com/maps/place/{lat:.6f},{lon:.6f}"
            f"/@{mid_lat:.6f},{mid_lon:.6f},{z}z")


def _extract_latlon(data):
    """Pull a latitude and longitude out of a JSON document.

    Signal K wraps the pair in "value" and carries a pile of per-sensor
    alternatives alongside it; take the top-level reading, which is the one
    Signal K has already chosen between sources. Falls back to a bare object
    so the setting also works against a plainer endpoint.
    """
    for scope in (data.get("value") if isinstance(data, dict) else None, data):
        if not isinstance(scope, dict):
            continue
        for la, lo in (("latitude", "longitude"), ("lat", "lon"), ("lat", "lng")):
            if isinstance(scope.get(la), (int, float)) and \
               isinstance(scope.get(lo), (int, float)):
                lat, lon = float(scope[la]), float(scope[lo])
                if -90 <= lat <= 90 and -180 <= lon <= 180:
                    return lat, lon
    return None


class _LivePosition:
    """Background poller for HOME_SOURCE.

    Polls on its own thread so that nothing on the request path ever waits on
    the boat's network, which on a marina wifi is not a safe thing to do. The
    last good fix is kept and used until a better one arrives: a receiver that
    has lost contact with the GPS has not moved, and a stale position a few
    hundred metres out changes nothing about a 500-mile radius.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._fix = None          # (lat, lon, iso timestamp or None)
        self._at = 0.0            # time.time() of that fix
        self._thread = None
        self._fails = 0

    def start(self):
        if self._thread is not None or not HOME_SOURCE:
            return
        self._thread = threading.Thread(target=self._loop, name="position",
                                        daemon=True)
        self._thread.start()

    def _loop(self):
        while True:
            self._poll()
            time.sleep(max(15.0, float(HOME_REFRESH_S or 300.0)))

    def _poll(self):
        try:
            req = urllib.request.Request(HOME_SOURCE,
                                         headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:
            self._fails += 1
            # Loud once, then rarely: a boat with the instruments off should
            # not fill the journal.
            if self._fails == 1 or self._fails % 60 == 0:
                log.warning("position source unreachable (%d attempt(s)): %s",
                            self._fails, e)
            return
        got = _extract_latlon(data)
        if not got:
            self._fails += 1
            if self._fails == 1:
                log.warning("position source returned no usable position")
            return
        stamp = data.get("timestamp") if isinstance(data, dict) else None
        with self._lock:
            first = self._fix is None
            self._fix, self._at = (got[0], got[1], stamp), time.time()
        if first or self._fails:
            log.info("position from %s: %.5f, %.5f", HOME_SOURCE, got[0], got[1])
        self._fails = 0

    def fix(self):
        with self._lock:
            return self._fix, self._at


LIVE_POSITION = _LivePosition()


def current_home():
    """Where the receiver is: a live fix if there is one, else the config.

    Returns (lat, lon, source, age_seconds) or None when position handling is
    switched off altogether.
    """
    LIVE_POSITION.start()
    fix, at = LIVE_POSITION.fix()
    if fix:
        return fix[0], fix[1], "live", max(0.0, time.time() - at)
    if HOME_LAT is not None and HOME_LON is not None:
        return float(HOME_LAT), float(HOME_LON), "config", None
    return None


def positions_in(text):
    """find_positions() with the configured home position applied.

    Returns [] when no home is set, which is what disables the feature: a map
    pin on a position five thousand miles away is noise, and without a home
    position there is no way to tell the difference.
    """
    home = current_home()
    if home is None:
        return []
    return find_positions(text, home=(home[0], home[1]),
                          max_nm=COORD_MAX_NM)


def find_positions(text, home=None, max_nm=None):
    """Positions mentioned in a transcript, as degrees and decimal minutes.

    A longitude whose hemisphere the decoder lost -- "33-11.870 north by
    117-44", where "west" came through as "Texas" -- is resolved only when a
    home position is configured: whichever hemisphere puts the point nearer
    home wins, and the result still has to pass the distance check. Without a
    home position an unmarked group is discarded rather than guessed at.
    """
    seq = []
    for m in _POS_RE.finditer(_normalise(text)):
        val = _value(m)
        if val is None:
            continue
        hem = (m.group("hem") or "")[:1]
        if hem in ("n", "s"):
            if val <= 90:
                seq.append(("lat", -val if hem == "s" else val))
            elif val <= 180:
                # Above 90 is past the pole, so the number is sound and the
                # word is not: "117 degrees 13.252 north" is a longitude that
                # was heard as a latitude. Hand it to the unknown-hemisphere
                # path, which picks the sign that lands nearer home and still
                # has to clear the distance check. Measured on a Ch22A
                # broadcast of 11 October that otherwise produced no position
                # at all.
                seq.append(("?", val))
        elif hem in ("e", "w"):
            if val <= 180:
                seq.append(("lon", -val if hem == "w" else val))
        else:
            seq.append(("?", val))

    out, i = [], 0
    while i < len(seq) - 1:
        kind, lat = seq[i]
        nkind, lon = seq[i + 1]
        # A filler word between the fraction and the hemisphere -- "decimal 9
        # OR north", "decimal 442 TO north" -- costs the group its hemisphere
        # and leaves it unknown. Enumerating the filler words is a losing
        # game; an unknown group sitting in front of a known longitude is a
        # latitude, if it could be one at all. Still distance-checked below,
        # and reported as assumed.
        lat_guessed = False
        if kind == "?" and nkind == "lon" and lat <= 90:
            kind, lat_guessed = "lat", True
        if kind != "lat" or nkind not in ("lon", "?"):
            i += 1
            continue
        if nkind == "?":
            if not home or lon > 180:
                i += 1
                continue
            # Pick the hemisphere that puts it nearer home, then let the
            # distance check below decide whether to keep it at all.
            lon = min((lon, -lon), key=lambda v: haversine_nm(
                home[0], home[1], lat, v))
        entry = {"lat": round(lat, 6), "lon": round(lon, 6),
                 "label": format_position(lat, lon),
                 "url": maps_url(lat, lon),
                 "assumed": nkind == "?" or lat_guessed}
        if home:
            entry["nm"] = round(haversine_nm(home[0], home[1], lat, lon), 1)
            if max_nm and entry["nm"] > max_nm:
                i += 2
                continue
            # Framed to show both, which is the only way to tell at a glance
            # whether something is near you or on the far side of the bight.
            entry["url_fit"] = maps_url_fit(lat, lon, home[0], home[1],
                                            entry["nm"])
        out.append(entry)
        i += 2
    return out


# ============================== Configuration file ==============================
# Channels, names, modulation and filter settings live in watchkeeper.toml so
# the program itself never has to be edited to add a frequency or move to a
# different band.

CONFIG_SEARCH = [
    "watchkeeper.toml",
    os.path.expanduser("~/watchkeeper.toml"),
    os.path.join(BASE_DIR, "watchkeeper.toml"),
]

# Per-preset settings that override module defaults when that preset is
# selected. Only one preset runs per process, so applying them to the module
# globals at startup is safe and keeps the signal path free of settings
# plumbing. Key in the file -> global name here.
PRESET_OVERRIDES = {
    "audio_hi_hz": "AM_AUDIO_HI",
    "fm_audio_hi_hz": "FM_AUDIO_HI",
    "vad_filter": "VAD_FILTER",
    "no_speech_threshold": "NO_SPEECH_THRESHOLD",
    "log_prob_threshold": "LOG_PROB_THRESHOLD",
    "max_tokens_per_second": "MAX_TOKENS_PER_SECOND",
    "thermal_pause_above": "THERMAL_PAUSE_ABOVE",
    "thermal_resume_below": "THERMAL_RESUME_BELOW",
    "thermal_max_wait_s": "THERMAL_MAX_WAIT_S",
    "hallucination_list": "HALLUCINATION_LIST_PATH",
    # Decode cost settings are per-preset as well as global: a band with sparse
    # traffic can afford a temperature ladder that a busy one cannot.
    "beam_size": "BEAM_SIZE",
    "temperatures": "WHISPER_TEMPERATURES",
    "loop_retry_temperatures": "LOOP_RETRY_TEMPERATURES",
    "compression_ratio_threshold": "COMPRESSION_RATIO_THRESHOLD",
    "squelch_dbfs": "AM_SQUELCH_DBFS",
    "open_margin_db": "AM_OPEN_MARGIN_DB",
    "close_margin_db": "AM_CLOSE_MARGIN_DB",
    "hang_s": "AM_HANG_S",
    "preroll_s": "AM_PREROLL_S",
    "carrier_tail_keep_s": "CARRIER_TAIL_KEEP_S",
    "tail_keep_s": "AM_TAIL_KEEP_S",
    "min_message_s": "MIN_MESSAGE_S",
    "min_snr_db": "MIN_SNR_DB",
    "limiter_crest": "LIMITER_CREST",
    "target_rms": "TARGET_RMS",
    "max_norm_gain_db": "MAX_NORM_GAIN_DB",
    "min_transcribe_quality": "MIN_TRANSCRIBE_QUALITY",
    "always_min_quality": "ALWAYS_MIN_QUALITY",
    "thermal_sample_s": "THERMAL_SAMPLE_S",
    "thermal_history_days": "THERMAL_HISTORY_DAYS",
    "keep_above_quality": "KEEP_ABOVE_QUALITY",
    "min_transcribe_s": "MIN_TRANSCRIBE_S",
    "always_transcribe": "ALWAYS_TRANSCRIBE",
    "transcribe_channels": "TRANSCRIBE_CHANNELS",
    "transcribe_backlog": "TRANSCRIBE_BACKLOG",
    "max_message_s": "MAX_MESSAGE_S",
    "fm_open_noise": "CARRIER_OPEN_NOISE",
    "fm_close_noise": "CARRIER_CLOSE_NOISE",
    "fm_split_silence_s": "SPLIT_SILENCE_S",
    "fm_target_message_s": "TARGET_MESSAGE_S",
}

STORAGE_OVERRIDES = {
    "base_dir": "BASE_DIR",
    "audio_dir": "AUDIO_DIR",
    "db_path": "DB_PATH",
}

RADIO_OVERRIDES = {
    "edge_measure": "EDGE_MEASURE",
    "reroll_short_quality": "REROLL_SHORT_QUALITY",
    "band_watch": "BAND_WATCH",
    "primary_model": "PRIMARY_MODEL",
    "primary_quant": "PRIMARY_QUANT",
    "primary_model_path": "PRIMARY_MODEL_PATH",
    "edge_head_trim_ms": "EDGE_HEAD_TRIM_MS",
    "edge_head_pad_ms": "EDGE_HEAD_PAD_MS",
    "edge_tail_trim_ms": "EDGE_TAIL_TRIM_MS",
    "edge_tail_pad_ms": "EDGE_TAIL_PAD_MS",
    "retry_min_s": "RETRY_MIN_S",
    "retry_min_cps": "RETRY_MIN_CPS",
    "retry_gain": "RETRY_GAIN",
    "reroll": "REROLL",
    "reroll_min_cps": "REROLL_MIN_CPS",
    "reroll_margin": "REROLL_MARGIN",
    "reroll_max_compress": "REROLL_MAX_COMPRESS",
    "reroll_min_s": "REROLL_MIN_S",
    "primary_chunk_s": "PRIMARY_CHUNK_S",
    "second_model": "SECOND_MODEL",
    "second_idle_release_s": "SECOND_IDLE_RELEASE_S",
    "second_pass_on_empty": "SECOND_PASS_ON_EMPTY",
    "second_pass_min_quality": "SECOND_PASS_MIN_QUALITY",
    "station_name": "STATION_NAME",
    "home_lat": "HOME_LAT",
    "home_lon": "HOME_LON",
    "coord_max_nm": "COORD_MAX_NM",
    "home_source": "HOME_SOURCE",
    "home_refresh_s": "HOME_REFRESH_S",
    "sample_rate": "SDR_SAMPLE_RATE",
    "gain": "SDR_GAIN",
    "ppm": "SDR_PPM",
    "device_index": "SDR_DEVICE_INDEX",
    "max_messages": "MAX_MESSAGES",
    "audio_hours": "AUDIO_HOURS",
    "max_record_gb": "MAX_RECORD_GB",
    "target_rms": "TARGET_RMS",
    "max_norm_gain_db": "MAX_NORM_GAIN_DB",
    "min_transcribe_quality": "MIN_TRANSCRIBE_QUALITY",
    "always_min_quality": "ALWAYS_MIN_QUALITY",
    "thermal_sample_s": "THERMAL_SAMPLE_S",
    "thermal_history_days": "THERMAL_HISTORY_DAYS",
    "keep_above_quality": "KEEP_ABOVE_QUALITY",
    "min_transcribe_s": "MIN_TRANSCRIBE_S",
    "always_transcribe": "ALWAYS_TRANSCRIBE",
    "transcribe_channels": "TRANSCRIBE_CHANNELS",
    "model": "MODEL_SIZE",
    "cpu_threads": "CPU_THREADS",
    "beam_size": "BEAM_SIZE",
    "temperatures": "WHISPER_TEMPERATURES",
    "loop_retry_temperatures": "LOOP_RETRY_TEMPERATURES",
    "compression_ratio_threshold": "COMPRESSION_RATIO_THRESHOLD",
    "low_conf_avg_logprob": "LOW_CONF_AVG_LOGPROB",
    "low_conf_no_speech": "LOW_CONF_NO_SPEECH",
}


def find_config(explicit=None):
    if explicit:
        if not os.path.exists(explicit):
            sys.exit(f"config file not found: {explicit}")
        return explicit
    for path in CONFIG_SEARCH:
        if os.path.exists(path):
            return path
    return None


def load_config(path):
    """Replace the built-in presets with those defined in the file.

    Validation happens here rather than at first use, so a typo in a frequency
    is reported before the dongle is ever opened.
    """
    with open(path, "rb") as f:
        cfg = tomllib.load(f)

    for key, name in RADIO_OVERRIDES.items():
        if key in cfg.get("radio", {}):
            globals()[name] = cfg["radio"][key]

    # Renamed when the log moved to nautical miles. Convert rather than
    # ignore, so an older config file does not silently lose its radius.
    if "coord_max_miles" in cfg.get("radio", {}):
        globals()["COORD_MAX_NM"] = float(cfg["radio"]["coord_max_miles"]) * 0.8689762
        log.warning("coord_max_miles is deprecated; rename it to coord_max_nm "
                    "(converted to %.0f nm)", COORD_MAX_NM)

    # Paths are resolved after base_dir so that setting only base_dir moves
    # everything, while audio_dir or db_path can still be pointed elsewhere --
    # which is how the recordings end up on tmpfs while the database stays on
    # durable storage.
    store = cfg.get("storage", {})
    if "base_dir" in store:
        base = os.path.expanduser(store["base_dir"])
        globals()["BASE_DIR"] = base
        globals()["AUDIO_DIR"] = os.path.join(base, "audio")
        globals()["DB_PATH"] = os.path.join(base, "watchkeeper.db")
    for key in ("audio_dir", "db_path"):
        if key in store:
            globals()[STORAGE_OVERRIDES[key]] = os.path.expanduser(store[key])

    _refresh_preset_defaults()

    presets = {}
    for name, body in cfg.get("preset", {}).items():
        if "center_hz" not in body:
            sys.exit(f"[preset.{name}] is missing center_hz")
        mode = body.get("mode", "nfm")
        if mode not in ("am", "nfm"):
            sys.exit(f"[preset.{name}] mode must be 'am' or 'nfm', got {mode!r}")
        chans = []
        for c in body.get("channels", []):
            if "name" not in c or "freq" not in c:
                sys.exit(f"[preset.{name}] every channel needs name and freq")
            chans.append(ChannelSpec(
                name=str(c["name"]),
                freq_hz=int(c["freq"]),
                voice=bool(c.get("voice", c.get("role", "voice") == "voice")),
                role=str(c.get("role", "voice")),
            ))
        if not chans:
            sys.exit(f"[preset.{name}] has no channels")
        presets[name] = {
            "center_hz": int(body["center_hz"]),
            "mode": mode,
            # An absent or empty prompt means no priming at all. Whisper is
            # given nothing to reach for, so what it invents on noise is
            # generic rather than domain-plausible -- and generic inventions
            # are the ones the filters can catch.
            "prompt": (body.get("prompt") or "").strip() or None,
            "channels": chans,
            "settings": {k: v for k, v in body.items() if k in PRESET_OVERRIDES},
        }

    if not presets:
        sys.exit(f"{path} defines no presets")
    globals()["PRESETS"] = presets
    return presets


# Baseline for anything a preset does not set, so one preset's settings cannot
# leak into the next. Refreshed after the [radio] section is read, which makes
# [radio] the default and the preset the override for keys that appear in both.
_PRESET_DEFAULTS = {name: globals()[name] for name in PRESET_OVERRIDES.values()}


def _refresh_preset_defaults():
    _PRESET_DEFAULTS.clear()
    _PRESET_DEFAULTS.update({n: globals()[n] for n in PRESET_OVERRIDES.values()})


def apply_preset_settings(preset):
    for name, default in _PRESET_DEFAULTS.items():
        globals()[name] = default
    for key, value in preset.get("settings", {}).items():
        globals()[PRESET_OVERRIDES[key]] = value


def validate_preset(name, preset):
    """Catch a bad frequency before the radio is touched."""
    center = preset["center_hz"]
    edge = 0.5 * globals()["SDR_SAMPLE_RATE"]
    problems = []
    for c in preset["channels"]:
        off = c.freq_hz - center
        if abs(off) >= edge:
            problems.append(
                f"{c.name} at {c.freq_hz/1e6:.4f} MHz is {abs(off)/1e6:.3f} MHz "
                f"from center, outside the {globals()['SDR_SAMPLE_RATE']/1e6:.3f} "
                f"MHz capture")
        cycles = off * CHUNK_SECONDS
        if abs(cycles - round(cycles)) > 1e-9:
            problems.append(
                f"{c.name}: offset {off} Hz is not a multiple of "
                f"{1/CHUNK_SECONDS:g} Hz")
    if problems:
        sys.exit(f"[preset.{name}] is not usable:\n  " + "\n  ".join(problems))

    limit = 0.4 * globals()["SDR_SAMPLE_RATE"]
    edgy = [c for c in preset["channels"] if abs(c.freq_hz - center) > limit]
    for c in edgy:
        log.warning("preset %s: %s is %.0f kHz from center, past the %.0f kHz "
                    "point where the tuner starts rolling off; expect a few dB "
                    "of loss", name, c.name, abs(c.freq_hz - center) / 1e3,
                    limit / 1e3)


# ============================== SDR capture ==============================

class SdrSource:
    """Runs rtl_sdr and hands raw uint8 I/Q chunks to a bounded queue.

    The reader runs in its own thread so that a slow consumer can never stall
    the USB pipe. When the queue fills, the oldest chunk is dropped and the
    loss is counted, because silently losing audio is worse than knowing you
    lost it.
    """

    def __init__(self, center_hz: int, queue_depth: int = QUEUE_DEPTH,
                 record_path: str = None, max_gb: float = MAX_RECORD_GB):
        self.center_hz = center_hz
        self.chunk_bytes = int(SDR_SAMPLE_RATE * CHUNK_SECONDS) * 2
        self.q: "queue.Queue[bytes]" = queue.Queue(maxsize=queue_depth)
        # Filled in by the DSP loop so a drop can say whether the loop
        # was working too hard or waiting for a core. Plain floats, read
        # and written without a lock: a torn read costs one imprecise
        # diagnostic line and nothing else.
        self.load_busy = 0.0
        self.load_cpu = 0.0
        self.load_open = ""
        self.dropped_chunks = 0
        self.proc = None
        self._stop = threading.Event()
        self._threads = []
        self.record_path = record_path
        self.max_bytes = int(max_gb * 1e9)
        self._rec = None
        self._rec_bytes = 0

    def start(self):
        cmd = [
            "rtl_sdr",
            "-d", SDR_DEVICE_INDEX,
            "-f", str(self.center_hz),
            "-s", str(SDR_SAMPLE_RATE),
            "-g", SDR_GAIN,
            "-p", SDR_PPM,
            "-",
        ]
        log.info("starting: %s", " ".join(cmd))
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0
        )
        if self.record_path:
            self._rec = open(self.record_path, "wb", buffering=1024 * 1024)
            write_iq_sidecar(self.record_path, self.center_hz)
            log.info("recording raw I/Q to %s (%.1f MB/s, cap %.1f GB)",
                     self.record_path, SDR_SAMPLE_RATE * 2 / 1e6,
                     self.max_bytes / 1e9)
        self._threads = [
            threading.Thread(target=self._read_loop, daemon=True),
            threading.Thread(target=self._stderr_loop, daemon=True),
        ]
        for t in self._threads:
            t.start()

    def _read_exact(self, stdout, n: int) -> bytes:
        """Read exactly n bytes.

        Popen was opened with bufsize=0, so stdout is a raw FileIO and read()
        returns whatever a single syscall yielded -- typically the 256 KiB pipe
        buffer, not the full chunk. Treating that as EOF is wrong; loop instead
        and only stop on a genuinely empty read.
        """
        buf = bytearray(n)
        view = memoryview(buf)
        got = 0
        while got < n:
            if self._stop.is_set():
                return b""
            chunk = stdout.read(n - got)
            if not chunk:
                return b""  # real EOF
            view[got:got + len(chunk)] = chunk
            got += len(chunk)
        return bytes(buf)

    def _read_loop(self):
        stdout = self.proc.stdout
        while not self._stop.is_set():
            data = self._read_exact(stdout, self.chunk_bytes)
            if not data:
                rc = self.proc.poll()
                log.warning("rtl_sdr stream ended (exit code %s)", rc)
                break
            if self._rec is not None:
                if self._rec_bytes + len(data) > self.max_bytes:
                    log.warning("I/Q recording hit the %.1f GB cap; "
                                "closing the file and continuing live",
                                self.max_bytes / 1e9)
                    self._rec.close()
                    self._rec = None
                else:
                    self._rec.write(data)
                    self._rec_bytes += len(data)
            try:
                self.q.put_nowait(data)
            except queue.Full:
                try:
                    self.q.get_nowait()
                    self.dropped_chunks += 1
                    if self.dropped_chunks % 20 == 1:
                        log.warning(
                            "DSP behind real time: dropped %d chunks (%.1f s of "
                            "audio); last 10 s: busy %.2f realtime (cpu %.2f, "
                            "starved %.2f), queue %d/%d%s",
                            self.dropped_chunks, self.dropped_chunks * CHUNK_SECONDS,
                            self.load_busy, self.load_cpu,
                            max(0.0, self.load_busy - self.load_cpu),
                            self.q.qsize(), self.q.maxsize,
                            ", open " + self.load_open if self.load_open else "",
                        )
                except queue.Empty:
                    pass
                try:
                    self.q.put_nowait(data)
                except queue.Full:
                    pass
        self.q.put(b"")  # sentinel

    def _stderr_loop(self):
        """rtl_sdr reports PLL lock failures and sample loss here. Do not
        discard it -- 'cb transfer status' messages are how you find out the
        dongle is overheating or the USB link is marginal."""
        for raw in iter(self.proc.stderr.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if line:
                log.info("rtl_sdr: %s", line)

    def stop(self):
        self._stop.set()
        if self._rec is not None:
            self._rec.close()
            log.info("wrote %.2f GB of I/Q (%.0f s)", self._rec_bytes / 1e9,
                     self._rec_bytes / (SDR_SAMPLE_RATE * 2))
            self._rec = None
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


def spectral_flatness(audio, sr=None):
    """Geometric over arithmetic mean of the voice-band spectrum.

    Speech has formants, so its spectrum is lumpy and the ratio sits low
    (0.01-0.15). Noise and most digital modes are flat and sit near 0.55.
    Unlike any level-based measure this is unaffected by gain, limiting or
    the FM capture effect, and it reflects what ARRIVED rather than how good
    the carrier was at our own antenna -- which is what decides whether the
    decoder can make sense of it.
    """
    sr = sr or AUDIO_RATE
    if audio is None or audio.size < 1024:
        return None
    N = 512
    step = N // 2
    frames = [audio[i:i + N] for i in range(0, audio.size - N, step)]
    if not frames:
        return None
    rms = np.array([float(np.sqrt(np.mean(f ** 2))) for f in frames])
    if not rms.size:
        return None
    cut = float(np.percentile(rms, 60))
    win = np.hanning(N)
    freqs = np.fft.rfftfreq(N, 1.0 / sr)
    band = (freqs > 300) & (freqs < 3400)
    vals = []
    for f, r in zip(frames, rms):
        if r <= cut or r < 1e-5:
            continue
        P = np.maximum(np.abs(np.fft.rfft(f * win)) ** 2, 1e-20)[band]
        vals.append(float(np.exp(np.mean(np.log(P))) / np.mean(P)))
    return float(np.median(vals)) if vals else None


def transcribe_gate(channel, quality, duration_s):
    """Why this clip should not be decoded, or None to go ahead.

    Returns a reason string so the log and the web interface can say which
    gate fired rather than leaving a silently empty transcript.
    """
    # Checked before always_transcribe: a channel outside the whitelist is
    # not decoded even if it is also named there. Startup warns if the two
    # lists disagree, because that combination is always a mistake.
    if TRANSCRIBE_CHANNELS and channel not in TRANSCRIBE_CHANNELS:
        return "channel not in transcribe_channels"
    if channel in ALWAYS_TRANSCRIBE:
        # Still decoded far below the ordinary floor -- that is what this
        # list is for -- but not when the audio is hopeless. A 42% clip on
        # Ch16 costs a full decode and comes back as subtitle boilerplate,
        # which is worse than silence because it reads like traffic.
        if (ALWAYS_MIN_QUALITY > 0 and quality is not None
                and quality < ALWAYS_MIN_QUALITY):
            return "readability %.1f below %.0f (priority channel)" % (
                quality, ALWAYS_MIN_QUALITY)
        return None
    if MIN_TRANSCRIBE_S > 0 and duration_s < MIN_TRANSCRIBE_S:
        return "under %.1fs" % MIN_TRANSCRIBE_S
    # quality is None, not 0, when the readability metric had no opinion -- a
    # steady carrier has constant frame energy, so the loud-frame filter in
    # spectral_flatness keeps nothing. Gating on that would silently drop
    # every continuous transmission, so None always passes.
    if (MIN_TRANSCRIBE_QUALITY > 0 and quality is not None
            and quality < MIN_TRANSCRIBE_QUALITY):
        # One decimal on the measured value: at %.0f a clip scoring 54.9
        # prints as "readability 55 below 55", which reads as a bug.
        return "readability %.1f below %.0f" % (quality, MIN_TRANSCRIBE_QUALITY)
    return None


def quality_score(flat):
    """Flatness mapped to 0-100, higher meaning more readable.

    Calibrated against clips whose transcription outcome is known: the ones
    that decoded correctly sit at 84-95, the ones the decoder invented text
    for sit at 47-52. A cut around 60 separates them.
    """
    if flat is None:
        return None
    return float(np.clip((FLATNESS_NOISE - flat) /
                         (FLATNESS_NOISE - FLATNESS_SPEECH) * 100.0, 0.0, 100.0))


# ---------------------------------------------------------------------------
# Channel 70
# ---------------------------------------------------------------------------
DSC_MIN_S = 1.7            # decode_file() rejects under 1.5; leave headroom


def decode_dsc(path, audio):
    """Decode one Ch70 burst. Returns the decoder's dict, or None.

    Never raises. This runs inside the receive path, and no third-party
    decoder gets to interrupt the watch because it met audio it disliked.
    """
    tmp = None
    try:
        import numpy as _np
        import soundfile as _sf
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import dsc_decode
        from pathlib import Path

        src = path
        # Pad a COPY. The archived recording stays exactly as received.
        if audio.size < DSC_MIN_S * AUDIO_RATE:
            pad = int(DSC_MIN_S * AUDIO_RATE) - audio.size
            tmp = path + ".padded.wav"
            _sf.write(tmp, _np.concatenate(
                [audio, _np.zeros(pad, dtype=audio.dtype)]),
                AUDIO_RATE, subtype="PCM_16")
            src = tmp
        return dsc_decode.decode_file(Path(src))
    except Exception as exc:                            # noqa: BLE001
        log.warning("DSC decode failed on %s: %s", os.path.basename(path), exc)
        return None
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _dsc_text(v):
    """Pull a readable name out of the decoder's {symbol, name} shapes."""
    if isinstance(v, dict):
        for k in ("name", "text", "value", "symbol"):
            if v.get(k) is not None:
                return str(v[k])
        return None
    return None if v is None else str(v)


def _dsc_comms(v):
    """The subsequent-communications element, in words.

    _dsc_text() looks for name/text/value/symbol keys. The decoder's
    communication dict has none of them -- it is
    {"kind": ..., "primary": {...}, "secondary": {...}, "elements": [...]}
    -- so every comms column has been NULL since the table was created,
    and the working channel of every voice call request was thrown away.
    The channel is the whole point of such a call: it says where the
    conversation is about to happen.
    """
    if not isinstance(v, dict):
        return _dsc_text(v)
    parts = []
    for key in ("primary", "secondary"):
        e = v.get(key)
        if not isinstance(e, dict):
            continue
        if e.get("channel") is not None:
            parts.append("channel %s" % e["channel"])
        elif e.get("frequency") is not None:
            parts.append("%s" % e["frequency"])
        else:
            t = _dsc_text(e)
            if t:
                parts.append(t)
    if not parts:
        t = _dsc_text(v.get("kind"))
        return t or None
    # The same channel twice (an element repeated for error detection)
    # is one channel, not two.
    seen = []
    for p in parts:
        if p not in seen:
            seen.append(p)
    return ", ".join(seen)


def _dsc_time(v):
    """The sender's own clock, as HH:MM.

    The decoder hands back {"raw": "0131", "valid": True, "hour": 1,
    "minute": 31} -- no name or value field, so _dsc_text found nothing in
    it and every utc came back NULL. Hence its own helper.
    """
    if not isinstance(v, dict) or v.get("valid") is False:
        return None
    h, m = v.get("hour"), v.get("minute")
    if h is None or m is None:
        return _dsc_text(v.get("raw"))
    try:
        return "%02d:%02d" % (int(h), int(m))
    except (TypeError, ValueError):
        return None


def dsc_fields(call):
    """Flatten one call into the typed columns, defensively.

    The decoder's per-format message dicts are not identical, so every
    lookup here tolerates absence. Anything this misses is still in `raw`.
    """
    out = {k: None for k in ("fmt", "category", "self_id", "address",
                             "nature", "lat", "lon", "utc", "comms",
                             "ecc_ok", "score")}
    if not isinstance(call, dict):
        return out
    out["fmt"] = _dsc_text(call.get("format"))
    out["category"] = _dsc_text(call.get("category"))
    out["self_id"] = _dsc_text(call.get("self_id"))
    out["address"] = _dsc_text(call.get("address"))
    ecc = call.get("ecc")
    if isinstance(ecc, dict) and ecc.get("ok") is not None:
        out["ecc_ok"] = 1 if ecc["ok"] else 0
    conf = call.get("confidence")
    if isinstance(conf, dict):
        try:
            out["score"] = float(conf.get("score"))
        except (TypeError, ValueError):
            pass
    msg = call.get("message")
    if isinstance(msg, dict):
        out["nature"] = _dsc_text(msg.get("nature"))
        out["utc"] = _dsc_time(msg.get("utc"))
        out["comms"] = (_dsc_comms(msg.get("communication"))
                        or _dsc_comms(msg.get("subsequent_communication")))
        pos = msg.get("position")
        # valid=False is the sender transmitting 9999999999, "position not
        # available". Guard on it: a decoder that also filled latitude with
        # 0.0 would otherwise put the casualty on Null Island.
        if isinstance(pos, dict) and pos.get("valid") is not False:
            for a, b in (("lat", "latitude"), ("lon", "longitude")):
                v = pos.get(a, pos.get(b))
                try:
                    out[a] = float(v)
                except (TypeError, ValueError):
                    pass
    return out


def soc_temperature():
    """SoC temperature in degrees C, or None where it cannot be read."""
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def fan_rpm():
    """Fan speed in RPM, or None where there is no kernel-controlled fan.

    The hwmon number is not stable across boots, so this globs rather than
    hardcoding hwmon0. A case fan wired straight to 5 V has no entry here at
    all, which is itself worth recording: it means the fan curve settings in
    config.txt are doing nothing.
    """
    for path in glob.glob("/sys/devices/platform/cooling_fan/hwmon/"
                          "hwmon*/fan1_input"):
        try:
            with open(path) as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            continue
    return None


def load_average():
    try:
        with open("/proc/loadavg") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def fstab_tmpfs_for(path: str) -> bool:
    """Is there a LIVE fstab entry mounting tmpfs at exactly this path?

    Partner to filesystem_of(). Together they catch the case worth warning
    about: an fstab that promises a tmpfs, and a mount that never came up,
    so the recordings are quietly going to the card.

    This used to be a substring search over the whole file -- "tmpfs" found
    anywhere and the path found anywhere. A commented-out entry matched just
    as well as a live one, so an operator who deliberately moved the
    recordings to durable storage by commenting the line out was warned
    about it on every single start. A warning that is always wrong is worse
    than no warning: it teaches you to stop reading them.

    So: comments stripped, blank lines skipped, and the type checked in its
    own column rather than anywhere on the line. A trailing slash on the
    mountpoint is the same mountpoint.
    """
    want = os.path.normpath(os.path.expanduser(path))
    try:
        with open("/etc/fstab") as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                parts = line.split()
                # device, mountpoint, type -- anything shorter is not an entry.
                if len(parts) < 3:
                    continue
                if parts[2] == "tmpfs" and os.path.normpath(parts[1]) == want:
                    return True
    except OSError:
        # No fstab, or unreadable. Nothing to warn about either way.
        pass
    return False


def filesystem_of(path: str) -> str:
    """Filesystem type backing a path, from /proc/mounts.

    Used to say out loud whether the recordings are on tmpfs. A tmpfs mount
    that silently failed to come up leaves a perfectly usable directory on the
    SD card underneath, so without checking there is nothing to notice.
    """
    try:
        target = os.path.realpath(path)
        best, best_type = "", "unknown"
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mount = parts[1]
                if (target == mount or target.startswith(mount.rstrip("/") + "/")) \
                        and len(mount) > len(best):
                    best, best_type = mount, parts[2]
        return best_type
    except OSError:
        return "unknown"


def write_iq_sidecar(path: str, center_hz: int):
    meta = {
        "center_hz": center_hz,
        "sample_rate": SDR_SAMPLE_RATE,
        "format": "u8 interleaved I/Q, as produced by rtl_sdr",
        "gain_db": SDR_GAIN,
        "ppm": SDR_PPM,
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    with open(path + ".json", "w") as f:
        json.dump(meta, f, indent=2)


def read_iq_sidecar(path: str):
    try:
        with open(path + ".json") as f:
            return json.load(f)
    except OSError:
        return {}


class FileSource:
    """Replays a recorded I/Q capture in place of the dongle.

    Runs as fast as the DSP allows rather than in real time, which is the whole
    point: a few minutes of real Ch 16 traffic can be pushed through the
    channelizer repeatedly at a desk while tuning squelch thresholds and
    segmentation, with no antenna and no waiting.
    """

    def __init__(self, path: str, queue_depth: int = 8):
        self.path = path
        self.meta = read_iq_sidecar(path)
        self.center_hz = self.meta.get("center_hz")
        rate = self.meta.get("sample_rate", SDR_SAMPLE_RATE)
        if rate != SDR_SAMPLE_RATE:
            raise ValueError(
                f"{path} was recorded at {rate} S/s but this build runs at "
                f"{SDR_SAMPLE_RATE}; the channel offsets would be wrong")
        self.chunk_bytes = int(SDR_SAMPLE_RATE * CHUNK_SECONDS) * 2
        self.q: "queue.Queue[bytes]" = queue.Queue(maxsize=queue_depth)
        # Filled in by the DSP loop so a drop can say whether the loop
        # was working too hard or waiting for a core. Plain floats, read
        # and written without a lock: a torn read costs one imprecise
        # diagnostic line and nothing else.
        self.load_busy = 0.0
        self.load_cpu = 0.0
        self.load_open = ""
        self.dropped_chunks = 0
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        size = os.path.getsize(self.path)
        log.info("replaying %s: %.2f GB, %.0f s of capture at %.3f MHz",
                 self.path, size / 1e9, size / (SDR_SAMPLE_RATE * 2),
                 (self.center_hz or 0) / 1e6)
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()

    def _read_loop(self):
        with open(self.path, "rb") as f:
            while not self._stop.is_set():
                data = f.read(self.chunk_bytes)
                if len(data) < self.chunk_bytes:
                    break
                self.q.put(data)          # block rather than drop; not live
        self.q.put(b"")

    def stop(self):
        self._stop.set()


# ============================== DSP ==============================

_U8_LUT = ((np.arange(256, dtype=np.float32) - 127.5) / 127.5).astype(np.float32)


def u8_to_complex(raw: bytes) -> np.ndarray:
    buf = np.frombuffer(raw, dtype=np.uint8)
    out = np.empty(buf.size // 2, dtype=np.complex64)
    out.real = _U8_LUT[buf[0::2]]
    out.imag = _U8_LUT[buf[1::2]]
    return out


class PolyphaseDecimator:
    """FIR decimator with state carried across chunks.

    scipy's upfirdn has no state, so we prepend the tail of the previous chunk
    and discard the outputs that depend on the zero-padded warm-up. Requires
    len(taps) - 1 to be a multiple of the decimation factor, and the input
    length to be a multiple of it too, which keeps the output length constant.
    """

    def __init__(self, taps: np.ndarray, factor: int, dtype=np.complex64):
        self.taps = taps.astype(np.float32)
        self.factor = factor
        self.history = (len(self.taps) // factor) * factor
        assert self.history >= len(self.taps) - 1
        self.skip = self.history // factor
        self.state = np.zeros(self.history, dtype=dtype)

    def __call__(self, x: np.ndarray) -> np.ndarray:
        assert len(x) % self.factor == 0, "chunk length must divide evenly"
        ext = np.concatenate((self.state, x))
        y = upfirdn(self.taps, ext, up=1, down=self.factor)
        self.state = ext[-self.history:]
        return y[self.skip: self.skip + len(x) // self.factor]


class OnePoleDeemphasis:
    def __init__(self, tau: float, fs: float):
        a = 1.0 - np.exp(-1.0 / (fs * tau))
        self.b = np.array([a], dtype=np.float64)
        self.a = np.array([1.0, -(1.0 - a)], dtype=np.float64)
        self.zi = lfilter_zi(self.b, self.a) * 0.0

    def __call__(self, x: np.ndarray) -> np.ndarray:
        y, self.zi = lfilter(self.b, self.a, x, zi=self.zi)
        return y.astype(np.float32)


def limit(audio: np.ndarray) -> np.ndarray:
    """Look-ahead limiter applied to a finished message.

    A waveshaper cannot fix a key-up transient: something six times over the
    ceiling still comes out at the ceiling, just without the clipping
    harmonics, and it is still a bang. What works is reducing gain *before*
    the peak arrives and restoring it gradually afterwards, which is audible
    as a brief dip rather than a click.

    Running this on the finished message rather than per chunk means the
    look-ahead needs no state and cannot glitch at a chunk boundary.
    """
    if audio.size == 0:
        return audio
    ceiling = min(0.9, LIMITER_CREST * TARGET_RMS)
    peak = float(np.max(np.abs(audio)))
    if peak <= ceiling:
        return audio

    n_la = max(1, int(LIMITER_LOOKAHEAD_S * AUDIO_RATE))
    need = np.minimum(1.0, ceiling / np.maximum(np.abs(audio), 1e-9))
    # Symmetric running minimum: the gain is already down when the peak
    # arrives and stays down until it has passed.
    gain = minimum_filter1d(need, size=2 * n_la + 1, mode="nearest")
    # Smooth so the gain change itself is not a step, which would click too.
    gain = uniform_filter1d(gain, size=n_la, mode="nearest")
    return np.clip(audio * gain, -1.0, 1.0).astype(np.float32)


@dataclass
class Message:
    channel: str
    freq_hz: int
    start_sample: int
    audio: np.ndarray
    peak_db: float
    snr_db: float
    norm_gain: float = 1.0
    quality: float = None


class ChannelReceiver:
    """One channel: mix to baseband, filter, demodulate, gate, segment."""

    def __init__(self, spec: ChannelSpec, center_hz: int, chunk_len: int,
                 taps1: np.ndarray, taps2: np.ndarray, taps_audio: np.ndarray,
                 mode: str = "nfm"):
        self.spec = spec
        self.mode = mode
        offset = spec.freq_hz - center_hz

        # The oscillator is precomputed once. With the chunk length and channel
        # offsets both chosen so that offset * CHUNK_SECONDS is a whole number
        # of cycles, the same buffer can be reused every chunk with no phase
        # discontinuity at the seam -- and no per-sample trig at 2 MSPS.
        cycles = offset * CHUNK_SECONDS
        if abs(cycles - round(cycles)) > 1e-9:
            raise ValueError(
                f"{spec.name}: offset {offset} Hz gives {cycles} cycles per "
                f"{CHUNK_SECONDS}s chunk, which is not a whole number. The offset "
                f"must be a multiple of {1/CHUNK_SECONDS:g} Hz. Any center on a "
                f"12.5 kHz grid satisfies this for standard channel plans."
            )
        n = np.arange(chunk_len, dtype=np.float64)
        phase = -2.0 * np.pi * offset / SDR_SAMPLE_RATE * n
        self.osc = np.exp(1j * phase).astype(np.complex64)

        self.dec1 = PolyphaseDecimator(taps1, DECIM_STAGE1)
        self.dec2 = PolyphaseDecimator(taps2, DECIM_STAGE2)
        self.dec_audio = PolyphaseDecimator(taps_audio, 2, dtype=np.float32)
        self.deemph = OnePoleDeemphasis(DEEMPHASIS_TAU, IF_RATE)
        self.demod_state = np.complex64(0)

        # FM only: highpass used as a measurement tap for the noise squelch.
        self.noise_taps = firwin(65, NOISE_BAND_HZ, fs=IF_RATE, pass_zero=False)
        self.noise_zi = np.zeros(len(self.noise_taps) - 1, dtype=np.float64)

        # AM only: asymmetric tracker following the carrier amplitude. Dividing
        # the envelope by it gives modulation depth, which is independent of
        # signal strength -- the AM detector's own AGC.
        self.am_track_len = max(1, int(IF_RATE * AM_TRACK_MS / 1000))
        step = self.am_track_len / IF_RATE
        self.am_att = 1.0 - np.exp(-step / AM_ATTACK_S)
        self.am_rel = 1.0 - np.exp(-step / AM_RELEASE_S)
        self.am_carrier = 1e-3
        self.floor_dbfs = None       # set by the calibrator from references
        self.am_hang_limit = int(AM_HANG_S * 1000 / GATE_FRAME_MS)

        self.frame_len = int(IF_RATE * GATE_FRAME_MS / 1000)      # complex samples
        self.audio_per_frame = self.frame_len // 2

        # Thresholds live on the instance, not as module constants, so the
        # calibrator can retune them from the reference channels at runtime.
        self.open_noise = CARRIER_OPEN_NOISE
        self.close_noise = CARRIER_CLOSE_NOISE
        self.idle_noise = NOMINAL_IDLE_NOISE

        # State machine: "idle" -> "carrier" -> "speech"
        self.state = "idle"
        self.carrier_hang = 0
        self.carrier_hang_limit = int(CARRIER_HANG_S * 1000 / GATE_FRAME_MS)
        self.quiet_frames = 0
        self.quiet_limit = int(SPLIT_SILENCE_S * 1000 / GATE_FRAME_MS)
        # Squelch gain applied to the audio itself. A real squelch mutes
        # whenever the carrier is absent, not merely at the end of a
        # transmission: on a fluttering signal the carrier drops repeatedly and
        # every dropout is a burst of full-scale discriminator noise sitting in
        # the middle of the recording.
        self.mute_gain = 0.0
        self.speech_floor = SPEECH_ABS_THRESHOLD
        # Squelch gain applied to the audio itself. A real squelch mutes
        # whenever the carrier is absent, not merely at the end of a
        # transmission: on a fluttering signal the carrier drops repeatedly and
        # every dropout is a burst of full-scale discriminator noise sitting in
        # the middle of the recording.
        self.mute_gain = 0.0

        pre_s = AM_PREROLL_S if mode == "am" else PREROLL_S
        preroll_frames = int(pre_s * 1000 / GATE_FRAME_MS)
        self.preroll = collections.deque(maxlen=max(1, preroll_frames))
        self.msg_audio = []
        # Running length of msg_audio in samples. Kept beside the list
        # because the gate tests it once per 10 ms frame, and summing
        # the list there makes a long transmission quadratic in its own
        # length -- which is exactly when the capture can least afford
        # it. Maintained at every assignment, append and clear below.
        self.msg_samples = 0
        self.msg_start_sample = 0
        self.msg_peak = 0.0
        self.msg_snr_sum = 0.0
        self.msg_frames = 0

        # Populated by demodulate() so --monitor and the calibrator can read
        # live metrics without reaching into the signal path.
        self.last_noise = 1.0
        self.last_speech_db = -99.0
        self.last_power_db = -99.0
        # Diagnostics: the strongest carrier ever seen, how often the gate
        # opened, and how many of those were thrown away for being too short.
        # Together these answer "is anything actually transmitting here?"
        self.peak_carrier = -99.0
        self.opens = 0
        self.short_rejects = 0
        self.weak_rejects = 0
        # Durations of quiet runs seen inside speech, used by --monitor to
        # report what SPLIT_SILENCE_S should actually be for this station.
        self.gaps = collections.deque(maxlen=300)

    # -- signal path ------------------------------------------------------
    def _demod_am(self, base):
        """Envelope detection with an asymmetric carrier-tracking AGC.

        audio = (envelope - carrier) / carrier, so the output is modulation
        depth rather than absolute amplitude. A distant aircraft and a local
        tower come out at comparable level, which is what Whisper wants.

        The tracker runs at 1 ms resolution rather than per sample, so the
        asymmetry costs a short Python loop of a few hundred iterations per
        chunk instead of tens of thousands. The result is interpolated back to
        the sample rate; an AGC has no business changing faster than that
        anyway.
        """
        env = np.abs(base).astype(np.float32)
        n = env.size
        fl = self.am_track_len
        nf = n // fl
        if nf < 1:
            carrier = np.full(n, max(self.am_carrier, 1e-5), dtype=np.float32)
        else:
            # tolist() matters: numpy scalars in a Python loop are roughly
            # twenty times slower than plain floats, and this loop runs a few
            # hundred times per chunk per channel.
            frames = env[:nf * fl].reshape(nf, fl).mean(axis=1).tolist()
            c = float(self.am_carrier)
            att = float(self.am_att)
            rel = float(self.am_rel)
            track = [c]
            append = track.append
            for x in frames:
                c += (att if x > c else rel) * (x - c)
                append(c)
            self.am_carrier = c
            xp = np.concatenate(([-0.5 * fl], (np.arange(nf) + 0.5) * fl))
            carrier = np.interp(np.arange(n), xp,
                                np.asarray(track, dtype=np.float32)).astype(np.float32)

        carrier = np.maximum(carrier, 1e-5)
        if self.floor_dbfs is not None:
            floor_amp = 10.0 ** (self.floor_dbfs / 20.0)
            carrier = np.maximum(carrier, AM_AGC_FLOOR_MULT * floor_amp)
        return ((env - carrier) / carrier).astype(np.float32)

    def _demod_fm(self, base):
        prev = np.concatenate(([self.demod_state], base[:-1]))
        self.demod_state = base[-1]
        disc = np.angle(base * np.conj(prev)).astype(np.float32)
        disc *= IF_RATE / (2.0 * np.pi * FM_MAX_DEVIATION)
        return disc

    def demodulate(self, iq: np.ndarray):
        """Mix, filter, demodulate.

        Returns (noise, speech, audio) where `noise` is the per-frame FM noise
        metric used for carrier detection and `speech` is the per-frame audio
        RMS used for segmentation.
        """
        base = self.dec2(self.dec1(iq * self.osc))
        n_frames = len(base) // self.frame_len

        if self.mode == "am":
            # Reference channels are measurement taps: their audio is never
            # recorded, so there is no reason to run the detector on them.
            disc = (np.zeros(len(base), dtype=np.float32)
                    if self.spec.role == "reference" else self._demod_am(base))
            # Carrier power per frame, in dBFS. This is the AM discriminator.
            b_f = base[: n_frames * self.frame_len].reshape(n_frames, self.frame_len)
            power = np.mean(np.abs(b_f) ** 2, axis=1)
            noise = 10 * np.log10(np.maximum(power, 1e-12))
            audio = self.dec_audio(disc)
        else:
            disc = self._demod_fm(base)
            # FM noise squelch tap: energy above the voice band, taken before
            # de-emphasis, which would tilt the very band being measured.
            hf, self.noise_zi = lfilter(self.noise_taps, [1.0], disc, zi=self.noise_zi)
            hf_f = hf[: n_frames * self.frame_len].reshape(n_frames, self.frame_len)
            noise = np.sqrt(np.mean(hf_f ** 2, axis=1))
            audio = self.dec_audio(self.deemph(disc))
        a_f = audio[: n_frames * self.audio_per_frame].reshape(n_frames, self.audio_per_frame)
        speech = np.sqrt(np.mean(a_f ** 2, axis=1))

        if n_frames:
            self.last_noise = float(np.median(noise))
            if self.mode == "am":
                self.peak_carrier = max(self.peak_carrier, float(np.max(noise)))
            self.last_speech_db = 20 * np.log10(max(float(np.median(speech)), 1e-9))
            # Absolute channel power. The noise metric deliberately ignores
            # amplitude, so it cannot tell a live antenna from a disconnected
            # one -- both produce random phase. Power can.
            self.last_power_db = 10 * np.log10(
                max(float(np.mean(np.abs(base) ** 2)), 1e-12))
        return noise, speech, audio

    def process(self, iq: np.ndarray, sample_index: int):
        """Returns a list of completed Messages (usually empty)."""
        noise, speech, audio = self.demodulate(iq)
        if self.mode == "am":
            return self._gate_am(noise, audio, sample_index)
        return self._gate(noise, speech, audio, sample_index)

    # -- squelch and segmentation ----------------------------------------
    def _am_thresholds(self):
        """Open above the noise floor, but never below the absolute guard."""
        floor = self.floor_dbfs
        if floor is None:
            return AM_SQUELCH_DBFS, AM_SQUELCH_DBFS - 3.0
        return (max(AM_SQUELCH_DBFS, floor + AM_OPEN_MARGIN_DB),
                max(AM_SQUELCH_DBFS - 3.0, floor + AM_CLOSE_MARGIN_DB))

    def _am_ready(self):
        """The gate stays shut until the noise floor has been measured.

        The absolute guard is a backstop against a bad calibration, not a
        usable standalone threshold: it can sit only a couple of dB above the
        real floor, in which case ordinary noise peaks trip it. Better to miss
        the first twenty seconds than to fill the database with noise.
        """
        return self.floor_dbfs is not None

    def _gate_am(self, power_db, audio, sample_index):
        """An AM transmission is exactly one keying of the carrier.

        No speech sub-gate: unlike a continuously-keyed weather station, an
        aircraft or controller keys up, talks, and unkeys, so the carrier
        itself marks the message boundaries.
        """
        done = []
        if not self._am_ready():
            for i in range(len(power_db)):
                self.preroll.append(
                    audio[i * self.audio_per_frame:(i + 1) * self.audio_per_frame])
            return done

        base_sample = sample_index // (DECIM_STAGE1 * DECIM_STAGE2 * 2)
        open_thr, close_thr = self._am_thresholds()

        for i, p in enumerate(power_db):
            a = audio[i * self.audio_per_frame:(i + 1) * self.audio_per_frame]

            if self.state != "speech":
                self.preroll.append(a)
                if p > open_thr:
                    self.state = "speech"
                    self.opens += 1
                    self.quiet_frames = 0
                    self.msg_audio = list(self.preroll)
                    self.msg_samples = sum(x.size for x in self.msg_audio)
                    self.preroll.clear()
                    frames_back = len(self.msg_audio)
                    self.msg_start_sample = max(
                        0, base_sample + (i - frames_back) * self.audio_per_frame)
                    self.msg_peak = 0.0
                    self.msg_snr_sum = 0.0
                    self.msg_frames = 0
                continue

            self.msg_audio.append(a)
            self.msg_samples += a.size
            self.msg_frames += 1
            self.msg_snr_sum += p - (self.floor_dbfs if self.floor_dbfs is not None
                                     else AM_SQUELCH_DBFS)
            if a.size:
                self.msg_peak = max(self.msg_peak, float(np.max(np.abs(a))))

            if p < close_thr:
                self.quiet_frames += 1
            else:
                self.quiet_frames = 0

            total = self.msg_samples
            if (self.quiet_frames >= self.am_hang_limit
                    or total >= MAX_MESSAGE_S * AUDIO_RATE):
                msg = self._close(snr_is_db=True)
                if msg:
                    done.append(msg)
                self.state = "idle"
        return done

    def _gate(self, noise, speech, audio, sample_index):
        done = []
        base_sample = sample_index // (DECIM_STAGE1 * DECIM_STAGE2 * 2)
        open_lin = 10 ** (SPEECH_OPEN_MARGIN_DB / 20)
        close_lin = 10 ** (SPEECH_CLOSE_MARGIN_DB / 20)

        for i in range(len(noise)):
            nz = noise[i]
            sp = speech[i]
            a = audio[i * self.audio_per_frame:(i + 1) * self.audio_per_frame]

            # --- carrier detection ---
            if self.state == "idle":
                if nz < self.open_noise:
                    self.state = "carrier"
                    self.carrier_hang = 0
                    self.quiet_frames = 0
                    self.speech_floor = SPEECH_ABS_THRESHOLD
            else:
                if nz > self.close_noise:
                    self.carrier_hang += 1
                else:
                    self.carrier_hang = 0
                if self.carrier_hang >= self.carrier_hang_limit:
                    if self.state == "speech":
                        # Trim back to where the carrier actually went, not to
                        # where the gate decided it had gone.
                        msg = self._close(trim_frames=self.carrier_hang,
                                          tail_keep_s=CARRIER_TAIL_KEEP_S)
                        if msg:
                            done.append(msg)
                    self.state = "idle"
                    self.mute_gain = 0.0
                    self.preroll.clear()
                    continue

            if self.state == "idle":
                self.preroll.append(a)
                continue

            # --- speech gate, only meaningful while a carrier is present ---
            if self.state == "carrier":
                # Track the quiet-carrier level, but never below the absolute
                # threshold and only while not already in speech, so a long
                # transmission cannot drag the reference up and mute itself.
                self.speech_floor = (0.98 * self.speech_floor + 0.02 * sp
                                     if sp < self.speech_floor
                                     else 0.9995 * self.speech_floor + 0.0005 * sp)
                self.speech_floor = max(self.speech_floor, SPEECH_ABS_THRESHOLD)

                self.preroll.append(a)
                if sp > self.speech_floor * open_lin:
                    self.state = "speech"
                    self.quiet_frames = 0
                    self.msg_audio = list(self.preroll)
                    self.msg_samples = sum(x.size for x in self.msg_audio)
                    self.preroll.clear()
                    frames_back = len(self.msg_audio)
                    self.msg_start_sample = max(
                        0, base_sample + (i - frames_back) * self.audio_per_frame
                    )
                    self.msg_peak = 0.0
                    self.msg_snr_sum = 0.0
                    self.msg_frames = 0
                continue

            # --- accumulating a message ---
            # Mute across any moment the carrier is not present, ramping over
            # the frame so the transition itself does not click.
            target = 1.0 if nz <= self.close_noise else 0.0
            if target != self.mute_gain or target == 0.0:
                a = a * np.linspace(self.mute_gain, target, a.size,
                                    dtype=np.float32)
            self.mute_gain = target
            self.msg_audio.append(a)
            self.msg_samples += a.size
            self.msg_frames += 1
            self.msg_snr_sum += nz
            if a.size:
                self.msg_peak = max(self.msg_peak, float(np.max(np.abs(a))))

            if sp < self.speech_floor * close_lin:
                self.quiet_frames += 1
            else:
                if self.quiet_frames:
                    self.gaps.append(self.quiet_frames * GATE_FRAME_MS / 1000.0)
                self.quiet_frames = 0

            total = self.msg_samples
            long_enough = total >= TARGET_MESSAGE_S * AUDIO_RATE
            if ((self.quiet_frames >= self.quiet_limit and long_enough)
                    or total >= MAX_MESSAGE_S * AUDIO_RATE):
                msg = self._close()
                if msg:
                    done.append(msg)
                self.state = "carrier"
        return done

    def _close(self, snr_is_db: bool = False, trim_frames: int = None,
               tail_keep_s: float = None):
        # Record the gap that ended this message. Without this the histogram
        # only ever shows gaps that were followed by more speech, so every gap
        # long enough to actually cause a split would be missing from it.
        if trim_frames is None and self.quiet_frames:
            self.gaps.append(self.quiet_frames * GATE_FRAME_MS / 1000.0)

        # The split timer keeps the message open through pauses, so on close
        # the buffer ends with SPLIT_SILENCE_S of quiet. Trim it back to a short
        # tail so the WAV matches the transmission.
        tail_s = AM_TAIL_KEEP_S if self.mode == "am" else TAIL_KEEP_S
        if tail_keep_s is not None:
            tail_s = tail_keep_s
        keep = int(tail_s * 1000 / GATE_FRAME_MS)
        # Which counter to trim by depends on what ended the message. Closing
        # on carrier loss means trimming the carrier hang; closing on a pause
        # in speech means trimming the silence.
        held = self.quiet_frames if trim_frames is None else trim_frames
        trim = max(0, held - keep)
        frames = self.msg_audio[:len(self.msg_audio) - trim] if trim else self.msg_audio
        audio = np.concatenate(frames) if frames else np.array([], np.float32)

        self.quiet_frames = 0
        self.msg_audio = []
        self.msg_samples = 0
        self.preroll.clear()

        if audio.size < MIN_MESSAGE_S * AUDIO_RATE:
            self.short_rejects += 1
            return None

        # Raised-cosine fade so the clip does not begin and end on a step,
        # which reads as a click and which Whisper sometimes hallucinates on.
        n_fade = min(int(FADE_MS * AUDIO_RATE / 1000), audio.size // 2)
        if n_fade > 1:
            w = 0.5 * (1.0 - np.cos(np.linspace(0.0, np.pi, n_fade,
                                                dtype=np.float32)))
            audio[:n_fade] *= w
            audio[-n_fade:] *= w[::-1]

        peak = max(self.msg_peak, 1e-6)
        rms = max(float(np.sqrt(np.mean(audio ** 2))), 1e-6)
        gain = min(TARGET_RMS / rms, 10 ** (MAX_NORM_GAIN_DB / 20))
        pre_limit_peak = float(np.max(np.abs(audio * gain))) if audio.size else 0.0
        audio = (audio * gain).astype(np.float32)

        audio = limit(audio)
        if not self.msg_frames:
            snr = 0.0
        elif snr_is_db:
            # AM: carrier power above the calibrated noise floor. A real
            # carrier-to-noise ratio, left alone.
            snr = self.msg_snr_sum / self.msg_frames
        else:
            # FM: mean discriminator noise, expressed as decibels below the
            # no-carrier reading. 0 dB means the gate opened on something no
            # better than noise; 25 dB is a solid carrier. Not a power ratio,
            # but monotonic with link quality, which the old figure was not.
            mean_nz = max(self.msg_snr_sum / self.msg_frames, 1e-4)
            idle = max(self.idle_noise, 1e-3)
            snr = float(np.clip(20 * np.log10(idle / mean_nz), 0.0, 40.0))
        if MIN_SNR_DB > 0 and snr < MIN_SNR_DB:
            self.weak_rejects += 1
            return None

        return Message(
            channel=self.spec.name,
            freq_hz=self.spec.freq_hz,
            start_sample=self.msg_start_sample,
            audio=audio,
            peak_db=float(pre_limit_peak),
            snr_db=float(snr),
            norm_gain=float(gain),
            quality=quality_score(spectral_flatness(audio)),
        )


class Calibrator:
    """Sets the carrier thresholds from reference channels parked on empty
    frequencies, and watches reference noise power for antenna faults.

    Deliberately conservative. A bad calibration produces a receiver that is
    silently deaf, which is the worst failure this system can have, so any
    reading that does not look like clean noise is rejected and the compiled-in
    defaults are kept.
    """

    def __init__(self, receivers, mode: str = "nfm"):
        self.mode = mode
        self.refs = [rx for rx in receivers if rx.spec.role == "reference"]
        self.targets = [rx for rx in receivers if rx.spec.role != "reference"]
        self.noise_samples = []
        self.power_samples = []
        self.calibrated = False
        self.baseline_power_db = None
        self.idle_noise = NOMINAL_IDLE_NOISE
        self.antenna_warned = False
        self._needed = int(CALIBRATION_SECONDS / CHUNK_SECONDS)

    def update(self):
        if not self.refs:
            return
        # Combine the reference channels in the direction a stray signal
        # cannot corrupt, rather than by median.
        #
        # A reference frequency is supposed to be empty, and every reference
        # is measuring the same thing, so they should agree. When they do not,
        # the odd one out is the contaminated one -- and contamination always
        # pushes in a known direction. On FM a carrier CAPTURES the
        # discriminator and drives the noise metric toward zero, so the
        # highest reading is the honest one. On AM a signal RAISES the
        # measured power, so the lowest reading is.
        #
        # The median was letting a carrier on one of two references drag the
        # calibration halfway to nonsense: with refs reading 0.87 and 0.05 the
        # median of two is their mean, 0.46, which is below the open threshold
        # the calibration is meant to be setting. Observed on 156.9875 in Long
        # Beach, where the reference fired dozens of times an hour.
        noise = [r.last_noise for r in self.refs]
        power = [r.last_power_db for r in self.refs]
        if self.mode == "am":
            self.noise_samples.append(float(np.min(noise)))
            self.power_samples.append(float(np.min(power)))
        else:
            self.noise_samples.append(float(np.max(noise)))
            self.power_samples.append(float(np.median(power)))
        if len(self.noise_samples) < self._needed:
            return

        idle = float(np.median(self.noise_samples))
        power = float(np.median(self.power_samples))
        self.noise_samples.clear()
        self.power_samples.clear()

        if self.mode == "am":
            # In AM the metric is already the noise floor in dBFS, so it is
            # published directly to the receivers rather than converted into a
            # ratio the way the FM noise metric is.
            for rx in self.targets:
                rx.floor_dbfs = idle
            if not self.calibrated:
                self.calibrated = True
                self.baseline_power_db = power
                self.idle_noise = idle
                open_thr, close_thr = self.targets[0]._am_thresholds() \
                    if self.targets else (AM_SQUELCH_DBFS, AM_SQUELCH_DBFS)
                log.info("AM squelch calibrated: noise floor %.1f dBFS -> open "
                         "above %.1f dBFS (absolute guard %.1f)",
                         idle, open_thr, AM_SQUELCH_DBFS)
            else:
                self.idle_noise = idle
                self._check_antenna(power)
            return

        lo, hi = REF_NOISE_SANE
        if not (lo <= idle <= hi):
            log.warning(
                "reference channels read %.2f, outside the sane range %.2f-%.2f; "
                "keeping default thresholds. Something may be transmitting on a "
                "reference frequency, or the front end is misbehaving.",
                idle, lo, hi)
            return

        self.idle_noise = idle
        open_thr = idle * OPEN_FRACTION
        close_thr = idle * CLOSE_FRACTION
        for rx in self.targets:
            rx.open_noise = open_thr
            rx.close_noise = close_thr
            rx.idle_noise = idle

        if not self.calibrated:
            self.calibrated = True
            self.baseline_power_db = power
            log.info("squelch calibrated from reference: idle noise %.2f -> "
                     "open < %.2f, close > %.2f (reference power %.1f dB)",
                     idle, open_thr, close_thr, power)
        else:
            self._check_antenna(power)

    def _check_antenna(self, power: float):
        delta = power - self.baseline_power_db
        if abs(delta) >= ANTENNA_ALARM_DB:
            if not self.antenna_warned:
                direction = "dropped" if delta < 0 else "risen"
                log.warning(
                    "reference noise power has %s %.1f dB since startup "
                    "(%.1f -> %.1f dB). A drop usually means the antenna or a "
                    "connector has come loose; a rise means new interference.",
                    direction, abs(delta), self.baseline_power_db, power)
                self.antenna_warned = True
        elif self.antenna_warned:
            log.info("reference noise power back to normal (%.1f dB)", power)
            self.antenna_warned = False


# How many threads share the per-channel work. Each channel is an
# independent downconverter -- its own oscillator, its own three
# decimation stages, its own state -- so they can run side by side, and
# roughly 90% of the time goes inside scipy's upfirdn, which releases
# the GIL. Measured: two threads on a two-core box gave 1.97x the
# throughput of one, which is as close to linear as this gets.
#
# Why it matters here: the loop was serial, so the receiver used one
# core and no more. On a four-core Pi running ten channels that meant
# one core pegged flat while three sat idle and audio was dropped for
# want of CPU that was right there -- measured at 1.19x realtime idle,
# against a budget of 1.0.
#
# One core is left for everything else: the transcriber (niced, two
# threads of its own), the web interface and the AIS ingest. Set
# WATCHKEEPER_DSP_WORKERS to override; 1 restores the old serial loop
# exactly, which is also what a single-core box gets.
def _dsp_workers():
    try:
        n = int(os.environ.get("WATCHKEEPER_DSP_WORKERS", "0"))
    except ValueError:
        n = 0
    if n > 0:
        return n
    return max(1, min(4, (os.cpu_count() or 2) - 1))


class BandWatch:
    """Carrier power on every 25 kHz channel in the capture, all at once.

    A transmitter close to the antenna overloads the tuner, which then makes
    faint copies of it on other channels, typically 200 kHz away. The squelch
    cannot tell a copy from a weak station. This can: a copy comes and goes at
    exactly the same instants as something much stronger elsewhere.

    Demodulating a channel to find that out costs about a tenth of a core.
    This takes a 2 ms spectrum every 12.5 ms and reads all the channels off
    it, whether or not the preset listens to them. An FM carrier has a
    constant envelope, so so short a look is enough.

    It only measures. Nothing is hidden or skipped on its account.
    """
    N = 4096                       # 500 Hz bins at 2.048 MSPS
    PER_CHUNK = 20
    HALF_HZ = 6000                 # half the width summed for one channel
    PAD_S = 1.0                    # looked at either side of a message
    EDGE_S = 2.0                   # the source is timed over this much of each end
    LOOKBACK_S = 8.0               # and further back if the source never lets up
    MIN_STRONGER_DB = 10.0

    def __init__(self, center_hz):
        fs = SDR_SAMPLE_RATE
        edge = 0.45 * fs
        lo = int(np.ceil((center_hz - edge) / 25000.0))
        hi = int(np.floor((center_hz + edge) / 25000.0))
        self.grid = np.arange(lo, hi + 1) * 25000
        self.win = np.hanning(self.N).astype(np.float32)
        self.norm = float(1.0 / (self.win.sum() ** 2))
        k = np.round((self.grid - center_hz) / (fs / self.N)).astype(int)
        w = int(self.HALF_HZ / (fs / self.N))
        self.bins = (k[:, None] + np.arange(-w, w + 1)[None, :]) % self.N
        self.dt = CHUNK_SECONDS / self.PER_CHUNK
        self.ring = collections.deque(
            maxlen=int((MAX_MESSAGE_S + 30.0) / CHUNK_SECONDS))
        self.first = 0             # chunk number of ring[0]
        self.seen = 0
        self.spent = 0.0

    def add(self, iq):
        t0 = time.thread_time()
        step = len(iq) // self.PER_CHUNK
        x = np.stack([iq[i * step:i * step + self.N]
                      for i in range(self.PER_CHUNK)]) * self.win
        X = _fft(x, axis=1)[:, self.bins]
        p = (X.real ** 2 + X.imag ** 2).sum(axis=2) * self.norm
        if len(self.ring) == self.ring.maxlen:
            self.first += 1
        self.ring.append((10.0 * np.log10(p + 1e-14)).astype(np.float32))
        self.seen += 1
        self.spent += time.thread_time() - t0

    def _frames(self, t0, t1):
        a = max(int(t0 / CHUNK_SECONDS) - 1, self.first)
        b = min(int(t1 / CHUNK_SECONDS) + 2, self.first + len(self.ring))
        if b - a < 2:
            return None, None
        P = np.concatenate([self.ring[i - self.first] for i in range(a, b)])
        t = a * CHUNK_SECONDS + (np.arange(len(P)) + 0.5) * self.dt
        keep = (t >= t0) & (t <= t1)
        return P[keep], t[keep]

    def explain(self, freq_hz, start_s, dur_s):
        """What was stronger than this message, and kept time with it.

        Timed from the strong signal, not from the message. A copy is faint
        and wobbles, so asking when IT was on gives ragged answers: the first
        version did, and missed copies it had measured correctly. The source
        is clean. The question is whether this channel was above its own
        quiet level all the while the source was on, and at it otherwise.
        """
        me = int(np.argmin(np.abs(self.grid - freq_hz)))
        end = start_s + dur_s + self.PAD_S
        P, t = self._frames(start_s - self.LOOKBACK_S, end)
        if P is None:
            return None
        inside = (t >= start_s) & (t <= start_s + dur_s)
        if inside.sum() < 10:
            return None
        near = t >= start_s - self.PAD_S
        middle = ((t > start_s + self.EDGE_S)
                  & (t < start_s + dur_s - self.EDGE_S))
        level = np.median(P[inside], axis=0)
        quiet = np.percentile(P, 5, axis=0)
        out = {"own_db": float(level[me]),
               "own_rise_db": float(level[me] - quiet[me]),
               "other_hz": None, "stronger_db": None, "tracks": None,
               "trace": None}
        # A ninth of a second of smoothing: a copy can sit within the scatter
        # of a single 2 ms look, but not of nine of them.
        own = uniform_filter1d(P[:, me], 9, mode="nearest")
        best = []
        for j in range(len(self.grid)):
            if j == me:
                continue
            p = P[:, j]
            hi = np.percentile(p[inside], 75)
            if hi - level[me] < self.MIN_STRONGER_DB or hi - quiet[j] < 10.0:
                continue
            # On at the strength that made the copy, or well below it. Taking
            # the midpoint of the two levels counted a reply 32 dB weaker on
            # the source's channel as the source still being on. It is far too
            # weak to make a copy, so the timing looked wrong and the copy was
            # missed.
            mid = (hi + quiet[j]) / 2
            on, off = p > max(hi - 6.0, mid), p <= max(hi - 12.0, mid)
            # Judge it over the message and a second either side. If the
            # source never lets up in that time, look further back for when
            # it did: one long call can be logged as several messages.
            w = near if off[near].sum() >= 20 else np.ones(len(t), bool)
            # A copy starts and stops with its source. In a long message the
            # middle says nothing about that and outvotes the ends, so a real
            # call made while a stronger channel stayed busy passed for one.
            up, down = w & on & ~middle, w & off
            if up.sum() < 10 or down.sum() < 20:
                continue
            base = np.median(own[down])
            thr = base + max(1.5, min(3.0, (np.median(own[up]) - base) / 2))
            tracks = 0.5 * ((own[up] > thr).mean() + (own[down] <= thr).mean())
            best.append((float(tracks), float(hi - level[me]), j))
        if not best:
            return out
        # A copy has company: the same transmitter shows up on several
        # channels, all keeping time. The strongest of those is the source.
        top = max(b[0] for b in best)
        tr, strong, j = max((b for b in best if b[0] >= top - 0.05),
                            key=lambda b: b[1])
        # Both levels as they were, half-dB steps from -127, so the rule can
        # be tried again later on what was really received. 160 bytes a
        # second.
        tb = np.clip((P[near][:, [me, j]] + 127.0) * 2.0, 0, 255)
        out.update(other_hz=int(self.grid[j]), stronger_db=strong, tracks=tr,
                   trace=tb.round().astype(np.uint8).T.tobytes())
        return out


class Channelizer:
    def __init__(self, center_hz: int, channels, mode: str = "nfm"):
        self.mode = mode
        chunk_len = int(SDR_SAMPLE_RATE * CHUNK_SECONDS)
        if chunk_len % (DECIM_STAGE1 * DECIM_STAGE2 * 2):
            raise ValueError("CHUNK_SECONDS does not divide evenly through the chain")

        # Stage 1 only has to keep energy from folding into the final +/-8 kHz,
        # so a wide, cheap filter is enough. Stage 2 does the real channel
        # selection and is what rejects the adjacent channel 25 kHz away.
        taps1 = firwin(DECIM_STAGE1 * 8 + 1, 50_000, fs=SDR_SAMPLE_RATE)
        # Airband AM occupies about 6 kHz of a 25 kHz channel; narrowband FM
        # needs roughly twice that. Using the FM width on AM would let the
        # adjacent channel through.
        # RF bandwidth follows the audio band: an AM channel needs one audio
        # bandwidth either side of the carrier, plus a little margin.
        chan_bw = (AM_AUDIO_HI + 600) if mode == "am" else 8_500
        taps2 = firwin(DECIM_STAGE2 * 64 + 1, chan_bw, fs=SDR_SAMPLE_RATE // DECIM_STAGE1)
        # ATC voice is fully intelligible inside 300-2700 Hz, and the top
        # octave is where most of the audible hiss lives. Narrower band, less
        # noise, no loss of words.
        audio_band = [300, AM_AUDIO_HI if mode == "am" else FM_AUDIO_HI]
        taps_audio = firwin(129, audio_band, fs=IF_RATE, pass_zero=False)

        self.receivers = [
            ChannelReceiver(c, center_hz, chunk_len, taps1, taps2, taps_audio, mode)
            for c in channels
        ]
        self.chunk_len = chunk_len
        workers = min(_dsp_workers(), len(self.receivers))
        # A persistent pool: this runs four times a second for the life
        # of the process, and spawning threads per chunk would cost more
        # than it saves.
        self.pool = (concurrent.futures.ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="dsp")
            if workers > 1 else None)
        log.info("DSP: %d channel(s) across %d worker thread(s)",
                 len(self.receivers), workers)
        self.calibrator = Calibrator(self.receivers, mode)
        if mode == "am" and not self.calibrator.refs:
            log.warning("preset has no reference channels; AM squelch will use "
                        "the fixed %.1f dBFS threshold with no floor tracking",
                        AM_SQUELCH_DBFS)
            for rx in self.receivers:
                rx.floor_dbfs = AM_SQUELCH_DBFS - AM_OPEN_MARGIN_DB

    def process(self, iq: np.ndarray, sample_index: int):
        # The receivers share nothing: each owns its oscillator, its
        # decimators and their filter history, and its gate state. The
        # calibrator reads them afterwards, never during. So the only
        # ordering that matters is of the messages coming out, and
        # Executor.map preserves the order it was given.
        if self.pool is None:
            results = [rx.process(iq, sample_index) for rx in self.receivers]
        else:
            results = list(self.pool.map(
                lambda rx: rx.process(iq, sample_index), self.receivers))

        out = []
        for rx, msgs in zip(self.receivers, results):
            # Reference channels are measurement taps only. If one ever
            # produces a message, that frequency is not empty and the whole
            # calibration is suspect -- so drop the message and say so.
            if rx.spec.role == "reference":
                if msgs:
                    log.warning("reference channel %s detected a signal; "
                                "pick a quieter frequency", rx.spec.name)
                continue
            out.extend(msgs)
        self.calibrator.update()
        return out


# ============================== Storage ==============================

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    channel      TEXT    NOT NULL,
    freq_hz      INTEGER NOT NULL,
    started_at   TEXT    NOT NULL,
    duration_s   REAL    NOT NULL,
    snr_db       REAL,
    audio_path   TEXT    NOT NULL,
    transcript   TEXT,
    status       TEXT    NOT NULL DEFAULT 'pending',
    avg_logprob  REAL,
    no_speech    REAL,
    created_at   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_started  ON messages(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_channel  ON messages(channel, started_at DESC);
"""


# A permanent record, parallel to `messages` and never pruned.
#
# `messages` is the live log: capped at max_messages, and every row whose WAV
# has gone is dropped at startup, which on tmpfs means the whole table after a
# reboot. That is right for a log you play back and wrong for analysis -- two
# days of gain experiments vanished before they could be compared.
#
# Rows are written here at INSERT and updated in place as the transcript and
# timings arrive. Archiving at insert rather than at deletion is deliberate:
# refresh.sh empties `messages` with raw SQL, outside this program, so anything
# hooked to prune() or reconcile() would miss exactly the data a gain
# experiment produces.
#
# No audio_path: the file is gone by the time this matters.
#
# The natural key is (started_at, channel). Message ids cannot be used --
# SQLite restarts INTEGER PRIMARY KEY from 1 once a table is emptied, so ids
# from different sessions collide.
#
# Cost is roughly half a kilobyte per message, so a few tens of megabytes a
# year at this traffic.
HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS history (
    hid          INTEGER PRIMARY KEY AUTOINCREMENT,
    channel      TEXT    NOT NULL,
    freq_hz      INTEGER,
    started_at   TEXT    NOT NULL,
    duration_s   REAL,
    snr_db       REAL,
    status       TEXT,
    transcript   TEXT,
    reject_reason TEXT,
    quality      REAL,
    gain_db      TEXT,
    rtf          REAL,
    soc_temp_c   REAL,
    thermal_wait_s REAL,
    preset       TEXT,
    noise_floor_db REAL,
    norm_gain    REAL,
    peak_pre_limit REAL,
    archived_at  TEXT    NOT NULL,
    UNIQUE(started_at, channel)
);
CREATE INDEX IF NOT EXISTS idx_hist_started ON history(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_hist_gain    ON history(gain_db);
"""


# Thermal time series, sampled on a fixed interval rather than per message.
#
# Per-message temperature is a biased sample: it only exists when traffic
# happens, so a quiet hot hour and a busy hot hour look identical and a quiet
# cool hour is invisible. A fixed cadence gives a series that can be plotted
# against message rate, which is what separates "this cooler is worse" from
# "that hour was busier".
#
# At the default 30 s that is 2,880 rows a day and about 20,000 a week, well
# under a megabyte. Rows older than thermal_history_days are dropped on the
# same schedule as message pruning.
DSC_SCHEMA = """
CREATE TABLE IF NOT EXISTS dsc (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT    NOT NULL,
    channel     TEXT    NOT NULL,
    audio_path  TEXT,
    ok          INTEGER NOT NULL,      -- did anything decode at all
    reason      TEXT,                  -- why not, when ok = 0
    fmt         TEXT,                  -- distress / individual / all-ships
    category    TEXT,
    self_id     TEXT,                  -- sender MMSI
    address     TEXT,                  -- addressee MMSI, when selective
    nature      TEXT,                  -- nature of distress
    lat         REAL,
    lon         REAL,
    utc         TEXT,                  -- the sender's own timestamp
    comms       TEXT,                  -- subsequent communications
    ecc_ok      INTEGER,               -- DSC has no CRC; this is the check
    score       REAL,
    n_calls     INTEGER,
    raw         TEXT    NOT NULL       -- the decoder's full JSON, verbatim
);
CREATE INDEX IF NOT EXISTS dsc_started ON dsc(started_at);
CREATE INDEX IF NOT EXISTS dsc_mmsi    ON dsc(self_id);
"""


# What else was on the air while a message was being received, one row per
# message. A separate table, keyed like history, so nothing that reads
# messages or history has to know about it.
BAND_SCHEMA = """
CREATE TABLE IF NOT EXISTS band (
    started_at  TEXT    NOT NULL,
    channel     TEXT    NOT NULL,
    own_db      REAL,              -- power on the message's own channel, dBFS
    own_rise_db REAL,              -- above that channel's quiet level
    other_hz    INTEGER,           -- the stronger signal that best tracks it
    stronger_db REAL,              -- how much stronger that signal was
    tracks      REAL,              -- 1.0 = came and went at the same instants
    trace       BLOB,              -- both levels, 12.5 ms steps; BandWatch
    PRIMARY KEY (started_at, channel)
) WITHOUT ROWID;
"""


THERMAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS thermal (
    ts       TEXT    PRIMARY KEY,
    soc_c    REAL,
    fan_rpm  INTEGER,
    load1    REAL,
    queued   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_thermal_ts ON thermal(ts DESC);
"""


# Columns added after the first release. Applied with ALTER TABLE on every
# start so an existing database keeps working rather than needing a rebuild.
MIGRATIONS = [
    ("preset",          "TEXT"),    # which preset captured it
    ("noise_floor_db",  "REAL"),    # measured floor at the time
    ("open_thresh",     "REAL"),    # squelch threshold then in force
    ("gain_db",         "TEXT"),    # tuner gain
    ("peak_pre_limit",  "REAL"),    # before normalisation and limiting
    ("norm_gain",       "REAL"),    # what normalisation applied
    ("raw_transcript",  "TEXT"),    # what Whisper said before filtering
    ("reject_reason",   "TEXT"),    # why the text was discarded, if it was
    ("rtf",             "REAL"),    # decode time over audio duration
    ("quality",         "REAL"),    # 0-100 readability, from spectral flatness
    ("soc_temp_c",      "REAL"),    # SoC temperature when the message closed
    ("thermal_wait_s",  "REAL"),    # how long the decode was held for heat
    ("second_transcript", "TEXT"),  # what the second-pass model said, if it ran
    ("positions_json",  "TEXT"),    # adjudicated coordinates, as JSON
    # Where the RECEIVER was, not what the transcript mentioned. Without
    # this an exported message cannot say where it was heard.
    ("own_lat",         "REAL"),
    ("own_lon",         "REAL"),
    ("own_pos_src",     "TEXT"),    # live | config
]

# The same two columns on the permanent archive. `messages` is a ring that
# turns over in about three days; history is kept for good, and the web
# interface's search and export read from it. Without these, a coordinate the
# second pass recovered disappears when the ring rolls past the row.
HISTORY_MIGRATIONS = [
    ("second_transcript", "TEXT"),
    ("positions_json",  "TEXT"),
    ("own_lat",         "REAL"),
    ("own_lon",         "REAL"),
    ("own_pos_src",    "TEXT"),
]


class Store:
    """SQLite is opened per-thread; sharing a connection across threads is the
    classic source of 'objects created in a thread can only be used in that
    same thread' at 3am."""

    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        with self._conn() as c:
            c.executescript(SCHEMA)
            c.executescript(HISTORY_SCHEMA)
            c.executescript(THERMAL_SCHEMA)
            c.executescript(DSC_SCHEMA)
            c.executescript(BAND_SCHEMA)
            if "trace" not in {r[1] for r in
                               c.execute("PRAGMA table_info(band)")}:
                c.execute("ALTER TABLE band ADD COLUMN trace BLOB")
            have = {r[1] for r in c.execute("PRAGMA table_info(messages)")}
            for name, kind in MIGRATIONS:
                if name not in have:
                    c.execute(f"ALTER TABLE messages ADD COLUMN {name} {kind}")
            have_h = {r[1] for r in c.execute("PRAGMA table_info(history)")}
            for name, kind in HISTORY_MIGRATIONS:
                if name not in have_h:
                    c.execute(f"ALTER TABLE history ADD COLUMN {name} {kind}")
            n = c.execute("SELECT COUNT(*) FROM history").fetchone()[0]
            if n:
                first = c.execute(
                    "SELECT MIN(started_at) FROM history").fetchone()[0]
                log.info("history holds %d message(s) since %s", n, first[:16])

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=10)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn

    def insert(self, msg: Message, started_at: datetime, audio_path: str,
               ctx: dict = None) -> int:
        ctx = ctx or {}
        # Read the fix once and hand it to both rows through ctx, so the
        # message and its archive copy cannot disagree about where the
        # boat was. current_home() returns the cached poll, so this does
        # not touch the network on the capture path.
        try:
            _home = current_home()
        except Exception:                                   # noqa: BLE001
            _home = None
        if _home:
            ctx = dict(ctx, own_lat=_home[0], own_lon=_home[1],
                       own_pos_src=_home[2])
        c = self._conn()
        with c:
            cur = c.execute(
                "INSERT INTO messages (channel, freq_hz, started_at, duration_s,"
                " snr_db, audio_path, status, created_at, preset, noise_floor_db,"
                " open_thresh, gain_db, peak_pre_limit, norm_gain, quality,"
                " soc_temp_c, own_lat, own_lon, own_pos_src)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (msg.channel, msg.freq_hz, started_at.isoformat(),
                 msg.audio.size / AUDIO_RATE, msg.snr_db, audio_path,
                 "pending", datetime.now(timezone.utc).isoformat(),
                 ctx.get("preset"), ctx.get("noise_floor_db"),
                 ctx.get("open_thresh"), SDR_GAIN,
                 msg.peak_db, msg.norm_gain, msg.quality,
                 ctx.get("soc_temp_c"), ctx.get("own_lat"),
                 ctx.get("own_lon"), ctx.get("own_pos_src")),
            )
        # Archived here rather than at deletion, so nothing is lost to prune,
        # to reconcile after a reboot, or to a raw "delete from messages".
        self._hist_new(msg, started_at, ctx)
        return cur.lastrowid

    # --- history ----------------------------------------------------------
    # Every write below is best-effort. A failure here must never cost a
    # recording or a transcript: the live log is the product, history is the
    # notebook, so errors are logged and swallowed.

    def _hist_key(self, row_id):
        """(started_at, channel) for a message row, or None if it is gone."""
        r = self._conn().execute(
            "SELECT started_at, channel FROM messages WHERE id=?",
            (row_id,)).fetchone()
        return (r[0], r[1]) if r else None

    def _hist_new(self, msg, started_at, ctx):
        c = self._conn()
        try:
            with c:
                c.execute(
                    "INSERT OR IGNORE INTO history (channel, freq_hz,"
                    " started_at, duration_s, snr_db, status, quality,"
                    " gain_db, soc_temp_c, preset, noise_floor_db, norm_gain,"
                    " peak_pre_limit, archived_at, own_lat, own_lon,"
                    " own_pos_src)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (msg.channel, msg.freq_hz, started_at.isoformat(),
                     msg.audio.size / AUDIO_RATE, msg.snr_db, "pending",
                     msg.quality, SDR_GAIN, ctx.get("soc_temp_c"),
                     ctx.get("preset"), ctx.get("noise_floor_db"),
                     msg.norm_gain, msg.peak_db,
                     datetime.now(timezone.utc).isoformat(),
                     ctx.get("own_lat"), ctx.get("own_lon"),
                     ctx.get("own_pos_src")))
        except sqlite3.Error as e:
            log.warning("could not archive %s to history: %s", msg.channel, e)

    def _hist_update(self, row_id, **fields):
        """Patch the history row belonging to a message id."""
        key = self._hist_key(row_id)
        if key is None or not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        c = self._conn()
        try:
            with c:
                c.execute(f"UPDATE history SET {sets}"
                          " WHERE started_at=? AND channel=?",
                          (*fields.values(), key[0], key[1]))
        except sqlite3.Error as e:
            log.warning("could not update history row %s: %s", row_id, e)

    def add_thermal(self, soc_c, fan, load1, queued):
        c = self._conn()
        try:
            with c:
                c.execute("INSERT OR REPLACE INTO thermal"
                          " (ts, soc_c, fan_rpm, load1, queued)"
                          " VALUES (?,?,?,?,?)",
                          (datetime.now(timezone.utc).isoformat(timespec="seconds"),
                           soc_c, fan, load1, queued))
        except sqlite3.Error as e:
            log.debug("thermal sample not stored: %s", e)

    def prune_thermal(self, days: float):
        """Drop samples older than `days`. Cheap: an index scan and a delete."""
        if days <= 0:
            return 0
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(days=days)).isoformat(timespec="seconds")
        c = self._conn()
        try:
            with c:
                cur = c.execute("DELETE FROM thermal WHERE ts < ?", (cutoff,))
                return cur.rowcount
        except sqlite3.Error as e:
            log.debug("thermal prune failed: %s", e)
            return 0

    def insert_band(self, started_at, channel, b):
        """What BandWatch measured during one message. Best effort."""
        try:
            c = self._conn()
            with c:
                c.execute("INSERT OR REPLACE INTO band (started_at, channel, own_db,"
                          " own_rise_db, other_hz, stronger_db, tracks, trace)"
                          " VALUES (?,?,?,?,?,?,?,?)",
                          (started_at.isoformat(), channel, b["own_db"],
                           b["own_rise_db"], b["other_hz"], b["stronger_db"],
                           b["tracks"], b["trace"]))
        except sqlite3.Error as e:
            log.warning("could not store band measurement: %s", e)

    def insert_dsc(self, started_at, channel, path, result):
        """One row per Ch70 burst, decoded or not."""
        import json as _json
        calls = (result or {}).get("calls") or []
        f = dsc_fields(calls[0] if calls else None)
        # Store has no _lock. It is thread-safe because _conn() hands
        # each thread its own connection via threading.local(), which is
        # how every other write in this class is done. The lock named
        # here never existed, so each insert raised AttributeError and
        # the burst was decoded and dropped.
        c = self._conn()      # Store has no lock; see above
        with c:
            c.execute(
                "INSERT INTO dsc (started_at, channel, audio_path, ok,"
                " reason, fmt, category, self_id, address, nature, lat, lon,"
                " utc, comms, ecc_ok, score, n_calls, raw)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                # Full precision: messages.started_at is isoformat() with
                # microseconds, and the log joins the two on it. Truncating
                # here meant a live DSC row never matched its transmission.
                (started_at.isoformat(), channel, path,
                 1 if calls else 0,
                 # decode_dsc() returns None only when it raised. A result
                 # that is present but callless means the decoder ran and
                 # heard no DSC -- much the commonest case on a live Ch70.
                 None if calls else (
                     "decoder_unavailable" if result is None
                     else (result.get("reason") or "no_dsc_detected")),
                 f["fmt"], f["category"], f["self_id"], f["address"],
                 f["nature"], f["lat"], f["lon"], f["utc"], f["comms"],
                 f["ecc_ok"], f["score"], len(calls),
                 _json.dumps(result, default=str)))

    def set_status(self, row_id: int, status: str, reason: str = None):
        c = self._conn()
        with c:
            if reason is None:
                c.execute("UPDATE messages SET status=? WHERE id=?",
                          (status, row_id))
            else:
                c.execute("UPDATE messages SET status=?, reject_reason=?"
                          " WHERE id=?", (status, reason, row_id))
        self._hist_update(row_id, status=status, **(
            {} if reason is None else {"reject_reason": reason}))

    def pending_jobs(self):
        """(id, audio_path) for every message still marked pending.

        Oldest first: the caller queues them behind live traffic, and a
        catch-up should drain in the order the traffic arrived.
        """
        return [(r[0], r[1]) for r in self._conn().execute(
            "SELECT id, audio_path FROM messages WHERE status='pending'"
            " ORDER BY started_at")]

    def close_orphan_history(self, status="interrupted"):
        """Mark history rows left pending whose message row is long gone.

        The message ring turns over at max_messages, so an abandoned row from
        last week has no audio and no message row to join against. Without
        this they sit at 'pending' forever and the log calls them
        "transcribing".
        """
        c = self._conn()
        try:
            with c:
                cur = c.execute(
                    "UPDATE history SET status=?, reject_reason="
                    "'the receiver restarted before this was transcribed'"
                    " WHERE status='pending' AND NOT EXISTS ("
                    "   SELECT 1 FROM messages m"
                    "    WHERE m.started_at = history.started_at"
                    "      AND m.channel = history.channel)", (status,))
                return cur.rowcount
        except sqlite3.Error as e:
            log.warning("could not close orphaned history rows: %s", e)
            return 0

    def set_thermal_wait(self, row_id: int, seconds: float):
        """Seconds this decode was held waiting for the SoC to cool."""
        c = self._conn()
        with c:
            c.execute("UPDATE messages SET thermal_wait_s=? WHERE id=?",
                      (float(seconds), row_id))
        self._hist_update(row_id, thermal_wait_s=float(seconds))

    def update_transcript_text(self, row_id: int, text: str):
        """Write pass 1's text, leaving status alone.

        The row stays 'pending' until the final write sets its status, so
        the log shows the transcript immediately while the refinement pass
        decides what it is. Deliberately narrow: nothing else is touched.
        """
        c = self._conn()
        with c:
            c.execute("UPDATE messages SET transcript=? WHERE id=?",
                      (text, row_id))
        self._hist_update(row_id, transcript=text)

    def update_transcript(self, row_id: int, text: str, status: str,
                          avg_logprob, no_speech, raw=None, reason=None, rtf=None,
                          second=None, positions=None):
        """Write a finished transcript.

        `second` and `positions` carry the two-pass result: what the
        second-pass model said and which coordinates were kept. Both default
        to None so older callers and historical rows are unaffected -- the
        web UI still parses the transcript when positions_json is NULL.
        """
        c = self._conn()
        with c:
            c.execute(
                "UPDATE messages SET transcript=?, status=?, avg_logprob=?,"
                " no_speech=?, raw_transcript=?, reject_reason=?, rtf=?,"
                " second_transcript=?, positions_json=? WHERE id=?",
                (text, status, avg_logprob, no_speech, raw, reason, rtf,
                 second,
                 json.dumps(positions) if positions else None,
                 row_id),
            )
        self._hist_update(row_id, transcript=text, status=status,
                          reject_reason=reason, rtf=rtf,
                          second_transcript=second,
                          positions_json=(json.dumps(positions)
                                          if positions else None))

    # Retention is strictly oldest-first, by id. Nothing else.
    #
    # This used to rank rows by transcription outcome so that a burst of
    # noise-triggered junk could not push out messages worth reading. That was
    # a mistake: status is assigned after the row is inserted, so a message
    # that arrived as 'pending' (top rank) and came back 'empty' or 'low'
    # became the lowest-ranked row in the table and was deleted by the very
    # next prune -- a minute after it appeared in the log, while hundreds of
    # older rows survived. Messages vanished from under the operator.
    #
    # A log the operator cannot trust to hold what it just showed is worse
    # than one that occasionally spends a slot on noise. Age is the only key
    # here, and the id is the only clock that never disagrees with itself.

    def reconcile(self):
        """Mark rows whose recording has gone. Keep the row.

        The audio lives on tmpfs, so a reboot takes every WAV and leaves the
        database behind. This used to DELETE those rows, reasoning that the
        log should not offer a play control that cannot work.

        That traded the wrong thing away. The transcript is what the log is
        read for; the recording matters for the few messages worth hearing in
        the speaker's own voice. Deleting the row to avoid a dead button cost
        the operator every message on the box each time it restarted -- three
        thousand of them, while `history` sat alongside holding the text of
        all of them. A row with no audio is worth keeping and saying so.

        `audio_path` is NOT NULL, so the marker is the empty string. Every
        reader already treats that as absent: prune() and pending_jobs() both
        guard with `if path`, and the interface sends audio_available=False.

        Rows already marked are skipped, so a second pass reports nothing and
        the count stays honest about what changed.
        """
        c = self._conn()
        rows = c.execute(
            "SELECT id, audio_path FROM messages"
            " WHERE audio_path IS NOT NULL AND audio_path <> ''").fetchall()
        gone = [(r[0],) for r in rows if not os.path.exists(r[1])]
        if gone:
            with c:
                c.executemany("UPDATE messages SET audio_path='' WHERE id=?",
                              gone)
            log.info("%d row(s) kept, their audio marked gone (expected after "
                     "a reboot if the recordings are on tmpfs)", len(gone))
        return len(gone)

    def prune(self, keep: int = None, hours: float = None,
              floor: int = None):
        """Drop recordings past their keep-time, and cap the row count.

        Age is the rule: `hours` matches TRACK_HOURS in ais_ingest.py, so a
        recording and the AIS track it belongs beside expire together. The
        transcript is not lost with it -- `history` keeps that for good.

        `keep` remains as a ceiling. It is what stops a storm day, or a
        stuck squelch, from filling the card between one prune and the
        next; in ordinary weather it never binds.

        Oldest-first by id, always, with no consideration of status or
        transcription outcome. A message that has been shown to the
        operator stays in the log until it is genuinely the oldest thing
        there.

        The clock is not trusted for this. See PRUNE_FLOOR: the newest
        `floor` rows by id are exempt from the age rule, so a stepped
        clock can cost you old-looking rows but never the watch you are
        standing. The count ceiling still applies to them, by id, which
        is immune to the same problem.
        """
        keep = MAX_MESSAGES if keep is None else keep
        hours = AUDIO_HOURS if hours is None else hours
        floor = PRUNE_FLOOR if floor is None else floor
        c = self._conn()

        # Dict rather than a list: a row can qualify under both rules and
        # must only be deleted, and its file unlinked, once.
        doomed = {}
        for row_id, path in c.execute(
                "SELECT id, audio_path FROM messages"
                " ORDER BY id DESC LIMIT -1 OFFSET ?",
                (max(int(keep), 1),)):
            doomed[row_id] = path
        if hours and float(hours) > 0:
            cutoff = (datetime.now(timezone.utc)
                      - timedelta(hours=float(hours))).isoformat()
            for row_id, path in c.execute(
                    "SELECT id, audio_path FROM messages"
                    " WHERE started_at < ?"
                    "   AND id NOT IN (SELECT id FROM messages"
                    "                   ORDER BY id DESC LIMIT ?)",
                    (cutoff, max(int(floor), 0))):
                doomed[row_id] = path

        for row_id, path in doomed.items():
            try:
                if path and os.path.exists(path):
                    os.remove(path)
            except OSError as e:
                log.warning("could not remove %s: %s", path, e)
        if doomed:
            with c:
                c.executemany("DELETE FROM messages WHERE id=?",
                              [(i,) for i in doomed])
        return len(doomed)


# ============================== Transcription ==============================

# Durations are measured on the monotonic clock, never the wall clock.
#
# This box keeps no battery-backed time: it boots with whatever the last
# shutdown left behind and NTP steps it once the network is up, which on
# a boat can be long after the watch has started. Every interval below
# is a stopwatch -- how long a decode took, how long we held off for
# heat, how long since the last prune -- and a stopwatch that can jump
# backwards stalls the thing it is pacing, while one that jumps forward
# records a decode that never happened. time.time() is kept for the
# things that are genuinely points in time: a fix's age, a filename, a
# row's started_at, anything another process or a later run has to agree
# with us about.
def elapsed():
    """Seconds from an arbitrary origin; immune to the clock being set."""
    return time.monotonic()


class NewestFirstQueue:
    """Transcription queue that serves the most recent message first.

    A plain FIFO is the wrong shape for a live watch. When transcription falls
    behind, FIFO means the newest message waits behind every stale one, so the
    top of the log shows "transcribing" while two-minute-old traffic is decoded
    first. That is exactly backwards for someone glancing at the screen.

    Serving newest-first keeps the top of the list current. Old entries are
    evicted rather than queued forever, and the caller marks them so the page
    stops claiming they are still being worked on. Their audio is untouched.
    """

    def __init__(self, maxsize, lowsize=None):
        self.maxsize = maxsize
        # Work recovered after a restart. Kept apart from live traffic rather
        # than mixed in: this queue is deliberately short, so letting a
        # recovery burst share it would evict the very messages it is meant to
        # protect -- trading old orphans for new ones.
        self.lowsize = maxsize if lowsize is None else lowsize
        self._items = collections.deque()
        self._low = collections.deque()
        self._cv = threading.Condition()
        self._closed = False

    def put(self, item, low=False):
        """Returns the items evicted to make room, oldest first.

        low=True is recovered work: it goes in the second tier, where it can
        never displace a live transmission.
        """
        with self._cv:
            if low:
                self._low.append(item)
                evicted = []
                while len(self._low) > self.lowsize:
                    evicted.append(self._low.popleft())
                self._cv.notify()
                return evicted
            self._items.append(item)
            evicted = []
            while len(self._items) > self.maxsize:
                evicted.append(self._items.popleft())
            self._cv.notify()
            return evicted

    def get(self):
        with self._cv:
            while not self._items and not self._low and not self._closed:
                self._cv.wait()
            if self._items:
                return self._items.pop()      # newest live message first
            if self._low:
                # FIFO here. Nothing in this tier is live, so newest-first
                # buys nothing, and oldest-first makes the catch-up finish
                # instead of leaving the oldest entry permanently last.
                return self._low.popleft()
            return None

    def qsize(self):
        """Live depth only -- what the log means by "backlog"."""
        with self._cv:
            return len(self._items)

    def lowsize_now(self):
        """Recovered items still waiting."""
        with self._cv:
            return len(self._low)

    def close(self):
        with self._cv:
            self._closed = True
            self._cv.notify_all()



class Transcriber(threading.Thread):
    """Consumes row ids, reads the WAV back off disk, updates the row.

    Deliberately decoupled from the audio path: the recording and the database
    row already exist by the time anything gets here, so a slow or failed
    transcription degrades to '[no transcript -- tap to listen]' rather than a
    missing message.
    """

    def __init__(self, store: Store, jobs, prompt=None):
        super().__init__(daemon=True, name="transcriber")
        self.store = store
        self.jobs = jobs
        self.prompt = prompt
        self.model = None
        self._stop = threading.Event()
        self._last_thermal_log = 0.0

    def _wait_if_hot(self):
        """Hold off starting a decode while the SoC is above the limit.

        Transcription is the hottest thing this program does, and on a Pi with
        a HAT fitted it will sit at the soft limit indefinitely. Waiting costs
        latency, which is nearly free here -- traffic is sparse and the log is
        read after the fact -- and avoids throttling, which slows the DSP too.

        The queue is newest-first, so anything that piles up during a pause is
        the oldest and least interesting.
        """
        if THERMAL_PAUSE_ABOVE <= 0:
            return 0.0
        t = soc_temperature()
        if t is None or t < THERMAL_PAUSE_ABOVE:
            return 0.0
        resume = THERMAL_RESUME_BELOW or (THERMAL_PAUSE_ABOVE - 4.0)
        start = elapsed()
        while elapsed() - start < THERMAL_MAX_WAIT_S and not self._stop.is_set():
            self._stop.wait(2.0)
            t = soc_temperature()
            if t is None or t <= resume:
                break
        waited = elapsed() - start
        if waited > 1.0 and elapsed() - self._last_thermal_log > 60:
            log.info("held transcription %.0fs at %.1f C to stay under the "
                     "thermal limit", waited, t if t is not None else -1)
            self._last_thermal_log = elapsed()
        return waited

    def _load(self):
        # Thread caps before any inference library is imported. CTranslate2
        # honours cpu_threads for its own pool, but OpenMP, OpenBLAS and
        # onnxruntime each start one thread per core unless told otherwise,
        # and the channelizer cannot fall behind without losing audio.
        os.environ.setdefault("OMP_NUM_THREADS", str(CPU_THREADS))
        os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
        os.environ.setdefault("MKL_NUM_THREADS", "1")
        try:
            import asr_engines
        except ImportError as e:
            raise RuntimeError(
                "asr_engines.py could not be imported (%s). It must sit "
                "beside watchkeeper.py, and onnx-asr must be installed in "
                "the interpreter running this service: "
                "pip install 'onnx-asr[cpu,hub]'" % e)

        home = current_home()
        t0 = elapsed()
        self.engines = asr_engines.Engines(
            sys.modules[__name__],
            home=(home[0], home[1]) if home else None,
            max_nm=COORD_MAX_NM,
            parakeet_model=PRIMARY_MODEL,
            whisper_model=SECOND_MODEL or MODEL_SIZE,
            quant=PRIMARY_QUANT,
            model_path=(PRIMARY_MODEL_PATH or None),
            chunk_s=PRIMARY_CHUNK_S,
            head_trim_ms=EDGE_HEAD_TRIM_MS,
            head_pad_ms=EDGE_HEAD_PAD_MS,
            tail_trim_ms=EDGE_TAIL_TRIM_MS,
            tail_pad_ms=EDGE_TAIL_PAD_MS,
            retry_min_s=RETRY_MIN_S,
            retry_min_cps=RETRY_MIN_CPS,
            retry_gain=RETRY_GAIN,
            reroll=REROLL,
            reroll_min_cps=REROLL_MIN_CPS,
            reroll_margin=REROLL_MARGIN,
            reroll_max_compress=REROLL_MAX_COMPRESS,
            reroll_min_s=REROLL_MIN_S,
            edge_measure=EDGE_MEASURE,
            reroll_short_quality=REROLL_SHORT_QUALITY,
            cpu_threads=CPU_THREADS,
            beam_size=BEAM_SIZE,
            idle_release_s=SECOND_IDLE_RELEASE_S,
            second_pass_on_empty=SECOND_PASS_ON_EMPTY,
            log=log)
        # Load the primary now. A missing model or a broken onnxruntime
        # should stop the transcriber at startup, where the log says so,
        # not silently on the first transmission of the day.
        self.engines._parakeet()
        log.info("primary decoder %s ready in %.1fs; %s loads on demand "
                 "and unloads after %.0fs idle",
                 PRIMARY_MODEL, elapsed() - t0, SECOND_MODEL or MODEL_SIZE,
                 SECOND_IDLE_RELEASE_S)
        # run() does not consult these, but leave them coherent for anything
        # that reaches into the transcriber.
        self.model = self.engines
        self.suppress = [-1]

    # Characters that only ever appear in subtitle annotations, censored
    # expletives or music marks -- never in a radio transmission.
    ANNOTATION_CHARS = set("[](){}<>*\u266a\u266b\u2669\u266c")

    def _annotation_tokens(self):
        """Every token whose text contains an annotation character.

        Whisper has no "do not transcribe sound effects" option, so suppressing
        the tokens is the only way to stop it at the decoder. Encoding a few
        sample strings is not enough: byte-level BPE merges characters, so "*",
        "**", "***" and "F***" are all different token ids. Scanning the whole
        vocabulary catches them regardless of how they happen to merge.

        Best effort -- tokenizer internals move between versions, and if this
        fails the post-filter still removes the text afterwards.
        """
        ids = {-1}
        try:
            tok = self.model.hf_tokenizer
            vocab = tok.get_vocab()
            for text, tid in vocab.items():
                if any(c in self.ANNOTATION_CHARS for c in text):
                    ids.add(tid)
            log.info("suppressing %d annotation token(s) in the decoder "
                     "(scanned %d)", len(ids) - 1, len(vocab))
        except Exception as e:
            log.debug("could not resolve annotation tokens: %s", e)
        return sorted(ids)

    def run(self):
        # Linux nice values are per-thread. Dropping this thread's priority
        # means the channelizer, which cannot fall behind without permanently
        # losing audio, always wins the CPU. Transcription simply runs late,
        # which the backlog handling already copes with.
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
            log.info("transcriber thread niced to +10; the DSP takes priority")
        except (AttributeError, OSError, PermissionError) as e:
            log.debug("could not renice transcriber thread: %s", e)

        try:
            self._load()
        except Exception:
            log.exception("failed to load Whisper; audio will still be recorded")
            return
        while not self._stop.is_set():
            item = self.jobs.get()
            if item is None:
                break
            row_id, path = item
            try:
                waited = self._wait_if_hot()
                if waited > 0:
                    self.store.set_thermal_wait(row_id, waited)
                self._transcribe(row_id, path)
            except Exception:
                log.exception("transcription failed for row %s", row_id)
                self.store.set_status(row_id, "error")

    def _transcribe(self, row_id: int, path: str):
        try:
            return self._run(row_id, path)
        except TypeError as e:
            # Older faster-whisper builds lack max_new_tokens. Fall back rather
            # than fail, and say so once so the missing protection is visible.
            if "max_new_tokens" not in str(e):
                raise
            if not getattr(self, "_warned_tokens", False):
                log.warning("this faster-whisper has no max_new_tokens; decoder "
                            "output is unbounded and a loop on noise will be "
                            "expensive. Upgrade faster-whisper if the log shows "
                            "large rtf values.")
                self._warned_tokens = True
            self._no_cap = True
            return self._run(row_id, path)

    def _retry_loop(self, audio, sr, row_id):
        """Re-decode a clip whose first pass collapsed into a repetition loop.

        Greedy decoding at a single temperature has no way out of a loop. This
        runs the fallback ladder for just this clip, with a tighter n-gram
        block, and accepts the result only if it is not itself a loop. Returns
        "" when nothing better came back, leaving the caller to discard as
        before.
        """
        if not LOOP_RETRY_TEMPERATURES:
            return ""
        cap = int(min(len(audio) / sr, WHISPER_WINDOW_S) * MAX_TOKENS_PER_SECOND) + 16
        extra = {} if getattr(self, "_no_cap", False) else {"max_new_tokens": cap}
        try:
            segments, _info = self.model.transcribe(
                audio,
                **extra,
                # Beam search is materially better at avoiding a loop than
                # greedy decoding, and this path is rare enough to afford it.
                beam_size=max(BEAM_SIZE, 2),
                temperature=LOOP_RETRY_TEMPERATURES,
                compression_ratio_threshold=COMPRESSION_RATIO_THRESHOLD,
                log_prob_threshold=LOG_PROB_THRESHOLD,
                no_speech_threshold=NO_SPEECH_THRESHOLD,
                no_repeat_ngram_size=3,
                condition_on_previous_text=False,
                initial_prompt=self.prompt,
                suppress_tokens=getattr(self, "suppress", [-1]),
                vad_filter=VAD_FILTER,
                vad_parameters=dict(min_silence_duration_ms=500,
                                    speech_pad_ms=300),
            )
            out = strip_annotations(
                " ".join(s.text.strip() for s in segments).strip())
        except Exception as e:
            log.warning("row %d: loop re-decode failed: %s", row_id, e)
            return ""
        # Only accept a real improvement: not empty, not another loop, and
        # more than a single stray word.
        if not out or looks_like_loop(out):
            return ""
        if len(re.findall(r"[a-z0-9']+", out.lower())) < 2:
            return ""
        return out

    def _run(self, row_id: int, path: str):
        audio, sr = sf.read(path, dtype="float32")
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        dur = len(audio) / float(sr)

        # Independent evidence that the recording held audible speech. It is
        # used for one decision only -- whether a silent primary result is
        # worth a second pass. It never discards anything.
        readable = quality_score(spectral_flatness(audio, sr))
        readable_ok = (readable is None
                       or readable >= SECOND_PASS_MIN_QUALITY)

        # The home position moves. Re-read it per message so a live fix
        # resolves hemispheres against where the boat actually is.
        home = current_home()
        self.engines.home = (home[0], home[1]) if home else None

        t0 = elapsed()
        res = self.engines.transcribe(
            audio, sr, readable=readable_ok, prompt=self.prompt,
            quality=readable,
            on_first=lambda t: self.store.update_transcript_text(
                row_id, strip_annotations(t)))
        rtf = (elapsed() - t0) / max(dur, 1e-6)

        # strip_annotations stays: it removes "[MUSIC]" and the like, which
        # costs nothing and is not a phrase filter. Everything else in the
        # old chain is gone -- see this patch's docstring for why.
        text = strip_annotations(res.text)

        reason = "; ".join(res.flags) if res.flags else None
        if res.positions and res.coord_source not in (None, "none"):
            # Which engine's digits were kept. Without this the reason line
            # says a coordinate was contested but not who won it, which is
            # the first thing you want when checking one against the audio.
            reason = ("coordinate: %s" % res.coord_source
                      + ("; " + reason if reason else ""))
        if res.second_pass:
            reason = ("second pass: %s" % res.second_reason
                      + ("; " + reason if reason else ""))

        if not text:
            status = "empty"
            reason = reason or "decoder returned nothing"
        elif res.second_reason == "nothing from readable audio":
            # This transcript came from the second-pass model on audio the
            # primary heard nothing in, which is exactly the situation where
            # that model invents. Kept, never presented as reliable.
            status = "low"
        elif any("dispute" in f for f in res.flags):
            status = "low"
        else:
            status = "ok"

        if text and DISTRESS_RE.search(text) and not ch16_admonishment(text):
            # Tiered, the same way the web interface tiers its badge.
            #
            # Matching the vocabulary alone fired on 13% of all decoded traffic
            # over 24 hours, almost all of it scheduled securite bulletins,
            # which buried the real incidents among the weather forecasts.
            #
            # A message with NO identified proword is the urgent case, not the
            # weak one: real distress is worked conversationally -- "vessel
            # taking on water, what is your current position, over" -- and
            # carries no preamble at all.
            if res.proword == "SECURITE":
                log.info("row %d: routine safety broadcast", row_id)
            else:
                log.warning("row %d on %s contains distress vocabulary -- LISTEN "
                            "to the recording, do not rely on the transcript: %r",
                            row_id, os.path.basename(path), text[:100])

        backlog = self.jobs.qsize()
        tag = f" backlog={backlog}" if backlog else ""
        if res.chunks > 1:
            tag += " chunks=%d" % res.chunks
        if res.second_pass:
            tag += " 2nd=%.1fs" % res.second_s
        if res.proword:
            tag += " %s" % res.proword
        log.info("row %d [%s] rtf=%.2f%s %s", row_id, status, rtf, tag,
                 text[:100] if text else "(no speech)")

        self.store.update_transcript(
            row_id, text, status, None, None,
            raw=res.text or None, reason=reason, rtf=rtf,
            second=res.second_text, positions=res.positions or None)

        # Give the memory back if the second pass has not been needed lately.
        self.engines.release_idle()

    def stop(self):
        self._stop.set()
        self.jobs.close()


# ============================== Main loop ==============================

class Watchkeeper:
    def __init__(self, preset_name: str, monitor: bool = False,
                 record_path: str = None, replay_path: str = None):
        preset = PRESETS[preset_name]
        apply_preset_settings(preset)
        validate_preset(preset_name, preset)
        self.monitor = monitor
        self.record_path = record_path
        self.replay_path = replay_path
        self.monitor_interval = 5.0
        self._floor_db = None      # measured noise floor, for the record
        self._open_thresh = None   # squelch threshold in force
        self.preset_name = preset_name
        self.center_hz = preset["center_hz"]
        self.channels = preset["channels"]
        self.mode = preset.get("mode", "nfm")
        self.voice_channels = {c.name for c in self.channels if c.voice}
        self.dsc_channels = {c.name for c in self.channels
                             if getattr(c, "role", "") == "dsc"}
        self.gated = 0             # decodes skipped by the pre-transcribe gate

        # A typo here fails silently and in the worst possible direction: the
        # channel stays gated and nobody finds out until a distress call is
        # not transcribed. Names must match a configured channel exactly.
        # An inverted pair is not an error the program can detect at runtime:
        # the guard simply never fires, and transmissions are discarded for
        # repetition that was real. Say so at startup instead.
        if 0 < KEEP_ABOVE_QUALITY <= MIN_TRANSCRIBE_QUALITY:
            log.warning("keep_above_quality (%.0f) is not above "
                        "min_transcribe_quality (%.0f), so the repetition "
                        "guard can never fire -- anything readable enough to "
                        "reach the decoder is already above it. Raise the "
                        "first or lower the second.",
                        KEEP_ABOVE_QUALITY, MIN_TRANSCRIBE_QUALITY)

        # The token cap is applied PER 30-SECOND ENCODER WINDOW and
        # faster-whisper raises ValueError rather than clamping past the
        # model's 448-token context. Above 14 tokens/second every single
        # message fails, which is silent except in the journal.
        _cap = int(WHISPER_WINDOW_S * MAX_TOKENS_PER_SECOND) + 16
        if _cap > 448:
            log.error("max_tokens_per_second=%g gives a per-window cap of %d, "
                      "over Whisper's 448-token context. EVERY decode will "
                      "fail with ValueError. Maximum usable value is %d.",
                      MAX_TOKENS_PER_SECOND, _cap,
                      int((448 - 16) / WHISPER_WINDOW_S))
        elif _cap > 400:
            log.warning("max_tokens_per_second=%g gives a per-window cap of "
                        "%d, close to Whisper's 448-token limit.",
                        MAX_TOKENS_PER_SECOND, _cap)

        names = {c.name for c in self.channels}
        if TRANSCRIBE_CHANNELS:
            missing = [n for n in TRANSCRIBE_CHANNELS if n not in names]
            if missing:
                log.warning("transcribe_channels names no channel in this "
                            "preset: %s -- check the spelling against %s",
                            ", ".join(repr(n) for n in missing),
                            ", ".join(repr(c.name) for c in self.channels))
            excluded = sorted(n for n in names
                              if n not in TRANSCRIBE_CHANNELS
                              and not any(c.name == n and c.role != "voice"
                                          for c in self.channels))
            log.info("decoder limited to: %s", ", ".join(TRANSCRIBE_CHANNELS))
            if excluded:
                log.info("recorded but NOT transcribed: %s "
                         "(audio is kept and playable)", ", ".join(excluded))
            contradiction = [n for n in ALWAYS_TRANSCRIBE
                             if n not in TRANSCRIBE_CHANNELS]
            if contradiction:
                log.warning("always_transcribe lists %s, which is not in "
                            "transcribe_channels -- the whitelist wins and "
                            "these are NOT decoded. Add them to "
                            "transcribe_channels or remove them here.",
                            ", ".join(repr(n) for n in contradiction))

        # The point of always_transcribe is a lower bar, not the same bar.
        # If the two floors cross, the priority channels are gated at least
        # as hard as everything else and the list stops meaning anything.
        if ALWAYS_MIN_QUALITY >= MIN_TRANSCRIBE_QUALITY > 0:
            log.warning("always_min_quality (%.0f) is not below "
                        "min_transcribe_quality (%.0f), so the priority "
                        "channels are now gated at least as hard as every "
                        "other channel. always_transcribe no longer buys "
                        "them anything.",
                        ALWAYS_MIN_QUALITY, MIN_TRANSCRIBE_QUALITY)
        elif ALWAYS_MIN_QUALITY > 0:
            log.info("priority channels decoded above %.0f readability "
                     "(ordinary floor %.0f)",
                     ALWAYS_MIN_QUALITY, MIN_TRANSCRIBE_QUALITY)

        unknown = [n for n in ALWAYS_TRANSCRIBE
                   if n not in {c.name for c in self.channels}]
        if unknown:
            log.warning("always_transcribe names no channel in this preset: "
                        "%s -- these are NOT exempt from the transcription "
                        "gate. Configured channels: %s",
                        ", ".join(repr(n) for n in unknown),
                        ", ".join(repr(c.name) for c in self.channels))
        elif ALWAYS_TRANSCRIBE:
            log.info("always transcribed regardless of readability: %s",
                     ", ".join(ALWAYS_TRANSCRIBE))

        os.makedirs(AUDIO_DIR, exist_ok=True)
        os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
        self.store = Store(DB_PATH)
        self.store.reconcile()

        if HALLUCINATION_LIST_PATH:
            load_hallucination_list(HALLUCINATION_LIST_PATH)

        fs = filesystem_of(AUDIO_DIR)
        note = ("recordings are in RAM and will not survive a reboot"
                if fs == "tmpfs" else
                "recordings are on persistent storage")
        log.info("audio: %s (%s) -- %s", AUDIO_DIR, fs, note)
        if fs != "tmpfs" and fstab_tmpfs_for(AUDIO_DIR):
            log.warning("fstab lists a tmpfs mount for %s but it is not "
                        "mounted; writes are going to the card instead",
                        AUDIO_DIR)
        self.jobs = NewestFirstQueue(TRANSCRIBE_BACKLOG)
        self.transcriber = Transcriber(self.store, self.jobs, preset.get("prompt"))
        if not preset.get("prompt"):
            log.info("no decoder prompt for this preset: nothing is being "
                     "suggested to the model")
        self.running = threading.Event()
        self.running.set()

    def _recover_pending(self):
        """Re-queue work a previous run was interrupted in the middle of.

        Queued at the low tier, so a restart that finds a pile of these does
        not push live traffic out of a 40-deep queue.
        """
        try:
            rows = self.store.pending_jobs()
        except Exception as e:                       # noqa: BLE001
            log.warning("could not look for interrupted transcriptions: %s", e)
            return
        queued = lost = 0
        for row_id, path in rows:
            if path and os.path.exists(path):
                self.jobs.put((row_id, path), low=True)
                queued += 1
            else:
                # The recording went with the tmpfs on a reboot, or was pruned
                # with the message ring. Say so rather than leaving the row
                # claiming to be in progress.
                self.store.set_status(
                    row_id, "interrupted",
                    reason="the receiver restarted before this was transcribed")
                lost += 1
        gone = self.store.close_orphan_history()
        if queued or lost or gone:
            log.info("interrupted transcriptions: %d re-queued behind live "
                     "traffic, %d had no audio left, %d older history row(s) "
                     "closed", queued, lost, gone)

    def run(self):
        if not self.monitor:
            self.transcriber.start()
            self._recover_pending()
        backoff = 1.0
        while self.running.is_set():
            try:
                ok = self._session()
                backoff = 1.0 if ok else min(backoff * 2, 60.0)
            except Exception:
                log.exception("session crashed")
                backoff = min(backoff * 2, 60.0)
            if not self.running.is_set():
                break
            log.warning("restarting capture in %.0fs", backoff)
            time.sleep(backoff)
        if not self.monitor:
            # Let the in-flight decode finish rather than tearing the thread out
            # from under CTranslate2, which aborts with "terminate called
            # without an active exception" on the way down.
            self.transcriber.stop()
            self.transcriber.join(timeout=20)
            if self.transcriber.is_alive():
                log.warning("transcriber still busy at shutdown; exiting anyway")

    def _session(self) -> bool:
        if self.replay_path:
            source = FileSource(self.replay_path)
            if source.center_hz and source.center_hz != self.center_hz:
                log.warning("capture was recorded at %.4f MHz but preset '%s' "
                            "expects %.4f MHz; channel offsets will be wrong",
                            source.center_hz / 1e6, self.preset_name,
                            self.center_hz / 1e6)
        else:
            source = SdrSource(self.center_hz, record_path=self.record_path)
        chan = Channelizer(self.center_hz, self.channels, self.mode)
        self.band = None
        if BAND_WATCH and self.mode == "nfm":
            try:
                self.band = BandWatch(self.center_hz)
                log.info("band watch: measuring %d channels, %.3f to %.3f MHz",
                         len(self.band.grid), self.band.grid[0] / 1e6,
                         self.band.grid[-1] / 1e6)
            except Exception as e:                      # noqa: BLE001
                log.warning("band watch is off: %s", e)
        source.start()

        stream_start = datetime.now(timezone.utc)
        sample_index = 0
        ran_clean = False
        last_prune = elapsed()
        last_thermal = 0.0
        last_monitor = 0.0
        _load_busy = _load_cpu = 0.0
        _load_n = 0

        log.info("watching %s (%s): %s", self.preset_name, self.mode.upper(),
                 ", ".join(f"{c.name}@{c.freq_hz/1e6:.3f}" for c in self.channels))
        if self.monitor:
            if self.mode == "am":
                log.info("monitor mode: nothing is recorded. Squelch opens "
                         "%.0f dB above the measured noise floor, never below "
                         "%.1f dBFS. Read the peak column in the summary at "
                         "exit: that says whether anything transmitted.",
                         AM_OPEN_MARGIN_DB, AM_SQUELCH_DBFS)
            else:
                log.info("monitor mode: nothing is recorded. noise < %.2f opens "
                         "the carrier gate, > %.2f closes it.",
                         CARRIER_OPEN_NOISE, CARRIER_CLOSE_NOISE)
        try:
            while self.running.is_set():
                raw = source.q.get()
                if raw == b"":
                    break
                # Wall and CPU clocks around the work itself, so a drop
                # can distinguish a loop that is too slow from one that
                # was ready and not scheduled. Two clock reads a chunk,
                # four times a second.
                _w0 = time.perf_counter()
                _c0 = time.thread_time()
                iq = u8_to_complex(raw)
                if self.band is not None:
                    # Never worth a recording: any fault turns it off and
                    # the receiver carries on without it.
                    try:
                        self.band.add(iq)
                        if self.band.seen == 1200:
                            log.info("band watch: %.2f%% of one core",
                                     100.0 * self.band.spent
                                     / (1200 * CHUNK_SECONDS))
                    except Exception as e:              # noqa: BLE001
                        log.warning("band watch stopped: %s", e)
                        self.band = None
                for msg in chan.process(iq, sample_index):
                    if not self.monitor:
                        self._emit(msg, stream_start, source.dropped_chunks)
                    else:
                        log.info("  would record %s %.1fs snr=%.1fdB",
                                 msg.channel, msg.audio.size / AUDIO_RATE, msg.snr_db)
                sample_index += len(iq)
                ran_clean = True
                _load_busy += time.perf_counter() - _w0
                _load_cpu += time.thread_time() - _c0
                _load_n += 1
                if _load_n >= int(10.0 / CHUNK_SECONDS):
                    span = _load_n * CHUNK_SECONDS
                    source.load_busy = _load_busy / span
                    source.load_cpu = _load_cpu / span
                    source.load_open = " ".join(
                        rx.spec.name for rx in chan.receivers
                        if rx.state == "speech") or ""
                    _load_busy = _load_cpu = 0.0
                    _load_n = 0

                if self.monitor and elapsed() - last_monitor >= self.monitor_interval:
                    last_monitor = elapsed()
                    cal = chan.calibrator
                    if not cal.calibrated:
                        tag = "calibrating"
                    elif self.mode == "am":
                        o, c = chan.receivers[0]._am_thresholds()
                        tag = f"floor={cal.idle_noise:.1f}dBFS open>{o:.1f} close<{c:.1f}"
                    else:
                        tag = (f"idle={cal.idle_noise:.2f} "
                               f"open<{chan.receivers[0].open_noise:.2f}")
                    log.info("[%s]  split threshold %.2fs", tag, SPLIT_SILENCE_S)
                    for rx in chan.receivers:
                        if rx.gaps:
                            g = np.array(rx.gaps)
                            gap_txt = (f"  gaps p50={np.median(g):.2f}s "
                                       f"p90={np.percentile(g, 90):.2f}s "
                                       f"max={g.max():.2f}s n={len(g)}")
                        else:
                            gap_txt = ""
                        if self.mode == "am":
                            metric = ("carrier=%6.1f peak=%6.1f dBFS  "
                                      "opens=%-3d short=%-3d weak=%-3d"
                                      % (rx.last_noise, rx.peak_carrier,
                                         rx.opens, rx.short_rejects,
                                         rx.weak_rejects))
                        else:
                            metric = "noise=%.2f" % rx.last_noise
                        log.info("    %-24s %s  audio=%6.1f dB  "
                                 "power=%6.1f dB  %-7s%s%s",
                                 rx.spec.name, metric, rx.last_speech_db,
                                 rx.last_power_db, rx.state,
                                 "  (reference)" if rx.spec.role == "reference" else "",
                                 gap_txt)

                cal = chan.calibrator
                if cal.calibrated and chan.receivers:
                    rx = chan.receivers[0]
                    if self.mode == "am":
                        self._floor_db = cal.idle_noise
                        self._open_thresh = rx._am_thresholds()[0]
                    else:
                        self._floor_db = cal.baseline_power_db
                        self._open_thresh = rx.open_noise

                if not self.monitor and elapsed() - last_prune > 60:
                    # Cheap, and the only warning before writes start failing.
                    # max_messages times the mean recording size has to fit in
                    # the mount; when the mean grows -- a bigger model, more
                    # channels, a longer max_message_s -- the ring quietly
                    # outgrows it.
                    try:
                        _st = os.statvfs(AUDIO_DIR)
                        _used = 1.0 - (_st.f_bavail / float(_st.f_blocks or 1))
                        if _used > 0.90:
                            log.warning(
                                "audio mount %.0f%% full (%.0f MB free). "
                                "max_messages x mean recording size no longer "
                                "fits; raise the tmpfs or lower max_messages "
                                "before writes start failing.",
                                _used * 100.0,
                                _st.f_bavail * _st.f_frsize / 1048576.0)
                    except OSError:
                        pass
                    self.store.prune()
                    self.store.prune_thermal(THERMAL_HISTORY_DAYS)
                    last_prune = elapsed()
                # Sampled here rather than on a thread: this loop already runs
                # continuously, and a sample taken from the thread doing the
                # work is a sample of the state that work is producing.
                if (THERMAL_SAMPLE_S > 0
                        and elapsed() - last_thermal >= THERMAL_SAMPLE_S):
                    self.store.add_thermal(soc_temperature(), fan_rpm(),
                                           load_average(), self.jobs.qsize())
                    last_thermal = elapsed()
        finally:
            source.stop()
            if self.monitor:
                self._monitor_summary(chan, sample_index)
        if self.replay_path:
            log.info("replay finished")
            self.running.clear()
        return ran_clean

    def _monitor_summary(self, chan, sample_index):
        """Compact end-of-run report. This is the thing worth reading: the peak
        column says whether anything ever transmitted, and opens vs short says
        whether the gate caught it or chopped it up."""
        secs = sample_index / SDR_SAMPLE_RATE
        cal = chan.calibrator
        log.info("")
        log.info("=== monitor summary: %s (%s), %.0f s ===",
                 self.preset_name, self.mode.upper(), secs)
        if cal.calibrated:
            # The units differ by mode and the label has to follow. In AM the
            # reference figure is a power floor in dBFS. In FM it is the
            # discriminator noise metric -- a dimensionless ratio, about 0.86
            # idle and near zero with a carrier -- which is deliberately
            # amplitude-independent, so it neither is nor tracks a dBFS level.
            # Printing "0.9 dBFS" was nonsense and made it look as though a
            # gain sweep had produced identical readings at every gain.
            if self.mode == "am":
                log.info("noise floor %.1f dBFS from %d reference channel(s)",
                         cal.idle_noise, len(cal.refs))
            else:
                log.info("reference noise metric %.2f from %d reference "
                         "channel(s) (dimensionless; does not vary with gain)",
                         cal.idle_noise, len(cal.refs))
        else:
            log.info("calibration never completed")
        if self.mode == "am" and chan.receivers:
            o, c = chan.receivers[0]._am_thresholds()
            log.info("squelch: open above %.1f dBFS, close below %.1f dBFS "
                     "(absolute guard %.1f)", o, c, AM_SQUELCH_DBFS)
        if MIN_SNR_DB > 0:
            log.info("discarding messages below %.0f dB mean SNR", MIN_SNR_DB)
        if MIN_TRANSCRIBE_QUALITY > 0 or MIN_TRANSCRIBE_S > 0:
            log.info("pre-transcribe gate: readability >= %.0f, length >= %.1fs"
                     " -- %d decode(s) skipped, all audio kept",
                     MIN_TRANSCRIBE_QUALITY, MIN_TRANSCRIBE_S, self.gated)
        log.info("%-26s %8s %8s %7s %7s %7s", "channel", "median", "peak",
                 "opens", "short", "weak")
        for rx in chan.receivers:
            tag = "  (reference)" if rx.spec.role == "reference" else ""
            log.info("%-26s %8.1f %8.1f %7d %7d %7d%s", rx.spec.name,
                     rx.last_noise, rx.peak_carrier, rx.opens,
                     rx.short_rejects, rx.weak_rejects, tag)
        log.info("")

    def _emit(self, msg: Message, stream_start: datetime, dropped: int):
        offset = timedelta(seconds=msg.start_sample / AUDIO_RATE
                           + dropped * CHUNK_SECONDS)
        started_at = stream_start + offset
        stamp = started_at.astimezone().strftime("%Y%m%d_%H%M%S")
        slug = re.sub(r"[^A-Za-z0-9]+", "_", msg.channel).strip("_")
        fname = f"{stamp}_{slug}_{int(time.time()*1000) % 1000:03d}.wav"
        path = os.path.join(AUDIO_DIR, fname)

        try:
            sf.write(path, msg.audio, AUDIO_RATE, subtype="PCM_16")
        except Exception as e:          # noqa: BLE001
            # Deliberately broad. soundfile raises LibsndfileError, which is a
            # RuntimeError and not an OSError, so a narrower clause here let a
            # full disk restart the capture session 49 times in one night. Any
            # failure to write one recording costs that recording and nothing
            # more, whatever raised it.
            # Almost always a full audio mount. Drop this one recording and
            # keep receiving: letting it reach run() restarts the session,
            # which costs a recalibration and an escalating backoff on top of
            # the message that was lost anyway.
            free = "unknown"
            try:
                st = os.statvfs(AUDIO_DIR)
                free = "%.0f MB free of %.0f" % (
                    st.f_bavail * st.f_frsize / 1048576.0,
                    st.f_blocks * st.f_frsize / 1048576.0)
            except OSError:
                pass
            log.error("could not write %s (%s): %s -- recording lost, "
                      "still receiving", os.path.basename(path), free, e)
            try:
                os.unlink(path)          # a truncated file helps nobody
            except OSError:
                pass
            return
        row_id = self.store.insert(msg, started_at, path, ctx={
            "preset": self.preset_name,
            "noise_floor_db": self._floor_db,
            "open_thresh": self._open_thresh,
            # One sysfs read. Recorded per message so the relationship between
            # heat, decode speed and thermal holds can be queried later rather
            # than inferred from a journal window and comparable traffic.
            "soc_temp_c": soc_temperature(),
        })

        dur = msg.audio.size / AUDIO_RATE
        if getattr(self, "band", None) is not None:
            try:
                b = self.band.explain(msg.freq_hz,
                                      msg.start_sample / AUDIO_RATE, dur)
                if b:
                    self.store.insert_band(started_at, msg.channel, b)
            except Exception as e:                      # noqa: BLE001
                log.warning("band watch could not explain row %d: %s",
                            row_id, e)
        log.info("%-24s %5.1fs snr=%4.1fdB -> row %d",
                 msg.channel, dur, msg.snr_db, row_id)

        if msg.channel in self.dsc_channels:
            # Not speech. Decode it as signalling and keep the result in its
            # own table; the message row stays as the recording's receipt.
            res = decode_dsc(path, msg.audio)
            try:
                self.store.insert_dsc(started_at, msg.channel, path, res)
            except Exception as exc:                    # noqa: BLE001
                log.warning("could not store DSC result: %s", exc)
            calls = (res or {}).get("calls") or []
            # dsc log v2. The `format` field is the DSC format specifier --
            # who the call is addressed to -- and a distress relay is
            # addressed to all ships, so logging it made a distress alert
            # indistinguishable from a routine all-ships call. What separates
            # them is category (distress/urgency/safety/routine) and the
            # message kind. Distress and urgency go out at WARNING so they
            # stand out in the journal and survive a priority filter.
            for c in calls:
                f = dsc_fields(c)
                kind = str((c.get("message") or {}).get("kind")
                           or f["fmt"] or "call").replace("_", " ")
                bits = [kind]
                if f["self_id"]:
                    bits.append("from " + f["self_id"])
                if f["address"]:
                    bits.append("to " + f["address"])
                if f["nature"]:
                    bits.append(f["nature"])
                if f["lat"] is not None and f["lon"] is not None:
                    bits.append("%.4f,%.4f" % (f["lat"], f["lon"]))
                if f["utc"]:
                    bits.append("utc " + f["utc"])
                line = "DSC %s [%s] %s" % (msg.channel,
                                           f["category"] or "?",
                                           " | ".join(bits))
                if (f["category"] or "").lower() in ("distress", "urgency"):
                    log.warning("*** %s ***", line)
                else:
                    log.info("%s", line)
            self.store.set_status(row_id, "skipped")
            return

        if msg.channel not in self.voice_channels:
            self.store.set_status(row_id, "skipped")
            return

        # Cheapest possible place for this: the readability score was computed
        # when the message closed, so the gate costs a comparison and saves a
        # whole encoder pass.
        gate = transcribe_gate(msg.channel, msg.quality, dur)
        if gate is not None:
            self.gated += 1
            self.store.set_status(row_id, "gated", reason=gate)
            log.info("row %d not transcribed: %s (audio kept)", row_id, gate)
            return
        for old_id, _ in self.jobs.put((row_id, path)):
            # Evicted because newer traffic arrived. The recording is intact;
            # only the transcript is skipped.
            self.store.set_status(old_id, "backlog")
            log.info("row %d dropped from the transcription queue (audio kept)",
                     old_id)

    def shutdown(self, *_):
        log.info("shutting down")
        self.running.clear()


def main():
    ap = argparse.ArgumentParser(
        description="Multi-channel SDR watchkeeper (AM airband / NFM marine)")
    ap.add_argument("--config", metavar="PATH",
                    help="channel configuration file. Default: the first of "
                         + ", ".join(CONFIG_SEARCH) + " that exists.")
    ap.add_argument("--preset", help="which preset in the config file to run")
    ap.add_argument("--list-presets", action="store_true",
                    help="show the presets in the config file and exit")
    ap.add_argument("--record", metavar="PATH",
                    help="also write the raw I/Q stream to PATH while running. "
                         "Capture real traffic once, then replay it at a desk "
                         "as many times as you like while tuning.")
    ap.add_argument("--replay", metavar="PATH",
                    help="read from a recorded I/Q file instead of the dongle. "
                         "Runs as fast as the DSP allows, not in real time.")
    ap.add_argument("--monitor", action="store_true",
                    help="print live squelch metrics instead of recording; "
                         "use this to calibrate the thresholds against real RF")
    ap.add_argument("--am-audio-hz", type=int, metavar="HZ",
                    help="top of the AM audio passband, default %d. Lower "
                         "values sound dramatically less hissy but do not "
                         "improve intelligibility, because the noise is flat "
                         "with frequency. 1500 approximates gqrx's AM narrow "
                         "filter; 2400 keeps more consonant detail."
                         % AM_AUDIO_HI)
    ap.add_argument("--gain", metavar="DB",
                    help="tuner gain in dB, overriding the built-in %s. Use "
                         "'0' for the tuner's own AGC. Lower this if a strong "
                         "in-band signal is close to full scale: an overloaded "
                         "front end raises the noise floor on every channel."
                         % SDR_GAIN)
    ap.add_argument("--log", metavar="PATH",
                    help="also append all output to PATH")
    ap.add_argument("--monitor-interval", type=float, default=5.0,
                    help="seconds between monitor reports (default 5). Peaks "
                         "are tracked continuously regardless, so a slower "
                         "cadence loses nothing.")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    cfg_path = find_config(args.config)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        stream=sys.stdout,
    )
    if args.log:
        fh = logging.FileHandler(args.log)
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
        logging.getLogger().addHandler(fh)

    # These libraries log per-clip detail at INFO, which buries our own output.
    if not args.verbose:
        for noisy in ("faster_whisper", "httpx", "httpcore", "urllib3"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

    if cfg_path:
        load_config(cfg_path)
        log.info("configuration: %s (%d preset(s))", cfg_path, len(PRESETS))
    else:
        log.warning("no watchkeeper.toml found; using the built-in presets. "
                    "Looked in: %s", ", ".join(CONFIG_SEARCH))

    if args.list_presets:
        for name in sorted(PRESETS):
            p = PRESETS[name]
            voice = [c for c in p["channels"] if c.role == "voice"]
            print(f"{name}  ({p['mode'].upper()}, centre {p['center_hz']/1e6:.4f} MHz, "
                  f"{len(voice)} channels)")
            for c in p["channels"]:
                tag = "" if c.role == "voice" else f"   [{c.role}]"
                print(f"    {c.freq_hz/1e6:10.4f}  {c.name}{tag}")
        return

    preset = args.preset
    if preset is None:
        preset = "socal_low" if "socal_low" in PRESETS else sorted(PRESETS)[0]
    if preset not in PRESETS:
        sys.exit(f"unknown preset {preset!r}. Available: "
                 + ", ".join(sorted(PRESETS)))

    if args.am_audio_hz:
        globals()["AM_AUDIO_HI"] = args.am_audio_hz
        log.info("AM audio passband set to 300-%d Hz (channel filter %d Hz)",
                 args.am_audio_hz, args.am_audio_hz + 600)

    if args.gain is not None:
        globals()["SDR_GAIN"] = args.gain
        log.info("tuner gain overridden to %s dB", args.gain)

    wk = Watchkeeper(preset, monitor=args.monitor,
                     record_path=args.record, replay_path=args.replay)
    wk.monitor_interval = args.monitor_interval
    signal.signal(signal.SIGINT, wk.shutdown)
    signal.signal(signal.SIGTERM, wk.shutdown)
    wk.run()


if __name__ == "__main__":
    main()
