"""
QGraphicsView-based drag-and-drop node editor for the backscatter
topology. Shares its backend with ui/main_window.py unchanged
(registry.NODE_TYPES/Port/Param, plan_topology(), TopologyMiddleware --
all from core.modulation_middleware/core.registry); this file is a
separate UI on top of that same core, not a fork of it.

Core interactions:
  - Left palette (registry.NODE_TYPES minus tag_analog/rx_analog -- see
    PLACEABLE_NODE_TYPES) drags onto the canvas to create a node.
  - Nodes show input ports (circles, left edge) and output ports (right
    edge), each with a tooltip for name/direction/dtype. Click-drag an
    output port to an input port to wire them; both ends snap to the
    nearest matching port within a small pixel radius so an exact-pixel
    hit isn't required (see CanvasView.SNAP_PIXELS/_port_near() and
    PortHandle.shape()). Fan-in (multiple edges into one input) is
    allowed -- TopologyMiddleware's adder logic handles it.
  - Selecting a node shows its registry Params in the right-side
    inspector as editable fields, built the same way
    build_fixed_topology()'s own *_params dicts are structured. A tag_*
    node also gets a Payload field (per-run data, not a registry Param).
  - Validate / Start / Stop mirror main_window.py: Validate runs
    plan_topology() over the canvas; Start builds a real
    TopologyMiddleware and runs it; Stop tears it down.
  - Delete removes selected nodes/edges; Clear wipes the canvas (both
    disabled while running). Save/Load persist named layouts as JSON;
    canvas_default_layout.json auto-loads on startup.
  - Plain scroll pans (vertical and horizontal); Ctrl+scroll zooms
    toward the mouse; Ctrl+0 zooms to fit every node. The scrollable
    area grows to cover every node (CanvasView.update_scene_bounds()).

Known gaps, not yet addressed:
  - No port-dtype checking on connect -- a bad wiring (type mismatch,
    dangling required input) only surfaces at Start, via whatever error
    gnuradio's own flowgraph validation raises.
  - No live param editing while running -- stop, edit, restart.
  - tag_analog/rx_analog aren't placeable (same Signal_In/float shape
    TopologyMiddleware's node loop doesn't support yet).
  - No automated test drives real mouse drag/drop (needs a live Qt
    event loop); what's verified headlessly is that the file compiles
    and that scene_to_topology()'s node/edge structure resolves through
    the real plan_topology() to the same shape build_fixed_topology()
    produces for an equivalent hand-built graph.

Run from the project root, venv active:
    python3 ui/canvas_window.py
"""
import sys
import re
import math
import cmath
from collections import defaultdict

import numpy as np

sys.path.insert(0, "blocks")
sys.path.insert(0, ".")

from PyQt6 import QtWidgets, QtCore, QtGui

import csv
import json
import random
import os

import core.registry as registry
import core.message_framer as message_framer
import core.units as units
import core.ber_theory as ber_theory
from core.modulation_middleware import (
    plan_topology, TopologyMiddleware, DEFAULT_TAG_OVERRIDES, SI_ISOLATION_DEFAULTS,
    SAMP_RATE, RX_ALREADY_AT_BIT_RATE, PREAMBLE_BITS, PREAMBLE,
)
from core.signal_probe import SignalProbe

# Types excluded from the drag palette, and why:
# - pie_decoder: not a standalone node -- every tag_* hier-block already
#   builds its own internally, wired to that tag's own enable_gated.
# - packet_hex_decoder: no longer user-wired. Its settings live as
#   NodeItem.decoder_params on the rx_* it decodes for (see
#   NodeInspector.show_node()); scene_to_topology() auto-creates and
#   wires one per receiver, same as the Tx_Leakage auto-wire. (Receivers
#   with no decoder_params at all -- rx_analog/rx_analog_fm, whose
#   Data_Out is a float sensor value, not a bitstream -- get no decoder.)
# - channel: every sender->tag_* or tag_*->rx_* edge now implicitly IS a
#   channel (see EdgeItem.channel_params/role) -- scene_to_topology()
#   creates and wires one per edge automatically, with per-tag distance/
#   fading/noise instead of one shared forward/return channel. Edit a
#   tag's channel by clicking the connecting arrow (NodeInspector.
#   show_edge()). Still a real registry.NODE_TYPES entry so an OLD saved
#   layout with explicit channel boxes keeps working; only new
#   placements lose it from the palette.
PLACEABLE_NODE_TYPES = [t for t in registry.NODE_TYPES
                         if t not in ("pie_decoder", "packet_hex_decoder", "channel")]

# A combined "reader" (one sender + one rx_*, see CanvasWindow.
# add_reader()) is a UI-only wrapper, not a real registry.NODE_TYPES
# entry. This sentinel string is what the palette drags and the drop
# handler recognizes to call add_reader() instead of add_node() --
# deliberately not a NODE_TYPES key, so it can't collide with a real one.
READER_PLACEHOLDER_TYPE = "reader"

# The modulation-mapped analog tags: tag_analog is the amplitude-mapped
# (AM) one, tag_analog_fm the frequency-mapped (Voigt-style) one. Both
# take a continuous sensor waveform on Signal_In, fed by the middleware's
# built-in signal generator (NodeItem.analog_sensor_mode/analog_sensor_hz
# -- the "Sensor source" inspector section), not bits.
ANALOG_TAG_TYPES = ("tag_analog", "tag_analog_fm")

# Ports always wired automatically, never by hand: tag_*'s Data_In (by
# TopologyMiddleware, from that node's payload; the analog tags' Signal_In
# from the built-in signal generator) and every sender's
# Tx_Leakage_Out -> every rx_*'s Tx_Leakage_In (by scene_to_topology()).
# Rendered greyed-out and excluded from drag/snap handling, but still
# visible rather than hidden outright.
AUTO_WIRED_PORTS = {
    "tag_ook": {"Data_In"}, "tag_bpsk": {"Data_In"},
    "tag_fm0": {"Data_In"}, "tag_miller": {"Data_In"},
    "tag_fsk": {"Data_In"}, "tag_analog": {"Signal_In"},
    "tag_analog_fm": {"Signal_In"},
    "sender": {"Tx_Leakage_Out"},
    "rx_ook": {"Tx_Leakage_In"}, "rx_bpsk": {"Tx_Leakage_In"},
    "rx_fm0": {"Tx_Leakage_In"}, "rx_miller": {"Tx_Leakage_In"},
    "rx_fsk": {"Tx_Leakage_In"}, "rx_analog": {"Tx_Leakage_In"},
    "rx_analog_fm": {"Tx_Leakage_In"},
}

# Known-good starting values for a freshly-dropped node, layered on top
# of plain registry defaults in NodeItem.__init__ -- the same validated
# overrides build_fixed_topology() bakes in for the fixed-shape path
# (DEFAULT_TAG_OVERRIDES, sender_params/fwd_channel_params,
# SI_ISOLATION_DEFAULTS). Raw registry defaults alone don't decode (e.g.
# sender's enable_gated=0, most tags' packet_bits=16 -- too short a burst
# to catch, si_isolation_db=25.0 which breaks OOK specifically), so every
# new node is seeded with these validated values instead. "channel" has
# no role yet when freshly dropped, so it's seeded at the forward
# channel's values (distance=1, noise_volt_c1=2e-7 = -104 dBm).
NODE_SEED_OVERRIDES = {
    "sender": {"enable_gated": 1},
    "channel": {"distance": 1, "noise_volt_c1": 2.0e-7},   # -104 dBm (2026-11-16, was 0.02 = -4 dBm)
    "tag_ook": dict(DEFAULT_TAG_OVERRIDES),
    "tag_bpsk": dict(DEFAULT_TAG_OVERRIDES),
    "tag_fm0": dict(DEFAULT_TAG_OVERRIDES),
    "tag_miller": dict(DEFAULT_TAG_OVERRIDES),
    "tag_fsk": dict(DEFAULT_TAG_OVERRIDES),
    # Analog tags: packet_bits IS the whole burst (a tone/waveform, no
    # payload) -- the override gives a 1 s burst at 10 kbps, long enough
    # for the receiver to track (an FFT is ~2 ms; the AM rx's envelope
    # needs a few cycles of the sensor wave).
    "tag_analog": dict(DEFAULT_TAG_OVERRIDES),
    "tag_analog_fm": dict(DEFAULT_TAG_OVERRIDES),
    # A freshly-dropped STANDALONE rx_* seeds si_enable=0 (overriding the
    # registry's own default of 1) -- no co-located sender means nothing
    # to self-interference-cancel, and si_enable/si_isolation_db are
    # hidden from a standalone rx's panel entirely (NodeInspector.
    # show_node()). add_reader() flips this back to 1 on a reader's rx
    # half right after this seed applies, since that IS the monostatic
    # case this cancellation is for. An old saved layout's own explicit
    # si_enable value is unaffected either way -- this only seeds new nodes.
    "rx_ook": {"si_isolation_db": SI_ISOLATION_DEFAULTS["OOK"], "si_enable": 0},
    "rx_bpsk": {"si_isolation_db": SI_ISOLATION_DEFAULTS["BPSK"], "si_enable": 0},
    "rx_fm0": {"si_isolation_db": SI_ISOLATION_DEFAULTS["FM0"], "si_enable": 0},
    "rx_miller": {"si_isolation_db": SI_ISOLATION_DEFAULTS["Miller"], "si_enable": 0},
    "rx_fsk": {"si_isolation_db": SI_ISOLATION_DEFAULTS["FSK"], "si_enable": 0},
    "rx_analog": {"si_isolation_db": 30.0, "si_enable": 0},
    "rx_analog_fm": {"si_isolation_db": SI_ISOLATION_DEFAULTS["Analog FM"], "si_enable": 0},
}

# Canvas-to-physical scale (screen pixels per simulated meter), not a
# physical constant -- just one number to retune if the canvas needs to
# feel more/less zoomed-in relative to distance. 200 (was 500): tighter,
# so meter-scale setups fit on screen without panning; kilometer-scale
# Voigt cards (LoRea) still belong typed into the edge's Distance field,
# not dragged -- at 3 km the node lands 600k px out regardless, and
# Ctrl+0 (fit all) is how you see it. Keeps a channel's Distance (m)
# param in step with how far apart its two nodes are drawn:
# EdgeItem.sync_distance_from_position() recomputes distance from
# position on creation and every drag; CanvasWindow.
# set_channel_edge_distance() is the inverse (typed distance moves the
# node). Distance is live from the moment an edge is wired, not just
# after the first drag -- more canvas distance always means more Friis
# attenuation in the real channel block.
PIXELS_PER_METER = 200

# Shipped DEFAULT for NodeItem.decode_snr_threshold_db -- the SNR (dB)
# a freshly-placed sender's decode-range ring starts at, before the user
# touches NodeInspector.decode_threshold_spin. 6dB is the figure the
# reference thesis's own empirical range-measurement method used for ITS
# decoder, per the proposal that introduced this feature -- a reasonable
# starting point, not a claim that holds for every modulation/detector
# this project supports. User-editable per sender (see the spinbox's own
# tooltip); this constant only sets where that spinbox starts.
DECODE_RANGE_SNR_THRESHOLD_DB = 6.0

# Param names that are semantically on/off toggles even though the
# registry -- and every real block constructor underneath -- stores them
# as plain int 0/1, not Python bool. Rendered as checkboxes in the
# inspector instead of int spinboxes (that's what "toggle" means to
# someone using the UI, whatever it is further down), writing back int
# 0/1 rather than True/False to match the registry default's own type
# exactly, in case a constructor is strict about it.
def _rx_avg_gain_db(rx, bit_rate):
    """SNR gain (dB) the receiver's averaging gives, for the decode ring:
    10*log10(averaging length) when "Enable Receiver Averaging" is ticked,
    else 0. Same gain the BER plot already adds (_resolve_decision_snr_for_
    tag). With Auto length on, the length is worked out from the tag's bit
    rate right here, so the ring follows the tick/length immediately --
    no Start needed."""
    if rx.type_name not in AVERAGING_RX_TYPES or not int(rx.params.get("enable_avg", 0) or 0):
        return 0.0
    if getattr(rx, "avg_len_auto", None) and bit_rate:
        length = ber_theory.recommended_avg_len(
            rx.type_name, float(bit_rate), rx.params.get("samp_rate", SAMP_RATE), rx.params.get("m", 2))
    else:
        length = int(rx.params.get("avg_len", 1) or 1)
    return 10.0 * math.log10(max(1, int(length)))


def _new_fade_seed():
    """A fresh seed for a channel's fading generator (calibration-plan
    item 8). Range fits the inspector's integer box (+-10,000,000)."""
    return random.randint(1, 9_999_999)


# Polarization mismatch loss (calibration-plan item 9), stored WITH the
# link's other channel settings so save/load, paste, modulation switch and
# a reader's hidden return leg all carry it like any other setting. It is
# NOT a registry Param and NOT a block argument: the block never sees it.
# Physically it's an extra loss between the two antennas of this link, so
# it is applied as a lower effective antenna gain -- in scene_to_topology()
# (what the block gets) and in every ring/energy/BER formula, through
# _effective_channel_params()/_effective_g_tag_dbi(), so the rings always
# match the run.
POL_LOSS_KEY = "pol_loss_db"


def _effective_g_tag_dbi(channel_params):
    """The tag-side antenna gain this link really uses: the typed
    g_tag_dbi minus the polarization loss. (Which side it comes off makes
    no difference -- Friis only uses g_reader_dbi + g_tag_dbi.)"""
    g = channel_params.get("g_tag_dbi")
    if g is None:
        return None
    return float(g) - float(channel_params.get(POL_LOSS_KEY, 0.0) or 0.0)


def _effective_channel_params(channel_params):
    """Copy of a link's settings as the channel BLOCK should get them:
    polarization loss folded into g_tag_dbi and the UI-only key removed
    (an unknown argument would crash the block at Start)."""
    out = dict(channel_params)
    out.pop(POL_LOSS_KEY, None)
    if "g_tag_dbi" in out:
        out["g_tag_dbi"] = _effective_g_tag_dbi(channel_params)
    return out


# Channel settings that belong to ONE channel and must never be copied
# onto a different channel (paste): its distance (geometry) and its fade
# pattern (a new channel is a new physical path, so a new fade).
CHANNEL_IDENTITY_PARAMS = ("distance", "fade_seed")

# Transmitter leakage (calibration-plan item 10). Shown on EVERY receiver
# since 2026-11-16 -- it used to be hidden on standalone receivers, where an
# old layout could still carry it switched ON invisibly (that silently cost
# BPSK its first packet, claude/first-packet-loss-fix.md).
LEAK_TOOLTIPS = {
    "leak_phase_deg": (
        "Angle of the leaked carrier compared with the transmitted one (degrees).\n"
        "Default 180 = the simulator's old fixed behaviour. In real hardware it depends\n"
        "on cables and antennas, so it is effectively random.\n"
        "BPSK/FM0/Miller don't care (phase tracking / transitions). OOK (which only\n"
        "looks at signal strength) does a little: near 0 or 180 the tag changes the\n"
        "strength fully (180 = inverted, which 'Accept Inverted Preamble' handles);\n"
        "near 90 the leak is sideways to the tag's reflection, so the tag changes the\n"
        "strength less and noise matters more. In tests the effect was small (OOK\n"
        "reader, 15-25 dB isolation: 8/8 at 180 vs 7/8 at 90).\n"
        "Only used when 'Add Transmitter Leakage' is ticked."),
    "rician_k": (
        "Rician K factor (linear, not dB): how strong the direct path is compared with\n"
        "all the scattered reflections. Only used when Fading Model = Rician.\n"
        "10 (default) = strong line of sight, mild fades; 1-3 = cluttered, deeper\n"
        "fades; near 0 behaves like Rayleigh (no direct path).\n"
        "Measured examples: indoor line of sight ~10 dB (K=10), outdoor ~3 dB (K=2)\n"
        "(Griffin & Durgin, via Sheikh 2019)."),
    "doppler_hz": (
        "How fast the fading changes (Hz). Default 10.\n"
        "0 = frozen: one fade value for the whole run (still tag, still people).\n"
        "Higher = faster changes (things moving around the link). Roughly speed /\n"
        "wavelength: walking pace (~1 m/s) at 915 MHz is ~3 Hz.\n"
        "Only used when Fading Model is Rician or Rayleigh."),
    "warmup_us": (
        "How long the reader sends plain carrier before its command (microseconds).\n"
        "Default 10000 = 10 ms. 0 = off (command at the very first sample, the old\n"
        "behaviour).\n"
        "Real readers do this: passive tags need power-up time before they can\n"
        "answer, and the reader's own receiver settles on its transmitter leakage\n"
        "meanwhile. Without it, with 'Add Transmitter Leakage' on, the first packet\n"
        "was lost (tests: 2 ms or more fixed it, DC blocker length up to 4096).\n"
        "Only delays tags in Gated Mode (they wait for the command); non-gated tags\n"
        "start at once regardless."),
    "si_enable": (
        "Adds the transmitter's own carrier into this receiver, weakened by\n"
        "'Leakage Isolation (dB)'. Unticked = no leakage at all (ideal).\n"
        "Reader: its own transmitter leaking into its receiver through the shared\n"
        "antenna / circulator -- always present in real hardware, so new readers\n"
        "start with it ticked.\n"
        "Separate receiver: the sender's signal reaching this receiver directly\n"
        "(the direct path) -- also real, usually much stronger than the tag.\n"
        "Off by default for separate receivers.\n"
        "Note: with leakage on, the carrier switching on at Start and the reader's\n"
        "command can upset the DC blocker just as the tag starts replying (can cost\n"
        "the first packet). Real readers avoid this with start-up behaviour the\n"
        "simulator doesn't model yet."),
    "si_isolation_db": (
        "How much weaker the leaked carrier is than the transmitted one (dB).\n"
        "Bigger = less leakage. Default 40 dB.\n"
        "Real readers: ~17 dB with a plain circulator (Wang 2020), >30 dB with a\n"
        "good antenna design (Ryu 2026), more with active cancellation.\n"
        "Only used when 'Add Transmitter Leakage' is ticked."),
}

def _shape_special_widget(name, widget):
    """Per-setting widget tweaks beyond the generic factory: the leak angle
    is an angle, so 0-360 degrees with wrap-around (370 == 10)."""
    if name == "leak_phase_deg" and isinstance(widget, QtWidgets.QDoubleSpinBox):
        widget.setRange(0.0, 360.0)
        widget.setWrapping(True)
        widget.setSingleStep(15.0)
        widget.setSuffix(" deg")


BOOLEAN_INT_PARAMS = {"enable_gated", "si_enable", "enable_mac", "accept_inverted", "model_phase", "enable_avg"}

# Receivers whose blocks have the moving-average stage (enable_avg/avg_len)
AVERAGING_RX_TYPES = {"rx_ook", "rx_bpsk", "rx_fm0", "rx_miller"}

_AVG_AUTO_TOOLTIP = (
    "Auto: the averaging length is recomputed from the bit rate whenever this panel "
    "opens or you press Start -- OOK/BPSK: half a bit; FM0: an eighth of a bit; "
    "Miller-M: 1/(8M) of a bit (FM0/Miller decoders sample at fixed points inside "
    "each half-period, so they need more margin).\n"
    "Untick to type your own length. Too long smears neighbouring levels together and "
    "causes errors even with no noise; longer (within that limit) = less noise: "
    "+10*log10(length) dB.\n\n"
    "Averaging is ON by default for new OOK/BPSK/Miller receivers (the decoders sample "
    "the middle of each bit). OFF by default for FM0: with averaging it still showed "
    "bit errors in tests, so tick it there only to experiment."
)

# Decoder settings whose sensible default depends on the receiver type,
# applied on top of packet_hex_decoder's registry defaults when a receiver
# is created AND when a receiver's modulation is switched (the old type's
# choice may be wrong for the new one). accept_inverted: BPSK's Costas loop
# can lock 180 deg off, inverting every bit -- see registry.py. OOK
# (2026-11-16): with transmitter leakage on, the leaked carrier is added
# with the opposite sign to the tag's reflection, so the envelope DROPS when
# the tag reflects a "1" -- every OOK bit arrives inverted. Measured in the
# real chain (reader, OOK, leakage 40/25 dB): nothing decoded with it off,
# all but packet 0 with it on; leakage off decodes 8/8 either way.
DECODER_DEFAULTS_BY_RX = {
    "rx_bpsk": {"accept_inverted": 1},
    "rx_ook": {"accept_inverted": 1},
}

# Params the inspector SHOWS in dBm while the stored value (node.params /
# edge.channel_params, layout JSON, and what the GNU Radio block receives)
# stays the exact same raw number as before -- conversion happens only
# inside the widget (see _make_dbm_widget() and core/units.py for the
# |x|**2 = watts convention). So old layouts, the wake/decode rings and
# the flowgraph are all untouched by this; only what a person reads and
# types changes. Per-param: (min dBm, max dBm, explanation for tooltip).
# The min doubles as an "Off" sentinel (raw value 0): no noise / always
# awake / no carrier.
DBM_OFF_SENTINEL = -250.0
DBM_PARAM_SPECS = {
    "tx_power_send": (
        DBM_OFF_SENTINEL, 70.0,
        "Transmit power of the sender's carrier, in dBm.\n"
        "Real UHF RFID readers: ~30 dBm (1 W) conducted, up to ~36 dBm EIRP.\n"
        "Stored/sent to the block as an AMPLITUDE: sqrt(P_watts) "
        "(|x|^2 = watts convention, core/units.py)."),
    "noise_volt_c1": (
        DBM_OFF_SENTINEL, 60.0,
        "Noise power this channel adds, in dBm, measured across the WHOLE "
        "sample-rate bandwidth (noise is added per sample).\n"
        f"Reference at {SAMP_RATE / 1e6:g} MHz: thermal floor kTB = "
        f"{units.thermal_noise_dbm(SAMP_RATE):.1f} dBm; with a 7 dB receiver "
        f"noise figure = {units.thermal_noise_dbm(SAMP_RATE, 7.0):.1f} dBm.\n"
        "Each +3 dB doubles the noise power; +6 dB doubles the noise voltage.\n"
        "Stored/sent to the block as a noise VOLTAGE (amplitude): sqrt(P_watts)."),
    "p_th": (
        DBM_OFF_SENTINEL, 60.0,
        "Minimum carrier power the tag needs at its antenna to wake up "
        "(its sensitivity), in dBm.\n"
        "Real tags: about -14 to -23 dBm for passive RFID chips, around "
        "-42 dBm for semi-passive wake-up receivers (Wang et al., JSSC 2020).\n"
        "Stored/sent to the block as POWER in watts (harvesting_gate compares "
        "it with mean(|x|^2))."),
}
DBM_DECIMALS = 2

# Per-param override for how many decimal places a float QDoubleSpinBox
# shows (make_param_widget()'s default is 4, which reads as needless
# clutter -- "1.0000" -- for a param nobody actually sets to 4-decimal
# precision by hand). "distance" is the one that got singled out by
# feedback so far; add more names here if another float param needs its
# own tighter display, rather than changing the global default and
# risking a different param that genuinely wants 4.
PARAM_DECIMALS = {"distance": 2,
                  # FM0 slicer threshold is absolute and now tiny (1e-6, realistic
                  # signal levels): 4 decimals would show 0.0000 and save 0.
                  "threshold": 8}

# Enum-like int params with GRC-documented word labels per value (from
# the source block's .block.yml "label:" field). Rendered as a
# QComboBox, writes back the plain int index.
#
# fading_type_c1: backscatter_channel_1's "Fading Mode (0=Clear,
# 1=Rician, 2=Rayleigh)" -- 0 bypasses fading entirely (plain Friis
# attenuation), 1 is LOS-present (Rician), 2 is no-LOS (Rayleigh).
ENUM_PARAMS = {
    "fading_type_c1": ["Clear (no fading)", "Rician (LOS present)", "Rayleigh (no LOS)"],
    # tag_analog_fm's gamma preset selector (from its .block.yml): which
    # pair of reflection coefficients the switch swings between.
    "analog_mode": ["Amplitude preset", "Phase preset", "Custom gammas"],
}

# Per-node modulation switcher (NodeInspector, any tag_*/rx_*). The analog
# entries work both ways: a bit tag switched to Analog AM/FM drops its
# payload (it has none -- the signal generator feeds the sensor input),
# and an analog tag switched back to bits gets a fresh default payload
# (see _convert_node_modulation()'s analog cleanup).
#
# Scoped to ONE node only, never cascading to a connected rx/tag:
# carries over params shared by name, reseeds new ones, and re-points
# edges by matching old/new ports POSITIONALLY per direction (handles
# tag_fm0/tag_miller's "Reflection_Out" vs tag_ook/tag_bpsk's "out" --
# same slot, different name). See _convert_node_modulation().
MODULATION_CHOICES = ["OOK", "BPSK", "FM0", "Miller", "FSK",
                      "Analog AM", "Analog FM"]

# type_name -> modulation key, the reverse of registry.MODULATION_MAP,
# so the inspector can preselect the right combo entry for whichever
# tag_*/rx_* node is currently selected.
TYPE_TO_MODULATION = {}
for _mod, _types in registry.MODULATION_MAP.items():
    if _mod in MODULATION_CHOICES:
        TYPE_TO_MODULATION[_types["tag_type"]] = _mod
        TYPE_TO_MODULATION[_types["rx_type"]] = _mod
del _mod, _types

# Where the auto-loaded-on-startup / "Save as Default" layout lives --
# next to this file, not inside the project's Test/ or core/ directories,
# since it's UI-session state, not a validated test or backend code.
DEFAULT_LAYOUT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "canvas_default_layout.json")


def _check_known_requirements(nodes, edges):
    """Checks requirements plan_topology() doesn't (it only resolves
    port names) but that gnuradio's real flowgraph validation rejects at
    Start with an opaque error ("insufficient connected input/output
    ports", "missing connection to input port 0"). Each rule below was
    reproduced against the real blocks before being added:

    - every rx_* needs its Tx_Leakage_In fed -- every rx_* hier-block
      wires its self-interference multiply_const_cc to Tx_Leakage_In
      unconditionally in __init__ (not gated by si_enable).
      scene_to_topology() auto-wires that port from any sender on the
      canvas, so this rule really means "is there a sender".
    - every tag_* needs its Carrier_In fed (no sender linked to it ->
      its internal PIE decoder has an unconnected input).
    - every tag_* needs its output (out / Reflection_Out) to feed
      something (no receiver linked to it -> its Complex Gamma Modulator
      has an unconnected output). This was the "several tags on a
      sender, no receiver" crash.
    - every rx_* needs its Antenna_In fed (no tag linked to it -> its
      selector has an unconnected input). A lone reader hits this.
    - an explicit "channel" box (old saved layouts only) needs both its
      Signal_In fed and its out feeding something.

    Not a stand-in for general port-dtype validation (still not
    implemented); on_start() also catches anything gnuradio still
    rejects, so an unknown case shows a message instead of crashing.
    """
    node_types = {n["id"]: n["type"] for n in nodes}
    params_by_id = {n["id"]: n.get("params", {}) for n in nodes}
    edge_targets = {(to_id, to_port) for (_from_id, _from_port, to_id, to_port) in edges}
    edge_sources = {(from_id, from_port) for (from_id, from_port, _to_id, _to_port) in edges}

    def _out_ports(type_name):
        return [p.name for p in registry.NODE_TYPES[type_name].ports if p.direction == "out"]

    problems = []
    for node_id, type_name in node_types.items():
        if type_name.startswith("rx_") and (node_id, "Tx_Leakage_In") not in edge_targets:
            problems.append(
                f"'{node_id}' ({type_name})'s Tx_Leakage_In has nothing feeding it. "
                "This auto-wires from any 'sender' node's Tx_Leakage_Out now (no "
                "manual wire needed) -- so this means there's no sender node on the "
                "canvas at all, not that a connection is missing. Add one."
            )
        if type_name.startswith("rx_") and (node_id, "Antenna_In") not in edge_targets:
            reader_id = node_id[:-len("_rx")] if node_id.endswith("_rx") else None
            if reader_id is not None and node_types.get(reader_id) == "sender":
                # a reader's hidden rx half (add_reader() names it
                # "<reader_id>_rx") -- name the box the user can see
                problems.append(
                    f"Reader '{reader_id}' has no tag linked to it, so its receiver "
                    "has nothing to listen to. Draw a link from the reader to a tag, "
                    "or delete it."
                )
            else:
                problems.append(
                    f"'{node_id}' ({type_name}) has nothing to listen to: no tag is "
                    "linked to it. Draw a link from a tag to this receiver, or delete it."
                )
        if type_name.startswith("tag_"):
            if (node_id, "Carrier_In") not in edge_targets:
                problems.append(
                    f"'{node_id}' ({type_name}) has no sender: nothing gives it a "
                    "carrier to reflect. Draw a link from a sender (or reader) to "
                    "this tag, or delete it."
                )
            if not any((node_id, port) in edge_sources for port in _out_ports(type_name)):
                problems.append(
                    f"'{node_id}' ({type_name}) has no receiver: its reflected signal "
                    "isn't linked to anything, and GNU Radio won't start with a loose "
                    "output. Draw a link from this tag to a receiver (rx_ node or "
                    "reader), or delete the tag."
                )
        if type_name == "channel":
            if (node_id, "Signal_In") not in edge_targets:
                problems.append(
                    f"'{node_id}' (channel box) has nothing feeding its Signal_In. "
                    "Link something into it, or delete it."
                )
            if not any((node_id, port) in edge_sources for port in _out_ports(type_name)):
                problems.append(
                    f"'{node_id}' (channel box)'s output isn't linked to anything. "
                    "Link it onward, or delete it."
                )

    # FSK orthogonality (translation guide §3): the detector integrates
    # exactly one bit, so each subcarrier tone must complete a whole
    # number of cycles per bit. A mismatched rate doesn't crash anything
    # -- it just silently degrades the link (tones leak into each other's
    # detectors), which is exactly the failure mode a researcher can't
    # see without reading the source. So this BLOCKS Start with an
    # explanation instead of relying on a status-bar note that later
    # messages overwrite.
    for node_id, type_name in node_types.items():
        if type_name != "tag_fsk":
            continue
        p = params_by_id.get(node_id, {})
        br, f0, f1 = p.get("bit_rate"), p.get("sc_f0"), p.get("sc_f1")
        if not br or not f0 or not f1:
            continue
        for tone in (float(f0), float(f1)):
            ratio = tone / float(br)
            if abs(ratio - round(ratio)) > 1e-6:
                problems.append(
                    f"tag '{node_id}': the {tone / 1e3:g} kHz tone is not a whole "
                    f"multiple of the {float(br):g} bit/s rate — the FSK tones "
                    "leak into each other's detectors and the link degrades "
                    "silently. Use a bit rate that divides both tones "
                    "(e.g. 2500 bit/s for the 50k/100k tones; 10k, 5k, 2.5k, "
                    "2k, 1.25k all work)."
                )
                break
    return problems


# Optional per-type icon images. A transparent-background .png named
# after a type (sender.png, tag_ook.png, ..., rx_miller.png) in this
# folder is picked up automatically; a type with no file keeps the
# plain colored rectangle (_node_color()). Shape must already be baked
# into the png's own transparency -- drawn as-is, never masked/cropped.
#
# Exception: a reader's visible half is an ordinary 'sender' NodeItem
# but looks up "reader.png" instead of "sender.png", via NodeItem's
# icon_type_name param (defaults to type_name; overridden by
# add_reader() and _load_layout_dict()), so it reads as visually
# distinct from a plain standalone sender.
ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")

_icon_pixmap_cache = {}  # type_name -> QPixmap or None (None = looked up, missing/invalid)


def _load_icon_pixmap(type_name):
    """QPixmap for this type's icon, or None if ICON_DIR/<type_name>.png
    doesn't exist or fails to load -- cached after the first lookup per
    type_name so dropping 50 tag_ook nodes doesn't re-hit disk 50 times."""
    if type_name in _icon_pixmap_cache:
        return _icon_pixmap_cache[type_name]
    path = os.path.join(ICON_DIR, f"{type_name}.png")
    pixmap = QtGui.QPixmap(path) if os.path.isfile(path) else None
    if pixmap is not None and pixmap.isNull():
        pixmap = None
    _icon_pixmap_cache[type_name] = pixmap
    return pixmap


def _node_color(type_name):
    """Rough category coloring so same-kind nodes are easy to tell apart
    at a glance -- NOT icons/images, just a flat fill color per category."""
    if type_name.startswith("tag_"):
        return QtGui.QColor("#cfe8ff")
    if type_name.startswith("rx_"):
        return QtGui.QColor("#d7f5d0")
    if type_name == "channel":
        return QtGui.QColor("#e8e8e8")
    if type_name == "sender":
        return QtGui.QColor("#ffe3c2")
    if type_name == "pie_decoder":
        return QtGui.QColor("#e6d6ff")
    if type_name == "packet_hex_decoder":
        return QtGui.QColor("#fff6b3")
    return QtGui.QColor("#f0f0f0")


def _node_type_tooltip(type_name):
    nt = registry.NODE_TYPES[type_name]
    ports = ", ".join(f"{p.name}({p.direction}/{p.dtype})" for p in nt.ports)
    return f"{type_name}\nPorts: {ports}"


def _tag_identity_color(order_seq):
    """Deterministic per-tag color for the wake-up-range ring and its
    matching icon-margin highlight, so a ring can be traced back to its
    tag by color. Golden-angle hue step off NodeItem.order_seq (stable
    across a modulation-switch rebuild, unlike node_id) -- same tag
    always gets the same color, any two tags land far apart in hue.
    order_seq=None falls back to seq 0 rather than crashing."""
    seq = order_seq if order_seq is not None else 0
    hue = int((seq * 137.5) % 360.0)
    return QtGui.QColor.fromHsv(hue, 210, 230)


def _wake_up_radius_m(tx_power_send, p_th, freq, g_reader_dbi, g_tag_dbi, path_loss_exp=2.0):
    """Forward-leg-only wake-up radius (meters): the distance at which a
    tag stops receiving enough power to turn on at all, given this
    sender's tx_power_send and this edge's channel settings. Says
    nothing about whether a tag inside this radius will decode
    correctly (that's the return leg's job) -- a deliberate scope
    limit, not an oversight.

    Derived by inverting backscatter_channel_1's Friis gain and
    harvesting_gate's wake check (tag powered while
    (tx_power_send * friis_gain(d))**2 >= p_th) and solving for d --
    hence sqrt(p_th) in the denominator. noise/fading are not folded in:
    this is a best-case radius for the given settings, not a guarantee.
    p_th<=0 returns float('inf') rather than dividing by zero; the
    caller treats a non-finite/non-positive radius as "don't draw"."""
    if p_th <= 0:
        return float("inf")
    c_light = 3e8
    gain_const = (10 ** ((g_reader_dbi + g_tag_dbi) / 20.0)) * (c_light / freq) / (4.0 * 3.14159265)
    # r0 = the free-space answer. Path-loss exponent revision: inside 1 m
    # the block is free space, so r0 stands; beyond 1 m the amplitude
    # falls as d**(-n/2), so solving tx*K*d**(-n/2) = sqrt(p_th) gives
    # r0**(2/n). Both agree at r0 = 1, and n = 2 gives r0 everywhere.
    r0 = max(0.0, (float(tx_power_send) * gain_const) / (p_th ** 0.5))
    if r0 < 1.0:
        return r0
    return r0 ** (2.0 / float(path_loss_exp))


def _harvested_power(tx_power_send, distance_m, freq, g_reader_dbi, g_tag_dbi, path_loss_exp=2.0):
    """Power arriving at a tag `distance_m` meters from its sender --
    the forward evaluation of the same Friis estimate _wake_up_radius_m()
    inverts (same best-case, noise/fading-excluded caveat applies).
    Mirrors backscatter_channel_1's friis_gain exactly, including its
    max(distance, 0.05) floor. Used by NodeInspector.
    _update_energy_info_label(). Kept separate from _wake_up_radius_m()
    since that one solves for distance, this one evaluates at a known
    distance."""
    # same 0.05 m floor and same free-space-below-1-m / d**(-n/2)-beyond
    # shape as backscatter_channel_1.py (see _distance_amplitude_factor)
    c_light = 3e8
    gain_const = (10 ** ((g_reader_dbi + g_tag_dbi) / 20.0)) * (c_light / freq) / (4.0 * 3.14159265)
    amplitude = float(tx_power_send) * gain_const * _distance_amplitude_factor(distance_m, path_loss_exp)
    return amplitude ** 2


def _distance_amplitude_factor(distance_m, path_loss_exp=2.0):
    """Distance part of one hop's AMPLITUDE gain, mirroring
    backscatter_channel_1's friis_gain exactly (path-loss exponent
    revision, calibration-plan item 4): free space (1/d, with the block's
    own 0.05 m floor) below 1 m, then d**(-n/2) from 1 m on -- n/2
    because the block scales amplitude and n is defined on power. The
    two pieces meet at d = 1 m (both 1.0), so n = 2 reproduces the old
    plain-Friis 1/d everywhere."""
    d = float(distance_m)
    if d < 1.0:
        return 1.0 / max(d, 0.05)
    return d ** (-float(path_loss_exp) / 2.0)


def _friis_amplitude_gain(distance_m, freq, g_reader_dbi, g_tag_dbi, path_loss_exp=2.0):
    """One-way Friis amplitude gain of a single hop at a known distance
    -- the same gain_const/distance split _wake_up_radius_m() and
    _harvested_power() both already use (confirmed against
    backscatter_channel_1.py's own `friis_gain` variable, including its
    max(distance, 0.05) floor), pulled out as its own function so the
    return-leg decode-range math below can apply ONE hop's formula twice
    (once per leg, each with its own freq/antenna-gain settings) without
    a third near-duplicate inline copy. Deliberately NOT used to
    refactor _wake_up_radius_m()/_harvested_power() themselves -- those
    are already independently verified (ui/test_wake_up_range_formula.py)
    and not worth the regression risk of touching for this."""
    c_light = 3e8
    gain_const = (10 ** ((g_reader_dbi + g_tag_dbi) / 20.0)) * (c_light / freq) / (4.0 * 3.14159265)
    return gain_const * _distance_amplitude_factor(distance_m, path_loss_exp)


def _reflection_swing_mag(gamma0_mag, gamma0_phase_deg, gamma1_mag, gamma1_phase_deg):
    """|Gamma_1 - Gamma_0| -- the magnitude of a tag's own reflection-
    coefficient swing between its two modulation states, mirroring
    complex_gamma_modulator_epy_block_0.py's own `delta_Gamma` exactly.
    This swing is what actually carries the bit on the return leg: A_s
    (the tag's static structural-scattering term) is identical in both
    states, so it cancels out of the DIFFERENCE and correctly has no
    effect here -- it's DC offset/self-interference, not information,
    same reasoning the module docstring below gives for leaving SI
    cancellation out of the decode-range scope entirely."""
    gamma0 = gamma0_mag * cmath.exp(1j * math.radians(gamma0_phase_deg))
    gamma1 = gamma1_mag * cmath.exp(1j * math.radians(gamma1_phase_deg))
    return abs(gamma1 - gamma0)


def _decode_snr_db(distance_m, tx_power_send,
                    fwd_freq, fwd_g_reader_dbi, fwd_g_tag_dbi,
                    gamma0_mag, gamma0_phase_deg, gamma1_mag, gamma1_phase_deg,
                    ret_freq, ret_g_reader_dbi, ret_g_tag_dbi, ret_noise_volt_c1,
                    fwd_distance_m=None, fwd_path_loss_exp=2.0, ret_path_loss_exp=2.0,
                    swing_scale=1.0):
    """SNR (dB) of the information-bearing backscattered signal arriving
    back at the receiver, `distance_m` meters out on the return leg --
    the return-leg, SNR-flavored counterpart to _harvested_power()'s
    forward-leg power evaluation. fwd_distance_m defaults to the same
    distance_m: every combined "reader" node this project places IS
    monostatic (EdgeItem._wire_reader_shadow_return() mirrors one
    distance onto both legs), and it's the natural assumption for a
    standalone sender/rx pair too -- pass it explicitly only for a
    genuinely bistatic setup where the two legs differ.

    swing_scale: fraction of the raw |Gamma1 - Gamma0| swing that
    actually reaches the receiver as AC signal. 1.0 for the classic
    same-frequency tags (the whole swing is information). 2/pi (~-3.9 dB)
    for a 50%-duty square-wave subcarrier tag (tag_fsk/tag_analog_fm):
    the fundamental of a 0..1 square wave has amplitude 2/pi of the full
    swing, so the tone carrying the bits/sensor value is that much
    smaller than the classic swing -- the Voigt papers' -9.9 dB
    sideband-power figure is this same factor in power terms for ONE
    sideband plus the mirror image (what the FSK detector adds).

    Deliberately the same channel-noise-only scope _wake_up_radius_m()
    already uses for the forward leg (see wake-up-range-visualization.md's
    scoping note): the two Friis hops (sender->tag, tag->receiver) and
    the tag's own reflection swing (_reflection_swing_mag()) against
    backscatter_channel_1's own noise_voltage on the RETURN channel --
    NOT self-interference cancellation (si_isolation_db) or DC-blocker/
    slicer behaviour, which would need a validated empirical calibration
    this project isn't comfortable shipping without one (same reason
    those were excluded from the wake-up ring)."""
    if fwd_distance_m is None:
        fwd_distance_m = distance_m
    delta_gamma_mag = _reflection_swing_mag(
        gamma0_mag, gamma0_phase_deg, gamma1_mag, gamma1_phase_deg) * swing_scale
    signal = (float(tx_power_send)
              * _friis_amplitude_gain(fwd_distance_m, fwd_freq, fwd_g_reader_dbi, fwd_g_tag_dbi,
                                      fwd_path_loss_exp)
              * delta_gamma_mag
              * _friis_amplitude_gain(distance_m, ret_freq, ret_g_reader_dbi, ret_g_tag_dbi,
                                      ret_path_loss_exp))
    if ret_noise_volt_c1 <= 0:
        return float("inf")
    if signal <= 0:
        return float("-inf")
    return 20.0 * math.log10(signal / float(ret_noise_volt_c1))


def _decode_range_m(tx_power_send,
                     fwd_freq, fwd_g_reader_dbi, fwd_g_tag_dbi,
                     gamma0_mag, gamma0_phase_deg, gamma1_mag, gamma1_phase_deg,
                     ret_freq, ret_g_reader_dbi, ret_g_tag_dbi, ret_noise_volt_c1,
                     snr_threshold_db=6.0, fwd_path_loss_exp=2.0, ret_path_loss_exp=2.0,
                     swing_scale=1.0):
    """Closed-form maximum SYMMETRIC round-trip distance (same d on both
    the forward and return leg -- see _decode_snr_db()'s docstring for
    why that's the right default) at which the backscattered signal's
    SNR against the return channel's own noise still clears
    snr_threshold_db. The range-via-SNR-threshold counterpart to
    _wake_up_radius_m() -- same inversion technique, same excluded-
    effects scope (see _decode_snr_db()'s docstring), just two Friis
    hops instead of one. swing_scale is _decode_snr_db()'s own (2/pi
    for square-wave-subcarrier tags), applied to the swing before the
    budget is built.

    Each one-way hop is K/d (K = _friis_amplitude_gain(1.0, ...), the
    same K/d split _wake_up_radius_m() already uses for its one hop), so
    the round-trip signal amplitude at distance d is (tx_power_send *
    delta_gamma_mag * K_fwd * K_ret) / d**2 -- a clean 1/d**2, not 1/d,
    since it's two hops. Solving (amplitude/noise)**2 >=
    10**(snr_threshold_db/10) for d is then a direct quartic inversion
    (d = (C**2 / (noise**2 * threshold_linear)) ** 0.25), not a numeric
    sweep -- verified against an independent SNR-at-distance evaluation
    in ui/test_decode_range_formula.py (SNR is exactly snr_threshold_db
    at the returned d, strictly above just inside it, strictly below
    just outside it).

    tx_power_send<=0 or a zero reflection swing (gamma0_mag/phase ==
    gamma1_mag/phase -- a mis-set tag with no actual modulation) means
    there is NO signal at any distance, so this returns 0.0 (not inf --
    the opposite failure mode from _wake_up_radius_m()'s p_th<=0, where
    the limiting resource is absent rather than the signal itself).
    ret_noise_volt_c1<=0 means noise never limits the range, so this
    returns float('inf'), mirroring _wake_up_radius_m()'s own p_th<=0
    case. Callers treat a non-finite/non-positive/zero range the same
    way _wake_up_radius_m()'s callers already do."""
    delta_gamma_mag = _reflection_swing_mag(
        gamma0_mag, gamma0_phase_deg, gamma1_mag, gamma1_phase_deg) * swing_scale
    if tx_power_send <= 0 or delta_gamma_mag <= 0:
        return 0.0
    if ret_noise_volt_c1 <= 0:
        return float("inf")
    k_fwd = _friis_amplitude_gain(1.0, fwd_freq, fwd_g_reader_dbi, fwd_g_tag_dbi)
    k_ret = _friis_amplitude_gain(1.0, ret_freq, ret_g_reader_dbi, ret_g_tag_dbi)
    c_budget = float(tx_power_send) * delta_gamma_mag * k_fwd * k_ret
    threshold_linear = 10 ** (snr_threshold_db / 10.0)
    # Path-loss exponent revision: the round-trip distance factor is
    # 1/d**2 below 1 m (both hops free space) and d**(-(n_f+n_r)/2)
    # beyond (see _distance_amplitude_factor). Setting signal/noise =
    # sqrt(threshold) needs factor = 1/T, so d = sqrt(T) inside 1 m and
    # T**(2/(n_f+n_r)) beyond. With both exponents 2 this is exactly the
    # original quartic inversion, d = (c^2/(noise^2*thr))**0.25 = sqrt(T).
    t_ratio = c_budget / (float(ret_noise_volt_c1) * threshold_linear ** 0.5)
    d_free = t_ratio ** 0.5
    if d_free < 1.0:
        return d_free
    return t_ratio ** (2.0 / (float(fwd_path_loss_exp) + float(ret_path_loss_exp)))


def _switch_energy_per_bit_joules(mode, vdd, c_gate_f=None, r_bias_ohm=None,
                                   duty_cycle=None, bit_rate=None):
    """Energy (Joules) consumed per transmitted bit by a tag's
    reflection switch, under one of two real switch-device models.
    Pure function (no NodeItem/Qt dependency) so it can be regression-
    tested the same way _harvested_power() is -- see ui/test_energy_
    estimate.py. Returns None if a param the chosen mode needs is
    missing/invalid; callers show "--" in that case.

    "fet" -- CMOS/FET gate, dynamic switching power P = C_gate * Vdd^2
    * f_toggle (the standard textbook C*V^2 result, e.g. Rabaey's
    *Digital Integrated Circuits*). Energy per toggle is power divided
    by toggle rate, which cancels the rate term: E_bit = C_gate *
    Vdd^2 -- flat, bit-value-symmetric, bit-rate-independent. This is
    the same SHAPE the original free-typed energy_per_bit field always
    assumed, so FET mode is a drop-in, now-justified replacement for
    it.

    "bjt" -- bipolar switch held on through a resistive base bias (the
    real Kimionis-thesis tag hardware: Fig 3.5's 2kOhm resistor at
    3V). It draws P = Vdd^2 / R_bias only while the base is actively
    being driven on, NOT a fixed per-toggle charge -- so unlike FET
    mode it is duty-cycle-dependent (how much of each bit period is
    spent biased on; duty_cycle is a documented approximation here,
    not derived from the tag's real transmitted bit values) and
    bit-RATE-dependent (it's a power x time quantity, not a per-
    transition charge): E_bit = duty_cycle * (Vdd^2 / R_bias) *
    (1 / bit_rate). This is the real structural difference from FET
    mode -- BJT mode cannot reuse a flat per-bit constant unchanged.
    """
    if vdd is None or vdd <= 0:
        return None
    if mode == "fet":
        if c_gate_f is None or c_gate_f < 0:
            return None
        return float(c_gate_f) * float(vdd) ** 2
    elif mode == "bjt":
        if not r_bias_ohm or r_bias_ohm <= 0 or duty_cycle is None or not bit_rate:
            return None
        return float(duty_cycle) * (float(vdd) ** 2 / float(r_bias_ohm)) * (1.0 / float(bit_rate))
    return None


def _format_energy_joules(joules):
    """Auto-scaled SI string for a Joule quantity (fJ..J). Used only
    for the "Consumed (switching)" figure, now that it's a real,
    physically-grounded number -- "Consumed (staying active)" stays in
    energy_static_rate's original uncalibrated "units" scale, since
    that field itself hasn't been upgraded."""
    if joules is None:
        return "--"
    j = float(joules)
    if j == 0:
        return "0 J"
    sign = "-" if j < 0 else ""
    j = abs(j)
    for scale, unit in ((1.0, "J"), (1e-3, "mJ"), (1e-6, "µJ"),
                         (1e-9, "nJ"), (1e-12, "pJ")):
        if j >= scale:
            return f"{sign}{j / scale:.3g} {unit}"
    return f"{sign}{j / 1e-15:.3g} fJ"


class _ValueTraceWidget(QtWidgets.QWidget):
    """Live strip-chart of one analog receiver's decoded sensor value
    (0..1; gaps where the value is -1 = nothing heard). The analog
    counterpart of the Fragments table's live feed -- the analog
    receivers output a continuous value, not packets, so poll_packets()
    pushes decimated samples here instead of filling rows."""
    TRACE_LEN = 1500   # points kept; poll decimation decides the time span

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(100)
        self._values = []

    def set_values(self, values):
        self._values = list(values)[-self.TRACE_LEN:]
        self.update()

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        try:
            painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
            painter.fillRect(self.rect(), QtGui.QColor("#1e1e1e"))
            w, h = self.width(), self.height()
            if w < 10 or h < 10:
                return
            pad = 4
            label_w = 26   # left margin for the 0 / 0.5 / 1 value labels
            plot_w = w - label_w

            def y_of(v):
                return h - pad - max(0.0, min(1.0, v)) * (h - 2 * pad)
            # 0 / 0.5 / 1 grid lines (value scale is fixed 0..1 -- the
            # sensor reading is normalized, so no autoscale needed), each
            # with its value label so the trace has an actual scale.
            for frac, text in ((1.0, "1"), (0.5, "0.5"), (0.0, "0")):
                y = pad + (1.0 - frac) * (h - 2 * pad)
                painter.setPen(QtGui.QPen(QtGui.QColor("#3a3a3a"), 1))
                painter.drawLine(label_w, int(y), w, int(y))
                painter.setPen(QtGui.QColor("#888888"))
                painter.drawText(0, int(y) - 6, label_w - 4, 12,
                                 QtCore.Qt.AlignmentFlag.AlignRight, text)
            values = self._values
            if len(values) < 2:
                painter.setPen(QtGui.QColor("#888888"))
                painter.drawText(self.rect(), QtCore.Qt.AlignmentFlag.AlignCenter,
                                 "waiting for readings…")
                return
            pen = QtGui.QPen(QtGui.QColor("#4fc3f7"), 1.5)
            painter.setPen(pen)
            step = plot_w / (len(values) - 1)
            prev_x = prev_y = None
            for i, v in enumerate(values):
                x = label_w + i * step
                if v < 0:            # "nothing heard" -- break the line
                    prev_x = prev_y = None
                    continue
                y = y_of(v)
                if prev_x is not None:
                    painter.drawLine(int(prev_x), int(prev_y), int(x), int(y))
                prev_x, prev_y = x, y
        finally:
            painter.end()


# --- per-node config export/import (YAML/JSON) --------------------------
# A node config file is a small self-describing mapping:
#   format: backscatter-node-config
#   version: 1
#   node_type: tag_fsk          (a registry.NODE_TYPES key, or "channel")
#   params: {param_name: value, ...}
# Most files will be app exports (possibly hand-edited), so parsing is
# strict about STRUCTURE but forgiving about extras: unknown keys are
# warnings, only a known key with an unusable value rejects the file.
try:
    import yaml as _yaml
except ImportError:
    _yaml = None

CONFIG_FORMAT_KEY = "backscatter-node-config"
# Sample rate is global now (the toolbar box, stamped onto every block at
# Start) -- never exported into or imported from a per-node file.
CONFIG_EXCLUDED_PARAMS = ("samp_rate", "samp_rate_c1", "samp_rate_send")
# UI-side keys a channel config may carry beyond the registry channel
# params (polarization loss lives on the edge, not in the registry).
CONFIG_CHANNEL_EXTRA_PARAMS = ("pol_loss_db",)


def _write_node_config(path, type_name, params):
    data = {
        "format": CONFIG_FORMAT_KEY,
        "version": 1,
        "node_type": type_name,
        "params": {k: v for k, v in params.items()
                   if k not in CONFIG_EXCLUDED_PARAMS},
    }
    if path.endswith((".yaml", ".yml")):
        if _yaml is None:
            raise ValueError("PyYAML is not installed -- save as .json instead.")
        text = _yaml.safe_dump(data, sort_keys=False, default_flow_style=False)
    else:
        text = json.dumps(data, indent=2)
    with open(path, "w") as f:
        f.write(text)


def _read_node_config(path):
    """(type_name, raw_params). Raises ValueError with a readable message
    on anything structurally wrong -- callers show it verbatim."""
    is_yaml = path.endswith((".yaml", ".yml"))
    try:
        with open(path) as f:
            text = f.read()
    except OSError as e:
        raise ValueError(f"Couldn't read file: {e}")
    try:
        if is_yaml:
            if _yaml is None:
                raise ValueError("PyYAML is not installed -- use a .json file instead.")
            data = _yaml.safe_load(text)
        else:
            data = json.loads(text)
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(
            f"File doesn't parse as {'YAML' if is_yaml else 'JSON'}: {e}")
    if not isinstance(data, dict):
        raise ValueError(
            f"Top level must be a mapping, got {type(data).__name__} -- "
            "is this a config exported from this app?")
    type_name = data.get("node_type")
    params = data.get("params")
    if not isinstance(type_name, str) or not type_name:
        raise ValueError("Missing 'node_type' (a string like 'tag_fsk').")
    if type_name not in registry.NODE_TYPES:
        raise ValueError(
            f"Unknown node_type {type_name!r} -- not a block type this "
            "simulator knows.")
    if not isinstance(params, dict):
        raise ValueError("Missing 'params' (a mapping of name: value).")
    return type_name, params


def _validate_config_params(type_name, raw_params):
    """Coerce each file value to the registry-declared type (from the
    default's Python type). Returns (clean, warnings, errors):
    - unknown keys and global (sample-rate) keys -> warnings, skipped;
    - a KNOWN key with an unusable value -> error; the caller rejects the
      whole import in that case (a half-applied config is worse than none)."""
    nt = registry.NODE_TYPES[type_name]
    declared = {p.name: p.default for p in nt.params}
    if type_name == "channel":
        for extra in CONFIG_CHANNEL_EXTRA_PARAMS:
            declared.setdefault(extra, 0.0)
    clean, warnings, errors = {}, [], []
    for key, value in raw_params.items():
        if key in CONFIG_EXCLUDED_PARAMS:
            warnings.append(f"'{key}': sample rate is a global toolbar "
                            "setting now -- ignored")
            continue
        if key not in declared:
            warnings.append(f"'{key}': not a parameter of {type_name} -- ignored")
            continue
        default = declared[key]
        try:
            if isinstance(default, int) and not isinstance(default, bool):
                iv = int(value)
                if key in BOOLEAN_INT_PARAMS and iv not in (0, 1):
                    raise ValueError("must be 0 or 1")
                if key in ENUM_PARAMS and not (0 <= iv < len(ENUM_PARAMS[key])):
                    raise ValueError(f"must be 0..{len(ENUM_PARAMS[key]) - 1}")
                clean[key] = iv
            elif isinstance(default, float):
                fv = float(value)
                if not math.isfinite(fv):
                    raise ValueError("must be a finite number")
                clean[key] = fv
            elif isinstance(default, tuple):     # sender command_bits
                clean[key] = tuple(int(b) for b in value)
            else:                                 # str (pie_bits, preamble)
                if not isinstance(value, str):
                    raise ValueError("must be a string")
                clean[key] = value
        except (TypeError, ValueError) as e:
            errors.append(f"'{key}': {e} (got {value!r})")
    return clean, warnings, errors


class PortHandle(QtWidgets.QGraphicsEllipseItem):
    """One connectable port on a node -- a small circle, blue for an
    input, orange for an output, labeled with the port's real registry
    name. `port` is the registry.Port this handle represents; `node_item`
    is the NodeItem it belongs to (back-reference used when finishing a
    drag-to-connect, and by EdgeItem to find this handle's scene
    position)."""

    RADIUS = 6
    # shape() (used for hit-testing) is a larger invisible circle than
    # the small dot paint() actually draws -- without this, a release a
    # couple pixels off-center misses the port and hits the node's rect
    # instead.
    HIT_PADDING = 6

    def __init__(self, node_item, port, auto_wired=False, show_label=True):
        super().__init__(-self.RADIUS, -self.RADIUS, 2 * self.RADIUS, 2 * self.RADIUS, node_item)
        self.node_item = node_item
        self.port = port
        # auto_wired: this port is connected by TopologyMiddleware itself
        # (see AUTO_WIRED_PORTS) -- greyed out and excluded from
        # CanvasView's press/release/snap handling entirely, so it can't
        # be dragged from or to, rather than looking like a normal
        # connectable port that's just been left empty.
        self.auto_wired = auto_wired
        if auto_wired:
            color = "#aaaaaa"
            if port.name == "Data_In":
                reason = "from this tag's Payload field (see the inspector)"
            else:
                reason = "to/from every sender/receiver pair automatically"
            tooltip = (f"{port.name} ({port.direction}, {port.dtype}) -- auto-wired "
                       f"{reason}; nothing to connect here")
        else:
            color = "#4a90d9" if port.direction == "out" else "#d9824a"
            tooltip = f"{port.name} ({port.direction}, {port.dtype})"
        self._normal_pen = QtGui.QPen(QtGui.QColor("#222222"), 1)
        self._active_pen = QtGui.QPen(QtGui.QColor("#000000"), 3)
        self.setBrush(QtGui.QBrush(QtGui.QColor(color)))
        self.setPen(self._normal_pen)
        self.setZValue(2)
        self.setToolTip(tooltip)

        # show_label=False (icon-bearing nodes) drops the on-canvas
        # port-name text -- still available via tooltip. position_
        # label() below no-ops with no label, so callers need no branch.
        if show_label:
            label_text = port.name
            label = QtWidgets.QGraphicsSimpleTextItem(label_text, node_item)
            font = label.font()
            font.setPointSize(7)
            label.setFont(font)
            if auto_wired:
                label.setBrush(QtGui.QBrush(QtGui.QColor("#999999")))
            # input labels sit to the right of their dot (dot is on the
            # left edge); output labels sit to the left of theirs (dot is
            # on the right edge) -- positioned once here, moved together
            # with the port handle since both are children of the same
            # NodeItem.
            self._label = label
        else:
            self._label = None

    def shape(self):
        r = self.RADIUS + self.HIT_PADDING
        path = QtGui.QPainterPath()
        path.addEllipse(-r, -r, 2 * r, 2 * r)
        return path

    def set_highlighted(self, active):
        """Visual feedback during a drag -- the drag's source port stays
        highlighted the whole time, and whatever "in" port is currently
        closest to the cursor (CanvasView._port_near's snap target)
        highlights too, so it's clear exactly which ports a connection
        is actually forming between before you release. auto_wired ports
        never participate in a drag, so never highlight."""
        if self.auto_wired:
            return
        self.setPen(self._active_pen if active else self._normal_pen)

    def position_label(self, node_width):
        if self._label is None:
            return
        if self.port.direction == "in":
            self._label.setPos(self.pos().x() + self.RADIUS + 3, self.pos().y() - 7)
        else:
            text_w = self._label.boundingRect().width()
            self._label.setPos(self.pos().x() - self.RADIUS - 3 - text_w, self.pos().y() - 7)

    def set_auto_wired(self, auto_wired):
        """Flips this already-built port between normal and auto_wired
        styling at runtime -- unlike other auto_wired ports (baked in
        once via AUTO_WIRED_PORTS), a tag's Carrier_Out/Reflection_Out
        is normally manual and only becomes "spoken for" when a reader
        wires into it (CanvasWindow._wire_reader_shadow_return()), going
        back to normal when that edge is deleted."""
        self.auto_wired = auto_wired
        if auto_wired:
            color = "#aaaaaa"
            tooltip = (f"{self.port.name} ({self.port.direction}, {self.port.dtype}) -- wired "
                       "automatically by the combined reader this tag is connected to; "
                       "nothing to connect here")
        else:
            color = "#4a90d9" if self.port.direction == "out" else "#d9824a"
            tooltip = f"{self.port.name} ({self.port.direction}, {self.port.dtype})"
        self.setBrush(QtGui.QBrush(QtGui.QColor(color)))
        self.setToolTip(tooltip)
        if self._label is not None:
            self._label.setBrush(QtGui.QBrush(QtGui.QColor("#999999" if auto_wired else "#000000")))


class NodeItem(QtWidgets.QGraphicsRectItem):
    """One placed node on the canvas. Holds the live, editable state for
    that node -- params (dict, seeded from registry defaults, edited via
    NodeInspector), payload (list[0/1] for tag_* nodes only, None
    otherwise), and decoder_params (packet_hex_decoder's own param dict,
    for rx_* nodes only, None otherwise -- see its own comment below) --
    which scene_to_topology() reads straight off when building the real
    (nodes, edges) spec for TopologyMiddleware."""

    WIDTH = 170
    HEADER_H = 26
    # Spacing between adjacent port dots on the same side. Bumped up from
    # an earlier 18px specifically because that was close enough to
    # CanvasView.SNAP_PIXELS' forgiving click radius that two adjacent
    # ports (e.g. a sender's Carrier_Out and Tx_Leakage_Out) could
    # plausibly snap-grab the wrong one -- a likely contributor to a
    # mis-wired Tx_Leakage_In that still crashed after "connecting" it.
    # 24px keeps a comfortable gap beyond SNAP_PIXELS=12.
    PORT_SPACING = 24
    MIN_HEIGHT = 50

    # Icon-node layout constants -- independent of WIDTH/HEADER_H (the
    # plain-rectangle layout); display size on screen, independent of
    # the source .png's actual resolution.
    ICON_SIZE = 96
    # Gap between the icon's own left/right edge and the node's -- this
    # IS the node's left/right edge too, so it's also exactly how close
    # a port dot sits to the image (feedback: "make the circle blue hook
    # closer to the png image"). Small on purpose.
    ICON_PORT_MARGIN = 14
    ICON_TOP_MARGIN = 6
    ICON_LABEL_H = 28  # room for the type/id text below the image

    def __init__(self, node_id, type_name, canvas, pos, icon_type_name=None):
        self.node_id = node_id
        self.type_name = type_name
        self.canvas = canvas  # CanvasWindow, used to keep edges in sync on move

        # Which icon file to look up (see ICON_DIR's own comment) --
        # normally just type_name itself (every ordinary node), but
        # add_reader()/_load_layout_dict() pass "reader" here for a
        # combined reader's visible sender half, so it gets its own
        # distinct icon instead of a plain sender's. Stored (not just
        # used inline below) so it's available if anything else ever
        # needs to know which icon this item is actually showing.
        self.icon_type_name = icon_type_name if icon_type_name is not None else type_name

        # order_seq: monotonically increasing id assigned once by
        # add_node(), carried over across a modulation-switch rebuild
        # even though node_id can change. Used by _find_upstream_tags()
        # so tag ordering depends on placement order alone, not node_id
        # or edge insertion order. None here is a placeholder.
        self.order_seq = None

        # Wake-up-range visualization (CanvasWindow._update_wake_
        # ranges()). show_wake_ranges is sender-only in practice but set
        # on every NodeItem so callers don't need a type_name check.
        # show_decode_range is the RECEIVER-side counterpart -- owned by
        # a standalone rx_* node or a reader's hidden rx half (see
        # NodeInspector._add_decode_range_controls()), not the sender,
        # since whether a backscattered signal is still decodable is a
        # receiver-side question. Also set on every NodeItem (not just
        # rx_* ones) for the same no-type_name-check-needed reason.
        # decode_snr_threshold_db is the user-editable SNR figure the
        # dashed decode-range ring treats as "can still be decoded" --
        # NOT a universal truth (see the spinbox's own tooltip and
        # claude/wake-up-range-visualization.md's revision note): it's a
        # reference line the user sets and checks against their own
        # measured BER, since the right SNR for "acceptable decode"
        # genuinely differs by modulation/detector and isn't something
        # this project can claim one fixed number for. Starts at the
        # module default (DECODE_RANGE_SNR_THRESHOLD_DB) rather than a
        # literal 6.0 here, so there's one place to change the shipped
        # default. _identity_highlight_item: lazily-created colored-
        # margin child, see set_identity_highlight() below.
        self.show_wake_ranges = False
        self.show_decode_range = False
        self.decode_snr_threshold_db = DECODE_RANGE_SNR_THRESHOLD_DB
        # Fade margin (dB) for the range rings this node owns: a sender's
        # wake-up rings, a receiver's decode rings. 0 = no margin (the old
        # rings). Link budgets reserve this so the link still works when a
        # fade hits: ~6 dB indoor LOS, ~15 dB outdoor (Sheikh 2019, 5% outage).
        # Rings only -- the simulation itself is not changed by it.
        self.ring_fade_margin_db = 0.0
        self._identity_highlight_item = None

        # Combined "reader" block (CanvasWindow.add_reader()): None for
        # every ordinary node. For a reader, the visible node is the
        # sender half; reader_partner points at an rx_* NodeItem that's
        # real bookkeeping but never added to the scene (add_node()'s
        # add_to_scene=False) -- it never draws or can be clicked, so
        # there's nothing to keep in sync. reader_partner on the hidden
        # rx points back at the sender. Plain nodes are always None, so
        # reader checks elsewhere are a simple "is not None" test.
        self.reader_partner = None

        nt = registry.NODE_TYPES[type_name]
        # Auto-wired ports (AUTO_WIRED_PORTS) are excluded from
        # in_ports/out_ports entirely -- no dot, no label. Nothing else
        # looks one up by name (CanvasView._port_near() already refuses
        # to drag from/to an auto-wired port).
        auto_wired_names = AUTO_WIRED_PORTS.get(type_name, set())
        self.in_ports = [p for p in nt.ports if p.direction == "in" and p.name not in auto_wired_names]
        self.out_ports = [p for p in nt.ports if p.direction == "out" and p.name not in auto_wired_names]
        port_rows = max(len(self.in_ports), len(self.out_ports), 1)

        # Icon if ICON_DIR/<type_name>.png exists, else the plain colored
        # rectangle. Either way this stays a QGraphicsRectItem -- the
        # icon is just drawn on top, not a different item type. Layout
        # (size, label position) is picked once here, before
        # super().__init__(), since the icon layout is a different shape
        # (narrower, ports hugging the image), not a resized rectangle.
        icon_pixmap = _load_icon_pixmap(self.icon_type_name)

        if icon_pixmap is not None:
            width = self.ICON_SIZE + 2 * self.ICON_PORT_MARGIN
            # Ports are centered on the icon's OWN vertical span (or a
            # taller band if this type somehow has more port rows than
            # fit inside the image) -- not spread across the whole node
            # including the label row below, the way the plain
            # rectangle's are.
            port_band_h = max(port_rows * self.PORT_SPACING, self.ICON_SIZE)
            height = self.ICON_TOP_MARGIN + port_band_h + self.ICON_LABEL_H
            port_first_y = self.ICON_TOP_MARGIN + port_band_h / 2 - (port_rows - 1) * self.PORT_SPACING / 2
        else:
            width = self.WIDTH
            height = max(self.MIN_HEIGHT, self.HEADER_H + port_rows * self.PORT_SPACING + 10)
            port_first_y = self.HEADER_H + self.PORT_SPACING / 2

        self.width = width  # instance, not the class's WIDTH -- an icon node is narrower

        super().__init__(0, 0, width, height)
        self.setPos(pos.x() - width / 2, pos.y() - height / 2)
        self.setFlag(QtWidgets.QGraphicsItem.GraphicsItemFlag.ItemIsMovable, True)
        self.setFlag(QtWidgets.QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)
        self.setFlag(QtWidgets.QGraphicsItem.GraphicsItemFlag.ItemSendsGeometryChanges, True)

        if icon_pixmap is not None:
            self.setBrush(QtGui.QBrush(QtCore.Qt.BrushStyle.NoBrush))
            # NoPen/NoBrush: self is still a rectangle underneath (the
            # icon is drawn on top, not a different item type), so any
            # visible pen would outline a rectangle around a round icon.
            # Qt's own dashed selection box still appears on select
            # regardless of pen/brush -- expected.
            self.setPen(QtGui.QPen(QtCore.Qt.PenStyle.NoPen))
            scaled = icon_pixmap.scaled(
                self.ICON_SIZE, self.ICON_SIZE,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation)
            icon_item = QtWidgets.QGraphicsPixmapItem(scaled, self)
            icon_item.setPos(
                (width - scaled.width()) / 2,
                self.ICON_TOP_MARGIN + (port_band_h - scaled.height()) / 2)
            icon_item.setZValue(-1)  # under the ports/label, above the rect

            # Name/id move BELOW the image instead of overlapping its
            # top-left corner, centered under it -- per feedback, once a
            # real icon made the old top-left overlay placement obvious.
            self.label = QtWidgets.QGraphicsTextItem(self)
            self.label.setPlainText(f"{type_name}\n{node_id}")
            text_option = self.label.document().defaultTextOption()
            text_option.setAlignment(QtCore.Qt.AlignmentFlag.AlignHCenter)
            self.label.document().setDefaultTextOption(text_option)
            self.label.setTextWidth(width)
            self.label.setPos(0, self.ICON_TOP_MARGIN + port_band_h)
        else:
            self.setBrush(QtGui.QBrush(_node_color(type_name)))
            self.setPen(QtGui.QPen(QtGui.QColor("#333333")))
            self.label = QtWidgets.QGraphicsTextItem(f"{type_name}\n{node_id}", self)
            self.label.setPos(4, 2)

        label_font = self.label.font()
        label_font.setPointSize(8)
        self.label.setFont(label_font)

        # params: every registry Param for this type, seeded at its
        # default and then at NODE_SEED_OVERRIDES' known-good value where
        # one exists -- edited in place by NodeInspector, read whole by
        # scene_to_topology() as that node's "params" dict. payload is
        # per-run DATA (not a registry Param), so it's a separate
        # attribute, same distinction build_fixed_topology() draws
        # between a tag node's "params" and its "payload" key.
        self.params = {p.name: p.default for p in nt.params}
        self.params.update(NODE_SEED_OVERRIDES.get(type_name, {}))
        # Analog tags (tag_analog AM / tag_analog_fm) are tags structurally
        # (carrier in, reflection out, harvesting gate, PIE wake) but carry
        # NO bit payload: their second input is the sensor waveform the
        # middleware's signal generator feeds. All the payload-derived
        # attributes stay None, which also hides the payload / packets-per-
        # wake / energy sections of the inspector (they key off
        # `payload is not None` / these attrs being None). The generator's
        # wave/frequency are the analog_sensor_* pair just below.
        is_analog_tag = type_name in ANALOG_TAG_TYPES
        self.payload = (None if is_analog_tag
                        else [1, 0, 1, 1, 0] if type_name.startswith("tag_") else None)

        # Long-message tags (message_framer.py). "raw": self.payload is
        # the one frame sent, repeated forever. "text": frames
        # message_text into fragments at scene_to_topology() build time
        # and loops the whole message; self.payload is irrelevant
        # (effective_fragment_bits() below is used instead). None/empty
        # for non-tag_* nodes, same as self.payload.
        self.payload_mode = None if is_analog_tag else ("raw" if type_name.startswith("tag_") else None)
        self.message_text = (None if is_analog_tag or not type_name.startswith("tag_") else "")
        self.chunk_bytes = (None if is_analog_tag or not type_name.startswith("tag_") else 4)
        # "file" mode: third payload_mode -- frames a file's raw bytes
        # via message_framer.build_fragments_from_bytes() (no UTF-8
        # round-trip). file_name is display-only, never transmitted.
        self.file_bytes = (None if is_analog_tag or not type_name.startswith("tag_") else b"")
        self.file_name = (None if is_analog_tag or not type_name.startswith("tag_") else "")

        # Readable UI-facing replacement for the raw packet_bits param
        # (registry's "Number of Packet Bits") -- "how many times the
        # full on-air cycle (preamble + payload, see full_cycle_bits())
        # repeats inside one wake burst", converted behind the scenes
        # into packet_bits itself instead of making the user hand-edit a
        # ~10000 magic number. None for a non-tag node, same pattern as
        # payload/chunk_bytes/etc. above. packet_bits is derived from it
        # immediately below using the simulator's own default PREAMBLE
        # length as a placeholder (no receiver is wired yet at
        # construction time) -- NodeInspector._update_packets_per_wake_
        # info() recomputes it again against the REAL wired preamble the
        # first time this tag's inspector panel is shown or edited.
        # None on tag_analog_fm: no payload cycle exists; its
        # packet_bits (burst length) is seeded directly by
        # NODE_SEED_OVERRIDES.
        self.packets_per_wake = (None if is_analog_tag
                                 else 3 if type_name.startswith("tag_") else None)
        # Tag Loss (dB) -- see _apply_tag_loss(). 0.0 for any tag (no
        # loss, identical to before this existed), None otherwise.
        self.tag_loss_db = 0.0 if type_name.startswith("tag_") else None
        # Receiver averaging length auto-fill (see _sync_decoder_params()
        # and core.ber_theory.recommended_avg_len()). True/False on
        # receivers that have the averaging stage, None otherwise.
        # UI-side only, never sent to a block.
        self.avg_len_auto = True if type_name in AVERAGING_RX_TYPES else None
        if self.packets_per_wake is not None:
            self.params["packet_bits"] = self.packets_per_wake * self.full_cycle_bits(len(PREAMBLE))

        # Energy-consumption ESTIMATE (NodeInspector._update_energy_
        # info_label()) -- tag-only, UI-only (not registry Params, not
        # read by any GNU Radio block).
        #
        # energy_per_bit is now DERIVED, not free-typed: it's
        # recomputed every refresh from energy_switch_mode plus that
        # mode's own params, via _switch_energy_per_bit_joules(). It's
        # kept as a real attribute (rather than purely a local) only so
        # Save/Load and Copy/Paste have a last-known value to persist,
        # same pattern as before -- the mode + params are the real
        # source of truth now.
        #
        # energy_switch_mode picks which real switch-device physics
        # the "Consumed (switching)" figure uses:
        #   "fet": CMOS/FET gate, dynamic switching power P = C_gate *
        #          Vdd^2 * f -- bit-value-symmetric, bit-rate-
        #          independent per-toggle energy (the standard CV^2
        #          result). energy_c_gate_fF is that gate capacitance.
        #   "bjt": bipolar switch held on via a resistive base bias
        #          (the real Kimionis-thesis tag hardware: Fig 3.5's
        #          2kOhm resistor at 3V) -- draws Vdd^2/R_bias only
        #          while actively biased on, so it's duty-cycle- and
        #          bit-rate-dependent, not a flat per-toggle charge.
        #          energy_r_bias_ohm/energy_duty_cycle are that model's
        #          params.
        # energy_vdd is shared by both modes (same supply rail).
        # Defaults: Vdd=3.0V (the real reference tag's CR2032 coin-cell
        # rail); C_gate=15fF (order-of-magnitude only -- a small-logic-
        # gate textbook example, not pinned to one verified datasheet,
        # deliberately adjustable); R_bias=2000 Ohm (directly from the
        # real Kimionis thesis's own measured circuit, Fig 3.5);
        # duty_cycle=0.5 (a documented approximation for arbitrary
        # data, not derived from the tag's actual transmitted bits).
        #
        # energy_static_rate: optional idle draw, defaults to 0 --
        # UNCHANGED, still illustrative/uncalibrated "units", not
        # joules -- this round's physical grounding only reaches the
        # switching figure, not this one.
        self.energy_per_bit = (None if is_analog_tag
                               else 1.0 if type_name.startswith("tag_") else None)
        self.energy_switch_mode = (None if is_analog_tag
                                   else "fet" if type_name.startswith("tag_") else None)
        self.energy_c_gate_fF = (None if is_analog_tag
                                 else 15.0 if type_name.startswith("tag_") else None)
        self.energy_vdd = (None if is_analog_tag
                           else 3.0 if type_name.startswith("tag_") else None)
        self.energy_r_bias_ohm = (None if is_analog_tag
                                  else 2000.0 if type_name.startswith("tag_") else None)
        self.energy_duty_cycle = (None if is_analog_tag
                                  else 0.5 if type_name.startswith("tag_") else None)
        self.energy_static_rate = (None if is_analog_tag
                                   else 0.0 if type_name.startswith("tag_") else None)

        # Sensor source for the analog tags (AM/FM): what the middleware's
        # signal generator plays into Signal_In. UI-only settings -- the
        # GNU Radio block never sees them; scene_to_topology() passes them
        # as the node's "sensor_mode"/"sensor_hz" keys and TopologyMiddleware
        # builds an analog.sig_source_f (mapped to 0..1, what the tag's
        # auto-normalizer expects). None for every other node type.
        self.analog_sensor_mode = "sine" if is_analog_tag else None
        self.analog_sensor_hz = 1.0 if is_analog_tag else None

        # Which output ports get a live "View signal" window --
        # ticked BEFORE Start, not opened while running (tapping an
        # already-running flowgraph visibly froze/stuttered the sim).
        # Tapped once, right after on_start() builds the topology but
        # before mw.start() launches it. Not persisted across Save/Load.
        # See CanvasWindow._open_pending_signal_views().
        self.signal_probe_ports = set()

        # decoder_params: packet_hex_decoder's own param dict, per-
        # receiver (not a separate node, not shared/global). bit_rate/
        # samp_rate seeded here are overwritten by scene_to_topology()'s
        # derivation every Validate/Start regardless of what's set.
        # None where there IS no packet decoder: rx_analog/rx_analog_fm's
        # Data_Out is the float sensor value, not a bitstream, so scene_to_
        # topology() builds no decoder for it and every UI section keyed
        # on decoder_params stays hidden.
        self.decoder_params = (
            {p.name: p.default for p in registry.NODE_TYPES["packet_hex_decoder"].params}
            if type_name.startswith("rx_") and type_name not in ("rx_analog", "rx_analog_fm")
            else None
        )
        if self.decoder_params is not None:
            self.decoder_params.update(DECODER_DEFAULTS_BY_RX.get(type_name, {}))

        # Auto-wired names are already filtered out above, so none of
        # these are ever auto_wired=True -- that constructor arg is kept
        # for any future port that needs to show but not connect.
        # show_label=False for icon nodes: no on-canvas port-name text.
        show_port_labels = icon_pixmap is None
        self.port_handles = {}  # (direction, name) -> PortHandle
        for i, p in enumerate(self.in_ports):
            h = PortHandle(self, p, show_label=show_port_labels)
            h.setPos(0, port_first_y + i * self.PORT_SPACING)
            h.position_label(width)
            self.port_handles[("in", p.name)] = h
        for i, p in enumerate(self.out_ports):
            h = PortHandle(self, p, show_label=show_port_labels)
            h.setPos(width, port_first_y + i * self.PORT_SPACING)
            h.position_label(width)
            self.port_handles[("out", p.name)] = h

    def set_identity_highlight(self, color):
        """Shows/hides the colored margin around this node's icon/rect.
        CanvasWindow._update_wake_ranges() sets `color` to the tag's
        _tag_identity_color() while its ring is visible, None to hide.
        A thin QGraphicsRectItem child drawn outside this node's rect()
        -- works the same for icon or plain-rectangle nodes. Reused
        (repositioned/recolored) rather than recreated, since
        _update_wake_ranges() redraws the whole set on most edits."""
        if color is None:
            if self._identity_highlight_item is not None:
                self._identity_highlight_item.setVisible(False)
            return
        margin = 5
        rect = self.rect().adjusted(-margin, -margin, margin, margin)
        if self._identity_highlight_item is None:
            self._identity_highlight_item = QtWidgets.QGraphicsRectItem(rect, self)
            self._identity_highlight_item.setBrush(QtGui.QBrush(QtCore.Qt.BrushStyle.NoBrush))
            self._identity_highlight_item.setZValue(5)  # above icon/label, below Qt's selection box
        else:
            self._identity_highlight_item.setRect(rect)
        self._identity_highlight_item.setPen(QtGui.QPen(color, 3))
        self._identity_highlight_item.setVisible(True)

    def effective_fragment_bits(self):
        """Length, in bits, of ONE transmitted frame -- feeds the
        receiver's payload_len/decoder payload_len_bits (see
        CanvasWindow._sync_decoder_params()). Raw mode: len(self.payload).
        Text/file mode: message_framer.fragment_len_bits(chunk_bytes) --
        depends only on chunk_bytes, not message/file content. 0 for a
        non-tag node or an empty raw-mode tag."""
        if self.payload_mode in ("text", "file"):
            return message_framer.fragment_len_bits(self.chunk_bytes)
        return len(self.payload) if self.payload else 0

    def total_frame_bits(self):
        """Total bits over ONE FULL payload cycle (every fragment, back
        to back) -- not just one fragment's length. Needed by
        NodeInspector._update_energy_info_label(): a longer message
        needs more fragments, so energy cost must scale with fragment
        count, not just effective_fragment_bits() alone (a real bug:
        different-length messages showed identical energy cost before
        this fix). Raw mode: same as effective_fragment_bits() (one
        frame looped). Text/file mode: actual fragment count (mirrors
        _update_message_info_label()'s build_fragments() call, 0 instead
        of raising on too-many-fragments) times effective_fragment_bits()."""
        if self.payload_mode not in ("text", "file"):
            return self.effective_fragment_bits()
        try:
            if self.payload_mode == "file":
                fragments = message_framer.build_fragments_from_bytes(
                    self.file_bytes, 0, self.chunk_bytes)
            else:
                fragments = message_framer.build_fragments(self.message_text, 0, self.chunk_bytes)
        except ValueError:
            return 0
        return len(fragments) * self.effective_fragment_bits()

    def full_cycle_bits(self, preamble_bits_len):
        """Total bits in ONE full on-air transmission cycle, preamble
        included -- mirrors plan_topology()'s real frame_bits
        construction (core/modulation_middleware.py) exactly: raw mode
        sends one preamble + one payload (preamble_bits_len +
        effective_fragment_bits()); text/file mode prepends a preamble
        to EVERY fragment (fragment count * (preamble_bits_len +
        effective_fragment_bits())), not just once for the whole
        message. Used only to turn packets_per_wake (a readable repeat
        count) into packet_bits (the raw burst-duration bit count the
        Tier-1 tag block actually wants) -- see NodeInspector.
        _update_packets_per_wake_info()."""
        if self.payload_mode not in ("text", "file"):
            return preamble_bits_len + self.effective_fragment_bits()
        try:
            if self.payload_mode == "file":
                fragments = message_framer.build_fragments_from_bytes(
                    self.file_bytes, 0, self.chunk_bytes)
            else:
                fragments = message_framer.build_fragments(self.message_text, 0, self.chunk_bytes)
        except ValueError:
            return preamble_bits_len + self.effective_fragment_bits()
        num_fragments = len(fragments) or 1
        return num_fragments * (preamble_bits_len + self.effective_fragment_bits())

    def itemChange(self, change, value):
        result = super().itemChange(change, value)
        if change == QtWidgets.QGraphicsItem.GraphicsItemChange.ItemPositionHasChanged:
            if self.canvas is not None:
                self.canvas.update_edges_for_node(self)
        return result


def _edge_channel_role(from_node, to_node):
    """Which implicit channel this edge represents, if any: "forward"
    (sender->tag), "return" (tag->rx), or None otherwise -- including an
    old saved layout's edges touching an explicit "channel" NodeItem box,
    which scene_to_topology() still passes through unchanged for
    backward compatibility."""
    if from_node.type_name == "sender" and to_node.type_name.startswith("tag_"):
        return "forward"
    if from_node.type_name.startswith("tag_") and to_node.type_name.startswith("rx_"):
        return "return"
    return None


class EdgeItem(QtWidgets.QGraphicsPathItem):
    """One connection between an output and input port, drawn as a
    straight line. from_node/to_node are NodeItems; from_port_name/
    to_port_name are registry port names -- the 4-tuple
    scene_to_topology() turns into a plan_topology() edge.

    role/channel_params: a sender->tag_* or tag_*->rx_* edge IS a
    channel (one per edge), seeded like a node's params and live-edited
    via NodeInspector.show_edge(); scene_to_topology() reads
    channel_params when auto-building that edge's channel node. None
    for edges _edge_channel_role() doesn't recognize."""

    # Line thickness in scene pixels. Was 2 -- feedback was "a bit
    # thicker", not a different style, so a modest bump rather than a
    # big jump. Same width for every edge, channel-bearing or not.
    PEN_WIDTH = 5

    def __init__(self, from_node, from_port_name, to_node, to_port_name):
        super().__init__()
        self.from_node = from_node
        self.from_port_name = from_port_name
        self.to_node = to_node
        self.to_port_name = to_port_name
        self.role = _edge_channel_role(from_node, to_node)
        if self.role is not None:
            ch_nt = registry.NODE_TYPES["channel"]
            self.channel_params = {p.name: p.default for p in ch_nt.params}
            if self.role == "forward":
                self.channel_params.update(NODE_SEED_OVERRIDES.get("channel", {}))
            # "return": registry's own defaults already are the
            # validated return-channel values, nothing to layer on.
            #
            # Cast to float: registry.Param("distance", 2, ...) is a
            # plain int, which would build an int QSpinBox -- but
            # sync_distance_from_position() always writes back a float,
            # and QSpinBox.setValue() raises on one. This value is
            # immediately replaced below anyway, but the cast stays as
            # a type guarantee regardless.
            self.channel_params["distance"] = float(self.channel_params["distance"])
            # Every NEW channel gets its own fade pattern. (Before, every
            # channel used seed 0, so all channels -- every tag, both legs --
            # faded identically, and every run replayed the same fades.)
            # Load/paste/modulation-switch then overwrite or keep it as
            # appropriate; a reader's hidden return leg copies its forward
            # leg's seed in _wire_reader_shadow_return().
            self.channel_params["fade_seed"] = _new_fade_seed()
            self.channel_params[POL_LOSS_KEY] = 0.0
        else:
            self.channel_params = None
        # This edge's channel node id from the LAST scene_to_topology()
        # run (regenerated every call) -- None until the first Start/
        # Validate. Lets CanvasWindow._open_pending_signal_views() find
        # this edge's live channel block in TopologyMiddleware.nodes.
        self.live_channel_id = None
        # Same idea as NodeItem.signal_probe_ports -- a channel only ever
        # has the one "out" port, but the set form keeps show_edge()'s
        # checkbox-building code identical to show_node()'s (see
        # NodeInspector._add_signal_checkboxes_for()).
        self.signal_probe_ports = set()

        # Combined-reader bookkeeping (CanvasWindow.add_reader()/
        # _wire_reader_shadow_return()). is_reader_shadow: True only for
        # the invisible tag->rx return edge a reader auto-creates -- never
        # added to the scene and never serialized (reconstructible from
        # reader_partner + the visible forward edge). reader_shadow: set
        # on the visible forward edge, pointing at its shadow, so a
        # channel_params edit mirrors onto both ("one channel, same
        # physical path"). None for non-reader edges.
        self.is_reader_shadow = False
        self.reader_shadow = None
        # Selectable (so clicking it opens NodeInspector.show_edge(), the
        # same "click it like a block" the id/param widgets below give a
        # real node) only when it actually carries a channel -- an old
        # layout's plain sender->channel/channel->tag wire isn't itself
        # the thing to edit, the explicit channel box next to it is.
        self.setFlag(QtWidgets.QGraphicsItem.GraphicsItemFlag.ItemIsSelectable,
                     self.role is not None)
        pen_color = "#5a7fa8" if self.role is not None else "#555555"
        self.setPen(QtGui.QPen(QtGui.QColor(pen_color), self.PEN_WIDTH))
        self.setZValue(-1)
        self.update_path()
        # Compute real distance from node positions at edge creation
        # time, rather than leaving the seeded placeholder (1.0/2.0)
        # until a later drag refreshes it.
        self.sync_distance_from_position()

    def update_path(self):
        p1 = self.from_node.port_handles[("out", self.from_port_name)].scenePos()
        p2 = self.to_node.port_handles[("in", self.to_port_name)].scenePos()
        # Straight line, not a curve. A curve's ENDPOINTS are still the
        # true port positions a bezier's visible bow just doesn't read as
        # "this far apart" the way a plain segment does -- and now that a
        # channel-bearing edge's length doubles as its distance display
        # (see sync_distance_from_position()), a straight line is what
        # makes that reading honest at a glance, not just an arbitrary
        # style choice.
        path = QtGui.QPainterPath(p1)
        path.lineTo(p2)
        self.setPath(path)

    def sync_distance_from_position(self):
        """Recomputes this edge's channel distance from the current gap
        between its two endpoints, using PIXELS_PER_METER. Called from
        __init__ (fresh edge) and from CanvasWindow.
        update_edges_for_node() (a node moved)."""
        if self.role is None or self.channel_params is None:
            return
        p1 = self.from_node.port_handles[("out", self.from_port_name)].scenePos()
        p2 = self.to_node.port_handles[("in", self.to_port_name)].scenePos()
        self.channel_params["distance"] = round(QtCore.QLineF(p1, p2).length() / PIXELS_PER_METER, 2)


class NodePaletteList(QtWidgets.QListWidget):
    """Left-side list of placeable node types -- drag an entry onto the
    canvas to create that node. Standard Qt drag-and-drop (QDrag/
    QMimeData carrying the type name as plain text); CanvasView's
    dropEvent reads it back out."""

    def __init__(self):
        super().__init__()
        self.setDragEnabled(True)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        for type_name in PLACEABLE_NODE_TYPES:
            item = QtWidgets.QListWidgetItem(type_name)
            item.setToolTip(_node_type_tooltip(type_name))
            self.addItem(item)
        # The combined reader (see READER_PLACEHOLDER_TYPE/CanvasWindow.
        # add_reader()) isn't a registry.NODE_TYPES entry, so it can't go
        # through the loop above (_node_type_tooltip() looks its argument
        # up in registry.NODE_TYPES and would KeyError on it) -- added as
        # its own item, with its own hand-written tooltip, instead.
        reader_item = QtWidgets.QListWidgetItem(READER_PLACEHOLDER_TYPE)
        reader_item.setToolTip(
            "Combined reader: one block, one OUTPUT port. Drag this onto the "
            "canvas -- it shows up as a single sender-looking box, one output, "
            "no input -- then wire that one output straight to a tag's "
            "Carrier_In with one arrow to connect both the forward "
            "(sender-to-tag) and return (tag-to-receiver) legs at once, "
            "sharing one measured distance, with self-interference "
            "cancellation on by default. The receiver side has no box of its "
            "own; edit its settings (including modulation) from the "
            "'Receiver (this reader)' section on this same panel."
        )
        self.addItem(reader_item)

    def startDrag(self, supportedActions):
        item = self.currentItem()
        if item is None:
            return
        mime = QtCore.QMimeData()
        mime.setText(item.text())
        drag = QtGui.QDrag(self)
        drag.setMimeData(mime)
        drag.exec(QtCore.Qt.DropAction.CopyAction)


class CanvasView(QtWidgets.QGraphicsView):
    """The actual drawing surface. Owns: accepting node-type drops from
    the palette, and the click-drag-release gesture that draws an edge
    between an output port and an input port. Everything else (adding
    the resulting node/edge to the model, keeping edges attached to
    moving nodes) is delegated back to `window` (the CanvasWindow) so
    this class stays about input handling, not app state."""

    # Snap tolerance for a port click/release, in viewport pixels (stays
    # constant across zoom via mapToScene). A second net on top of
    # PortHandle.shape()'s hit area: if itemAt() misses the exact pixel,
    # search a small ring for the nearest matching port instead of
    # giving up. Kept below PORT_SPACING (24px) so it can't snap to the
    # wrong adjacent port.
    SNAP_PIXELS = 12

    # The canvas used to be a FIXED 4000 x 4000 px box (+-4 m at
    # PIXELS_PER_METER = 500), so a tag typed to 10 m away landed outside
    # it and the scrollbars hit a wall. Now this is only the MINIMUM area;
    # update_scene_bounds() grows it to cover every node plus a margin, so
    # anything placed far away can always be scrolled to at normal zoom.
    # Size costs nothing to render: Qt only draws what's on screen.
    BASE_SCENE_RECT = QtCore.QRectF(-2000, -2000, 4000, 4000)
    MIN_SCENE_MARGIN = 1000  # scene px (2 m) of empty space around the nodes

    def __init__(self, window):
        scene = QtWidgets.QGraphicsScene()
        scene.setSceneRect(self.BASE_SCENE_RECT)
        super().__init__(scene)
        self.window = window
        # Ctrl+scroll zooms toward the mouse, not the middle of the view,
        # so you can zoom straight in on a far-away tag.
        self.setTransformationAnchor(QtWidgets.QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setAcceptDrops(True)
        self.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        self.setDragMode(QtWidgets.QGraphicsView.DragMode.RubberBandDrag)
        self._pending_edge_start = None  # PortHandle (an "out" port) mid-drag, or None
        self._temp_line = None
        self._hover_target = None  # PortHandle currently snap-highlighted during a drag

    def _nodes_bounding_rect(self):
        rect = QtCore.QRectF()
        for node in getattr(self.window, "nodes", {}).values():
            if node.scene() is self.scene():
                rect = rect.united(node.sceneBoundingRect())
        return rect

    def update_scene_bounds(self, upcoming_zoom=1.0):
        """Grow (or shrink back) the scrollable area to cover every node
        plus a margin of at least half a screen, never smaller than
        BASE_SCENE_RECT. Called whenever a node is added or moved (dragged
        or moved by typing a distance), on zoom, and after loading."""
        rect = QtCore.QRectF(self.BASE_SCENE_RECT)
        nodes = self._nodes_bounding_rect()
        if not nodes.isNull():
            visible = self.mapToScene(self.viewport().rect()).boundingRect()
            # upcoming_zoom < 1: about to zoom out, so size the margin for
            # the bigger area that will be visible afterwards
            m = max(self.MIN_SCENE_MARGIN, visible.width() / 2, visible.height() / 2) / min(1.0, upcoming_zoom)
            rect = rect.united(nodes.adjusted(-m, -m, m, m))
        if rect != self.scene().sceneRect():
            self.scene().setSceneRect(rect)

    def fit_all(self):
        """Ctrl+0: zoom so every node is on screen."""
        nodes = self._nodes_bounding_rect()
        if nodes.isNull():
            return
        self.update_scene_bounds()
        self.fitInView(nodes.adjusted(-100, -100, 100, 100),
                       QtCore.Qt.AspectRatioMode.KeepAspectRatio)
        self.update_scene_bounds()
        self._update_node_scale_mode()

    # Below this view scale, nodes stop shrinking with the zoom
    # (ItemIgnoresTransformations): at kilometer-scale layouts (LoRea
    # cards, 200k px across) a fitted view would render every node a few
    # pixels tall -- unfindable, undraggable. Pinned, they stay full size
    # on screen (overlapping freely, which is fine -- position still
    # reads from the wires/rings) and stay clickable. Wires, rings and
    # the grid keep scaling normally. Hysteresis-free on purpose: the
    # toggle is cheap and idempotent.
    NODE_PIN_ZOOM = 0.5

    def _update_node_scale_mode(self):
        pin = self._zoom_scale() < self.NODE_PIN_ZOOM
        scene = self.scene()
        if scene is None:
            return
        for item in scene.items():
            if isinstance(item, NodeItem):
                item.setFlag(
                    QtWidgets.QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations,
                    pin)

    def _zoom_scale(self):
        return abs(self.transform().m11()) or 1.0

    def _port_near(self, viewport_pos, direction):
        """The topmost non-auto_wired PortHandle of the given direction
        exactly under viewport_pos, or -- if none -- the nearest one
        within SNAP_PIXELS screen pixels, or None if there's nothing
        close. auto_wired ports (see AUTO_WIRED_PORTS) never match --
        they're not connectable from the canvas at all."""
        def _matches(candidate):
            return (isinstance(candidate, PortHandle)
                    and candidate.port.direction == direction
                    and not candidate.auto_wired)

        item = self.itemAt(viewport_pos)
        if _matches(item):
            return item

        # The snap ring is SNAP_PIXELS on screen, but never wider than a
        # port's own hit area in scene units. Zoomed far out, a whole node
        # is only a few screen pixels, and a fixed 12-pixel ring swallowed
        # it: every click on the node grabbed its output port and started
        # a link (then "Can't connect a node to itself") instead of
        # selecting/dragging the node. Capped, the ring stays "on the
        # port"; clicking the body of a tiny node drags it as usual.
        port_hit_scene = PortHandle.RADIUS + PortHandle.HIT_PADDING
        snap = min(self.SNAP_PIXELS, int(port_hit_scene * self._zoom_scale()))
        if snap < 1:
            return None
        search_rect = QtCore.QRect(
            viewport_pos.x() - snap, viewport_pos.y() - snap,
            snap * 2, snap * 2,
        )
        scene_search_rect = self.mapToScene(search_rect).boundingRect()
        target_scene_pos = self.mapToScene(viewport_pos)

        best, best_dist = None, None
        for candidate in self.scene().items(scene_search_rect):
            if _matches(candidate):
                dist = (candidate.scenePos() - target_scene_pos).manhattanLength()
                if best is None or dist < best_dist:
                    best, best_dist = candidate, dist
        return best

    def dragEnterEvent(self, event):
        text = event.mimeData().text() if event.mimeData().hasText() else None
        if text in registry.NODE_TYPES or text == READER_PLACEHOLDER_TYPE:
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        text = event.mimeData().text() if event.mimeData().hasText() else None
        if text in registry.NODE_TYPES or text == READER_PLACEHOLDER_TYPE:
            event.acceptProposedAction()

    def dropEvent(self, event):
        type_name = event.mimeData().text()
        scene_pos = self.mapToScene(event.position().toPoint())
        if type_name == READER_PLACEHOLDER_TYPE:
            self.window.add_reader(scene_pos)
            event.acceptProposedAction()
            return
        if type_name not in registry.NODE_TYPES:
            return
        self.window.add_node(type_name, scene_pos)
        event.acceptProposedAction()

    def mousePressEvent(self, event):
        out_handle = self._port_near(event.position().toPoint(), "out")
        if out_handle is not None:
            self._start_edge_drag(out_handle)
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._temp_line is not None:
            pos = event.position().toPoint()
            start = self._pending_edge_start.scenePos()
            end = self.mapToScene(pos)
            path = QtGui.QPainterPath(start)
            path.lineTo(end)
            self._temp_line.setPath(path)

            # Live snap-target feedback: whichever "in" port _port_near()
            # would land on right now gets highlighted, so it's visible
            # BEFORE releasing which port a connection is actually about
            # to form to -- directly answers "did I grab/land on the
            # right one" without having to guess from the crash after.
            candidate = self._port_near(pos, "in")
            if candidate is not self._hover_target:
                if self._hover_target is not None:
                    self._hover_target.set_highlighted(False)
                if candidate is not None:
                    candidate.set_highlighted(True)
                self._hover_target = candidate
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._temp_line is not None:
            in_handle = self._port_near(event.position().toPoint(), "in")
            if in_handle is not None:
                self._finish_edge_drag(in_handle)
            else:
                self._cancel_edge_drag()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event):
        # Ctrl+scroll (either axis) zooms, same convention as most apps
        # with a pannable canvas (image editors, map views, node editors).
        if event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier:
            dy = event.angleDelta().y() or event.angleDelta().x()
            if dy == 0:
                return
            factor = 1.15 if dy > 0 else 1 / 1.15
            # grow the area BEFORE zooming out, so the zoom-toward-mouse
            # anchor isn't clamped by the old scrollable area; tidy after
            self.update_scene_bounds(upcoming_zoom=factor)
            self.scale(factor, factor)
            self.update_scene_bounds()
            self._update_node_scale_mode()
            event.accept()
            return
        # No modifier: defer to QGraphicsView's own scrollbar wheel
        # handling (pans vertical from angleDelta().y(), horizontal from
        # angleDelta().x()) instead of overriding it to always zoom.
        super().wheelEvent(event)

    def drawBackground(self, painter, rect):
        super().drawBackground(painter, rect)
        # Grid spacing grows with zoom-out (20 px = 4 cm, 100 = 20 cm,
        # 500 = 1 m, 2500 = 5 m, ...) so lines stay >= ~8 screen pixels
        # apart. A fixed 20 px grid over a zoomed-out view meant tens of
        # thousands of lines per repaint.
        grid = 20
        scale = self._zoom_scale()
        while grid * scale < 8:
            grid *= 5
        left = int(rect.left()) - (int(rect.left()) % grid)
        top = int(rect.top()) - (int(rect.top()) % grid)
        lines = []
        x = left
        while x < rect.right():
            lines.append(QtCore.QLineF(x, rect.top(), x, rect.bottom()))
            x += grid
        y = top
        while y < rect.bottom():
            lines.append(QtCore.QLineF(rect.left(), y, rect.right(), y))
            y += grid
        # Low alpha by request -- grid is decorative, not a measuring aid.
        pen = QtGui.QPen(QtGui.QColor(200, 200, 200, 35))
        pen.setWidth(0)
        painter.setPen(pen)
        painter.drawLines(lines)

    def _start_edge_drag(self, out_handle):
        self._pending_edge_start = out_handle
        out_handle.set_highlighted(True)
        self._temp_line = QtWidgets.QGraphicsPathItem()
        self._temp_line.setPen(QtGui.QPen(QtGui.QColor("#4a90d9"), 2, QtCore.Qt.PenStyle.DashLine))
        self.scene().addItem(self._temp_line)

    def _finish_edge_drag(self, in_handle):
        out_handle = self._pending_edge_start
        self.window.add_edge(out_handle.node_item, out_handle.port.name,
                              in_handle.node_item, in_handle.port.name)
        self._cancel_edge_drag()

    def _cancel_edge_drag(self):
        if self._pending_edge_start is not None:
            self._pending_edge_start.set_highlighted(False)
        if self._hover_target is not None:
            self._hover_target.set_highlighted(False)
        if self._temp_line is not None:
            self.scene().removeItem(self._temp_line)
        self._temp_line = None
        self._pending_edge_start = None
        self._hover_target = None


class _NoScrollMixin:
    """Prevents mouse-wheel-while-merely-hovering over a spin box/combo
    from silently changing its value while scrolling the sidebar --
    only a clicked/tabbed-into (focused) field reacts to wheel; otherwise
    the event passes up to the enclosing scroll area.

    GOTCHA: checking self.hasFocus() in wheelEvent() alone is NOT
    enough -- QAbstractSpinBox/QComboBox default to focusPolicy()==
    WheelFocus, and Qt's dispatch grants focus as a side effect of
    delivering the wheel event, before wheelEvent() ever runs. The
    actual fix is forcing focusPolicy() to StrongFocus (click/Tab only,
    excludes WheelFocus) so hovering alone never grants focus."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


class NoScrollSpinBox(_NoScrollMixin, QtWidgets.QSpinBox):
    pass


class NoScrollDoubleSpinBox(_NoScrollMixin, QtWidgets.QDoubleSpinBox):
    pass


class NoScrollComboBox(_NoScrollMixin, QtWidgets.QComboBox):
    pass


# Tag Loss (dB): a UI-side setting on every tag, NOT a registry Param and
# NOT a GNU Radio block parameter (_build_node() hands every registry Param
# to the block constructor, which has no such argument). complex_gamma_
# modulator outputs carrier * (A_s - Gamma), so a loss L inside the tag
# (switch insertion loss, cables, antenna mismatch, conversion loss) is
# exactly a common factor 10**(-L/20) on A_s, Gamma0 and Gamma1 together.
# Scaling all of them by the same factor keeps the modulation's SHAPE
# (OOK: same direction, different length; BPSK: equal and opposite) and
# only shrinks its SIZE. Applied in scene_to_topology() (what the block
# receives) and wherever the rings/SNR read tag gammas, so both stay in
# sync. calibration-plan item 5; values: Ryu 2026 switch ~1.1 dB +
# cables ~1.5 dB, Wang 2020 SSB chip ~15 dB, Liu 2025 COTS FSK tag ~22.6 dB.
TAG_LOSS_SCALED_PARAMS = ("gamma0_mag", "gamma1_mag", "as_real", "as_imag",
                          "custom_g0_magnitude", "custom_g1_mag")


def _apply_tag_loss(params, tag_loss_db):
    """Copy of a tag's params with TAG_LOSS_SCALED_PARAMS multiplied by
    10**(-tag_loss_db/20). tag_loss_db None/0 -> unchanged copy. Phases
    are untouched (a loss shrinks, it doesn't rotate)."""
    out = dict(params)
    try:
        loss = float(tag_loss_db or 0.0)
    except (TypeError, ValueError):
        loss = 0.0
    if loss == 0.0:
        return out
    factor = 10.0 ** (-loss / 20.0)
    for key in TAG_LOSS_SCALED_PARAMS:
        if key in out and out[key] is not None:
            try:
                out[key] = float(out[key]) * factor
            except (TypeError, ValueError):
                pass
    return out


def _dbm_tooltip(name, raw_value):
    """Static explanation + the live raw number actually going into the
    block, so the conversion is never hidden."""
    raw = float(raw_value)
    if name in units.AMPLITUDE_PARAMS:
        live = f"Currently sent to the block as: amplitude {raw:.4g}  (= {raw * raw:.4g} W)"
    else:
        live = f"Currently sent to the block as: {raw:.4g} W"
    return DBM_PARAM_SPECS[name][2] + "\n\n" + live


def _make_dbm_widget(name, current_value, on_change):
    """dBm spinbox for one of DBM_PARAM_SPECS. Shows dBm, writes back the
    RAW block value (amplitude or watts, see core/units.py) through the
    same on_change(name, value) every other widget uses -- so callers
    (node params, channel params, reader halves) need no changes.

    Only writes back when the shown dBm actually changed: editingFinished
    also fires on a plain focus-out, and converting a 2-decimal display
    back to raw would otherwise silently nudge an untouched value (e.g.
    raw 20 -> 56.02 dBm -> 19.9998)."""
    lo, hi, _doc = DBM_PARAM_SPECS[name]
    w = NoScrollDoubleSpinBox()
    w.setDecimals(DBM_DECIMALS)
    w.setRange(lo, hi)
    w.setSingleStep(1.0)
    w.setSuffix(" dBm")
    # shown instead of the number when the box sits at its minimum
    w.setSpecialValueText("Off (0)")
    try:
        raw = float(current_value)
    except (TypeError, ValueError):
        raw = 0.0
    dbm = units.raw_to_dbm(name, raw)
    if not math.isfinite(dbm) or dbm < lo:
        dbm = lo
    elif dbm > hi:
        dbm = hi
    w.setValue(dbm)
    w._shown_dbm = w.value()          # what's on screen right now (rounded)
    w.setToolTip(_dbm_tooltip(name, raw))

    def _commit(n=name, box=w):
        new_dbm = box.value()
        if abs(new_dbm - box._shown_dbm) < 0.5 * 10 ** (-DBM_DECIMALS):
            return  # unchanged (focus-out) -- keep the exact stored raw value
        box._shown_dbm = new_dbm
        new_raw = 0.0 if new_dbm <= lo else units.dbm_to_raw(n, new_dbm)
        box.setToolTip(_dbm_tooltip(n, new_raw))
        on_change(n, new_raw)

    w.editingFinished.connect(_commit)
    return w


def make_param_widget(name, current_value, on_change):
    """Builds the one widget for a single registry Param, dispatched by
    name (ENUM_PARAMS / BOOLEAN_INT_PARAMS) and then by the Python type
    of its current value -- a standalone function (not a NodeInspector
    method) so show_node() can build decoder-param widgets with the same
    dispatch logic as a node's own params, just writing back into
    node_item.decoder_params instead of node_item.params. on_change(name,
    value) is called whenever the widget's value changes."""
    if name in ENUM_PARAMS:
        w = NoScrollComboBox()
        w.addItems(ENUM_PARAMS[name])
        try:
            idx = int(current_value)
        except (TypeError, ValueError):
            idx = 0
        if 0 <= idx < w.count():
            w.setCurrentIndex(idx)
        w.currentIndexChanged.connect(lambda idx, n=name: on_change(n, idx))
        return w
    if name in BOOLEAN_INT_PARAMS:
        w = QtWidgets.QCheckBox()
        w.setChecked(bool(current_value))
        w.stateChanged.connect(lambda _state, n=name, box=w: on_change(n, int(box.isChecked())))
        return w
    if name in DBM_PARAM_SPECS:
        return _make_dbm_widget(name, current_value, on_change)
    # bool before int: Python's bool is an int subclass, so this order
    # matters even though no current registry Param defaults to a bool
    # -- future-proofing, not dead code by accident.
    if isinstance(current_value, bool):
        w = QtWidgets.QCheckBox()
        w.setChecked(current_value)
        w.stateChanged.connect(lambda _state, n=name, box=w: on_change(n, box.isChecked()))
    elif isinstance(current_value, int):
        w = NoScrollSpinBox()
        w.setRange(-10_000_000, 10_000_000)
        w.setValue(current_value)
        w.editingFinished.connect(lambda n=name, box=w: on_change(n, box.value()))
    elif isinstance(current_value, float):
        w = NoScrollDoubleSpinBox()
        w.setRange(-1e12, 1e12)
        w.setDecimals(PARAM_DECIMALS.get(name, 4))
        w.setValue(current_value)
        w.editingFinished.connect(lambda n=name, box=w: on_change(n, box.value()))
    elif isinstance(current_value, (tuple, list)):
        # list, not just tuple: a registry default is a tuple, but any
        # param saved to layout JSON and reloaded comes back as a list
        # (JSON has no tuple type) -- checking tuple alone meant a
        # reloaded command_bits fell through to the generic str(value)
        # branch below, and editing it then handed the widget's raw
        # text straight to the sender's constructor as a literal string
        # (e.g. "[1, 1, 0, 1]"), crashing on Start with a pybind11
        # argument-type error. Always reconstructed as a tuple on
        # change, same as a fresh node's default -- gnuradio's blocks
        # accept a tuple wherever a list is declared, confirmed by the
        # existing hardcoded tuple default already working.
        w = QtWidgets.QLineEdit(",".join(str(v) for v in current_value))
        w.editingFinished.connect(lambda n=name, box=w: on_change(
            n, tuple(int(v.strip()) for v in box.text().split(",") if v.strip() != "")))
    else:
        w = QtWidgets.QLineEdit(str(current_value))
        w.editingFinished.connect(lambda n=name, box=w: on_change(n, box.text()))
    return w


_ACCEPT_INVERTED_TOOLTIP = (
    "Also start a packet when the bit-INVERTED preamble arrives, and flip that "
    "packet's bits back.\n\n"
    "Why: the receiver's phase tracker (Costas loop) can lock 180 degrees off. "
    "For BPSK that turns every 0 into a 1 and vice versa, so the normal preamble "
    "never matches and nothing decodes. On by default for BPSK receivers.\n"
    "OOK: when 'Add Transmitter Leakage' is on, the leaked carrier points opposite "
    "to the tag's reflection, so the signal gets WEAKER on a 1 -- every bit arrives "
    "inverted (in real hardware the leak's angle is arbitrary, so this happens too). "
    "On by default for OOK receivers.\n"
    "FM0 and Miller carry data in transitions, so inversion doesn't affect them; "
    "leave it off there: accepting a second pattern doubles the chance of a false "
    "packet start on noise."
)

_PAYLOAD_LEN_BITS_TOOLTIP = (
    "Auto-derived from whatever tag(s) feed this receiver -- not something to "
    "set by hand (_sync_decoder_params() overwrites it on every rebuild). For a "
    "Text/File-mode tag this total is chunk_bytes*8 PLUS a 40-bit header the "
    "simulation adds to track tag/fragment identity + a checksum -- that header "
    "isn't part of what you typed, so this number will read larger than "
    "chunk_bytes*8 alone (see the tag's own 'Bytes per fragment' tooltip for the "
    "breakdown). For a Raw-bits tag there's no header at all, so this is exactly "
    "that tag's payload length."
)


def _format_sim_header(sim_header):
    """One short string for the Fragments table's "Sim Info" column --
    see TopologyMiddleware.get_packets()'s "sim_header" key. None (a
    raw/non-framed tag's packet, which has no header at all) renders
    as an em dash rather than an empty cell, so it reads as "not
    applicable here" rather than "missing/broken"."""
    if sim_header is None:
        return "—"
    status = "" if sim_header["crc_ok"] else " ✗ CRC fail"
    return (
        f"tag {sim_header['tag_id']}, frag {sim_header['frag_index']}/"
        f"{sim_header['frag_count']}{status}"
    )


def _hex_str_to_bits(hex_str, n_bits):
    """Reverses packet_hex_decoder_epy_block_0.py's own bit-packing
    (_dispatch_packet(): 8 bits/byte, MSB first, a final partial byte
    left-shift-padded with zeros) so a decoded packet's hex dump --
    already emitted by that Tier-1 block exactly as-is, nothing added
    there -- can be compared bit-for-bit against ground truth for BER.
    n_bits (pkt["bits"], the real collected-bit count before padding)
    truncates off any padding bits the last partial byte added."""
    bits = []
    for byte_str in hex_str.split():
        val = int(byte_str, 16)
        bits.extend((val >> shift) & 1 for shift in range(7, -1, -1))
    return bits[:n_bits]


def _worst_bit_run(fragments, preamble_bits):
    """Longest run of identical bits across the CONTINUOUSLY LOOPED
    transmission (preamble + every fragment, wrapped once to catch the
    loop seam). This is what the DC-blocker droop problem (see
    whitening-fix-findings.md) depends on -- the header is whitened,
    but the payload is deliberately NOT, so any message whose bytes
    contain a long run can still need a larger dc_len.
    _update_message_info_label() surfaces this directly instead of
    "crank dc_len until it works"."""
    stream = []
    for frag in fragments:
        stream += preamble_bits + list(frag)
    looped = stream + stream
    best = cur = 0
    prev = None
    for b in looped:
        cur = cur + 1 if b == prev else 1
        best = max(best, cur)
        prev = b
    return best


class WaveformWidget(QtWidgets.QWidget):
    """Minimal, dependency-free oscilloscope: a rolling sample window
    drawn with plain QPainter -- not gr-qtgui (Qt-binding risk) or
    matplotlib/pyqtgraph (extra dependency); see core/signal_probe.py.
    Complex signal: real part solid, imaginary dashed. Float/byte: one
    line. Y-axis auto-scales to the window. Also shows a numeric power
    readout and, for complex signals, a color-swatch legend.

    2026-10-22: switched from "accumulate and trim" to "replace with the
    latest snapshot" -- matches core/signal_probe.py's own switch to a
    fixed-size ring with no decimation. There's no backlog to trim here
    any more: SignalProbe.read_snapshot() already hands back something
    bounded to _NUM_POINTS (1024), so set_samples() just displays
    whatever it's given, same as GNU Radio's own free-running sink mode
    (each poll shows "the latest window", not an attempt to stitch
    together every sample that ever arrived)."""

    # Below this, treat the signal as silence rather than reporting a
    # huge negative number every frame it's gated off -- a REAL
    # vector_sink reporting exactly 0.0 (a gated-off tag, a channel with
    # nothing feeding it yet) would otherwise make 10*log10(0) blow up
    # to -inf and print nonsense.
    POWER_FLOOR_DB = -120.0

    def __init__(self, is_complex, samp_rate=None):
        super().__init__()
        self.is_complex = is_complex
        # Read straight off the tapped block's own get_samp_rate() (see
        # SignalProbe._read_samp_rate()) -- None if that node type's
        # sample-rate param wasn't recognized. Only used for the
        # informational time-span readout in paintEvent(); never for any
        # buffering/decimation decision.
        self.samp_rate = samp_rate
        self._real = np.empty(0, dtype=np.float64)
        self._imag = np.empty(0, dtype=np.float64) if is_complex else None
        self.setMinimumSize(480, 260)
        self.setStyleSheet("background-color: #1e1e1e;")

    def set_samples(self, samples):
        """Replaces the displayed window wholesale with SignalProbe's
        current ring-buffer snapshot. Not an accumulate-and-trim: the
        ring itself already bounds how much there is (see
        core/signal_probe.py's module docstring for why that's the
        fix), so there's nothing left to trim here -- just convert and
        draw whatever came back."""
        if not samples:
            return
        arr = np.asarray(samples, dtype=np.complex128 if self.is_complex else np.float64)
        if self.is_complex:
            self._real = arr.real
            self._imag = arr.imag
        else:
            self._real = arr
        self.update()

    def _power_db(self):
        """Mean power of the current rolling window, in dB relative to
        amplitude 1.0 (dBFS-style -- no absolute calibration in this
        signal chain, labeled "rel." wherever drawn)."""
        if self._real.size == 0:
            return None
        if self.is_complex:
            mean_sq = float(np.mean(self._real * self._real + self._imag * self._imag))
        else:
            mean_sq = float(np.mean(self._real * self._real))
        if mean_sq <= 0.0:
            return self.POWER_FLOOR_DB
        return max(10.0 * math.log10(mean_sq), self.POWER_FLOOR_DB)

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        painter.fillRect(self.rect(), QtGui.QColor("#1e1e1e"))

        if self._real.size == 0:
            painter.setPen(QtGui.QColor("#888888"))
            painter.drawText(self.rect(), QtCore.Qt.AlignmentFlag.AlignCenter,
                              "Waiting for samples…")
            return

        if self.is_complex:
            vmax = float(max(self._real.max(), self._imag.max()))
            vmin = float(min(self._real.min(), self._imag.min()))
        else:
            vmax = float(self._real.max())
            vmin = float(self._real.min())
        if vmax == vmin:  # flat signal (e.g. a silent gated tag) -- avoid a divide-by-zero
            vmax += 1.0
            vmin -= 1.0
        span = vmax - vmin

        def y_of(v):
            return h - 1 - int((v - vmin) / span * (h - 1))

        # Zero line, when zero actually falls within the current window.
        if vmin <= 0.0 <= vmax:
            zero_y = y_of(0.0)
            painter.setPen(QtGui.QColor("#444444"))
            painter.drawLine(0, zero_y, w, zero_y)

        def draw_trace(trace, color, dashed):
            n = trace.size
            if n < 2:
                return
            pen = QtGui.QPen(QtGui.QColor(color))
            pen.setWidth(2)
            if dashed:
                pen.setStyle(QtCore.Qt.PenStyle.DashLine)
            painter.setPen(pen)
            pixel_cols = max(int(w), 1)
            if n <= pixel_cols:
                # Sparse (at most ~1 sample/pixel): a single connected
                # path reads as a continuous trace, and cost is trivial
                # at this point count regardless of content.
                path = QtGui.QPainterPath()
                step = w / max(n - 1, 1)
                path.moveTo(0.0, y_of(float(trace[0])))
                for i in range(1, n):
                    path.lineTo(i * step, y_of(float(trace[i])))
                painter.drawPath(path)
            else:
                # Dense: one independent vertical segment per pixel
                # column (that column's min/max -- NumPy reduceat(),
                # not average, so brief spikes stay visible), drawn via
                # drawLines() rather than a single continuous
                # QPainterPath. This isn't just a style choice -- a
                # stroked QPainterPath's join/miter computation between
                # consecutive points gets measurably expensive once the
                # trace reverses direction often (e.g. noise/silence
                # being sliced essentially at random, every sample)
                # even at a FIXED, already-decimated point count:
                # measured 200x+ slower for a maximally jagged trace
                # than a smooth one at the same point count, in this
                # project's own offscreen-Qt timing probe. Independent
                # per-column lines have no joins between unrelated
                # columns, so cost stays flat (~pixel_cols cheap draws)
                # no matter how noisy the underlying samples are.
                starts = np.linspace(0, n, pixel_cols + 1)[:-1].astype(np.int64)
                col_mins = np.minimum.reduceat(trace, starts)
                col_maxs = np.maximum.reduceat(trace, starts)
                col_width = w / pixel_cols
                lines = [
                    QtCore.QLineF(col * col_width, y_of(float(col_mins[col])),
                                   col * col_width, y_of(float(col_maxs[col])))
                    for col in range(starts.size)
                ]
                painter.drawLines(lines)

        real_color = "#5dade2"
        imag_color = "#f5b041"
        draw_trace(self._real, real_color, dashed=False)
        if self.is_complex:
            draw_trace(self._imag, imag_color, dashed=True)

        # Legend -- an actual swatch (a short line segment in the
        # trace's own color/style) next to each trace's label, not just
        # text colored to match: text stays in the same muted ink
        # either way so it's readable regardless of the trace color
        # underneath it. Only drawn for the complex case -- two traces
        # is the only time identity ("which line is which") isn't
        # already obvious from there being just the one.
        muted = QtGui.QColor("#aaaaaa")
        if self.is_complex:
            legend_y = 14
            for i, (label, color, dashed) in enumerate(
                    [("I", real_color, False), ("Q", imag_color, True)]):
                x0 = 8 + i * 70
                pen = QtGui.QPen(QtGui.QColor(color))
                pen.setWidth(2)
                if dashed:
                    pen.setStyle(QtCore.Qt.PenStyle.DashLine)
                painter.setPen(pen)
                painter.drawLine(x0, legend_y, x0 + 20, legend_y)
                painter.setPen(muted)
                painter.drawText(x0 + 26, legend_y + 4, label)

        # Numeric readout -- mean power over the current rolling window,
        # in dB relative to amplitude 1.0 (see _power_db()'s own
        # docstring on why "rel." rather than a real dBm/dBW figure).
        # Muted ink, top-right corner, same as the legend labels -- this
        # is informational text, not another trace, so it doesn't get a
        # trace color of its own.
        db = self._power_db()
        if db is not None:
            db_text = f"Power: {db:.1f} dB (rel.)"
            painter.setPen(muted)
            metrics = painter.fontMetrics()
            text_w = metrics.horizontalAdvance(db_text)
            painter.drawText(w - text_w - 8, 16, db_text)

        # Time-span readout -- how much real time the current window
        # actually represents (sample count / the tapped block's own
        # samp_rate, read once at connect time -- see SignalProbe), so
        # "it looks dense/compressed" has an honest number next to it
        # instead of being a mystery. Bottom-left corner: never competes
        # with the legend (top-left) or the power readout (top-right).
        # Omitted entirely when samp_rate wasn't resolvable for this
        # node type, rather than showing a guessed figure.
        if self.samp_rate and self._real.size:
            span_s = self._real.size / self.samp_rate
            if span_s < 1e-3:
                span_text = f"{span_s * 1e6:.0f} µs"
            elif span_s < 1.0:
                span_text = f"{span_s * 1e3:.1f} ms"
            else:
                span_text = f"{span_s:.2f} s"
            readout = f"{self._real.size} pts @ {self.samp_rate / 1e6:.2f} MSps ({span_text})"
            painter.setPen(muted)
            painter.drawText(8, h - 8, readout)


class SignalViewWindow(QtWidgets.QWidget):
    """Free-floating, non-modal window showing every ticked SignalProbe's
    live output stacked vertically in one column (GRC-style, not one
    popup per port), inside a QScrollArea so many ticked ports don't
    grow the window unbounded. One shared poll timer for all rows.
    Tears every probe down on close, whichever side closes first (the
    user, or CanvasWindow.on_stop() force-closing before the sim
    itself stops)."""

    POLL_INTERVAL_MS = 50

    def __init__(self, on_closed):
        super().__init__()
        self._on_closed = on_closed
        self._torn_down = False
        self._rows = []  # list of (probe, waveform_widget), polled together
        self.setWindowTitle("Signal Monitor")
        self.resize(560, 420)

        outer = QtWidgets.QVBoxLayout(self)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll)

        self._rows_container = QtWidgets.QWidget()
        self._rows_layout = QtWidgets.QVBoxLayout(self._rows_container)
        scroll.setWidget(self._rows_container)

        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(self.POLL_INTERVAL_MS)
        self.timer.timeout.connect(self._poll)
        self.timer.start()

    def add_probe(self, title, probe):
        """Adds one more stacked row for an already-created SignalProbe.
        A divider precedes every row after the first, so N rows get
        exactly N-1 separators rather than a trailing one after the
        last row."""
        if self._rows:
            divider = QtWidgets.QFrame()
            divider.setFrameShape(QtWidgets.QFrame.Shape.HLine)
            divider.setFrameShadow(QtWidgets.QFrame.Shadow.Sunken)
            self._rows_layout.addWidget(divider)

        title_label = QtWidgets.QLabel(title)
        title_label.setStyleSheet("font-weight: bold;")
        self._rows_layout.addWidget(title_label)

        waveform = WaveformWidget(is_complex=(probe.dtype == "complex"),
                                   samp_rate=probe.samp_rate)
        self._rows_layout.addWidget(waveform)

        self._rows.append((probe, waveform))

    def _poll(self):
        for probe, waveform in self._rows:
            waveform.set_samples(probe.read_snapshot())

    def closeEvent(self, event):
        self.timer.stop()
        if not self._torn_down:
            for probe, _waveform in self._rows:
                probe.teardown()
            self._torn_down = True
        self._on_closed(self)
        super().closeEvent(event)


class LinkBudgetWindow(QtWidgets.QDialog):
    """Live per-point power table for one run (the toolbar's "Link
    budget" checkbox). Each row is one SignalProbe tap on a standard
    point -- sender out, tag in (forward channel out), tag reflected out,
    receiver in (return channel out) -- showing measured power in dBm.

    dBm is REAL here, not the signal view's "(rel.)" scale: the sim's
    samples are physical (|x|^2 = watts, core/units.py), so
    10*log10(mean|x|^2 * 1000) is absolute dBm. "Now" is the freshest
    1024-sample window (bursty -- the tag only transmits in gated
    bursts); "Peak" holds the highest window since Start so the burst
    level stays readable between bursts. "Noise floor" is that channel's
    own noise_volt_c1 converted to dBm -- at long range the rx-input row
    sits AT its floor because the tag tone is below the noise there; the
    receiver's one-bit integration (~+29 dB at 2.5 kbps) is what digs it
    out, which is exactly the dB story this table exists to show."""

    POLL_MS = 500

    def __init__(self, taps, on_closed=None, parent=None):
        """taps: [(label, SignalProbe, noise_floor_dbm_or_None), ...]"""
        super().__init__(parent)
        self.setWindowTitle("Link budget (live)")
        self._on_closed = on_closed
        self._taps = taps
        self._peaks = [None] * len(taps)

        layout = QtWidgets.QVBoxLayout(self)
        self.table = QtWidgets.QTableWidget(len(taps), 4)
        self.table.setHorizontalHeaderLabels(
            ["Point", "Now (dBm)", "Peak (dBm)", "Noise floor (dBm)"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        for row, (label, _probe, floor) in enumerate(taps):
            self.table.setItem(row, 0, QtWidgets.QTableWidgetItem(label))
            self.table.setItem(row, 1, QtWidgets.QTableWidgetItem("--"))
            self.table.setItem(row, 2, QtWidgets.QTableWidgetItem("--"))
            self.table.setItem(row, 3, QtWidgets.QTableWidgetItem(
                "--" if floor is None else f"{floor:.1f}"))
        layout.addWidget(self.table)

        note = QtWidgets.QLabel(
            "Read during a burst (Fragments tab filling) -- between bursts the "
            "'Now' column drops to the noise floor. If a receiver input reads at "
            "its noise floor but packets still decode, that's the FSK detector's "
            "one-bit integration digging the tone out (~+29 dB at 2.5 kbps).")
        note.setStyleSheet("color: #666666; font-style: italic;")
        note.setWordWrap(True)
        layout.addWidget(note)

        button_row = QtWidgets.QHBoxLayout()
        button_row.addStretch(1)
        copy_button = QtWidgets.QPushButton("Copy CSV")
        copy_button.setToolTip(
            "Copy the whole table to the clipboard as CSV (point, now_dBm, "
            "peak_dBm, noise_floor_dBm) -- paste straight into a notes file "
            "or spreadsheet.")
        copy_button.clicked.connect(self._copy_csv)
        button_row.addWidget(copy_button)
        layout.addLayout(button_row)

        self._timer = QtCore.QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(self.POLL_MS)
        self._poll()

    @staticmethod
    def _power_dbm(samples):
        if not samples:
            return None
        arr = np.asarray(samples)
        p = float(np.mean(np.abs(arr) ** 2))
        if p <= 0:
            return None
        return 10.0 * np.log10(p) + 30.0  # |x|^2 = watts -> dBm

    def _poll(self):
        for row, (_label, probe, _floor) in enumerate(self._taps):
            dbm = self._power_dbm(probe.read_snapshot())
            if dbm is None:
                continue
            self.table.item(row, 1).setText(f"{dbm:.1f}")
            if self._peaks[row] is None or dbm > self._peaks[row]:
                self._peaks[row] = dbm
                self.table.item(row, 2).setText(f"{dbm:.1f}")

    def _copy_csv(self):
        """Clipboard export of the current table as CSV -- same values on
        screen, quoted via the csv module so labels with commas stay one
        field."""
        import io
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["point", "now_dbm", "peak_dbm", "noise_floor_dbm"])
        for row in range(self.table.rowCount()):
            writer.writerow([self.table.item(row, col).text() if self.table.item(row, col) else ""
                             for col in range(4)])
        QtGui.QGuiApplication.clipboard().setText(buf.getvalue())
        self.setWindowTitle("Link budget (CSV copied to clipboard)")

    def freeze(self):
        """Stop polling and detach the probes, keeping the last numbers
        on screen -- called by on_stop() BEFORE the flowgraph stops (the
        probes' lock/disconnect must hit a still-running top_block, same
        rule as the signal-view window)."""
        self._timer.stop()
        for _label, probe, _floor in self._taps:
            try:
                probe.teardown()
            except Exception:
                pass
        self.setWindowTitle("Link budget (run stopped -- last values)")

    def closeEvent(self, event):
        self.freeze()
        if self._on_closed is not None:
            self._on_closed(self)
        super().closeEvent(event)


class NodeInspector(QtWidgets.QWidget):
    """Right-side property panel for the currently selected node.
    Rebuilds its param form from registry.NODE_TYPES[...].params on
    every selection change -- one widget per Param, dispatched by
    Python type (bool->checkbox, int->spinbox, float->double spinbox,
    tuple->comma text, else plain text)."""

    def __init__(self, window):
        super().__init__()
        self.window = window
        self.current_node = None
        self.current_edge = None  # set instead of current_node when an
                                   # EdgeItem (a per-tag channel -- see
                                   # show_edge()) is what's selected
        self.param_widgets = {}
        self.decoder_param_widgets = {}
        self.reader_rx_param_widgets = {}
        self.reader_decoder_param_widgets = {}
        # Which NodeItem the wake-range checkbox edits -- a standalone
        # sender, or a reader's sender half (current_node is always
        # normalized to the rx half for a reader, so this can't just
        # reuse current_node). None when neither applies.
        self._wake_range_owner = None
        # Which NodeItem the "Show decode range" checkbox/threshold
        # spinbox edit -- a standalone rx_*, or a reader's hidden rx half
        # (reader_rx_item). Lives on the RECEIVER, deliberately not the
        # same owner as _wake_range_owner above -- see the dynamic rows
        # in show_node() that set this. None when neither applies.
        self._decode_range_owner = None
        # (label_widget, field_widget) pairs hidden/shown by the
        # Advanced toggle, rebuilt on every form rebuild.
        self._advanced_param_rows = []
        # Persists across selections so switching nodes doesn't
        # collapse the toggle each time.
        self._show_advanced = False

        self.setMinimumWidth(300)
        outer = QtWidgets.QVBoxLayout(self)

        self.title_label = QtWidgets.QLabel("No node selected")
        self.title_label.setStyleSheet("font-weight: bold;")
        outer.addWidget(self.title_label)

        id_row = QtWidgets.QFormLayout()
        self.id_edit = QtWidgets.QLineEdit()
        self.id_edit.editingFinished.connect(self._on_id_changed)
        id_row.addRow("Node ID", self.id_edit)
        outer.addLayout(id_row)

        # Per-node config export/import (YAML or JSON): the node's registry
        # params as a small self-describing file (node_type + params), so a
        # tuned tag/receiver/sender/channel can be saved, edited, shared and
        # re-applied to another node of the SAME type. Payload/message,
        # energy estimate and sensor settings are deliberately NOT part of
        # it -- those stay editable on the node itself. Import validates
        # type match + per-param types and refuses incompatible files.
        config_row = QtWidgets.QHBoxLayout()
        self.export_config_button = QtWidgets.QPushButton("Export config...")
        self.export_config_button.setToolTip(
            "Save this node's settings (block type + all its parameters) to a "
            "YAML or JSON file -- e.g. to reuse a tuned tag/receiver/channel "
            "later or share it. Payload text, energy estimate and sensor "
            "source are not included.")
        self.export_config_button.clicked.connect(self._on_export_config)
        self.import_config_button = QtWidgets.QPushButton("Import config...")
        self.import_config_button.setToolTip(
            "Load a previously exported config file into THIS node. The file's "
            "block type must match the selected node exactly (a tag_fsk config "
            "only loads onto a tag_fsk node) -- incompatible files are refused. "
            "Parameters missing from the file keep their current values; "
            "unknown keys are ignored with a warning.")
        self.import_config_button.clicked.connect(self._on_import_config)
        config_row.addWidget(self.export_config_button)
        config_row.addWidget(self.import_config_button)
        config_row.addStretch(1)
        outer.addLayout(config_row)

        # Everything below the Node ID -- modulation/payload selectors,
        # the params form, and the ports summary -- lives in ONE
        # scrollable area, not a fixed header above a separately-
        # scrolling params box.
        self.scroll_content = QtWidgets.QWidget()
        self.scroll_layout = QtWidgets.QVBoxLayout(self.scroll_content)
        self.scroll_layout.setContentsMargins(0, 0, 0, 0)

        # Modulation switcher, tag_*/rx_* only (see MODULATION_CHOICES).
        # Separate from params_form: a structural type choice, not a
        # tunable value.
        self.modulation_label = QtWidgets.QLabel("Modulation")
        self.modulation_combo = NoScrollComboBox()
        self.modulation_combo.addItems(MODULATION_CHOICES)
        self._updating_modulation_combo = False
        self.modulation_combo.currentTextChanged.connect(self._on_modulation_changed)
        self.scroll_layout.addWidget(self.modulation_label)
        self.scroll_layout.addWidget(self.modulation_combo)

        # "Show tag wake-up ranges" -- sender-only. Takes effect
        # immediately (CanvasWindow._update_wake_ranges()); state lives
        # on the sender's show_wake_ranges, not persisted across
        # Save/Load -- a view toggle, not backend state. The decode-range
        # ring is a SEPARATE toggle living on the receiver instead (see
        # "Show decode range" in the Decoder/Receiver section below) --
        # it used to be bolted onto this same checkbox, but that put a
        # receiver-side concern (can THIS decoder actually decode it)
        # behind a control that only exists on the sender, which doesn't
        # generalize to a standalone, separately-placed rx at all.
        self.wake_range_checkbox = QtWidgets.QCheckBox("Show tag wake-up ranges")
        self.wake_range_checkbox.setToolTip(
            "Draws one colored ring per tag wired directly to this sender (a forward "
            "edge), centered on the sender, sized by that tag's own Harvesting "
            "Threshold (p_th) against this sender's Tx Power and each edge's own "
            "channel settings (frequency, antenna gains) -- see "
            "CanvasWindow._update_wake_ranges(). Forward leg only: being inside the "
            "ring means that tag CAN receive enough power to turn on, not that it "
            "will decode correctly -- that's the separate, receiver-owned 'Show "
            "decode range' ring (select the receiver, or this reader's own Receiver "
            "Settings section below)."
        )
        self.wake_range_checkbox.toggled.connect(self._on_wake_range_toggled)
        self.scroll_layout.addWidget(self.wake_range_checkbox)
        # Fade margin for this sender's wake-up rings (NodeItem.
        # ring_fade_margin_db); shown/hidden together with the checkbox.
        self.wake_margin_row = QtWidgets.QWidget()
        _wm = QtWidgets.QHBoxLayout(self.wake_margin_row)
        _wm.setContentsMargins(0, 0, 0, 0)
        _wm.addWidget(QtWidgets.QLabel("Wake ring fade margin (dB)"))
        self.wake_margin_spin = NoScrollDoubleSpinBox()
        self.wake_margin_spin.setRange(0.0, 40.0)
        self.wake_margin_spin.setDecimals(1)
        self.wake_margin_spin.setSingleStep(0.5)
        self.wake_margin_spin.setToolTip(
            "Shrinks the ring(s) to leave room for fading: the link must have this many dB to spare.\\n"
            "0 = no margin. Link budgets typically reserve ~6 dB indoors (line of sight) and\\n"
            "~15 dB outdoors (Sheikh 2019, for links that work 95% of the time).\\n"
            "Only changes the ring -- the simulation itself is not affected.")
        self.wake_margin_spin.valueChanged.connect(self._on_wake_margin_changed)
        _wm.addWidget(self.wake_margin_spin, 1)
        self.scroll_layout.addWidget(self.wake_margin_row)

        # Payload mode: "Raw bits" is one hand-typed frame repeated
        # forever; "Text message" frames message_text into fragments
        # and loops the whole thing (message_framer.py). tag_* only.
        self.payload_mode_label = QtWidgets.QLabel("Payload source")
        self.payload_mode_combo = NoScrollComboBox()
        self.payload_mode_combo.addItems(["Raw bits", "Text message", "File"])
        self._updating_payload_mode_combo = False
        self.payload_mode_combo.currentTextChanged.connect(self._on_payload_mode_changed)
        self.scroll_layout.addWidget(self.payload_mode_label)
        self.scroll_layout.addWidget(self.payload_mode_combo)

        self.payload_label = QtWidgets.QLabel("Payload (bits, comma-separated)")
        self.payload_edit = QtWidgets.QLineEdit()
        self.payload_edit.editingFinished.connect(self._on_payload_changed)
        self.scroll_layout.addWidget(self.payload_label)
        self.scroll_layout.addWidget(self.payload_edit)

        # Text mode: message content, bytes per fragment, and a live
        # read-only summary of how that resolves.
        self.message_text_label = QtWidgets.QLabel("Message")
        self.message_text_edit = QtWidgets.QLineEdit()
        self.message_text_edit.editingFinished.connect(self._on_message_text_changed)
        self.scroll_layout.addWidget(self.message_text_label)
        self.scroll_layout.addWidget(self.message_text_edit)

        # File mode: a file picker instead of typed text. Framed the
        # same way as text mode (message_framer.build_fragments_from_
        # bytes()); chunk_bytes/message_info_label below are shared
        # with text mode rather than duplicated.
        self.file_picker_button = QtWidgets.QPushButton("Choose File...")
        self.file_picker_button.clicked.connect(self._on_choose_file_clicked)
        self.file_info_label = QtWidgets.QLabel("")
        self.file_info_label.setWordWrap(True)
        self.file_info_label.setStyleSheet("color: #666666;")
        self.scroll_layout.addWidget(self.file_picker_button)
        self.scroll_layout.addWidget(self.file_info_label)

        self.chunk_bytes_label = QtWidgets.QLabel("Bytes per fragment")
        self.chunk_bytes_spin = NoScrollSpinBox()
        self.chunk_bytes_spin.setRange(1, message_framer.MAX_CHUNK_BYTES)
        self.chunk_bytes_spin.valueChanged.connect(self._on_chunk_bytes_changed)
        self.scroll_layout.addWidget(self.chunk_bytes_label)
        self.scroll_layout.addWidget(self.chunk_bytes_spin)

        self.message_info_label = QtWidgets.QLabel("")
        self.message_info_label.setWordWrap(True)
        self.message_info_label.setStyleSheet("color: #666666;")
        self.scroll_layout.addWidget(self.message_info_label)

        # Preamble is deliberately receiver-side-only -- a tag has no
        # preamble of its own, it transmits whatever its governing
        # receiver's decoder expects. This label shows the tag's actual
        # resolved preamble and where to change it, without a second
        # editable copy that could drift out of sync.
        self.preamble_info_label = QtWidgets.QLabel("")
        self.preamble_info_label.setWordWrap(True)
        # Styled as a standout callout (not the same flat gray as the
        # other info labels around it) -- this is the one place a tag's
        # actual on-air preamble is visible at all, and it was easy to
        # miss sitting among plain helper text. See this method's own
        # docstring for why it's read-only here.
        self.preamble_info_label.setStyleSheet(
            "color: #5c4500; font-weight: 600; padding: 3px 6px; "
            "background-color: #fff3cd; border: 1px solid #ffca28; "
            "border-radius: 4px;"
        )
        self.scroll_layout.addWidget(self.preamble_info_label)

        # Readable replacement for the tag's own (now-disabled, see
        # show_node()'s packet_bits special case) packet_bits param --
        # "how many times the full on-air cycle above repeats inside one
        # wake burst". Persistent (not rebuilt per show_node() call),
        # same reasoning as preamble_info_label just above: both depend
        # on live content state (message/file/chunk_bytes) that can
        # change while a tag's inspector panel stays open. Converted
        # into packet_bits behind the scenes by _update_packets_per_
        # wake_info() -- see NodeItem.packets_per_wake/full_cycle_bits().
        self.packets_per_wake_label = QtWidgets.QLabel("Packets to Send")
        self.packets_per_wake_spin = NoScrollSpinBox()
        self.packets_per_wake_spin.setRange(1, 1000)
        self.packets_per_wake_spin.valueChanged.connect(self._on_packets_per_wake_changed)
        self.scroll_layout.addWidget(self.packets_per_wake_label)
        self.scroll_layout.addWidget(self.packets_per_wake_spin)

        # Tag Loss (dB) -- tag-only, NodeItem.tag_loss_db, see
        # _apply_tag_loss(). Persistent widget like Packets to Send.
        self.tag_loss_label = QtWidgets.QLabel("Tag Loss (dB)")
        self.tag_loss_spin = NoScrollDoubleSpinBox()
        self.tag_loss_spin.setRange(0.0, 60.0)
        self.tag_loss_spin.setDecimals(1)
        self.tag_loss_spin.setSingleStep(0.5)
        self.tag_loss_spin.setSuffix(" dB")
        _tag_loss_tip = (
            "Power lost inside the tag before its reflection leaves the antenna: "
            "switch insertion loss, cables/connectors, antenna mismatch, and for "
            "frequency-shifting tags the conversion loss.\n\n"
            "Shrinks Gamma 0, Gamma 1 and the structural scattering by the SAME "
            "factor (10^(-loss/20)) before they reach the block, so the modulation's "
            "shape (OOK strong/weak, BPSK equal/opposite) is kept and only its size "
            "drops. Your typed Gamma values are not changed. The rings and BER plot "
            "use the same scaled values.\n\n"
            "Leave at 0 if your Gamma values were measured at the antenna port "
            "(they already include these losses).\n"
            "Reference: switch ~1.1 dB + cables ~1.5 dB (Ryu 2026); SSB chip ~15 dB "
            "(Wang 2020); commercial FSK tag ~22.6 dB (Liu 2025).")
        self.tag_loss_label.setToolTip(_tag_loss_tip)
        self.tag_loss_spin.setToolTip(_tag_loss_tip)
        self.tag_loss_spin.valueChanged.connect(self._on_tag_loss_changed)
        self.scroll_layout.addWidget(self.tag_loss_label)
        self.scroll_layout.addWidget(self.tag_loss_spin)

        # Energy model -- tag-only; see _update_energy_info_label().
        # NodeItem attributes, not registry Params, not read by any
        # GNU Radio block (claude/energy-consumption-estimate.md).
        # "Consumed (switching)" is now derived from a real FET/CMOS or
        # BJT switch-device formula (_switch_energy_per_bit_joules()),
        # in real joules -- "Consumed (staying active)" (energy_
        # Sensor source -- analog tags (AM/FM) only. The middleware plays
        # this wave into the tag's Signal_In port (its "sensor"): which
        # wave and how fast it varies. UI-only -- never a registry Param,
        # the GNU Radio tag block never sees it (TopologyMiddleware builds
        # an analog.sig_source_f from it, mapped to 0..1). Hidden for every
        # other node type, same gating as the Energy group.
        self.sensor_group = QtWidgets.QGroupBox("Sensor source")
        sensor_layout = QtWidgets.QVBoxLayout(self.sensor_group)
        self.scroll_layout.addWidget(self.sensor_group)

        self.sensor_mode_label = QtWidgets.QLabel("Wave")
        self.sensor_mode_combo = NoScrollComboBox()
        for _label, _key in (("Sine", "sine"), ("Square", "square"),
                             ("Triangle", "triangle"), ("Constant (mid)", "constant")):
            self.sensor_mode_combo.addItem(_label, _key)
        self.sensor_mode_combo.setToolTip(
            "What the built-in signal generator plays into this tag's sensor "
            "input. The tag's auto-normalizer maps whatever arrives to 0..1, "
            "so the whole wave is always visible. 'Constant' holds the mid "
            "value (a static reading)."
        )
        self.sensor_mode_combo.currentIndexChanged.connect(self._on_sensor_mode_changed)
        sensor_layout.addWidget(self.sensor_mode_label)
        sensor_layout.addWidget(self.sensor_mode_combo)

        self.sensor_hz_label = QtWidgets.QLabel("Frequency (Hz)")
        self.sensor_hz_spin = NoScrollDoubleSpinBox()
        self.sensor_hz_spin.setRange(0.001, 1e6)
        self.sensor_hz_spin.setDecimals(3)
        self.sensor_hz_spin.setSingleStep(0.5)
        self.sensor_hz_spin.setToolTip(
            "How fast the sensor wave varies. Default 1 Hz = one full "
            "0..1..0 sweep per second. (An uploaded/recorded sensor trace "
            "is future work -- today the generator is the sensor.)"
        )
        self.sensor_hz_spin.valueChanged.connect(self._on_sensor_hz_changed)
        sensor_layout.addWidget(self.sensor_hz_label)
        sensor_layout.addWidget(self.sensor_hz_spin)

        # static_rate) is UNCHANGED, still illustrative/uncalibrated
        # "units". Grouped in one QGroupBox so show_node()/show_edge()
        # toggle one widget's visibility instead of every child
        # individually.
        self.energy_group = QtWidgets.QGroupBox("Energy")
        energy_layout = QtWidgets.QVBoxLayout(self.energy_group)
        self.scroll_layout.addWidget(self.energy_group)

        # Switch-technology mode: picks which real switch-device
        # physics the "Consumed (switching)" figure below is derived
        # from (_switch_energy_per_bit_joules()) -- no longer a free-
        # typed constant. "fet": CMOS/FET gate, dynamic C*V^2 switching
        # (bit-value-symmetric, bit-rate-independent). "bjt": bipolar
        # switch held on via a resistive base bias, matching the real
        # Kimionis-thesis tag hardware (duty-cycle- and bit-rate-
        # dependent -- see _switch_energy_per_bit_joules()'s docstring
        # for why these two need different shapes, not just different
        # constants).
        self.energy_mode_label = QtWidgets.QLabel("Switch technology")
        self.energy_mode_combo = NoScrollComboBox()
        self.energy_mode_combo.addItem("FET / CMOS (dynamic C·V²)", "fet")
        self.energy_mode_combo.addItem("BJT (resistive base bias)", "bjt")
        self.energy_mode_combo.setToolTip(
            "Which real switch-device physics the switching-energy figure "
            "below is derived from. FET/CMOS: flat cost per bit, independent "
            "of bit rate. BJT: cost depends on duty cycle and bit rate -- "
            "matches the bipolar transistors (NXP/Agilent/CEL) actually used "
            "in the reference backscatter-tag hardware this model cites."
        )
        self.energy_mode_combo.currentIndexChanged.connect(self._on_energy_mode_changed)
        energy_layout.addWidget(self.energy_mode_label)
        energy_layout.addWidget(self.energy_mode_combo)

        self.energy_vdd_label = QtWidgets.QLabel("Supply voltage Vdd (V)")
        self.energy_vdd_spin = NoScrollDoubleSpinBox()
        self.energy_vdd_spin.setRange(0.01, 1e3)
        self.energy_vdd_spin.setDecimals(3)
        self.energy_vdd_spin.setSingleStep(0.1)
        self.energy_vdd_spin.setToolTip(
            "Shared by both switch-technology modes. Default 3.0V -- the "
            "reference tag's CR2032 coin-cell supply rail."
        )
        self.energy_vdd_spin.valueChanged.connect(self._on_energy_vdd_changed)
        energy_layout.addWidget(self.energy_vdd_label)
        energy_layout.addWidget(self.energy_vdd_spin)

        self.energy_c_gate_label = QtWidgets.QLabel("Gate capacitance C_gate (fF)")
        self.energy_c_gate_spin = NoScrollDoubleSpinBox()
        self.energy_c_gate_spin.setRange(0.0, 1e9)
        self.energy_c_gate_spin.setDecimals(3)
        self.energy_c_gate_spin.setSingleStep(1.0)
        self.energy_c_gate_spin.setToolTip(
            "FET/CMOS mode only. Order-of-magnitude default (15fF, a small-"
            "logic-gate textbook example) -- not pinned to one verified "
            "datasheet. Adjust freely; E_bit = C_gate * Vdd^2."
        )
        self.energy_c_gate_spin.valueChanged.connect(self._on_energy_c_gate_changed)
        energy_layout.addWidget(self.energy_c_gate_label)
        energy_layout.addWidget(self.energy_c_gate_spin)

        self.energy_r_bias_label = QtWidgets.QLabel("Base-bias resistor R_bias (Ω)")
        self.energy_r_bias_spin = NoScrollDoubleSpinBox()
        self.energy_r_bias_spin.setRange(0.01, 1e9)
        self.energy_r_bias_spin.setDecimals(2)
        self.energy_r_bias_spin.setSingleStep(100.0)
        self.energy_r_bias_spin.setToolTip(
            "BJT mode only. Default 2000Ω -- directly from the Kimionis "
            "reference thesis's own measured tag circuit (Fig 3.5)."
        )
        self.energy_r_bias_spin.valueChanged.connect(self._on_energy_r_bias_changed)
        energy_layout.addWidget(self.energy_r_bias_label)
        energy_layout.addWidget(self.energy_r_bias_spin)

        self.energy_duty_cycle_label = QtWidgets.QLabel("Duty cycle (fraction of bit time biased on)")
        self.energy_duty_cycle_spin = NoScrollDoubleSpinBox()
        self.energy_duty_cycle_spin.setRange(0.0, 1.0)
        self.energy_duty_cycle_spin.setDecimals(3)
        self.energy_duty_cycle_spin.setSingleStep(0.05)
        self.energy_duty_cycle_spin.setToolTip(
            "BJT mode only. Default 0.5 -- a documented approximation for "
            "arbitrary data, not derived from this tag's actual transmitted "
            "bit values."
        )
        self.energy_duty_cycle_spin.valueChanged.connect(self._on_energy_duty_cycle_changed)
        energy_layout.addWidget(self.energy_duty_cycle_label)
        energy_layout.addWidget(self.energy_duty_cycle_spin)

        self.energy_static_rate_label = QtWidgets.QLabel("Energy per second (while active)")
        self.energy_static_rate_spin = NoScrollDoubleSpinBox()
        self.energy_static_rate_spin.setRange(0.0, 1e9)
        self.energy_static_rate_spin.setDecimals(4)
        self.energy_static_rate_spin.setSingleStep(0.1)
        self.energy_static_rate_spin.setToolTip(
            "Optional baseline draw for staying active during transmission, "
            "independent of bit count. Defaults to 0."
        )
        self.energy_static_rate_spin.valueChanged.connect(self._on_energy_static_rate_changed)
        energy_layout.addWidget(self.energy_static_rate_label)
        energy_layout.addWidget(self.energy_static_rate_spin)

        # Clear visual break between the two editable inputs above and
        # the read-only computed results below.
        self.energy_result_divider = QtWidgets.QFrame()
        self.energy_result_divider.setFrameShape(QtWidgets.QFrame.Shape.HLine)
        self.energy_result_divider.setFrameShadow(QtWidgets.QFrame.Shadow.Sunken)
        energy_layout.addWidget(self.energy_result_divider)

        # Four computed results (time/switch/static/harvest), each a
        # bold value line + a small grey calculation line underneath.
        # Read-only QLabels, not line edits.
        self._energy_result_rows = []
        for attr_prefix in ("time", "switch", "static", "harvest"):
            value_label = QtWidgets.QLabel("")
            value_label.setStyleSheet("font-weight: bold; font-size: 11pt;")
            value_label.setWordWrap(True)
            desc_label = QtWidgets.QLabel("")
            desc_label.setStyleSheet("color: #888888; font-size: 8pt;")
            desc_label.setWordWrap(True)
            energy_layout.addWidget(value_label)
            energy_layout.addWidget(desc_label)
            setattr(self, f"energy_{attr_prefix}_value_label", value_label)
            setattr(self, f"energy_{attr_prefix}_desc_label", desc_label)
            self._energy_result_rows.append((value_label, desc_label))

        # Advanced toggle hides every row whose registry Param has
        # basic=False, driven by Param.basic (registry.py), not a
        # hardcoded field list. self.advanced_toggle_button is NOT
        # created here -- it's a row INSIDE params_form (see
        # _insert_advanced_toggle_row()), rebuilt fresh on every form
        # rebuild same as every other param widget; self._show_advanced
        # is the state that actually survives rebuilds.
        self.params_form_widget = QtWidgets.QWidget()
        self.params_form = QtWidgets.QFormLayout(self.params_form_widget)
        # Label above field (WrapAllRows), not side-by-side -- long
        # labels with a fixed panel width used to push edit boxes out
        # of view, requiring horizontal scroll.
        self.params_form.setRowWrapPolicy(QtWidgets.QFormLayout.RowWrapPolicy.WrapAllRows)
        self.params_form.setFieldGrowthPolicy(
            QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        # params_form_widget is a plain child of scroll_layout -- scrolls
        # together with the selectors above in one scroll area.
        self.scroll_layout.addWidget(self.params_form_widget)

        self.ports_label = QtWidgets.QLabel("")
        self.ports_label.setWordWrap(True)
        self.scroll_layout.addWidget(self.ports_label)

        # "View signal" checkboxes, one per output port shown. Ticking
        # one only records intent (node_item.signal_probe_ports); the
        # tap connects once at Start, before mw.start() launches it
        # (CanvasWindow._open_pending_signal_views()) -- tapping a
        # running flowgraph mid-run visibly froze the sim. Rebuilt per
        # selection like params_form. Disabled while running (see
        # _update_signal_checkboxes_enabled()).
        self.signal_checks_widget = QtWidgets.QWidget()
        self.signal_checks_layout = QtWidgets.QVBoxLayout(self.signal_checks_widget)
        self.signal_checks_layout.setContentsMargins(0, 0, 0, 0)
        self.scroll_layout.addWidget(self.signal_checks_widget)
        self._signal_checks = []  # (checkbox, probe_owner, port_name) triples

        self.scroll_layout.addStretch(1)

        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.scroll_content)
        outer.addWidget(scroll, 1)

        self.setEnabled(False)

    def _config_target(self):
        """What Export/Import config act on: the selected node's
        (type_name, params) or, when a channel edge is selected, the
        edge's channel_params under the pseudo-type "channel". None when
        there's nothing applicable (nothing selected, or an old-layout
        plain edge with no channel settings)."""
        if self.current_node is not None:
            return self.current_node.type_name, self.current_node.params, "node"
        if (self.current_edge is not None
                and self.current_edge.channel_params is not None):
            return "channel", self.current_edge.channel_params, "edge"
        return None

    def _on_export_config(self):
        target = self._config_target()
        if target is None:
            QtWidgets.QMessageBox.information(
                self, "Export config", "Select a node (or a channel arrow) first.")
            return
        type_name, params, _kind = target
        path, chosen_filter = QtWidgets.QFileDialog.getSaveFileName(
            self, "Export config", f"{type_name}_config.yaml",
            "YAML (*.yaml *.yml);;JSON (*.json)")
        if not path:
            return
        if not path.endswith((".yaml", ".yml", ".json")):
            path += ".json" if "JSON" in chosen_filter else ".yaml"
        try:
            _write_node_config(path, type_name, dict(params))
        except (OSError, ValueError) as e:
            QtWidgets.QMessageBox.warning(self, "Export config", str(e))
            return
        self.window.status.showMessage(f"Config exported to {path}", 5000)

    def _on_import_config(self):
        target = self._config_target()
        if target is None:
            QtWidgets.QMessageBox.information(
                self, "Import config", "Select a node (or a channel arrow) first.")
            return
        type_name, params, kind = target
        path, _selected = QtWidgets.QFileDialog.getOpenFileName(
            self, "Import config", "",
            "Configs (*.yaml *.yml *.json);;All files (*)")
        if not path:
            return
        try:
            file_type, raw_params = _read_node_config(path)
        except ValueError as e:
            QtWidgets.QMessageBox.warning(self, "Import config", str(e))
            return
        if file_type != type_name:
            QtWidgets.QMessageBox.warning(
                self, "Import config",
                f"Incompatible config: the file is for '{file_type}', but the "
                f"selected {'node' if kind == 'node' else 'channel'} is "
                f"'{type_name}'.\n\nConfigs only load onto the exact same block "
                "type -- use the modulation selector to convert a node first.")
            return
        clean, warnings, errors = _validate_config_params(type_name, raw_params)
        if errors:
            QtWidgets.QMessageBox.warning(
                self, "Import config",
                "Nothing was applied -- fix these values and retry:\n\n"
                + "\n".join(errors))
            return
        params.update(clean)
        # A typed channel distance normally moves the downstream node (see
        # set_channel_edge_distance) -- an imported one should behave the
        # same way so the canvas doesn't silently disagree with the value.
        if kind == "edge" and "distance" in clean:
            self.window.set_channel_edge_distance(self.current_edge,
                                                  float(clean["distance"]))
        # Refresh the panel so the imported values are visible immediately.
        if kind == "node":
            self.show_node(self.current_node)
        else:
            self.show_edge(self.current_edge)
        msg = (f"Applied {len(clean)} parameter(s) from "
               f"{os.path.basename(path)}")
        if warnings:
            msg += " -- skipped: " + "; ".join(warnings)
        self.window.status.showMessage(msg, 9000)

    def show_node(self, node_item):
        # A reader's hidden rx half is never scene-added, so node_item
        # can only ever be the sender half in practice -- the
        # startswith("rx_") branch below is defensive/dead but kept as
        # cheap insurance. node_item is normalized to the sender half
        # here so everything below can treat it as an ordinary sender,
        # with reader_rx_item tracked separately for the modulation
        # combo and "Receiver (this reader)" section.
        reader_rx_item = None
        if node_item is not None and node_item.type_name.startswith("tag_"):
            # show the Tari this tag will actually use (copied from its sender)
            self.window._sync_tag_tari_from_senders()
        if node_item is not None and node_item.reader_partner is not None:
            if node_item.type_name.startswith("rx_"):
                node_item = node_item.reader_partner
            reader_rx_item = node_item.reader_partner

        self.current_node = node_item
        self.current_edge = None
        self._clear_params_form()
        self._clear_signal_checks()

        if node_item is None:
            self.setEnabled(False)
            self.title_label.setText("No node selected")
            self.id_edit.setText("")
            self.id_edit.setEnabled(True)
            self.modulation_label.setVisible(False)
            self.modulation_combo.setVisible(False)
            self.wake_range_checkbox.setVisible(False)
            self.wake_margin_row.setVisible(False)
            self._wake_range_owner = None
            self._decode_range_owner = None
            self.payload_mode_label.setVisible(False)
            self.payload_mode_combo.setVisible(False)
            self.payload_label.setVisible(True)
            self.payload_edit.setVisible(True)
            self.payload_edit.setText("")
            self.message_text_label.setVisible(False)
            self.message_text_edit.setVisible(False)
            self.file_picker_button.setVisible(False)
            self.file_info_label.setVisible(False)
            self.chunk_bytes_label.setVisible(False)
            self.chunk_bytes_spin.setVisible(False)
            self.message_info_label.setVisible(False)
            self.preamble_info_label.setVisible(False)
            self.packets_per_wake_label.setVisible(False)
            self.packets_per_wake_spin.setVisible(False)
            self.tag_loss_label.setVisible(False)
            self.tag_loss_spin.setVisible(False)
            self.energy_group.setVisible(False)
            self.sensor_group.setVisible(False)
            self.ports_label.setText("")
            return

        self.setEnabled(True)
        self.id_edit.setEnabled(True)
        self.title_label.setText(
            f"{node_item.type_name}  (combined reader -- rx: {reader_rx_item.type_name})"
            if reader_rx_item is not None else node_item.type_name)
        self.id_edit.setText(node_item.node_id)

        # Modulation selector: "a selector to choose the modulation
        # technique for the RX" was the original ask, verbatim -- for a
        # reader that's the hidden rx's own type, never node_item's own
        # (node_item is the sender here, and TYPE_TO_MODULATION has no
        # "sender" entry at all). Unaffected for a plain standalone
        # tag_*/rx_* node, where reader_rx_item is just None.
        modulation_source = reader_rx_item if reader_rx_item is not None else node_item
        modulation = TYPE_TO_MODULATION.get(modulation_source.type_name)
        show_modulation = modulation is not None
        self.modulation_label.setVisible(show_modulation)
        self.modulation_combo.setVisible(show_modulation)
        if show_modulation:
            self._updating_modulation_combo = True
            idx = self.modulation_combo.findText(modulation)
            if idx >= 0:
                self.modulation_combo.setCurrentIndex(idx)
            self._updating_modulation_combo = False

        # "Show tag wake-up ranges" lives conceptually on a SENDER
        # (show_wake_ranges, see that checkbox's own comment) -- node_
        # item IS always the sender half now, whether standalone or a
        # reader's visible half (see the normalization at the top of
        # this method), so this no longer needs a separate reader case
        # at all: it's just "is this a sender", full stop.
        is_sender = node_item.type_name == "sender"
        self._wake_range_owner = node_item if is_sender else None
        show_wake_range_ui = is_sender
        self.wake_range_checkbox.setVisible(show_wake_range_ui)
        self.wake_margin_row.setVisible(show_wake_range_ui)
        if show_wake_range_ui:
            self.wake_range_checkbox.blockSignals(True)
            self.wake_range_checkbox.setChecked(self._wake_range_owner.show_wake_ranges)
            self.wake_range_checkbox.blockSignals(False)
            self.wake_margin_spin.blockSignals(True)
            self.wake_margin_spin.setValue(float(self._wake_range_owner.ring_fade_margin_db or 0.0))
            self.wake_margin_spin.blockSignals(False)

        # "Show decode range" lives on the RECEIVER, not the sender --
        # see the dynamic row built in the standalone-rx "Decoder (this
        # receiver)" section and the reader's "Receiver Settings (this
        # reader)" section below, both of which set
        # self._decode_range_owner themselves right before building it.
        # Defaulted to None here so a node type that's neither (a tag_*,
        # a plain sender with no reader_partner) correctly shows nothing.
        self._decode_range_owner = None

        is_tag = node_item.payload is not None
        is_raw_mode = is_tag and node_item.payload_mode == "raw"
        is_text_mode = is_tag and node_item.payload_mode == "text"
        is_file_mode = is_tag and node_item.payload_mode == "file"
        # chunk_bytes/message_info_label are shared between text and
        # file mode -- "how many bytes per fragment" and "how many
        # fragments does this resolve to" mean exactly the same thing
        # either way, see message_framer.build_fragments_from_bytes().
        is_framed_mode = is_text_mode or is_file_mode

        self.payload_mode_label.setVisible(is_tag)
        self.payload_mode_combo.setVisible(is_tag)
        if is_tag:
            self._updating_payload_mode_combo = True
            idx = self.payload_mode_combo.findText(
                "File" if is_file_mode else "Text message" if is_text_mode else "Raw bits")
            if idx >= 0:
                self.payload_mode_combo.setCurrentIndex(idx)
            self._updating_payload_mode_combo = False

        self.payload_label.setVisible(is_raw_mode)
        self.payload_edit.setVisible(is_raw_mode)
        if is_raw_mode:
            self.payload_edit.setText(",".join(str(b) for b in node_item.payload))

        self.message_text_label.setVisible(is_text_mode)
        self.message_text_edit.setVisible(is_text_mode)
        if is_text_mode:
            self.message_text_edit.setText(node_item.message_text)

        self.file_picker_button.setVisible(is_file_mode)
        self.file_info_label.setVisible(is_file_mode)
        if is_file_mode:
            self._update_file_info_label()

        self.chunk_bytes_label.setVisible(is_framed_mode)
        self.chunk_bytes_spin.setVisible(is_framed_mode)
        self.message_info_label.setVisible(is_framed_mode)
        if is_framed_mode:
            self.chunk_bytes_spin.blockSignals(True)
            self.chunk_bytes_spin.setValue(node_item.chunk_bytes)
            self.chunk_bytes_spin.blockSignals(False)
            self._update_message_info_label()

        self.preamble_info_label.setVisible(is_tag)
        if is_tag:
            self._update_preamble_info_label(node_item)

        self.packets_per_wake_label.setVisible(is_tag)
        self.packets_per_wake_spin.setVisible(is_tag)
        if is_tag:
            # Before the generic params loop below builds the (now-
            # disabled) packet_bits widget -- self.param_widgets is
            # already the fresh, empty dict by this point (see
            # _clear_params_form(), called at the very top of this
            # method), so this only writes into node_item.params; the
            # widget itself picks up the freshly-derived value when the
            # loop creates it from node_item.params.get("packet_bits", ...).
            self._update_packets_per_wake_info(node_item)

        self.tag_loss_label.setVisible(is_tag)
        self.tag_loss_spin.setVisible(is_tag)
        if is_tag:
            self.tag_loss_spin.blockSignals(True)
            self.tag_loss_spin.setValue(float(node_item.tag_loss_db or 0.0))
            self.tag_loss_spin.blockSignals(False)

        self.energy_group.setVisible(is_tag)
        if is_tag:
            mode_idx = self.energy_mode_combo.findData(node_item.energy_switch_mode)
            self.energy_mode_combo.blockSignals(True)
            self.energy_mode_combo.setCurrentIndex(mode_idx if mode_idx >= 0 else 0)
            self.energy_mode_combo.blockSignals(False)

            self.energy_vdd_spin.blockSignals(True)
            self.energy_vdd_spin.setValue(node_item.energy_vdd)
            self.energy_vdd_spin.blockSignals(False)
            self.energy_c_gate_spin.blockSignals(True)
            self.energy_c_gate_spin.setValue(node_item.energy_c_gate_fF)
            self.energy_c_gate_spin.blockSignals(False)
            self.energy_r_bias_spin.blockSignals(True)
            self.energy_r_bias_spin.setValue(node_item.energy_r_bias_ohm)
            self.energy_r_bias_spin.blockSignals(False)
            self.energy_duty_cycle_spin.blockSignals(True)
            self.energy_duty_cycle_spin.setValue(node_item.energy_duty_cycle)
            self.energy_duty_cycle_spin.blockSignals(False)

            self.energy_static_rate_spin.blockSignals(True)
            self.energy_static_rate_spin.setValue(node_item.energy_static_rate)
            self.energy_static_rate_spin.blockSignals(False)

            self._update_energy_mode_visibility(node_item.energy_switch_mode)
            self._update_energy_info_label()

        # Sensor source -- analog tags only (AM/FM). Seeded from the node,
        # written straight back to it by the two handlers.
        show_sensor = node_item.analog_sensor_mode is not None
        self.sensor_group.setVisible(show_sensor)
        if show_sensor:
            self._updating_sensor_combo = True
            idx = self.sensor_mode_combo.findData(node_item.analog_sensor_mode)
            if idx >= 0:
                self.sensor_mode_combo.setCurrentIndex(idx)
            self._updating_sensor_combo = False
            self.sensor_hz_spin.blockSignals(True)
            self.sensor_hz_spin.setValue(float(node_item.analog_sensor_hz or 1.0))
            self.sensor_hz_spin.blockSignals(False)
            is_const = node_item.analog_sensor_mode == "constant"
            self.sensor_hz_label.setEnabled(not is_const)
            self.sensor_hz_spin.setEnabled(not is_const)

        # Recompute decoder config before building the params form, so
        # the panel never shows a stale placement-time default.
        # notify=False: this call IS the refresh, must not retrigger
        # show_node(). For a reader, redirected to the hidden rx
        # (node_item is the sender; its decoder_params is always None).
        decoder_sync_target = reader_rx_item if reader_rx_item is not None else node_item
        if decoder_sync_target.decoder_params is not None:
            self.window._sync_decoder_params(
                decoder_sync_target, self.window._find_upstream_tags(decoder_sync_target),
                notify=False)

        nt = registry.NODE_TYPES[node_item.type_name]
        # "Transmission Settings" header, reader-only -- a plain
        # standalone sender has nothing to separate its params from, so
        # it keeps the header-less look. Modulation combo/wake-range
        # tick/Gated Mode stay at the top either way.
        if reader_rx_item is not None:
            self._add_section_header("Transmission Settings")
        # Toggle lands right before the first advanced (basic=False)
        # row, same as every other param -- enable_gated included,
        # since the registry now marks it basic=False everywhere it
        # appears. Types without any advanced params at all (none
        # currently) would fall back to the trailing insert below.
        advanced_toggle_inserted = False
        for p in nt.params:
            # Sample rate lives ONLY in the toolbar's global box (stamped
            # onto every block at Start) -- never shown per block.
            if p.name in ("samp_rate", "samp_rate_c1", "samp_rate_send"):
                continue
            # si_enable/si_isolation_db used to be hidden on a standalone
            # rx; now shown (LEAK_TOOLTIPS explains what they mean there).
            widget = self._make_param_widget(p.name, node_item.params.get(p.name, p.default))
            if p.name in LEAK_TOOLTIPS:
                widget.setToolTip(LEAK_TOOLTIPS[p.name])
            _shape_special_widget(p.name, widget)
            if p.name == "tari" and node_item.type_name.startswith("tag_"):
                widget.setEnabled(False)
                widget.setToolTip(
                    "Tari = the length of one short symbol in the reader's command (µs).\n"
                    "The tag needs the same value as its sender to read the command,\n"
                    "so it is copied from the sender/reader wired to this tag at every\n"
                    "Start -- change Tari on the sender instead.")
            if p.name == "packet_bits" and node_item.payload is not None:
                # Derived now from the readable "Packets to Send" field
                # above (NodeItem.packets_per_wake/full_cycle_bits(), see
                # _update_packets_per_wake_info()) instead of hand-typed
                # directly -- same "disable + explain" convention as
                # bit_rate/samp_rate in the decoder section below, and
                # for the same reason: a value typed here would silently
                # stop matching what plan_topology() actually puts on
                # the wire the next time the message/preamble changes.
                widget.setEnabled(False)
                widget.setToolTip(
                    "Derived automatically from 'Packets to Send' above (one "
                    "full preamble+payload cycle's bit length, repeated that "
                    "many times) -- edit Packets to Send instead of this field."
                )
            if p.name == "enable_gated":
                # Same placement rule as every other param (not p.basic
                # decides basic vs. advanced) -- just with the inline
                # label-beside-checkbox layout instead of _add_param_row's
                # label-above-field. basic=False (the current registry
                # default for this param): toggle goes in BEFORE the row,
                # and the row starts hidden/shown with the toggle, like
                # any other advanced field. basic=True (kept for any
                # future param that wants this inline style while staying
                # always-visible): preserves the original behaviour of
                # forcing the toggle immediately after it.
                if not advanced_toggle_inserted and not p.basic:
                    self._insert_advanced_toggle_row()
                    advanced_toggle_inserted = True
                self._add_inline_checkbox_row(p.label or p.name, widget, not p.basic)
                self.param_widgets[p.name] = widget
                if p.basic and not advanced_toggle_inserted:
                    self._insert_advanced_toggle_row()
                    advanced_toggle_inserted = True
                continue
            if not advanced_toggle_inserted and not p.basic:
                self._insert_advanced_toggle_row()
                advanced_toggle_inserted = True
            if p.name == "avg_len" and getattr(node_item, "avg_len_auto", None) is not None:
                self._add_avg_auto_row(node_item, widget, not p.basic)
            self._add_param_row(p.label or p.name, widget, not p.basic)
            self.param_widgets[p.name] = widget
        if not advanced_toggle_inserted:
            self._insert_advanced_toggle_row()

        # Decoder settings, standalone rx_* only in this block (a
        # reader's decoder settings live in the "Receiver (this reader)"
        # section below, reusing this same per-param logic against
        # reader_rx_item). bit_rate/samp_rate stay disabled -- always
        # derived by scene_to_topology(), a wrong value here would be a
        # lie, not just unused.
        # dnt is defined unconditionally since both the standalone-rx
        # block and the reader's decoder block below need it.
        dnt = registry.NODE_TYPES["packet_hex_decoder"]
        if node_item.decoder_params is not None:
            self.params_form.addRow(QtWidgets.QLabel("<b>Decoder (this receiver)</b>"))
            for p in dnt.params:
                # FM0/Miller carry their own payload_len/preamble
                # (registry.py). Skip showing them again here -- the
                # receiver's own params section is the single editable
                # copy, mirrored into decoder_params by
                # _sync_decoder_params. OOK/BPSK have no such params, so
                # nothing is redundant for them.
                if p.name == "payload_len_bits" and "payload_len" in node_item.params:
                    continue
                if p.name == "preamble" and "preamble" in node_item.params:
                    continue
                widget = make_param_widget(
                    p.name, node_item.decoder_params.get(p.name, p.default),
                    self._on_decoder_param_changed)
                if p.name in ("bit_rate", "samp_rate"):
                    widget.setEnabled(False)
                    widget.setToolTip(
                        "Derived automatically for this receiver (see "
                        "scene_to_topology()'s decoder auto-wiring) -- OOK/BPSK and "
                        "FM0/Miller need different values here, so it's not something "
                        "to set by hand. Edit bit rate on the tag or this receiver "
                        "itself instead."
                    )
                elif p.name == "accept_inverted":
                    widget.setToolTip(_ACCEPT_INVERTED_TOOLTIP)
                elif p.name == "preamble":
                    widget.setToolTip(
                        "What this receiver's decoder hunts for, AND what every "
                        "upstream tag actually transmits -- plan_topology() resolves "
                        "each tag's preamble by walking forward to its own receiver's "
                        "decoder, so editing it here changes both sides of the match "
                        "consistently (used to be a fixed, hardcoded value ignored by "
                        "this field -- fixed now, see plan_topology()'s docstring)."
                    )
                elif p.name == "payload_len_bits":
                    widget.setToolTip(_PAYLOAD_LEN_BITS_TOOLTIP)
                self._add_param_row(p.label or p.name, widget, not p.basic)
                self.decoder_param_widgets[p.name] = widget

            # Decode-range ring controls -- receiver-owned (see
            # NodeItem.__init__'s show_decode_range comment), so they
            # belong in THIS receiver's own section, not the sender's.
            self._add_decode_range_controls(node_item)

        # "Receiver Settings (this reader)" -- the hidden rx half,
        # rendered as its own section with a divider (_add_section_
        # header()) to stay visually separate from "Transmission
        # Settings" above. Includes si_enable/si_isolation_db
        # unconditionally (unlike a standalone rx) -- this IS the
        # monostatic case SI cancellation is for. Same registry loop as
        # above, writing into reader_rx_item.params, reusing the one
        # Advanced toggle already inserted rather than adding a second.
        if reader_rx_item is not None:
            self._add_section_header("Receiver Settings (this reader)")
            rnt = registry.NODE_TYPES[reader_rx_item.type_name]
            for p in rnt.params:
                if p.name in ("samp_rate", "samp_rate_c1", "samp_rate_send"):
                    continue  # global-only, see show_node's params loop
                widget = make_param_widget(
                    p.name, reader_rx_item.params.get(p.name, p.default),
                    self._on_reader_rx_param_changed)
                if p.name in LEAK_TOOLTIPS:
                    widget.setToolTip(LEAK_TOOLTIPS[p.name])
                _shape_special_widget(p.name, widget)
                if p.name == "avg_len" and getattr(reader_rx_item, "avg_len_auto", None) is not None:
                    self._add_avg_auto_row(reader_rx_item, widget, not p.basic)
                self._add_param_row(p.label or p.name, widget, not p.basic)
                self.reader_rx_param_widgets[p.name] = widget

            # This reader's own decoder settings -- same per-param logic
            # as the standalone-rx "Decoder (this receiver)" block above
            # (bit_rate/samp_rate disabled, FM0/Miller's own payload_len/
            # preamble deduped against reader_rx_item.params instead of
            # node_item's), just targeting the hidden rx and writing
            # through _on_reader_decoder_param_changed instead.
            if reader_rx_item.decoder_params is not None:
                self.params_form.addRow(QtWidgets.QLabel("<b>Decoder (this reader's receiver)</b>"))
                for p in dnt.params:
                    if p.name == "payload_len_bits" and "payload_len" in reader_rx_item.params:
                        continue
                    if p.name == "preamble" and "preamble" in reader_rx_item.params:
                        continue
                    widget = make_param_widget(
                        p.name, reader_rx_item.decoder_params.get(p.name, p.default),
                        self._on_reader_decoder_param_changed)
                    if p.name in ("bit_rate", "samp_rate"):
                        widget.setEnabled(False)
                        widget.setToolTip(
                            "Derived automatically for this receiver (see "
                            "scene_to_topology()'s decoder auto-wiring) -- OOK/BPSK and "
                            "FM0/Miller need different values here, so it's not something "
                            "to set by hand. Edit bit rate on the tag or this reader's "
                            "receiver section above instead."
                        )
                    elif p.name == "preamble":
                        widget.setToolTip(
                            "What this receiver's decoder hunts for, AND what every "
                            "upstream tag actually transmits -- plan_topology() resolves "
                            "each tag's preamble by walking forward to its own receiver's "
                            "decoder, so editing it here changes both sides of the match "
                            "consistently."
                        )
                    elif p.name == "payload_len_bits":
                        widget.setToolTip(_PAYLOAD_LEN_BITS_TOOLTIP)
                    self._add_param_row(p.label or p.name, widget, not p.basic)
                    self.reader_decoder_param_widgets[p.name] = widget

            # Decode-range ring controls for this reader's hidden rx
            # half -- same helper as the standalone-rx case above, just
            # targeting reader_rx_item instead of node_item.
            self._add_decode_range_controls(reader_rx_item)

        port_descriptions = ", ".join(f"{p.name} ({p.direction}/{p.dtype})" for p in nt.ports)
        if reader_rx_item is not None:
            rx_port_descriptions = ", ".join(
                f"{p.name} ({p.direction}/{p.dtype})" for p in registry.NODE_TYPES[reader_rx_item.type_name].ports)
            self.ports_label.setText(
                f"Ports (this block): {port_descriptions}\n"
                f"Ports (hidden receiver): {rx_port_descriptions}")
        else:
            self.ports_label.setText(f"Ports: {port_descriptions}")

        self._add_signal_checkboxes_for(node_item.type_name, node_item, node_item.node_id)
        if reader_rx_item is not None:
            # So "View signal: Data_Out" (the decoded bitstream) is still
            # reachable for a reader, same as it always was when the rx
            # itself used to be the visible half -- this is the one
            # capability that would otherwise quietly disappear by only
            # ever building checkboxes for node_item's own ports.
            self._add_signal_checkboxes_for(
                reader_rx_item.type_name, reader_rx_item, reader_rx_item.node_id)

    def show_edge(self, edge_item):
        """The per-tag channel on a sender->tag_* or tag_*->rx_* edge
        (EdgeItem.role/channel_params), shown in this same Block panel
        instead of a separate tab."""
        self.current_node = None
        self.current_edge = edge_item
        self._clear_params_form()
        self._clear_signal_checks()

        self.setEnabled(True)
        role_text = ("Forward (sender -> tag)" if edge_item.role == "forward"
                     else "Return (tag -> receiver)")
        self.title_label.setText(f"channel -- {role_text}")
        self.id_edit.setText(f"{edge_item.from_node.node_id}  →  {edge_item.to_node.node_id}")
        self.id_edit.setEnabled(False)  # identified by its endpoints, not renamed
        self.modulation_label.setVisible(False)
        self.modulation_combo.setVisible(False)
        self.wake_range_checkbox.setVisible(False)
        self.wake_margin_row.setVisible(False)
        self._wake_range_owner = None
        self._decode_range_owner = None
        self.payload_mode_label.setVisible(False)
        self.payload_mode_combo.setVisible(False)
        self.payload_label.setVisible(False)
        self.payload_edit.setVisible(False)
        self.message_text_label.setVisible(False)
        self.message_text_edit.setVisible(False)
        self.file_picker_button.setVisible(False)
        self.file_info_label.setVisible(False)
        self.chunk_bytes_label.setVisible(False)
        self.chunk_bytes_spin.setVisible(False)
        self.message_info_label.setVisible(False)
        self.preamble_info_label.setVisible(False)
        self.packets_per_wake_label.setVisible(False)
        self.packets_per_wake_spin.setVisible(False)
        self.tag_loss_label.setVisible(False)
        self.tag_loss_spin.setVisible(False)
        self.energy_group.setVisible(False)
        self.sensor_group.setVisible(False)

        ch_nt = registry.NODE_TYPES["channel"]
        # channel has no "enable_gated" row -- always the generic rule,
        # right before the first basic=False row (see the matching
        # comment in show_node()).
        advanced_toggle_inserted = False
        for p in ch_nt.params:
            widget = make_param_widget(
                p.name, edge_item.channel_params.get(p.name, p.default),
                self._on_channel_param_changed)
            if p.name in LEAK_TOOLTIPS:
                widget.setToolTip(LEAK_TOOLTIPS[p.name])
            _shape_special_widget(p.name, widget)
            if not advanced_toggle_inserted and not p.basic:
                self._insert_advanced_toggle_row()
                advanced_toggle_inserted = True
            self._add_param_row(p.label or p.name, widget, not p.basic)
            self.param_widgets[p.name] = widget
        if not advanced_toggle_inserted:
            self._insert_advanced_toggle_row()
        self._update_fading_field_states()

        # "Max noise (from receiver spec)" helper -- translates a
        # receiver's datasheet sensitivity into the MOST noise (over the
        # sim's 2 MHz window) that receiver can tolerate. It's a
        # capability bound, NOT a prediction of this channel's noise:
        # real channels can be quieter (that's your link margin) or
        # noisier (the link fails). Type any value you like -- the
        # helper only suggests the limit. (Also: a data rate is not a
        # noise bandwidth -- datasheet-to-sim-translation-guide.md §2.)
        sens_box = QtWidgets.QGroupBox("Max noise (from receiver spec)")
        sens_form = QtWidgets.QFormLayout(sens_box)
        self.sens_dbm_spin = NoScrollDoubleSpinBox()
        self.sens_dbm_spin.setRange(-150.0, 0.0)
        self.sens_dbm_spin.setDecimals(1)
        self.sens_dbm_spin.setSuffix(" dBm")
        self.sens_dbm_spin.setToolTip(
            "The receiving device's sensitivity (weakest signal it can still "
            "decode), from its datasheet or a paper.")
        sens_form.addRow("Sensitivity", self.sens_dbm_spin)
        self.sens_bw_spin = NoScrollDoubleSpinBox()
        self.sens_bw_spin.setRange(0.1, 10000.0)
        self.sens_bw_spin.setDecimals(1)
        self.sens_bw_spin.setSuffix(" kHz")
        self.sens_bw_spin.setToolTip(
            "The receiving device's actual listening bandwidth in kHz -- its "
            "datasheet minimum filter or configured capture bandwidth, NOT a "
            "data rate. (e.g. CC1310 ~2-4 kHz; CC2500 minimum ~14 kHz.)")
        sens_form.addRow("Bandwidth", self.sens_bw_spin)
        sens_apply = QtWidgets.QPushButton("Set Noise to this limit")
        sens_apply.setToolTip(
            "Fill the Noise field with the most noise this receiver tolerates: "
            "noise = sensitivity + 10·log10(2 MHz / BW). The field updates "
            "immediately and stays freely editable -- quieter gives margin, "
            "noisier breaks the link.")
        sens_apply.clicked.connect(self._on_sensitivity_to_noise)
        sens_form.addRow(sens_apply)
        # Prefill from what the Noise field currently implies (reverse of
        # the forward conversion, at a 14 kHz reference bandwidth), so the
        # two numbers always describe the CURRENT setting.
        self._sens_edge = edge_item
        cur_raw = edge_item.channel_params.get("noise_volt_c1")
        if cur_raw:
            cur_dbm = units.raw_to_dbm("noise_volt_c1", float(cur_raw))
            self.sens_dbm_spin.setValue(cur_dbm - 10.0 * math.log10(
                SAMP_RATE / (self.sens_bw_spin.value() * 1e3)))
        self.params_form.addRow(sens_box)

        # Polarization loss: UI-only link setting (POL_LOSS_KEY), shown
        # with the other advanced antenna settings.
        pol_spin = NoScrollDoubleSpinBox()
        pol_spin.setRange(0.0, 40.0)
        pol_spin.setSingleStep(0.5)
        pol_spin.setDecimals(1)
        pol_spin.setSuffix(" dB")
        pol_spin.setValue(float(edge_item.channel_params.get(POL_LOSS_KEY, 0.0) or 0.0))
        pol_spin.setToolTip(
            "Loss from the two antennas on this link not being lined up (polarization\n"
            "mismatch). 0 = perfectly aligned (the old behaviour).\n"
            "Typical: circular reader antenna + linear tag antenna = ~3 dB, whichever\n"
            "way the tag faces; link-budget papers use 2.2 dB per link (Sheikh 2019).\n"
            "Tilted or crossed linear antennas can lose much more.\n"
            "Acts like lowering this link's antenna gain by the same amount: the channel\n"
            "block, the range rings and the energy estimate all use (gains - this).\n"
            "On a reader it applies to both directions (same antennas).")
        pol_spin.valueChanged.connect(lambda v: self._on_channel_param_changed(POL_LOSS_KEY, float(v)))
        self._add_param_row("Polarization Loss (dB)", pol_spin, True)
        self.param_widgets[POL_LOSS_KEY] = pol_spin

        # Interference_In is deliberately not surfaced at all -- nothing
        # wires it on a per-edge channel (TopologyMiddleware zero-sources
        # any channel's unconnected Interference_In automatically, see
        # plan_topology()'s own docstring), so there's nothing here to
        # click or connect for it.
        self.ports_label.setText(
            "This channel's Interference_In is left unconnected (silently "
            "zero-sourced) -- nothing to wire for it here."
        )

        # live_channel_id is only assigned by scene_to_topology() (i.e.
        # once Validate/Start has actually run) -- doesn't matter here,
        # unlike the old button version: ticking this checkbox just
        # records intent on edge_item.signal_probe_ports, and
        # CanvasWindow._open_pending_signal_views() reads
        # edge_item.live_channel_id fresh, AFTER the next
        # scene_to_topology() call, not whatever stale value this show_
        # edge() call happened to see.
        self._add_signal_checkboxes_for("channel", edge_item, "channel")

    def _on_sensitivity_to_noise(self):
        """Sensitivity (dBm) + bandwidth (kHz) -> channel noise_volt_c1
        (dBm over the sim's 2 MHz window), written through the same
        _on_channel_param_changed path a hand edit uses (reader-shadow
        mirroring included). Rebuilds the panel afterwards so the Noise
        field SHOWES the new value immediately, and re-fills these two
        spins with what the new setting implies (reverse conversion)."""
        sens_dbm = self.sens_dbm_spin.value()
        bw_hz = self.sens_bw_spin.value() * 1e3
        noise_dbm = sens_dbm + 10.0 * math.log10(SAMP_RATE / bw_hz)
        self._on_channel_param_changed("noise_volt_c1",
                                       units.dbm_to_raw("noise_volt_c1", noise_dbm))
        if self.current_edge is not None:
            self.show_edge(self.current_edge)  # Noise field now shows it
        self.window.status.showMessage(
            f"Max tolerable noise for this receiver: {noise_dbm:.1f} dBm "
            f"(from {sens_dbm:g} dBm in {bw_hz / 1e3:g} kHz) -- the Noise "
            "field is set to it and stays freely editable: quieter = margin, "
            "noisier = link starts failing.", 10000)

    def refresh_after_run_state_change(self):
        """Called from CanvasWindow.on_start()/on_stop() -- re-shows
        whatever node or edge is currently selected so its "View signal"
        checkboxes reflect the state that just changed: enabled/disabled
        (ticking one has no effect while already running, so they're
        greyed out then). A no-op when nothing is selected -- there are
        no checkboxes to refresh in that case."""
        if self.current_node is not None:
            self.show_node(self.current_node)
        elif self.current_edge is not None:
            self.show_edge(self.current_edge)

    def _clear_params_form(self):
        while self.params_form.rowCount():
            self.params_form.removeRow(0)
        self.param_widgets = {}
        self.decoder_param_widgets = {}
        self.reader_rx_param_widgets = {}
        self.reader_decoder_param_widgets = {}
        # The form was just torn down -- every row in it, including any
        # advanced ones, is gone, so the tracking list has to start empty
        # again too (the rebuild below repopulates it).
        self._advanced_param_rows = []

    def _clear_signal_checks(self):
        while self.signal_checks_layout.count():
            item = self.signal_checks_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._signal_checks = []

    def _add_signal_checkboxes_for(self, type_name, owner, title_prefix):
        """Adds one "View signal: <port>" checkbox per OUTPUT port
        `type_name` declares. `owner` is the NodeItem/EdgeItem the state
        lives on (owner.signal_probe_ports); ticking only edits that set
        -- CanvasWindow._open_pending_signal_views() acts on it at the
        next Start. Shared by show_node()/show_edge(). `title_prefix` is
        unused now (titles are built in _open_pending_signal_views()),
        kept so callers don't need to change."""
        nt = registry.NODE_TYPES[type_name]
        out_ports = [p for p in nt.ports if p.direction == "out"]
        for p in out_ports:
            label = f"View signal: {p.name}" if len(out_ports) > 1 else "View signal"
            checkbox = QtWidgets.QCheckBox(label)
            checkbox.blockSignals(True)
            checkbox.setChecked(p.name in owner.signal_probe_ports)
            checkbox.blockSignals(False)
            checkbox.toggled.connect(
                lambda checked, ow=owner, pn=p.name: self._on_signal_check_toggled(ow, pn, checked)
            )
            self.signal_checks_layout.addWidget(checkbox)
            self._signal_checks.append((checkbox, owner, p.name))
        self._update_signal_checks_enabled()

    def _on_signal_check_toggled(self, owner, port_name, checked):
        if checked:
            owner.signal_probe_ports.add(port_name)
        else:
            owner.signal_probe_ports.discard(port_name)

    def _update_signal_checks_enabled(self):
        """Greys out signal checkboxes while running -- ticking one then
        would silently do nothing until the next Start."""
        running = self.window.mw is not None
        for checkbox, _owner, _port_name in self._signal_checks:
            checkbox.setEnabled(not running)
            checkbox.setToolTip(
                "Stop the simulation to change which signals are shown -- "
                "ticking this only takes effect the next time you Start."
                if running else ""
            )

    def _make_param_widget(self, name, current_value):
        return make_param_widget(name, current_value, self._on_param_changed)

    def _add_param_row(self, label_text, widget, is_advanced):
        """Adds one row to params_form; an advanced (basic=False) row
        is also tracked for the toggle and starts matching the toggle's
        current state, so switching nodes while "Show advanced" is on
        doesn't visually reset it. The one place that reads Param.basic
        -- applies uniformly to every node/edge type, no special-casing.

        Checkboxes (BOOLEAN_INT_PARAMS widgets) are laid out as ONE row
        with the box in front of its own text ("[x] Label"), the same style
        as the "View signal" checkboxes -- not WrapAllRows' label-on-one-
        row, box-on-the-next stacking."""
        if isinstance(widget, QtWidgets.QCheckBox):
            widget.setText(label_text)
            self.params_form.addRow(widget)
            if is_advanced:
                self._advanced_param_rows.append((None, widget))
                widget.setVisible(self._show_advanced)
            return
        self.params_form.addRow(label_text, widget)
        if is_advanced:
            label_widget = self.params_form.labelForField(widget)
            self._advanced_param_rows.append((label_widget, widget))
            widget.setVisible(self._show_advanced)
            if label_widget is not None:
                label_widget.setVisible(self._show_advanced)

    def _insert_advanced_toggle_row(self):
        """Builds a fresh Advanced-toggle button row at the caller's
        current position in params_form. Rebuilt every call (not a
        persistent instance) since _clear_params_form() deletes every
        row's Qt widgets on rebuild -- self._show_advanced is the state
        that actually persists."""
        self.advanced_toggle_button = QtWidgets.QPushButton()
        self.advanced_toggle_button.setCheckable(True)
        self.advanced_toggle_button.blockSignals(True)
        self.advanced_toggle_button.setChecked(self._show_advanced)
        self.advanced_toggle_button.blockSignals(False)
        self._update_advanced_toggle_text()
        self.advanced_toggle_button.toggled.connect(self._on_advanced_toggled)
        self.params_form.addRow(self.advanced_toggle_button)

    def _add_inline_checkbox_row(self, label_text, checkbox_widget, is_advanced=False):
        """Gated Mode only: keeps its checkbox beside its label instead
        of WrapAllRows' label-above-field stacking (a form-wide setting
        with no per-row override), via a composite single-field widget.
        is_advanced mirrors _add_param_row()'s tracking so this row
        also respects the Advanced toggle -- there's no separate label
        column to register here (addRow() takes the one composite
        widget), so the whole row_widget (label + checkbox together)
        is what gets hidden/shown."""
        # Box in front of its text, one row ("[x] Label") -- same style as
        # the "View signal" checkboxes (was label first, box after it).
        checkbox_widget.setText(label_text)
        self.params_form.addRow(checkbox_widget)
        if is_advanced:
            self._advanced_param_rows.append((None, checkbox_widget))
            checkbox_widget.setVisible(self._show_advanced)

    def _add_avg_auto_row(self, receiver_item, avg_len_widget, is_advanced):
        """"Auto (from bit rate)" checkbox placed right above the receiver's
        Averaging Length field (standalone rx or a reader's hidden rx).
        Ticked: the length field is greyed out and filled by
        _sync_decoder_params(); unticked: the field is editable."""
        box = QtWidgets.QCheckBox()
        box.setChecked(bool(receiver_item.avg_len_auto))
        box.setToolTip(_AVG_AUTO_TOOLTIP)
        avg_len_widget.setEnabled(not receiver_item.avg_len_auto)
        if receiver_item.avg_len_auto:
            avg_len_widget.setToolTip("Filled automatically from the bit rate -- untick "
                                      "'Auto' above to set it by hand.\n\n" + _AVG_AUTO_TOOLTIP)
        box.toggled.connect(
            lambda checked, rx=receiver_item, w=avg_len_widget: self._on_avg_auto_toggled(rx, w, checked))
        self._add_inline_checkbox_row("Averaging Length: Auto (from bit rate)", box, is_advanced)

    def _on_avg_auto_toggled(self, receiver_item, avg_len_widget, checked):
        receiver_item.avg_len_auto = bool(checked)
        avg_len_widget.setEnabled(not checked)
        if checked:
            self.window._sync_decoder_params(
                receiver_item, self.window._find_upstream_tags(receiver_item), notify=False)
            avg_len_widget.blockSignals(True)
            avg_len_widget.setValue(int(receiver_item.params.get("avg_len", 1)))
            avg_len_widget.blockSignals(False)
            avg_len_widget.setToolTip("Filled automatically from the bit rate -- untick "
                                      "'Auto' above to set it by hand.\n\n" + _AVG_AUTO_TOOLTIP)
        else:
            avg_len_widget.setToolTip(_AVG_AUTO_TOOLTIP)
        self.window._update_wake_ranges()  # decode ring includes the averaging gain

    def _add_decode_range_controls(self, receiver_item):
        """Builds the "Show decode range" checkbox + "Decode SNR
        Threshold (dB)" spinbox as two dynamic rows in params_form,
        targeting receiver_item -- a standalone rx_* node, or a reader's
        hidden rx half. Called from both places show_node() needs it
        (its own comment at each call site says which) rather than
        duplicated, since the logic is identical either way, just a
        different target NodeItem. These live on the RECEIVER, not the
        sender -- deliberately a separate control from wake_range_
        checkbox above (see that checkbox's own comment for why: a
        decode-SNR concern bolted onto a sender-only control doesn't
        generalize to a standalone, separately-placed rx).

        Always visible (no Advanced-toggle gating), same treatment the
        sender's own "Show tag wake-up ranges" gets in scroll_layout --
        this is a view toggle plus its calibration value, not a
        physics param. Fresh widgets every show_node() call (same as
        every other row in this method), since params_form itself is
        cleared and rebuilt each time."""
        self._decode_range_owner = receiver_item
        checkbox = QtWidgets.QCheckBox("Show decode range")
        checkbox.setToolTip(
            "Draws a dashed ring, centered on THIS receiver, around every tag wired "
            "to it that also has a known sender -- the maximum distance at which the "
            "backscattered signal's SNR against this return leg's own noise still "
            "clears the Decode SNR Threshold below. Return leg only, same as the "
            "sender's solid wake-up ring is forward-leg only -- being inside this "
            "ring means the channel-noise SNR clears the threshold, not that self-"
            "interference cancellation or the real DC-blocker/slicer will actually "
            "lock onto it (deliberately excluded, same reason as the wake-up ring)."
        )
        checkbox.setChecked(receiver_item.show_decode_range)
        checkbox.toggled.connect(self._on_decode_range_toggled)
        self.params_form.addRow(checkbox)

        threshold_label = QtWidgets.QLabel("Decode SNR Threshold (dB)")
        threshold_spin = NoScrollDoubleSpinBox()
        threshold_spin.setRange(-40.0, 60.0)
        threshold_spin.setDecimals(1)
        threshold_spin.setSingleStep(0.5)
        threshold_spin.setValue(receiver_item.decode_snr_threshold_db)
        threshold_spin.setToolTip(
            "SNR (dB) the ring above treats as \"can still be decoded\" for THIS "
            "receiver. NOT a universal truth -- it's a reference value you set and "
            "check against your own measured BER (see the Fragments table's BER "
            "column), since the SNR a modulation/decoder actually needs differs by "
            "type. Default 6dB is just where this feature's reference thesis "
            "happened to measure range for its own decoder; raise this if you're "
            "seeing real bit errors near the ring's edge, lower it if the ring looks "
            "too conservative."
        )
        threshold_spin.valueChanged.connect(self._on_decode_threshold_changed)
        self.params_form.addRow(threshold_label, threshold_spin)

        margin_label = QtWidgets.QLabel("Decode ring fade margin (dB)")
        margin_spin = NoScrollDoubleSpinBox()
        margin_spin.setRange(0.0, 40.0)
        margin_spin.setDecimals(1)
        margin_spin.setSingleStep(0.5)
        margin_spin.setValue(float(receiver_item.ring_fade_margin_db or 0.0))
        margin_spin.setToolTip(
            "Shrinks the ring(s) to leave room for fading: the link must have this many dB to spare.\\n"
            "0 = no margin. Link budgets typically reserve ~6 dB indoors (line of sight) and\\n"
            "~15 dB outdoors (Sheikh 2019, for links that work 95% of the time).\\n"
            "Only changes the ring -- the simulation itself is not affected." + "\n\n"
            "The decode ring also includes this receiver's averaging gain "
            "(+10*log10(length) dB) whenever 'Enable Receiver Averaging' is ticked.")
        margin_spin.valueChanged.connect(self._on_decode_margin_changed)
        self.params_form.addRow(margin_label, margin_spin)

    def _add_section_header(self, text):
        """Adds one bold, centered section-header row to params_form
        ("Transmission Settings" / "Receiver Settings") with a thin
        divider ahead of it (skipped if it'd be the form's first row).
        Deliberately not a QGroupBox -- stays inside the one shared
        QFormLayout, same lightweight pattern as the Decoder
        sub-section's plain bold-label marker. Centered, not
        left-aligned, so it reads as a heading rather than another
        field label."""
        if self.params_form.rowCount() > 0:
            divider = QtWidgets.QFrame()
            divider.setFrameShape(QtWidgets.QFrame.Shape.HLine)
            divider.setFrameShadow(QtWidgets.QFrame.Shadow.Sunken)
            self.params_form.addRow(divider)
        label = QtWidgets.QLabel(f"<b>{text}</b>")
        label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.params_form.addRow(label)

    def _update_advanced_toggle_text(self):
        self.advanced_toggle_button.setText(
            "Hide advanced parameters ▲" if self._show_advanced
            else "Show advanced parameters ▼")

    def _on_advanced_toggled(self, checked):
        self._show_advanced = checked
        self._update_advanced_toggle_text()
        for label_widget, field_widget in self._advanced_param_rows:
            field_widget.setVisible(checked)
            if label_widget is not None:
                label_widget.setVisible(checked)

    def _on_decoder_param_changed(self, name, value):
        if self.current_node is not None and self.current_node.decoder_params is not None:
            self.current_node.decoder_params[name] = value

    def _on_reader_rx_param_changed(self, name, value):
        """Edits the OTHER half of a combined reader -- the hidden rx's
        own params dict -- from the "Receiver (this reader)" section in
        show_node(). self.current_node is always normalized to the
        sender half for a reader (see show_node()'s own comment), so
        this can't just reuse _on_param_changed(); it writes through
        current_node.reader_partner instead."""
        if self.current_node is not None and self.current_node.reader_partner is not None:
            self.current_node.reader_partner.params[name] = value
            # si_enable/bit_rate and friends don't feed _wake_up_radius_m()
            # the way tx_power_send does, but refreshing unconditionally
            # here is cheap and matches _on_param_changed()'s own
            # "just always refresh" reasoning rather than special-casing
            # which of the rx's own param names would actually matter.
            self.window._update_wake_ranges()

    def _on_reader_decoder_param_changed(self, name, value):
        """Edits the OTHER half of a combined reader -- the hidden rx's
        own decoder_params dict -- from the "Decoder (this reader's
        receiver)" section in show_node(). Mirrors _on_decoder_param_
        changed() exactly, just through current_node.reader_partner
        instead of current_node itself, same reasoning as _on_reader_rx_
        param_changed() right above."""
        if (self.current_node is not None and self.current_node.reader_partner is not None
                and self.current_node.reader_partner.decoder_params is not None):
            self.current_node.reader_partner.decoder_params[name] = value

    def _on_wake_range_toggled(self, checked):
        if self._wake_range_owner is not None:
            self._wake_range_owner.show_wake_ranges = checked
            self.window._update_wake_ranges()

    def _on_decode_range_toggled(self, checked):
        if self._decode_range_owner is not None:
            self._decode_range_owner.show_decode_range = checked
            self.window._update_wake_ranges()

    def _on_decode_margin_changed(self, value):
        if self._decode_range_owner is not None:
            self._decode_range_owner.ring_fade_margin_db = float(value)
            self.window._update_wake_ranges()

    def _on_wake_margin_changed(self, value):
        if self._wake_range_owner is not None:
            self._wake_range_owner.ring_fade_margin_db = float(value)
            self.window._update_wake_ranges()

    def _on_decode_threshold_changed(self, value):
        if self._decode_range_owner is not None:
            self._decode_range_owner.decode_snr_threshold_db = value
            self.window._update_wake_ranges()

    def _on_param_changed(self, name, value):
        if self.current_node is not None:
            self.current_node.params[name] = value
            # tx_power_send (sender) and p_th (any tag) both feed
            # _wake_up_radius_m() -- cheap enough at this canvas's scale
            # to just always refresh rather than checking `name` against
            # those two specifically.
            self.window._update_wake_ranges()
            # bit_rate and p_th both feed _update_energy_info_label()
            # too (duration = N/bit_rate; p_th gates the harvested
            # figure) -- same "just always refresh" reasoning. A no-op
            # for a non-tag node (that label isn't even visible then).
            self._update_energy_info_label()

    # fading_type_c1 index -> which fading settings apply
    _FADING_NONE, _FADING_RICIAN, _FADING_RAYLEIGH = 0, 1, 2

    def _update_fading_field_states(self):
        """Grey out fading settings that the chosen Fading Model ignores:
        K only matters for Rician; fade speed and seed only when there is
        fading at all. Greyed, not hidden, so the panel doesn't jump."""
        if self.current_edge is None or self.current_edge.channel_params is None:
            return
        ftype = int(self.current_edge.channel_params.get("fading_type_c1", 0) or 0)
        rules = {
            "rician_k": (ftype == self._FADING_RICIAN,
                         "Only used with the Rician fading model."),
            "doppler_hz": (ftype != self._FADING_NONE,
                           "Only used when a fading model is selected."),
            "fade_seed": (ftype != self._FADING_NONE,
                          "Only used when a fading model is selected."),
        }
        for name, (enabled, why) in rules.items():
            widget = self.param_widgets.get(name)
            if widget is None:
                continue
            widget.setEnabled(enabled)
            base = LEAK_TOOLTIPS.get(name, "")
            widget.setToolTip(base if enabled else (why + ("\n\n" + base if base else "")))

    def _on_channel_param_changed(self, name, value):
        if self.current_edge is None or self.current_edge.channel_params is None:
            return
        self.current_edge.channel_params[name] = value
        if name == "fading_type_c1":
            self._update_fading_field_states()
        # A combined reader's hidden return leg (reader_shadow) is the
        # SAME physical path as this visible edge. update_edges_for_node()
        # only copied settings across on a drag, so editing e.g. noise,
        # gains or the path-loss exponent here used to leave the return
        # leg (and the decode ring) on stale values until something moved.
        shadow = getattr(self.current_edge, "reader_shadow", None)
        if shadow is not None and shadow.channel_params is not None:
            shadow.channel_params[name] = value
        # freq/g_reader_dbi/g_tag_dbi all feed _wake_up_radius_m() too --
        # same reasoning as _on_param_changed() above, always refresh
        # rather than special-casing which param names matter. The
        # "distance" branch below ALSO ends up here indirectly (via
        # set_channel_edge_distance() -> itemChange() -> update_edges_
        # for_node()), so this call is harmless-redundant in that case,
        # not wrong.
        self.window._update_wake_ranges()
        if name == "distance":
            # Keep the canvas honest: typing a new distance moves the
            # tag end of this edge to match, the same proportional-
            # distance relationship a drag keeps (see
            # CanvasWindow.set_channel_edge_distance() and
            # EdgeItem.sync_distance_from_position()). That setPos()
            # call re-derives this exact field's value right back from
            # the new position afterward (refresh_channel_distance()),
            # so this is a request, not a guaranteed final number --
            # it'll settle within rounding of what was typed.
            self.window.set_channel_edge_distance(self.current_edge, value)

    def refresh_channel_distance(self, edge_item):
        """Keeps the Distance field live while its edge is open and a
        node is being dragged (or after set_channel_edge_distance()'s own
        move) -- without this, the inspector would keep showing whatever
        distance was true when the panel was last (re)built, not the
        number that now matches the arrow actually on screen."""
        if self.current_edge is not edge_item:
            return
        widget = self.param_widgets.get("distance")
        if widget is None:
            return
        widget.blockSignals(True)
        widget.setValue(edge_item.channel_params["distance"])
        widget.blockSignals(False)

    def _on_modulation_changed(self, text):
        if self._updating_modulation_combo or self.current_node is None:
            return
        # For a reader, this combo is showing (and editing) the HIDDEN
        # rx's modulation, not current_node's own -- current_node is
        # always the sender half here (see show_node()'s normalization),
        # and _convert_node_modulation() only knows how to rebuild a
        # tag_*/rx_* node in the first place (TYPE_TO_MODULATION has no
        # "sender" entry, so passing current_node itself for a reader
        # would silently do nothing -- findText() on the combo wouldn't
        # even have matched a modulation to show it in the first place
        # if that were the target).
        target = self.current_node
        if target.type_name == "sender" and target.reader_partner is not None:
            target = target.reader_partner
        self.window._convert_node_modulation(target, text)

    def _on_payload_changed(self):
        if self.current_node is None:
            return
        try:
            bits = [int(b.strip()) for b in self.payload_edit.text().split(",") if b.strip() != ""]
        except ValueError:
            QtWidgets.QMessageBox.warning(self.window, "Invalid payload",
                                           "Payload must be comma-separated 0/1 bits.")
            return
        self.current_node.payload = bits
        self._update_energy_info_label()  # raw-mode payload length feeds N bits
        self._update_packets_per_wake_info(self.current_node)  # raw-mode length feeds packet_bits too

    def _on_payload_mode_changed(self, text):
        if self._updating_payload_mode_combo or self.current_node is None:
            return
        self.current_node.payload_mode = {"Text message": "text", "File": "file"}.get(text, "raw")
        self.show_node(self.current_node)  # rebuild to flip which widgets show

    def _on_message_text_changed(self):
        if self.current_node is None:
            return
        self.current_node.message_text = self.message_text_edit.text()
        self._update_message_info_label()
        self._update_energy_info_label()
        self._update_packets_per_wake_info(self.current_node)

    def _on_choose_file_clicked(self):
        """File-mode's equivalent of _on_message_text_changed() --
        reads the chosen file's raw bytes ONCE, here, into node.
        file_bytes (NOT re-read from disk at build/Start time), so a
        tag keeps transmitting the file it was shown even if the
        original file on disk later changes or moves. file_name is
        kept purely for display and as the default name later offered
        back when SAVING a reassembled copy (see poll_packets()'s
        "Save as file..." row action) -- message_framer never sees it,
        only the bytes themselves."""
        if self.current_node is None:
            return
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self.window, "Choose a file to transmit")
        if not path:
            return
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            QtWidgets.QMessageBox.warning(self.window, "Couldn't read file", str(e))
            return
        self.current_node.file_bytes = data
        self.current_node.file_name = os.path.basename(path)
        self._update_file_info_label()
        self._update_message_info_label()
        self._update_energy_info_label()
        self._update_packets_per_wake_info(self.current_node)

    def _on_chunk_bytes_changed(self, value):
        if self.current_node is None:
            return
        self.current_node.chunk_bytes = value
        self._update_message_info_label()
        self._update_energy_info_label()
        self._update_packets_per_wake_info(self.current_node)

    def _on_tag_loss_changed(self, value):
        if self.current_node is None or self.current_node.tag_loss_db is None:
            return
        self.current_node.tag_loss_db = float(value)
        # the decode ring reads the loss-scaled gammas
        self.window._update_wake_ranges()

    def _on_packets_per_wake_changed(self, value):
        if self.current_node is None:
            return
        self.current_node.packets_per_wake = value
        self._update_packets_per_wake_info(self.current_node)

    def _update_file_info_label(self):
        """Live summary of the currently-chosen file (name + size), same
        spot message_info_label occupies for text mode's fragment
        count -- so a tag with no file chosen yet doesn't read as
        broken/empty, just not-yet-configured."""
        node = self.current_node
        if node is None or node.payload_mode != "file":
            return
        if not node.file_name:
            self.file_info_label.setText("No file chosen yet.")
        else:
            self.file_info_label.setText(f"{node.file_name}  ({len(node.file_bytes)} byte(s))")

    def _update_message_info_label(self):
        """Live summary of what message/file + chunk-size resolves to
        (fragment count, bits/fragment) -- without this, a too-many-
        fragments error only surfaces as a ValueError at Start. Shared
        by text/file mode. For tag_ook/tag_bpsk, also shows the longest
        identical-bit run (DC-blocker droop, whitening-fix-findings.md)
        -- skipped for tag_fm0/tag_miller, whose self-clocking line
        coding never produces a long enough run to matter."""
        node = self.current_node
        if node is None or node.payload_mode not in ("text", "file"):
            return
        try:
            if node.payload_mode == "file":
                fragments = message_framer.build_fragments_from_bytes(
                    node.file_bytes, 0, node.chunk_bytes)
            else:
                fragments = message_framer.build_fragments(node.message_text, 0, node.chunk_bytes)
        except ValueError as e:
            self.message_info_label.setText(str(e))
            return
        chunk_bits = node.chunk_bytes * 8
        frag_bits = message_framer.fragment_len_bits(node.chunk_bytes)
        header_bits = message_framer.HEADER_BYTES * 8
        # Kept to ONE short line on purpose -- this used to spell out
        # byte/fragment/bit counts in a full sentence, which ate too
        # much vertical space in the sidebar (especially with the
        # decoder section open below it). The "why" (auto-sets payload
        # length) now lives in this label's tooltip instead.
        #
        # Shows chunk_bits (YOUR payload, chunk_bytes*8) here, not
        # frag_bits (chunk + the simulator's HEADER_BYTES header) --
        # frag_bits is what actually goes out over the air and is what
        # the receiver's payload_len_bits gets auto-set to, but it's
        # not a number you chose, so it doesn't belong in the one line
        # you see as "your" fragment size. The full on-wire breakdown
        # is in this label's tooltip instead, same as the "why".
        text = f"{len(fragments)} fragment(s), {chunk_bits} bit(s) payload each"
        tooltip = (
            "Sets this tag's receiver's payload length automatically.\n\n"
            f"On the wire each fragment is {frag_bits} bit(s): your {chunk_bits}-bit "
            f"payload plus a {header_bits}-bit header the simulation adds (tag/"
            f"fragment identity + checksum) to track messages across fragments and "
            f"tags -- not something you typed, and not shown as part of \"your\" "
            f"number above."
        )

        if node.type_name in ("tag_ook", "tag_bpsk"):
            rx = self.window._find_downstream_receiver(node)
            preamble_str = (rx.decoder_params.get("preamble")
                             if rx is not None and rx.decoder_params else None)
            preamble_bits = [int(b) for b in preamble_str] if preamble_str else PREAMBLE_BITS
            worst_bits = _worst_bit_run(fragments, preamble_bits)
            samp_rate = node.params.get("samp_rate", SAMP_RATE)
            bit_rate = node.params.get("bit_rate") or 1
            worst_samples = worst_bits * (samp_rate / bit_rate)
            text += f"  |  worst run: {worst_bits} bit(s)"
            tooltip += (
                f"\n\nLongest run of identical bits this content puts on the wire: "
                f"{worst_bits} bit(s), ~{int(worst_samples)} samples at this tag's own "
                f"bit_rate/samp_rate. OOK/BPSK's receiver has a DC blocker ahead of the "
                f"slicer (dc_len, in samples) that droops/fails to decode on a run "
                f"longer than its own length, independent of TX power -- if you see "
                f"that, try setting the receiver's dc_len to at least "
                f"~{int(worst_samples * 1.5)}."
            )
        self.message_info_label.setText(text)
        self.message_info_label.setToolTip(tooltip)

    def _update_preamble_info_label(self, tag_item):
        """Shows which preamble this tag actually transmits, resolved
        from its receiver, without a second editable copy here."""
        rx = self.window._find_downstream_receiver(tag_item)
        if rx is None:
            self.preamble_info_label.setText("Preamble: not wired yet.")
            return
        preamble = rx.decoder_params.get("preamble") if rx.decoder_params else None
        # Kept to ONE short line on purpose -- this used to be a full
        # explanatory paragraph, which ate too much vertical space in
        # the sidebar (especially with the decoder section open below
        # it). The "why can't I edit it here" explanation now lives in
        # this label's tooltip instead of its always-visible text.
        self.preamble_info_label.setText(f"Preamble: {preamble}  (set on '{rx.node_id}')")
        self.preamble_info_label.setToolTip(
            "Set on the receiver's Decoder settings, not here -- editing it "
            "there updates every tag feeding that receiver together, so it "
            "can't desync tag vs. receiver."
        )

    def _update_packets_per_wake_info(self, tag_item):
        """Recomputes tag_item's derived packet_bits from its readable
        'Packets to Send' repeat count and writes the result straight
        into tag_item.params["packet_bits"] -- same "Tier 2 writes into
        the Tier 1 param dict" pattern CanvasWindow._sync_decoder_params()
        already uses for a receiver's payload_len_bits. packet_bits
        itself is never hand-edited any more (see show_node()'s
        packet_bits-disabling branch in the generic params loop) --
        this is the one place that sets it.

        Resolves the preamble length the same way _update_preamble_
        info_label() does just above (walk forward to the governing
        receiver's decoder_params, falling back to the simulator's own
        default PREAMBLE if this tag isn't wired to a receiver yet), so
        the packet_bits this computes always matches what plan_
        topology() will actually put on the wire for THIS tag.

        Safe to call both mid-show_node() -- before the generic params
        loop builds the packet_bits widget, where self.param_widgets is
        already the fresh, empty dict (see _clear_params_form(), called
        at the very top of show_node()), so this only writes into
        tag_item.params there -- and from a live edit handler after the
        panel is already built, where self.param_widgets["packet_bits"]
        is the real on-screen widget and gets updated in place so it
        doesn't go stale without a full show_node() rebuild."""
        if tag_item is None or tag_item.packets_per_wake is None:
            return
        rx = self.window._find_downstream_receiver(tag_item)
        preamble_str = (rx.decoder_params.get("preamble")
                         if rx is not None and rx.decoder_params else None)
        preamble_len = len(preamble_str) if preamble_str else len(PREAMBLE)
        cycle_bits = tag_item.full_cycle_bits(preamble_len)
        packet_bits = max(1, tag_item.packets_per_wake * cycle_bits)
        tag_item.params["packet_bits"] = packet_bits

        self.packets_per_wake_spin.blockSignals(True)
        self.packets_per_wake_spin.setValue(tag_item.packets_per_wake)
        self.packets_per_wake_spin.blockSignals(False)
        # The spin box repeats the WHOLE message: in Text/File mode one
        # message is several fragments (one packet each), so "Packets to
        # Send = 4" really meant 4 x (fragment count) packets -- misleading.
        # Say what it is, and show the real packet total.
        n_frags = max(1, round(cycle_bits / max(1, preamble_len + tag_item.effective_fragment_bits())))
        if tag_item.payload_mode in ("text", "file"):
            total = n_frags * tag_item.packets_per_wake
            self.packets_per_wake_label.setText(
                f"Times to Send Message  (= {total} packets: "
                f"{n_frags} fragment{'s' if n_frags != 1 else ''} x {tag_item.packets_per_wake})")
        else:
            self.packets_per_wake_label.setText("Packets to Send")
        self.packets_per_wake_label.setToolTip(
            f"One full on-air cycle (preamble + payload, repeated per fragment "
            f"in Text/File mode) is {cycle_bits} bit(s) at this tag's own "
            f"bit_rate -- {tag_item.packets_per_wake} x that = {packet_bits} "
            f"raw bit(s), written into 'Number of Packet Bits' below."
        )

        widget = self.param_widgets.get("packet_bits")
        if widget is not None:
            widget.blockSignals(True)
            widget.setValue(packet_bits)
            widget.blockSignals(False)

    def _on_sensor_mode_changed(self, _idx):
        node = self.current_node
        if node is None or node.analog_sensor_mode is None:
            return
        node.analog_sensor_mode = self.sensor_mode_combo.currentData()
        # Constant has no meaningful frequency -- dim the field, don't hide
        # it (keeps the layout from jumping).
        is_const = node.analog_sensor_mode == "constant"
        self.sensor_hz_label.setEnabled(not is_const)
        self.sensor_hz_spin.setEnabled(not is_const)

    def _on_sensor_hz_changed(self, value):
        node = self.current_node
        if node is None or node.analog_sensor_hz is None:
            return
        node.analog_sensor_hz = float(value)

    def _update_energy_mode_visibility(self, mode):
        """Shows only the fields the active switch_mode actually uses:
        FET mode needs C_gate, BJT mode needs R_bias + duty_cycle; Vdd
        is shared by both so it's never hidden."""
        is_fet = (mode == "fet")
        self.energy_c_gate_label.setVisible(is_fet)
        self.energy_c_gate_spin.setVisible(is_fet)
        self.energy_r_bias_label.setVisible(not is_fet)
        self.energy_r_bias_spin.setVisible(not is_fet)
        self.energy_duty_cycle_label.setVisible(not is_fet)
        self.energy_duty_cycle_spin.setVisible(not is_fet)

    def _on_energy_mode_changed(self, index):
        if self.current_node is not None:
            mode = self.energy_mode_combo.itemData(index)
            self.current_node.energy_switch_mode = mode
            self._update_energy_mode_visibility(mode)
            self._update_energy_info_label()

    def _on_energy_vdd_changed(self, value):
        if self.current_node is not None:
            self.current_node.energy_vdd = value
            self._update_energy_info_label()

    def _on_energy_c_gate_changed(self, value):
        if self.current_node is not None:
            self.current_node.energy_c_gate_fF = value
            self._update_energy_info_label()

    def _on_energy_r_bias_changed(self, value):
        if self.current_node is not None:
            self.current_node.energy_r_bias_ohm = value
            self._update_energy_info_label()

    def _on_energy_duty_cycle_changed(self, value):
        if self.current_node is not None:
            self.current_node.energy_duty_cycle = value
            self._update_energy_info_label()

    def _on_energy_static_rate_changed(self, value):
        if self.current_node is not None:
            self.current_node.energy_static_rate = value
            self._update_energy_info_label()

    def refresh_energy_info(self, node_item):
        """Keeps the energy-estimate label live while dragging a tag or
        its sender -- distance feeds the harvested-power figure."""
        if self.current_node is node_item:
            self._update_energy_info_label()

    def _update_energy_info_label(self):
        """Recomputes and displays four rows for the current tag, kept
        as separate figures rather than one combined number:
          1. Transmission time: duration = N bits / bit_rate (pure
             arithmetic, not a live clock -- shown first so it doesn't
             read as a running timer).
          2. Consumed by switching: a real per-bit joule figure from
             _switch_energy_per_bit_joules(), under whichever switch_
             mode ("fet"/"bjt") is selected, times N bits (N =
             node.total_frame_bits(), the full payload cycle, not just
             one fragment). Unlike before, this is no longer a free-
             typed constant -- see that function's docstring for why
             FET and BJT need genuinely different formula shapes, not
             just different numbers plugged into the same one.
          3. Consumed by staying active: energy_static_rate * duration
             (defaults to 0, opt-in) -- UNCHANGED, still illustrative/
             uncalibrated "units", not joules.
          4. Harvested: _harvested_power() at this tag's current
             forward-edge distance over the same duration; 0 if below
             the tag's p_th, matching harvesting_gate's real gate.
        Each row is a bold value label + a small grey calculation label
        (self._energy_result_rows)."""
        node = self.current_node
        if node is None or node.energy_switch_mode is None:
            return
        bit_rate = node.params.get("bit_rate")
        n_bits = node.total_frame_bits()
        if not bit_rate or n_bits <= 0:
            self.energy_time_value_label.setText("Energy estimate unavailable")
            self.energy_time_desc_label.setText(
                "Requires a bit_rate and a non-empty payload/message")
            for value_label, desc_label in self._energy_result_rows[1:]:
                value_label.setText("")
                desc_label.setText("")
            return
        duration = n_bits / float(bit_rate)

        # Row 1: transmission duration.
        self.energy_time_value_label.setText(f"Transmission time: {duration:.3g}s")
        self.energy_time_desc_label.setText(
            f"{n_bits} bit(s) / {bit_rate:.3g} bit/s")

        # Row 2: consumed by switching -- the PRIMARY figure. Real
        # joules now, derived from the selected switch-device model;
        # node.energy_per_bit is kept in sync purely so Save/Load and
        # Copy/Paste have a last-known value to persist (the mode +
        # its own params are the actual source of truth).
        switch_e_per_bit = _switch_energy_per_bit_joules(
            node.energy_switch_mode, node.energy_vdd,
            c_gate_f=(node.energy_c_gate_fF * 1e-15
                      if node.energy_c_gate_fF is not None else None),
            r_bias_ohm=node.energy_r_bias_ohm,
            duty_cycle=node.energy_duty_cycle,
            bit_rate=bit_rate,
        )
        if switch_e_per_bit is None:
            self.energy_switch_value_label.setText("Consumed (switching): --")
            self.energy_switch_desc_label.setText(
                "Missing/invalid switch-model parameter for the selected mode")
        else:
            node.energy_per_bit = switch_e_per_bit
            mode_label = "FET/CMOS" if node.energy_switch_mode == "fet" else "BJT"
            self.energy_switch_value_label.setText(
                f"Consumed (switching): {_format_energy_joules(switch_e_per_bit * n_bits)}")
            self.energy_switch_desc_label.setText(
                f"{n_bits} bit(s) x {_format_energy_joules(switch_e_per_bit)}/bit ({mode_label})")

        # Row 3: consumed by staying active -- secondary, opt-in.
        self.energy_static_value_label.setText(
            f"Consumed (staying active): {node.energy_static_rate * duration:.3g} units")
        self.energy_static_desc_label.setText(
            f"{duration:.3g}s x {node.energy_static_rate:.3g}/s")

        # Row 4: harvested -- tertiary, gated by this tag's own p_th
        # exactly like harvesting_gate's real check.
        fwd_edge = next((e for e in self.window.edges
                          if e.role == "forward" and e.to_node is node), None)
        if fwd_edge is None or fwd_edge.channel_params is None:
            self.energy_harvest_value_label.setText("Harvested: --")
            self.energy_harvest_desc_label.setText("No forward edge wired")
        else:
            sender = fwd_edge.from_node
            tx_power_send = sender.params.get("tx_power_send")
            freq = fwd_edge.channel_params.get("freq")
            g_reader_dbi = fwd_edge.channel_params.get("g_reader_dbi")
            g_tag_dbi = _effective_g_tag_dbi(fwd_edge.channel_params)  # minus polarization loss
            distance = fwd_edge.channel_params.get("distance")
            p_th = node.params.get("p_th")
            if tx_power_send is None or not freq or distance is None:
                self.energy_harvest_value_label.setText("Harvested: --")
                self.energy_harvest_desc_label.setText("Missing sender/channel settings")
            else:
                power = _harvested_power(
                    float(tx_power_send), float(distance), float(freq),
                    float(g_reader_dbi), float(g_tag_dbi),
                    float(fwd_edge.channel_params.get("path_loss_exp", 2.0)))
                if p_th is not None and power < float(p_th):
                    self.energy_harvest_value_label.setText("Harvested: 0 units")
                    self.energy_harvest_desc_label.setText(
                        f"Below Harvesting Threshold at {distance:.3g}m")
                else:
                    self.energy_harvest_value_label.setText(
                        f"Harvested: {power * duration:.3g} units")
                    self.energy_harvest_desc_label.setText(
                        f"{duration:.3g}s at {distance:.3g}m")

        switch_tooltip = (
            "Real joules, from the selected FET/CMOS or BJT switch-device "
            "formula -- accurate only as far as the C_gate/Vdd/R_bias/"
            "duty_cycle values above match real hardware; defaults are "
            "order-of-magnitude or thesis-cited, not a universal constant. "
            "Reported as a separate figure, not folded into a combined total."
        )
        other_tooltip = (
            "Illustrative, uncalibrated relative units. Reported as separate "
            "figures rather than a combined total."
        )
        self.energy_switch_value_label.setToolTip(switch_tooltip)
        self.energy_switch_desc_label.setToolTip(switch_tooltip)
        for value_label, desc_label in self._energy_result_rows:
            if value_label is self.energy_switch_value_label:
                continue
            value_label.setToolTip(other_tooltip)
            desc_label.setToolTip(other_tooltip)

    def _on_id_changed(self):
        if self.current_node is None:
            return
        new_id = self.id_edit.text().strip()
        old_id = self.current_node.node_id
        if new_id == old_id or not new_id:
            self.id_edit.setText(old_id)
            return
        if new_id in self.window.nodes:
            QtWidgets.QMessageBox.warning(self.window, "Duplicate ID",
                                           f"Node id '{new_id}' is already used.")
            self.id_edit.setText(old_id)
            return
        del self.window.nodes[old_id]
        self.window.nodes[new_id] = self.current_node
        self.current_node.node_id = new_id
        self.current_node.label.setPlainText(f"{self.current_node.type_name}\n{new_id}")


class CanvasWindow(QtWidgets.QMainWindow):
    # Pixel offset applied to each paste, in BOTH x and y, so repeated
    # Ctrl+V presses cascade diagonally across the canvas instead of
    # stacking every copy exactly on top of the last one.
    PASTE_OFFSET = 40

    # How often poll_packets() drains the backend and refreshes the
    # decoder tables, in ms. Was 150 -- raised to 400 because a busy
    # decoder draining (and repainting a QTableWidget) that often is
    # exactly what was making tab-switching freeze: see poll_packets()'s
    # own docstring for the rest of the fix (batched inserts + a row cap).
    DECODER_POLL_INTERVAL_MS = 400

    # Each receiver's table keeps only its most recent rows -- an
    # unbounded table is cheap to insert into but expensive to lay out
    # and repaint, and THAT cost is what shows up as a freeze the moment
    # you switch to (or resize) a tab holding a few thousand rows.
    # Oldest rows beyond this are dropped; nothing downstream reads the
    # table back out, so trimming it is safe.
    MAX_DECODER_ROWS = 500

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Backscatter Canvas (experimental)")
        self.mw = None  # the running TopologyMiddleware, or None while stopped
        # The one open SignalViewWindow (holding every ticked port's
        # probe as a stacked row), or None while none is open -- see
        # _open_pending_signal_views() and on_stop()'s force-close-
        # before-mw.stop() ordering.
        self._signal_view_window = None
        self._node_counter = defaultdict(int)
        self._next_order_seq = 0  # see NodeItem.order_seq's own comment
        self.nodes = {}   # node_id -> NodeItem
        self.edges = []   # list of EdgeItem
        # Every QGraphicsEllipseItem currently drawn by _update_wake_
        # ranges() (the wake-up-range rings) -- tracked separately from
        # self.edges/self.nodes since these aren't backend state, just
        # this method's own on-canvas drawing, cleared and rebuilt from
        # scratch on every call.
        self.wake_range_items = []
        # Decoder settings now live on each rx_* NodeItem itself
        # (.decoder_params) -- see NodeItem's comment. No global dict
        # here any more.

        # copy_selected()/paste_clipboard()'s clipboard -- a plain dict
        # (not a NodeItem/EdgeItem reference) so pasting doesn't share
        # any live state with the node it was copied from. None until
        # the first Copy. See copy_selected()'s own docstring for what's
        # captured.
        self._clipboard = None

        # QSplitter (not a plain QHBoxLayout) so every pane boundary
        # gets a draggable handle, letting the right panel resize and
        # the canvas shrink/grow with it. QSplitter IS a QWidget, so it
        # can be the central widget directly.
        self.main_splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        self.setCentralWidget(self.main_splitter)

        palette_box = QtWidgets.QGroupBox("Node palette (drag onto canvas)")
        palette_layout = QtWidgets.QVBoxLayout(palette_box)
        self.palette_list = NodePaletteList()
        palette_layout.addWidget(self.palette_list, 1)

        # --- Sweep panel: automated parameter sweeps (one param, one
        # element, N steps). Enable, select an edge or node, pick a
        # param, set From/To/Steps and a per-step run time, then Run
        # Sweep: each step applies the value, Starts the sim fresh, runs
        # the fixed duration, captures a BER+SNR point onto the existing
        # BER-vs-SNR plot machinery, Stops, and advances. Disabled =
        # normal single runs, nothing changes. Deliberately limited to
        # single-param sweeps (multi-param grids are a possible v2; the
        # engine below already takes its steps as a list).
        self._sweep_target = None    # ("edge"|"node", item) from selection
        self._sweep_state = None     # active sweep bookkeeping, None = idle
        self._sweep_internal_stop = False

        self.sweep_group = QtWidgets.QGroupBox("Sweep")
        sweep_form = QtWidgets.QFormLayout(self.sweep_group)
        self.sweep_enable = QtWidgets.QCheckBox("Enable sweep")
        self.sweep_enable.setToolTip(
            "Automate a parameter sweep: select ONE edge (channel) or node, "
            "pick a parameter, set From/To and the number of steps (= runs), "
            "then Run Sweep. Each step runs the sim fresh for the set "
            "duration and adds its BER point to the BER-vs-SNR plot. "
            "Requires exactly one sender (or reader), one tag and one "
            "receiver on the canvas.")
        self.sweep_enable.toggled.connect(self._on_sweep_enable_toggled)
        sweep_form.addRow(self.sweep_enable)

        self.sweep_controls = QtWidgets.QWidget()
        controls_form = QtWidgets.QFormLayout(self.sweep_controls)
        controls_form.setContentsMargins(0, 0, 0, 0)
        self.sweep_target_label = QtWidgets.QLabel("Select one edge or node")
        self.sweep_target_label.setWordWrap(True)
        self.sweep_target_label.setStyleSheet("color: #666666; font-style: italic;")
        controls_form.addRow(self.sweep_target_label)

        self.sweep_param_combo = NoScrollComboBox()
        self.sweep_param_combo.currentIndexChanged.connect(self._on_sweep_param_changed)
        controls_form.addRow("Parameter", self.sweep_param_combo)

        self.sweep_from_spin = NoScrollDoubleSpinBox()
        # Tight range on purpose: a huge range bloats the spinbox's size
        # hint, which is what made the whole left panel (and window)
        # grow when the sweep panel was shown.
        self.sweep_from_spin.setRange(-1e6, 1e6)
        self.sweep_from_spin.setDecimals(4)
        controls_form.addRow("From", self.sweep_from_spin)
        self.sweep_to_spin = NoScrollDoubleSpinBox()
        self.sweep_to_spin.setRange(-1e6, 1e6)
        self.sweep_to_spin.setDecimals(4)
        controls_form.addRow("To", self.sweep_to_spin)
        self.sweep_steps_spin = QtWidgets.QSpinBox()
        self.sweep_steps_spin.setRange(2, 100)
        self.sweep_steps_spin.setValue(5)
        self.sweep_steps_spin.setToolTip("Number of runs. Values are spaced "
                                         "linearly from From to To (To may be "
                                         "smaller than From -- a descending sweep).")
        controls_form.addRow("Steps (runs)", self.sweep_steps_spin)
        self.sweep_duration_spin = NoScrollDoubleSpinBox()
        self.sweep_duration_spin.setRange(1.0, 600.0)
        self.sweep_duration_spin.setDecimals(1)
        self.sweep_duration_spin.setValue(5.0)
        self.sweep_duration_spin.setSuffix(" s")
        self.sweep_duration_spin.setToolTip(
            "How long each step's run lasts. Each step is a fresh Start, so "
            "the usual first-packet settling applies per step -- BER is "
            "unaffected (it compares bits), but don't read per-step message "
            "counts as exact.")
        controls_form.addRow("Run time per step", self.sweep_duration_spin)

        self.sweep_run_button = QtWidgets.QPushButton("Run Sweep")
        self.sweep_run_button.clicked.connect(self.on_run_sweep)
        controls_form.addRow(self.sweep_run_button)

        # Save buttons for the LAST sweep's outputs. Both read from
        # state that survives the sweep itself: plot points live in
        # ber_vs_snr_points (already persistent until the next sweep or
        # a fresh canvas), the results table until the next Run Sweep.
        save_row = QtWidgets.QHBoxLayout()
        self.sweep_save_plot_button = QtWidgets.QPushButton("Save plot...")
        self.sweep_save_plot_button.setToolTip(
            "Save the BER-vs-SNR plot (theory curve + all captured sweep "
            "points) as a PNG/PDF/SVG image file. Works any time after a "
            "sweep -- the points are kept until the next sweep replaces them.")
        self.sweep_save_plot_button.clicked.connect(self._on_sweep_save_plot)
        self.sweep_save_table_button = QtWidgets.QPushButton("Save table CSV...")
        self.sweep_save_table_button.setToolTip(
            "Save the sweep results table (step value, BER, bits compared) "
            "as a CSV file.")
        self.sweep_save_table_button.clicked.connect(self._on_sweep_save_table)
        save_row.addWidget(self.sweep_save_plot_button)
        save_row.addWidget(self.sweep_save_table_button)
        controls_form.addRow(save_row)
        self._last_sweep_rx_id = None
        self._last_sweep_param_label = ""
        self.sweep_status_label = QtWidgets.QLabel("")
        self.sweep_status_label.setWordWrap(True)
        self.sweep_status_label.setStyleSheet("color: #666666;")
        controls_form.addRow(self.sweep_status_label)

        self.sweep_results_table = QtWidgets.QTableWidget(0, 3)
        self.sweep_results_table.setHorizontalHeaderLabels(["Value", "BER", "Bits"])
        self.sweep_results_table.horizontalHeader().setStretchLastSection(True)
        self.sweep_results_table.verticalHeader().setVisible(False)
        self.sweep_results_table.setEditTriggers(
            QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.sweep_results_table.setMaximumHeight(140)
        controls_form.addRow(self.sweep_results_table)

        self.sweep_controls.setVisible(False)
        sweep_form.addRow(self.sweep_controls)
        palette_layout.addWidget(self.sweep_group)

        # Global settings that lived in the toolbar until they pushed its
        # minimum width past the window's: every toolbar widget counts
        # toward the window's horizontal minimum, and the row had no room
        # left (the canvas went "rigid"). They live in the left column
        # now -- same controls, same behavior.
        settings_form = QtWidgets.QFormLayout()
        settings_form.setContentsMargins(0, 0, 0, 0)
        # The ONE place the simulation sample rate is set (2026-12-06 --
        # it used to be a "Sample Rate" field on every block; that's now
        # hidden everywhere and stamped from here at Start, see
        # scene_to_topology()). Every block's internal rate, the sensor
        # generator and the decoders all follow this single value.
        self.global_samp_rate = float(SAMP_RATE)
        self.samp_rate_spin = NoScrollDoubleSpinBox()
        self.samp_rate_spin.setRange(1e3, 1e8)
        self.samp_rate_spin.setDecimals(0)
        self.samp_rate_spin.setSingleStep(1e5)
        self.samp_rate_spin.setSuffix(" Hz")
        self.samp_rate_spin.setValue(self.global_samp_rate)
        self.samp_rate_spin.setToolTip(
            "The simulator's one sample rate -- how fast every block runs, in "
            "samples/second. Default 2 MHz: the whole simulated bandwidth fits "
            "inside it, and the validated defaults (subcarrier tones, noise "
            "conversions, FSK detector windows) assume it.\n"
            "Advanced: raising it widens the usable band (more room for "
            "subcarrier tones) but every run gets proportionally slower. "
            "Hidden from every block's panel on purpose -- this box is the "
            "only place it exists."
        )
        self.samp_rate_spin.valueChanged.connect(self._on_global_samp_rate_changed)
        settings_form.addRow("Sample rate (Hz)", self.samp_rate_spin)
        # Link budget: at Start, auto-tap the four standard power points
        # (sender out / tag in / tag out / rx in) with SignalProbes and
        # show a live dBm table (LinkBudgetWindow). The per-point answer
        # to "where did my dBs go" -- absolute dBm, not the signal view's
        # relative scale, because the sim's samples ARE watts (|x|^2).
        self.link_budget_checkbox = QtWidgets.QCheckBox("Open link-budget panel")
        self.link_budget_checkbox.setToolTip(
            "Tick BEFORE Start: taps the standard power points (sender out, each "
            "tag's input, each tag's reflected output, each receiver's input) and "
            "opens a live table of the measured power in dBm at each, next to that "
            "channel's noise floor. Run it during a burst (Fragments tab filling) "
            "to see the budget; the Peak column holds the burst level so you can "
            "read it after. One run is enough -- the taps are passive.")
        settings_form.addRow(self.link_budget_checkbox)
        palette_layout.addLayout(settings_form)
        self.main_splitter.addWidget(palette_box)

        # A splitter pane has to be an actual widget, not a bare layout
        # -- wrapped in center_widget purely to give the toolbar+canvas
        # column a widget identity.
        center_widget = QtWidgets.QWidget()
        center_col = QtWidgets.QVBoxLayout(center_widget)

        toolbar = QtWidgets.QHBoxLayout()
        self.validate_button = QtWidgets.QPushButton("Validate")
        self.start_button = QtWidgets.QPushButton("Start")
        self.stop_button = QtWidgets.QPushButton("Stop")
        self.autowire_button = QtWidgets.QPushButton("Auto-wire selected")
        self.autowire_button.setToolTip(
            "Select a sender and/or a receiver PLUS the tags to wire them to (rubber-"
            "band select, or ctrl/shift-click), then click this -- wires every selected "
            "tag to the selected sender's Carrier_Out and/or the selected receiver's "
            "Antenna_In in one go, instead of dragging each wire by hand. Safe to click "
            "again: it never creates the same connection twice."
        )
        self.copy_button = QtWidgets.QPushButton("Copy")
        self.copy_button.setToolTip(
            "Select exactly one node and click this (or Ctrl+C) to copy it. For a tag "
            "that's already wired to a sender and/or receiver, Paste also recreates "
            "that same wiring on the new copy -- wire one tag, then Copy/Paste it "
            "repeatedly instead of wiring each one by hand."
        )
        self.paste_button = QtWidgets.QPushButton("Paste")
        self.paste_button.setToolTip("Paste the last copied node (or Ctrl+V), offset "
                                      "slightly so repeated pastes don't stack exactly on top of each other.")
        self.clear_button = QtWidgets.QPushButton("Clear canvas")
        self.save_button = QtWidgets.QPushButton("Save...")
        self.load_button = QtWidgets.QPushButton("Load...")
        self.save_default_button = QtWidgets.QPushButton("Save as Default")
        # calibration-plan item 8: every channel has its own fading seed
        # (Advanced -> "Fading Seed"). Ticked (default): runs reuse those
        # seeds, so a run can be repeated exactly. Unticked: each Start
        # gives every channel a fresh seed and KEEPS it -- tick again to
        # replay that run. A reader's two hidden legs always share a seed.
        self.same_fades_checkbox = QtWidgets.QCheckBox("Same fades every run")
        self.same_fades_checkbox.setChecked(True)
        self.same_fades_checkbox.setToolTip(
            "Only matters when a channel's Fading Model is Rician or Rayleigh.\n"
            "Ticked: every Start reuses each channel's Fading Seed, so the fades are\n"
            "identical run to run (good for comparing settings).\n"
            "Unticked: every Start picks a new random seed for every channel and keeps\n"
            "it (good for averaging over many fades). Tick it again to repeat the last run.\n"
            "New channels always get their own random seed; a reader's forward and\n"
            "return legs always share one, since they are the same physical path.")
        self.stop_button.setEnabled(False)
        for b in (self.validate_button, self.start_button, self.stop_button, self.same_fades_checkbox,
                  self.autowire_button,
                  self.copy_button, self.paste_button,
                  self.clear_button, self.save_button, self.load_button, self.save_default_button):
            toolbar.addWidget(b)
        toolbar.addStretch(1)
        center_col.addLayout(toolbar)

        self.view = CanvasView(self)
        # Floor so the splitter handle can't shrink the canvas to
        # nothing, while still leaving plenty of room to shrink.
        self.view.setMinimumWidth(200)
        center_col.addWidget(self.view, 1)

        self.main_splitter.addWidget(center_widget)

        # Decoded-packet display: one QDockWidget per receiver (see
        # _rebuild_decoder_docks()). Built empty; populated from
        # on_start() once the run's receivers are known.
        self.decoder_docks = {}    # decoder_id -> QDockWidget
        self.decoder_tables = {}   # decoder_id -> QTableWidget (fragments)
        self.message_tables = {}  # decoder_id -> QTableWidget (reassembled
                                   # messages -- see message_framer.py)
        self.decoder_ber_stats = {}   # decoder_id -> {"errors", "bits"}
        self.decoder_ber_labels = {}  # decoder_id -> QLabel (cumulative BER)
        self.decoder_preambles = {}   # decoder_id -> synced preamble string
        # Live LinkBudgetWindow for the current run (toolbar "Link
        # budget" checkbox), or None. Probes inside it are torn down by
        # on_stop() BEFORE the flowgraph stops, same rule as the
        # signal-view window.
        self._link_budget_window = None
        # rx node_id -> [{"snr_db", "ber", "n_wrong", "n_bits", "tag_id"}, ...]
        # -- "Capture point"'s running BER-vs-SNR measurements for that
        # receiver. Deliberately NOT reset by _rebuild_decoder_docks()
        # (unlike decoder_ber_stats, which IS a per-run figure) -- the
        # whole point is that it survives Start -> Stop -> change
        # distance -> Start again, so each click adds one more point to
        # the SAME growing plot instead of losing prior runs. Cleared
        # only by on_clear() (a fresh canvas). See _capture_ber_snr_
        # point()/_show_ber_vs_snr_plot().
        self.ber_vs_snr_points = defaultdict(list)
        self.setDockNestingEnabled(True)

        # Right panel is just the one "Block" tab. Decoder settings and
        # a channel's own settings both show inline in this same
        # panel (NodeInspector.show_node()/show_edge()) rather than
        # separate tabs.
        self.inspector = NodeInspector(self)
        self.right_tabs = QtWidgets.QTabWidget()
        self.right_tabs.addTab(self.inspector, "Block")
        self.main_splitter.addWidget(self.right_tabs)

        # Stretch factors: whole-window resize grows/shrinks the canvas
        # pane (1) first; palette (0) and inspector (2) stay at whatever
        # width their handle was last dragged to. Handles stay freely
        # draggable down to each pane's own minimumWidth floor.
        # No explicit setSizes() here: before the window is shown, the
        # splitter has no real geometry and a pixel-size call is a
        # silent no-op (confirmed directly) -- the stretch factors +
        # each pane's sizeHint/minimumWidth already produce a
        # reasonable starting split once shown.
        self.main_splitter.setStretchFactor(0, 0)
        self.main_splitter.setStretchFactor(1, 1)
        self.main_splitter.setStretchFactor(2, 0)

        self.view.scene().selectionChanged.connect(self.on_selection_changed)

        self.validate_button.clicked.connect(self.on_validate)
        self.start_button.clicked.connect(self.on_start)
        self.stop_button.clicked.connect(self.on_stop)
        self.autowire_button.clicked.connect(self.auto_wire_selected)
        self.copy_button.clicked.connect(self.copy_selected)
        self.paste_button.clicked.connect(self.paste_clipboard)
        self.clear_button.clicked.connect(self.on_clear)
        self.save_button.clicked.connect(self.on_save_as)
        self.load_button.clicked.connect(self.on_load)
        self.save_default_button.clicked.connect(self.on_save_as_default)

        self.timer = QtCore.QTimer()
        self.timer.setInterval(self.DECODER_POLL_INTERVAL_MS)
        self.timer.timeout.connect(self.poll_packets)

        self.status = QtWidgets.QStatusBar()
        self.setStatusBar(self.status)

        # "set a default config to start the UI so i can test fast" --
        # auto-load whatever was last saved as the default layout
        # (canvas_default_layout.json, next to this file) instead of
        # opening to an empty canvas every time. A shipped default
        # (2-tag BPSK, the modulation that's actually been run
        # end-to-end) comes with this file; "Save as Default" lets you
        # replace it with whatever you'd rather start from.
        if os.path.exists(DEFAULT_LAYOUT_PATH):
            try:
                with open(DEFAULT_LAYOUT_PATH) as f:
                    self._load_layout_dict(json.load(f))
                self.status.showMessage(f"Loaded default layout from {DEFAULT_LAYOUT_PATH}", 4000)
            except Exception as e:
                self.status.showMessage(f"Couldn't load default layout: {e}", 6000)

    # --- model mutation, called by CanvasView on drop / finished edge drag ---

    def add_node(self, type_name, scene_pos, node_id=None, params=None, payload=None,
                 decoder_params=None, payload_mode=None, message_text=None, chunk_bytes=None,
                 file_bytes=None, file_name=None, order_seq=None, packets_per_wake=None,
                 tag_loss_db=None, avg_len_auto=None,
                 energy_per_bit=None, energy_static_rate=None,
                 energy_switch_mode=None, energy_c_gate_fF=None, energy_vdd=None,
                 energy_r_bias_ohm=None, energy_duty_cycle=None,
                 decode_snr_threshold_db=None,
                 ring_fade_margin_db=None,
                 analog_sensor_mode=None, analog_sensor_hz=None,
                 add_to_scene=True, icon_type_name=None):
        """add_to_scene=False registers the NodeItem in self.nodes
        without scene().addItem() -- used only for a reader's hidden rx
        half, which never draws or is clickable. icon_type_name passes
        through to NodeItem (None = look up by own type_name);
        add_reader() and _load_layout_dict() pass "reader" for a
        reader's visible sender. node_id/params/.../file_name let
        _load_layout_dict() recreate a saved node exactly, left at
        NodeItem's defaults if missing (older layout). order_seq: None
        allocates fresh; _convert_node_modulation() passes the old
        item's value through so a modulation switch doesn't look like a
        new tag for tag_id purposes. packets_per_wake: the readable
        repeat count packet_bits is derived from (see NodeItem.
        packets_per_wake/full_cycle_bits()) -- params' own "packet_bits"
        key, if passed, is always overwritten by the fresh derivation
        below rather than kept as a raw hand-set number."""
        if node_id is None:
            self._node_counter[type_name] += 1
            node_id = f"{type_name}{self._node_counter[type_name]}"
            while node_id in self.nodes:
                self._node_counter[type_name] += 1
                node_id = f"{type_name}{self._node_counter[type_name]}"
        item = NodeItem(node_id, type_name, self, scene_pos, icon_type_name=icon_type_name)
        if order_seq is not None:
            item.order_seq = order_seq
            self._next_order_seq = max(self._next_order_seq, order_seq + 1)
        else:
            item.order_seq = self._next_order_seq
            self._next_order_seq += 1
        if params:
            item.params.update(params)
        if payload is not None:
            item.payload = list(payload)
        if decoder_params and item.decoder_params is not None:
            item.decoder_params.update(decoder_params)
        if payload_mode is not None and item.payload_mode is not None:
            item.payload_mode = payload_mode
        if message_text is not None and item.message_text is not None:
            item.message_text = message_text
        if chunk_bytes is not None and item.chunk_bytes is not None:
            item.chunk_bytes = chunk_bytes
        if file_bytes is not None and item.file_bytes is not None:
            item.file_bytes = file_bytes
        if file_name is not None and item.file_name is not None:
            item.file_name = file_name
        if tag_loss_db is not None and item.tag_loss_db is not None:
            item.tag_loss_db = float(tag_loss_db)
        if avg_len_auto is not None and item.avg_len_auto is not None:
            item.avg_len_auto = bool(avg_len_auto)
        if packets_per_wake is not None and item.packets_per_wake is not None:
            # Explicit intent -- a fresh node whose caller actually
            # knows a packets_per_wake value (paste_clipboard(),
            # _convert_node_modulation(), or a layout saved AFTER this
            # feature existed). Recompute packet_bits now that payload/
            # payload_mode/message_text/chunk_bytes/file_bytes above are
            # all set on `item` -- mirrors NodeItem.__init__'s own
            # initial derivation, but against THIS node's actual loaded/
            # pasted/converted content rather than a brand-new tag's
            # defaults. No receiver is wired yet at node-creation time
            # (this runs before the edges loop in both _load_layout_
            # dict() and paste_clipboard()), so the preamble length
            # falls back to the simulator's own default PREAMBLE --
            # correct for the overwhelming common case (every receiver's
            # own preamble itself defaults to PREAMBLE; only an explicit
            # per-receiver edit would disagree), and NodeInspector.
            # _update_packets_per_wake_info() recomputes again against
            # the REAL wired preamble the first time this tag's
            # inspector panel is shown or edited.
            item.packets_per_wake = packets_per_wake
            item.params["packet_bits"] = item.packets_per_wake * item.full_cycle_bits(len(PREAMBLE))
        elif item.packets_per_wake is not None and params and "packet_bits" in params:
            # No packets_per_wake given, but a raw packet_bits WAS --
            # an old layout saved before this feature existed (or any
            # other caller handing add_node() a literal params dict).
            # That number is a deliberately-tuned burst duration (the
            # whole reason this feature exists at all -- see this
            # window's "packet_bits is like smth around 10000" ask), so
            # it must NOT be silently clobbered down to the brand-new-
            # tag default (3) just because this concept didn't exist
            # when it was saved. Leave packet_bits exactly as already
            # loaded (item.params.update(params) above already applied
            # it) and back-derive a readable repeat count FROM it
            # instead, purely so "Packets to Send" in the inspector
            # shows something consistent with what's actually configured.
            cycle_bits = item.full_cycle_bits(len(PREAMBLE)) or 1
            item.packets_per_wake = max(1, round(params["packet_bits"] / cycle_bits))
        # Else: brand new tag, nothing passed at all -- NodeItem.
        # __init__ already derived packet_bits from its own fresh-tag
        # default (3) before add_node() was ever called; nothing left
        # to do here.
        if energy_per_bit is not None and item.energy_per_bit is not None:
            item.energy_per_bit = energy_per_bit
        if energy_static_rate is not None and item.energy_static_rate is not None:
            item.energy_static_rate = energy_static_rate
        if energy_switch_mode is not None and item.energy_switch_mode is not None:
            item.energy_switch_mode = energy_switch_mode
        if energy_c_gate_fF is not None and item.energy_c_gate_fF is not None:
            item.energy_c_gate_fF = energy_c_gate_fF
        if energy_vdd is not None and item.energy_vdd is not None:
            item.energy_vdd = energy_vdd
        if energy_r_bias_ohm is not None and item.energy_r_bias_ohm is not None:
            item.energy_r_bias_ohm = energy_r_bias_ohm
        if energy_duty_cycle is not None and item.energy_duty_cycle is not None:
            item.energy_duty_cycle = energy_duty_cycle
        # type_name-gated, not "item.X is not None" like the energy_*
        # fields above -- every NodeItem already has a non-None default
        # (DECODE_RANGE_SNR_THRESHOLD_DB) regardless of type, so that
        # guard wouldn't actually restrict this to receivers. Gated on
        # rx_* (standalone receiver OR a reader's hidden rx half, both
        # of which use that prefix), not "sender" -- decode_snr_
        # threshold_db moved to being receiver-owned (see NodeItem.
        # __init__'s show_decode_range comment for why).
        if decode_snr_threshold_db is not None and type_name.startswith("rx_"):
            item.decode_snr_threshold_db = decode_snr_threshold_db
        if ring_fade_margin_db is not None:
            item.ring_fade_margin_db = float(ring_fade_margin_db)
        if analog_sensor_mode is not None and item.analog_sensor_mode is not None:
            item.analog_sensor_mode = analog_sensor_mode
        if analog_sensor_hz is not None and item.analog_sensor_hz is not None:
            item.analog_sensor_hz = float(analog_sensor_hz)
        if add_to_scene:
            self.view.scene().addItem(item)
            self.view._update_node_scale_mode()  # new node respects a zoomed-out view
        self.nodes[node_id] = item
        if add_to_scene:
            self.view.update_scene_bounds()
        self.status.showMessage(f"Added {type_name} as '{node_id}'", 3000)
        return item

    READER_DEFAULT_RX_TYPE = "rx_bpsk"

    def add_reader(self, scene_pos, rx_type_name=None):
        """Places a combined "reader" as one visible block with one
        connectable port. On canvas: an ordinary 'sender' NodeItem (one
        real port, Carrier_Out) id "reader1"... Its reader_partner is a
        real rx_* NodeItem created with add_to_scene=False (never draws
        or clickable) -- no second box to keep in sync.

        Wiring the visible output to a tag is the real forward leg;
        _wire_reader_shadow_return() (add_edge()) auto-creates the
        matching tag->rx return edge as an invisible shadow, mirroring
        channel_params so both legs share one distance, and greys out
        the tag's output port so it can't be hand-wired a second time.

        NodeInspector shows the hidden rx's params (si_enable/
        si_isolation_db included, unlike a standalone rx) as "Receiver
        Settings (this reader)". si_enable is forced back on here since
        NODE_SEED_OVERRIDES defaults a fresh standalone rx to 0.
        icon_type_name="reader" gives the visible half its own icon."""
        rx_type_name = rx_type_name or self.READER_DEFAULT_RX_TYPE
        self._node_counter["reader"] += 1
        reader_id = f"reader{self._node_counter['reader']}"
        while reader_id in self.nodes:
            self._node_counter["reader"] += 1
            reader_id = f"reader{self._node_counter['reader']}"
        sender_item = self.add_node(
            "sender", scene_pos, node_id=reader_id, icon_type_name="reader")
        rx_item = self.add_node(
            rx_type_name, scene_pos, node_id=f"{reader_id}_rx", add_to_scene=False)
        rx_item.params["si_enable"] = 1
        rx_item.reader_partner = sender_item
        sender_item.reader_partner = rx_item
        self.status.showMessage(
            f"Added combined reader '{reader_id}'. Wire its one output straight to a tag's "
            "Carrier_In to connect both the forward and return legs at once.",
            6000,
        )
        return sender_item, rx_item

    def add_edge(self, from_node, from_port_name, to_node, to_port_name):
        if from_node is to_node:
            self.status.showMessage("Can't connect a node to itself.", 4000)
            return None
        edge = EdgeItem(from_node, from_port_name, to_node, to_port_name)
        self.view.scene().addItem(edge)
        self.edges.append(edge)
        self._update_wake_ranges()
        if edge.role == "forward" and from_node.reader_partner is not None:
            # from_node is a reader's visible sender; wire the hidden
            # return leg FIRST, before the modulation auto-match below
            # -- that check needs _find_upstream_tags(rx_item) to see
            # this tag via the shadow edge, or it'll count 0, not 1.
            # Safe even if auto-match then rebuilds the rx:
            # _convert_node_modulation() re-derives a fresh shadow for
            # whichever forward edge feeds the rebuilt rx, and `edge`
            # itself survives (neither endpoint is the rx).
            self._wire_reader_shadow_return(edge)
            self._maybe_auto_match_reader_modulation(from_node.reader_partner, to_node)
        return edge

    def _wire_reader_shadow_return(self, forward_edge):
        """Auto-creates the matching tag->rx return edge once a
        reader's visible output is wired into a tag: a normal EdgeItem
        (role="return"), appended to self.edges so scene_to_topology()
        builds its channel normally, but never scene().addItem()'d --
        only the one forward arrow the user drew appears on screen.
        Also greys out the tag's output port so it can't be re-wired
        elsewhere while claimed by a reader (the port is greyed, not
        the edge -- the visible forward edge stays normal-colored)."""
        rx = forward_edge.from_node.reader_partner
        tag = forward_edge.to_node
        if not tag.out_ports or not rx.in_ports:
            return
        out_port, in_port = tag.out_ports[0].name, rx.in_ports[0].name
        if self._edge_exists(tag, out_port, rx, in_port):
            return
        shadow = EdgeItem(tag, out_port, rx, in_port)
        shadow.is_reader_shadow = True
        # A reader's forward and return legs are the same physical path
        # (one antenna, same air), so they must fade TOGETHER: same seed.
        # Later edits to the forward leg's seed are mirrored here by
        # _on_channel_param_changed() like every other channel setting.
        if forward_edge.channel_params is not None and shadow.channel_params is not None:
            shadow.channel_params["fade_seed"] = forward_edge.channel_params.get(
                "fade_seed", shadow.channel_params["fade_seed"])
        self.edges.append(shadow)  # deliberately never scene().addItem()'d -- see docstring
        forward_edge.reader_shadow = shadow
        if tag.out_ports:
            out_handle = tag.port_handles.get(("out", tag.out_ports[0].name))
            if out_handle is not None:
                out_handle.set_auto_wired(True)
        self._update_wake_ranges()

    def _maybe_auto_match_reader_modulation(self, rx_item, tag_item):
        """Wiring the FIRST tag into a reader's rx auto-switches that
        rx's modulation to match. A one-time nudge, not a standing link
        -- a second, differently-modulated tag wired in later does NOT
        re-switch it. Returns True iff it actually switched."""
        if len(self._find_upstream_tags(rx_item)) != 1:
            return False
        tag_modulation = TYPE_TO_MODULATION.get(tag_item.type_name)
        rx_modulation = TYPE_TO_MODULATION.get(rx_item.type_name)
        if tag_modulation and tag_modulation != rx_modulation:
            self._convert_node_modulation(rx_item, tag_modulation)
            return True
        return False

    def _edge_exists(self, from_node, from_port_name, to_node, to_port_name):
        return any(e.from_node is from_node and e.from_port_name == from_port_name
                   and e.to_node is to_node and e.to_port_name == to_port_name
                   for e in self.edges)

    def auto_wire_selected(self):
        """Select a sender and/or receiver plus the tags to connect
        them to, click the toolbar button, and every selected tag gets
        wired to both in one pass -- same edges as dragging each by
        hand, just without the dragging."""
        selected_nodes = [i for i in self.view.scene().selectedItems() if isinstance(i, NodeItem)]
        senders = [n for n in selected_nodes if n.type_name == "sender"]
        receivers = [n for n in selected_nodes if n.type_name.startswith("rx_")]
        tags = [n for n in selected_nodes if n.type_name.startswith("tag_")]

        if len(senders) > 1 or len(receivers) > 1:
            self.status.showMessage(
                "Select at most one sender and one receiver (plus the tags) to auto-wire.", 5000)
            return
        if not tags or (not senders and not receivers):
            self.status.showMessage(
                "Select a sender and/or a receiver, plus the tag(s) to wire them to, then "
                "click Auto-wire selected.", 5000)
            return

        created = 0
        if senders and senders[0].out_ports:
            sender = senders[0]
            out_port = sender.out_ports[0].name
            for tag in tags:
                if not tag.in_ports:
                    continue
                in_port = tag.in_ports[0].name
                if self._edge_exists(sender, out_port, tag, in_port):
                    continue
                self.add_edge(sender, out_port, tag, in_port)
                created += 1
        if receivers and receivers[0].in_ports:
            rx = receivers[0]
            in_port = rx.in_ports[0].name
            for tag in tags:
                if not tag.out_ports:
                    continue
                out_port = tag.out_ports[0].name
                if self._edge_exists(tag, out_port, rx, in_port):
                    continue
                self.add_edge(tag, out_port, rx, in_port)
                created += 1

        if created:
            self.status.showMessage(f"Auto-wired {created} connection(s).", 4000)
        else:
            self.status.showMessage("Nothing to wire -- those connections already exist.", 4000)

    def update_edges_for_node(self, node_item):
        for edge in self.edges:
            if edge.from_node is node_item or edge.to_node is node_item:
                if edge.is_reader_shadow:
                    # A reader's hidden return leg never measures its
                    # own distance -- it mirrors the ONE visible channel
                    # (the forward edge the user actually wired) a few
                    # lines below instead, since "only one channel, same
                    # physical path" is the whole point of a monostatic
                    # reader. Still needs update_path() so its endpoints
                    # stay correct for scene_to_topology()'s own distance
                    # math, even though nothing ever draws it.
                    edge.update_path()
                    continue
                edge.update_path()
                if edge.role is not None:
                    edge.sync_distance_from_position()
                    self.inspector.refresh_channel_distance(edge)
                    if edge.role == "forward":
                        # Dragging EITHER endpoint (the tag or its
                        # sender) changes this edge's actual distance,
                        # which feeds the tag's own harvested-energy
                        # estimate -- see NodeInspector._update_energy_
                        # info_label(). edge.to_node is always the tag
                        # on a forward edge (see _edge_channel_role()).
                        self.inspector.refresh_energy_info(edge.to_node)
                        if edge.reader_shadow is not None:
                            edge.reader_shadow.channel_params.update(edge.channel_params)
        self._update_wake_ranges()
        self.view.update_scene_bounds()
        # No position-lock needed here any more: a combined reader is ONE
        # visible node now (see add_reader()) -- its hidden rx half is
        # never added to the scene, so nothing can ever drag it
        # independently, and there's no second on-canvas position left
        # to keep in sync with this one.

    def _update_wake_ranges(self):
        """Redraws every visible wake-up-range AND decode-range ring
        (plus each tag's colored icon margin) from scratch -- clear
        everything, rebuild from current state, rather than tracking
        which ring a given edit staled. Called on node move, any
        formula-feeding param edit, either checkbox, and wire/unwire of
        a forward or return edge.

        Two rings per tag, same color, independently gated, different
        leg AND different owner:
        - Solid wake-up ring: one per forward edge into a tag whose
          SENDER has show_wake_ranges on, centered on the SENDER, radius
          from _wake_up_radius_m() using that edge's own channel_params.
          Sender-owned because whether the tag wakes up is a property of
          the forward (power-up) leg.
        - Dashed decode-range ring: drawn for the same tag whenever its
          return edge's RECEIVER has show_decode_range on (independent
          of the wake-up checkbox above -- see NodeInspector._add_
          decode_range_controls()'s own comment for why: decode success
          is a receiver-side question, not the sender's), centered on
          the RECEIVER, radius from _decode_range_m() using the tag's
          own gamma0/gamma1 params, the forward edge's channel_params
          (tx_power_send/freq/gains) and the return edge's channel_params
          plus that receiver's own decode_snr_threshold_db. See
          _decode_snr_db()'s docstring for exactly what this does and
          does not model.
        Still requires a forward edge to exist at all (the formula needs
        the forward leg's own tx_power_send/freq/gains), but drawing it
        no longer depends on the sender's show_wake_ranges checkbox.
        Neither ring is a function of edge distance -- each is the max
        distance its own leg would still work at; dragging the tag moves
        it relative to these fixed rings (the whole point). Non-finite/
        non-positive/zero radius is skipped rather than drawn, for
        either ring independently. tag.set_identity_highlight() fires if
        EITHER ring actually gets drawn for that tag, not just the
        wake-up one -- a tag visible only via its decode ring still
        deserves its color on the canvas."""
        scene = self.view.scene()
        for item in self.wake_range_items:
            scene.removeItem(item)
        self.wake_range_items = []
        for node in self.nodes.values():
            if node.type_name.startswith("tag_"):
                node.set_identity_highlight(None)

        for edge in self.edges:
            if edge.role != "forward" or edge.channel_params is None:
                continue
            sender, tag = edge.from_node, edge.to_node
            tx_power_send = sender.params.get("tx_power_send")
            freq = edge.channel_params.get("freq")
            g_reader_dbi = edge.channel_params.get("g_reader_dbi")
            g_tag_dbi = _effective_g_tag_dbi(edge.channel_params)  # minus polarization loss
            color = _tag_identity_color(tag.order_seq)
            border_color = QtGui.QColor(color)
            border_color.setAlpha(220)
            ring_drawn_for_tag = False

            if sender.show_wake_ranges:
                p_th = tag.params.get("p_th")
                if p_th is not None:
                    # fade margin: the tag must harvest margin-dB more than p_th
                    p_th = float(p_th) * 10 ** (float(sender.ring_fade_margin_db or 0.0) / 10.0)
                radius_m = (
                    _wake_up_radius_m(float(tx_power_send), float(p_th), float(freq),
                                       float(g_reader_dbi), float(g_tag_dbi),
                                       float(edge.channel_params.get("path_loss_exp", 2.0)))
                    if tx_power_send is not None and p_th is not None and freq
                    else float("inf"))
                if radius_m > 0 and radius_m != float("inf"):
                    radius_px = radius_m * PIXELS_PER_METER
                    center = sender.sceneBoundingRect().center()
                    ellipse = QtWidgets.QGraphicsEllipseItem(
                        center.x() - radius_px, center.y() - radius_px,
                        radius_px * 2, radius_px * 2)
                    # Filled, not just an outline -- an earlier NoBrush/
                    # thin-dashed-line version ("low opacity", per
                    # feedback) was very easy to lose against the grid
                    # background/other rings, especially with several
                    # tags' circles overlapping. Same per-tag color on
                    # both the fill (translucent, so nodes/edges drawn
                    # on top of it -- see zValue below -- and
                    # overlapping rings from OTHER tags stay readable)
                    # and the border (solid, near-opaque, so the
                    # boundary itself -- the actual point of the ring --
                    # still reads clearly even where two tags' fills
                    # overlap and blend).
                    fill_color = QtGui.QColor(color)
                    fill_color.setAlpha(60)
                    ellipse.setBrush(QtGui.QBrush(fill_color))
                    # Outline width only (NOT the fill/circle size) --
                    # per explicit feedback that with several tags'
                    # rings on screen at once, the boundary itself ("the
                    # actual point of the ring") is the thing that needs
                    # to stay readable where rings overlap.
                    ellipse.setPen(QtGui.QPen(border_color, 5))
                    ellipse.setZValue(-2)  # under edges/nodes, same convention as EdgeItem's -1
                    ellipse.setFlag(QtWidgets.QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, False)
                    scene.addItem(ellipse)
                    self.wake_range_items.append(ellipse)
                    ring_drawn_for_tag = True

                    # Small tag_id label identifying which tag this ring
                    # belongs to -- can't curve text along the ellipse's
                    # own outline in Qt's graphics view without building
                    # a custom path-text item, so per the user's own
                    # stated fallback, it's placed just above the ring's
                    # top point instead, attached to the line visually
                    # by color + proximity rather than by sitting
                    # literally on top of the stroke.
                    label = QtWidgets.QGraphicsSimpleTextItem(tag.node_id)
                    label_font = label.font()
                    label_font.setPointSize(15)
                    label_font.setBold(True)
                    label.setFont(label_font)
                    label.setBrush(QtGui.QBrush(border_color))
                    label_rect = label.boundingRect()
                    label.setPos(
                        center.x() - label_rect.width() / 2.0,
                        center.y() - radius_px - label_rect.height())
                    label.setZValue(-2)
                    label.setFlag(QtWidgets.QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, False)
                    scene.addItem(label)
                    self.wake_range_items.append(label)

            # Decode-range ring (return leg): a SECOND ring for the same
            # tag, dashed so it reads as distinct from the solid wake-up
            # ring above even when they're nested, drawn only once this
            # tag's return edge (tag -> rx) actually exists AND that
            # return edge's own receiver has show_decode_range on --
            # independent of sender.show_wake_ranges above (used to
            # share that one checkbox; moved off it per explicit
            # feedback that a receiver-side concern shouldn't ride on a
            # sender-side toggle). A tag wired to a sender but not yet
            # to any receiver, or wired to a receiver with the toggle
            # off, has nothing to draw here, same "nothing to draw yet"
            # treatment the wake-up ring gives a missing forward edge.
            # Centered on the RECEIVER, not the sender: the two are the
            # same point for a combined "reader" node (the common case --
            # EdgeItem._wire_reader_shadow_return() ties both legs'
            # distance together for exactly this setup), but a
            # standalone, separately-placed sender/rx pair genuinely has
            # two different "how far can X be" questions, and this ring
            # answers the receiver's one.
            ret_edge = next((e for e in self.edges
                              if e.role == "return" and e.from_node is tag), None)
            if ret_edge is None or ret_edge.channel_params is None:
                if ring_drawn_for_tag:
                    tag.set_identity_highlight(color)
                continue
            if tag.type_name in ANALOG_TAG_TYPES:
                # No packet decode exists for the analog tags (their
                # receivers read a sensor value, not bits), so there is
                # no decode ring to draw -- the wake-up ring above is the
                # only ring they get. Their gammas also use the
                # custom_g0_* names the formula below doesn't read.
                if ring_drawn_for_tag:
                    tag.set_identity_highlight(color)
                continue
            receiver = ret_edge.to_node
            if not receiver.show_decode_range:
                if ring_drawn_for_tag:
                    tag.set_identity_highlight(color)
                continue
            tag_eff = _apply_tag_loss(tag.params, tag.tag_loss_db)  # same values the block gets
            gamma0_mag = tag_eff.get("gamma0_mag")
            gamma0_phase_deg = tag_eff.get("gamma0_phase_deg")
            gamma1_mag = tag_eff.get("gamma1_mag")
            gamma1_phase_deg = tag.params.get("gamma1_phase_deg")
            ret_freq = ret_edge.channel_params.get("freq")
            ret_g_reader_dbi = ret_edge.channel_params.get("g_reader_dbi")
            ret_g_tag_dbi = _effective_g_tag_dbi(ret_edge.channel_params)
            ret_noise_volt_c1 = ret_edge.channel_params.get("noise_volt_c1")
            if (tx_power_send is None or not freq or gamma0_mag is None
                    or gamma1_mag is None or not ret_freq or ret_noise_volt_c1 is None):
                if ring_drawn_for_tag:
                    tag.set_identity_highlight(color)
                continue
            # receiver.decode_snr_threshold_db -- THIS receiver's own
            # user-editable SNR figure (NodeInspector._add_decode_range_
            # controls()'s threshold_spin), not the sender's and not the
            # module default. See that spinbox's own tooltip for why
            # this is deliberately NOT a fixed constant: the right "can
            # decode" SNR genuinely differs by modulation/detector, so
            # it's a value the user calibrates against their own
            # measured BER, not a universal truth.
            # + this receiver's fade margin, - the averaging gain when its
            # averaging is ticked (the ring's SNR is per-sample; averaging L
            # samples cuts noise by 10*log10(L) dB, same as the BER plot)
            snr_threshold_db = (receiver.decode_snr_threshold_db
                                + float(receiver.ring_fade_margin_db or 0.0)
                                - _rx_avg_gain_db(receiver, tag.params.get("bit_rate")))
            decode_radius_m = _decode_range_m(
                float(tx_power_send),
                float(freq), float(g_reader_dbi), float(g_tag_dbi),
                float(gamma0_mag), float(gamma0_phase_deg),
                float(gamma1_mag), float(gamma1_phase_deg),
                float(ret_freq), float(ret_g_reader_dbi), float(ret_g_tag_dbi),
                float(ret_noise_volt_c1),
                snr_threshold_db=snr_threshold_db,
                fwd_path_loss_exp=float(edge.channel_params.get("path_loss_exp", 2.0)),
                ret_path_loss_exp=float(ret_edge.channel_params.get("path_loss_exp", 2.0)),
                # Square-wave subcarrier tags put only the fundamental's
                # 2/pi of the swing into each tone (the Voigt sideband
                # factor); the classic tags use the whole swing.
                swing_scale=(2.0 / math.pi if tag.type_name == "tag_fsk" else 1.0))
            if not (decode_radius_m > 0) or decode_radius_m == float("inf"):
                if ring_drawn_for_tag:
                    tag.set_identity_highlight(color)
                continue

            decode_radius_px = decode_radius_m * PIXELS_PER_METER
            decode_center = receiver.sceneBoundingRect().center()
            decode_ellipse = QtWidgets.QGraphicsEllipseItem(
                decode_center.x() - decode_radius_px, decode_center.y() - decode_radius_px,
                decode_radius_px * 2, decode_radius_px * 2)
            # No fill (NoBrush) -- this ring commonly nests inside or
            # overlaps the solid wake-up ring above (same tag, same
            # general area), and two translucent fills stacked would
            # blend into a third, misleading color. The dashed, same-
            # hue border is enough to trace it back to its tag while
            # staying visually distinct from the solid ring.
            decode_ellipse.setBrush(QtGui.QBrush(QtCore.Qt.BrushStyle.NoBrush))
            decode_pen = QtGui.QPen(border_color, 3)
            decode_pen.setStyle(QtCore.Qt.PenStyle.DashLine)
            decode_ellipse.setPen(decode_pen)
            decode_ellipse.setZValue(-2)
            decode_ellipse.setFlag(QtWidgets.QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, False)
            scene.addItem(decode_ellipse)
            self.wake_range_items.append(decode_ellipse)
            ring_drawn_for_tag = True

            decode_label = QtWidgets.QGraphicsSimpleTextItem(
                f"{tag.node_id} decode @ {snr_threshold_db:g}dB")
            decode_label_font = decode_label.font()
            decode_label_font.setPointSize(11)
            decode_label_font.setItalic(True)
            decode_label.setFont(decode_label_font)
            decode_label.setBrush(QtGui.QBrush(border_color))
            decode_label_rect = decode_label.boundingRect()
            decode_label.setPos(
                decode_center.x() - decode_label_rect.width() / 2.0,
                decode_center.y() - decode_radius_px - decode_label_rect.height())
            decode_label.setZValue(-2)
            decode_label.setFlag(QtWidgets.QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, False)
            scene.addItem(decode_label)
            self.wake_range_items.append(decode_label)

            tag.set_identity_highlight(color)

    def set_channel_edge_distance(self, edge, meters):
        """Inverse of EdgeItem.sync_distance_from_position(): typing a
        distance moves the edge's DOWNSTREAM (right-side) node so the
        on-canvas gap matches -- the tag on a forward (sender->tag)
        edge, the receiver on a return (tag->rx) edge. The upstream
        (left-side) node never moves: typing a return distance no longer
        shoves the tag and silently rewrites the forward distance (the
        old behavior, which made distance sweeps like the LoRea cards
        maddening -- every return edit invalidated the forward leg).
        Moving the node fires NodeItem.itemChange() -> update_edges_for_node()
        as a manual drag would, re-syncing this edge's distance (and any
        other edge touching the moved node) from the new position.

        Forward edges keep the careful behavior: _solve_tag_move() picks
        the tag translation that hits the NEW typed distance while
        leaving the return edge's distance unchanged (circle/circle
        intersection), since the tag sits between two channels. Return
        edges just extend/shrink the tag->rx line to the right (no
        circle solve -- the receiver is a leaf). Note: if several tags
        feed the SAME receiver, moving that receiver re-syncs ALL their
        return distances to the new geometry -- that's real, not a bug;
        per-tag return distances only exist while the rx stays put."""
        if edge.role == "forward":
            anchor_node, anchor_key = edge.from_node, ("out", edge.from_port_name)
            mover_node, mover_key = edge.to_node, ("in", edge.to_port_name)
            other_edge = next((e for e in self.edges
                                if e.role == "return" and e.from_node is mover_node), None)
        elif edge.role == "return":
            anchor_node, anchor_key = edge.from_node, ("out", edge.from_port_name)
            mover_node, mover_key = edge.to_node, ("in", edge.to_port_name)
            other_edge = None  # extend/shrink rightward only, see docstring
        else:
            return

        anchor_pos = anchor_node.port_handles[anchor_key].scenePos()
        target_px = max(0.0, meters) * PIXELS_PER_METER
        delta = self._solve_tag_move(mover_node, mover_key, anchor_pos, target_px, other_edge)
        mover_node.setPos(mover_node.pos() + delta)

    def _solve_tag_move(self, mover_node, mover_key, anchor_pos, target_px, other_edge):
        """Computes the translation for mover_node (a tag) so its
        `mover_key` port ends up exactly target_px from anchor_pos,
        while leaving `other_edge` (the tag's other channel edge, if
        any) at its CURRENT distance -- a circle/circle intersection:
        circle A = positions hitting the new target distance, circle B
        = positions keeping the other edge's distance unchanged (the
        tag's current position already lies on B), so their
        intersection nearest the origin is the least-disruptive move.

        Falls back to a plain ray-slide along the anchor line when
        there's no other edge yet, or when the two distances are
        geometrically incompatible (circles don't intersect) -- the
        other edge just drifts in that fallback case."""
        old_mover_port_pos = mover_node.port_handles[mover_key].scenePos()
        direction = old_mover_port_pos - anchor_pos
        length = QtCore.QLineF(QtCore.QPointF(0, 0), direction).length()
        if length < 1e-6:
            # Coincident ports (e.g. a node dropped right on top of its
            # anchor) -- there's no direction to extend along, so pick an
            # arbitrary one rather than dividing by zero.
            unit = QtCore.QPointF(1.0, 0.0)
        else:
            unit = QtCore.QPointF(direction.x() / length, direction.y() / length)
        fallback_delta = (anchor_pos + unit * target_px) - old_mover_port_pos

        if other_edge is None or other_edge.channel_params is None:
            return fallback_delta

        if other_edge.role == "forward":
            other_anchor_pos = other_edge.from_node.port_handles[
                ("out", other_edge.from_port_name)].scenePos()
            other_mover_key = ("in", other_edge.to_port_name)
        else:
            other_anchor_pos = other_edge.to_node.port_handles[
                ("in", other_edge.to_port_name)].scenePos()
            other_mover_key = ("out", other_edge.from_port_name)
        old_other_port_pos = mover_node.port_handles[other_mover_key].scenePos()
        other_r_px = other_edge.channel_params["distance"] * PIXELS_PER_METER

        # Solve for translation D such that:
        #   |old_mover_port_pos + D - anchor_pos|       == target_px  (circle A)
        #   |old_other_port_pos + D - other_anchor_pos| == other_r_px (circle B)
        center_a = anchor_pos - old_mover_port_pos
        center_b = other_anchor_pos - old_other_port_pos
        d_vec = center_b - center_a
        d = QtCore.QLineF(QtCore.QPointF(0, 0), d_vec).length()
        r1, r2 = target_px, other_r_px

        if d < 1e-6 or d > r1 + r2 or d < abs(r1 - r2):
            # No intersection: centers coincide, or the circles are too
            # far apart / one fully inside the other with no overlap --
            # the two typed distances can't both be hit exactly from the
            # sender/receiver's current canvas placement.
            return fallback_delta

        a = (r1 * r1 - r2 * r2 + d * d) / (2 * d)
        h = max(0.0, r1 * r1 - a * a) ** 0.5
        mid = center_a + d_vec * (a / d)
        perp = QtCore.QPointF(-d_vec.y(), d_vec.x()) * (1.0 / d)
        cand1, cand2 = mid + perp * h, mid - perp * h

        # Pick whichever intersection keeps the tag closest to where it
        # already sits (D nearest (0, 0)) -- the least visually jarring
        # choice, and the natural one since D=(0, 0) already satisfies
        # circle B exactly before this move.
        len1 = QtCore.QLineF(QtCore.QPointF(0, 0), cand1).length()
        len2 = QtCore.QLineF(QtCore.QPointF(0, 0), cand2).length()
        return cand1 if len1 <= len2 else cand2

    def on_selection_changed(self):
        selected = self.view.scene().selectedItems()
        if len(selected) == 1 and isinstance(selected[0], NodeItem):
            self.inspector.show_node(selected[0])
        elif (len(selected) == 1 and isinstance(selected[0], EdgeItem)
              and selected[0].channel_params is not None):
            # Clicking the connecting arrow is "basically a block" --
            # see EdgeItem.role/channel_params and NodeInspector.show_edge().
            self.inspector.show_edge(selected[0])
        else:
            self.inspector.show_node(None)
        # Keep the sweep panel's param dropdown in step with the selection
        # (no-op unless the sweep panel is enabled).
        self._update_sweep_target()

    def delete_selected(self):
        for item in list(self.view.scene().selectedItems()):
            if isinstance(item, NodeItem):
                self._delete_node(item)
            elif isinstance(item, EdgeItem):
                self._delete_edge(item)

    def _delete_node(self, node_item, _cascade_partner=True):
        """_cascade_partner=False is used only by the recursive call
        just below (deleting a reader's OTHER half) and by
        _convert_node_modulation() (rebuilding one half of a reader in
        place must never take its partner down too) -- every other
        caller wants the normal cascading behavior. The leading guard
        makes deleting BOTH halves of one reader in the same
        delete_selected() pass safe: the first call's own cascade
        already removed the second half from self.nodes by the time
        delete_selected()'s loop reaches it directly."""
        if self.nodes.get(node_item.node_id) is not node_item:
            return
        partner = node_item.reader_partner
        for edge in [e for e in self.edges if e.from_node is node_item or e.to_node is node_item]:
            self._delete_edge(edge)
        del self.nodes[node_item.node_id]
        # A reader's hidden rx half (see add_reader()/NodeItem.
        # reader_partner) was deliberately never added to the scene --
        # scene() is None for it, same reason _delete_edge() guards its
        # own removeItem() call for a shadow return edge.
        if node_item.scene() is not None:
            self.view.scene().removeItem(node_item)
        if self.inspector.current_node is node_item:
            self.inspector.show_node(None)
        self._update_wake_ranges()
        if _cascade_partner and partner is not None and partner.node_id in self.nodes:
            self._delete_node(partner, _cascade_partner=False)

    def _delete_edge(self, edge_item):
        if edge_item not in self.edges:
            return
        self.edges.remove(edge_item)
        # A reader's hidden shadow return edge (see
        # _wire_reader_shadow_return()) was deliberately never added
        # to the scene -- scene() is None for it, and QGraphicsScene.
        # removeItem() on an item that was never added to this scene is
        # exactly the thing to avoid calling.
        if edge_item.scene() is not None:
            self.view.scene().removeItem(edge_item)
        if self.inspector.current_edge is edge_item:
            self.inspector.show_node(None)
        if edge_item.reader_shadow is not None:
            # This was a reader's visible forward edge (sender->tag) --
            # take its hidden return leg (tag->rx) down with it, and
            # give the tag's output port back since it's no longer
            # spoken for by this reader.
            shadow = edge_item.reader_shadow
            if shadow in self.edges:
                self.edges.remove(shadow)
            edge_item.reader_shadow = None
            tag = edge_item.to_node
            if tag.out_ports:
                out_handle = tag.port_handles.get(("out", tag.out_ports[0].name))
                if out_handle is not None:
                    out_handle.set_auto_wired(False)
        self._update_wake_ranges()

    def copy_selected(self):
        """Copies the one selected node's data (type, params, payload,
        decoder_params) into self._clipboard as a plain dict -- NOT a
        reference to the live NodeItem, so later edits/deletes of the
        original can't affect a later Paste.

        For a tag_* node, also remembers its wired sender (forward) and
        receiver (return) plus those edges' channel_params (noise/fading,
        NOT distance -- see paste_clipboard()), so a pasted tag arrives
        pre-wired to the same sender/receiver (the "wire one, clone it 9
        times" workflow)."""
        selected_nodes = [i for i in self.view.scene().selectedItems() if isinstance(i, NodeItem)]
        if len(selected_nodes) != 1:
            self.status.showMessage("Select exactly one node to copy.", 4000)
            return
        node = selected_nodes[0]
        if node.reader_partner is not None:
            # Not supported yet -- a combined reader (see add_reader())
            # is visibly one node, but it's still backed by two real
            # NodeItems (the visible sender plus its never-scene-added
            # hidden rx), and this clipboard only ever holds one node's
            # data. Copying just the sender alone would paste a floating
            # sender with no hidden rx behind it at all, silently
            # dropping the "combined reader" behavior entirely --
            # refusing is less confusing than that. (The hidden rx
            # itself can never reach this method in the first place,
            # since selectedItems() only ever contains items that were
            # added to the scene.)
            self.status.showMessage(
                "Copy/paste isn't supported for a combined reader yet -- drag a fresh "
                "'reader' from the palette instead.", 6000)
            return

        fwd_edge = next((e for e in self.edges if e.role == "forward" and e.to_node is node), None)
        ret_edge = next((e for e in self.edges if e.role == "return" and e.from_node is node), None)

        self._clipboard = {
            "type_name": node.type_name,
            "params": dict(node.params),
            "payload": list(node.payload) if node.payload is not None else None,
            "decoder_params": dict(node.decoder_params) if node.decoder_params is not None else None,
            "payload_mode": node.payload_mode,
            "message_text": node.message_text,
            "chunk_bytes": node.chunk_bytes,
            "file_bytes": node.file_bytes,
            "file_name": node.file_name,
            "packets_per_wake": node.packets_per_wake,
            "tag_loss_db": node.tag_loss_db,
            "avg_len_auto": node.avg_len_auto,
            "energy_per_bit": node.energy_per_bit,
            "energy_switch_mode": node.energy_switch_mode,
            "energy_c_gate_fF": node.energy_c_gate_fF,
            "energy_vdd": node.energy_vdd,
            "energy_r_bias_ohm": node.energy_r_bias_ohm,
            "energy_duty_cycle": node.energy_duty_cycle,
            "energy_static_rate": node.energy_static_rate,
            "decode_snr_threshold_db": (
                node.decode_snr_threshold_db if node.type_name.startswith("rx_") else None),
            "ring_fade_margin_db": node.ring_fade_margin_db,
            "analog_sensor_mode": node.analog_sensor_mode,
            "analog_sensor_hz": node.analog_sensor_hz,
            "forward_from": fwd_edge.from_node if fwd_edge is not None else None,
            "forward_channel_params": dict(fwd_edge.channel_params) if fwd_edge is not None else None,
            "return_to": ret_edge.to_node if ret_edge is not None else None,
            "return_channel_params": dict(ret_edge.channel_params) if ret_edge is not None else None,
            # Where the NEXT paste should land -- bumped by PASTE_OFFSET
            # after every paste (see paste_clipboard()) so repeated
            # Ctrl+V cascades outward instead of restacking on the exact
            # same spot every time.
            "next_pos": node.sceneBoundingRect().center(),
        }
        self.status.showMessage(f"Copied {node.node_id}. Paste (or Ctrl+V) to duplicate it.", 3000)

    def paste_clipboard(self):
        clip = self._clipboard
        if clip is None:
            self.status.showMessage("Nothing copied yet -- select a node and Copy (or Ctrl+C) first.", 4000)
            return

        paste_pos = clip["next_pos"] + QtCore.QPointF(self.PASTE_OFFSET, self.PASTE_OFFSET)
        clip["next_pos"] = paste_pos  # so the NEXT paste cascades further still
        new_node = self.add_node(clip["type_name"], paste_pos, params=clip["params"],
                                  payload=clip["payload"], decoder_params=clip["decoder_params"],
                                  payload_mode=clip["payload_mode"], message_text=clip["message_text"],
                                  chunk_bytes=clip["chunk_bytes"], file_bytes=clip["file_bytes"],
                                  file_name=clip["file_name"],
                                  packets_per_wake=clip.get("packets_per_wake"),
                                  tag_loss_db=clip.get("tag_loss_db"),
                                  avg_len_auto=clip.get("avg_len_auto"),
                                  energy_per_bit=clip.get("energy_per_bit"),
                                  energy_switch_mode=clip.get("energy_switch_mode"),
                                  energy_c_gate_fF=clip.get("energy_c_gate_fF"),
                                  energy_vdd=clip.get("energy_vdd"),
                                  energy_r_bias_ohm=clip.get("energy_r_bias_ohm"),
                                  energy_duty_cycle=clip.get("energy_duty_cycle"),
                                  energy_static_rate=clip.get("energy_static_rate"),
                                  decode_snr_threshold_db=clip.get("decode_snr_threshold_db"),
                                  ring_fade_margin_db=clip.get("ring_fade_margin_db"),
                                  analog_sensor_mode=clip.get("analog_sensor_mode"),
                                  analog_sensor_hz=clip.get("analog_sensor_hz"))

        # Recreate the same wiring the original tag had, to the SAME
        # sender/receiver (not a copy of them) -- only if that node is
        # still actually on the canvas (checked by identity, not just
        # node_id, in case it was deleted and a new unrelated node
        # happens to reuse the id).
        wired = 0
        sender = clip["forward_from"]
        if sender is not None and sender in self.nodes.values() and sender.out_ports and new_node.in_ports:
            edge = self.add_edge(sender, sender.out_ports[0].name, new_node, new_node.in_ports[0].name)
            if edge is not None and clip["forward_channel_params"] is not None:
                # Carry over the tuned noise/fading/etc, but NOT the
                # copied distance -- this new edge's distance was just
                # computed fresh from the PASTED node's own position
                # (EdgeItem.__init__ -> sync_distance_from_position()),
                # which is the whole point: paste it somewhere, that
                # position IS its distance, same as any other edge.
                other = {k: v for k, v in clip["forward_channel_params"].items()
                         if k not in CHANNEL_IDENTITY_PARAMS}  # pasted tag = new paths: own distance, own fades
                edge.channel_params.update(other)
            wired += 1
        rx = clip["return_to"]
        if rx is not None and rx in self.nodes.values() and rx.in_ports and new_node.out_ports:
            edge = self.add_edge(new_node, new_node.out_ports[0].name, rx, rx.in_ports[0].name)
            if edge is not None and clip["return_channel_params"] is not None:
                other = {k: v for k, v in clip["return_channel_params"].items()
                         if k not in CHANNEL_IDENTITY_PARAMS}
                edge.channel_params.update(other)
            wired += 1

        msg = f"Pasted {new_node.node_id}"
        msg += f" with {wired} wire(s) matching the original." if wired else "."
        self.status.showMessage(msg, 4000)
        self.view.scene().clearSelection()
        new_node.setSelected(True)
        # add_edge() above already refreshed the wake-up-range rings, but
        # using the freshly-SEEDED channel_params -- the carried-over
        # freq/g_reader_dbi/g_tag_dbi (see the channel_params.update()
        # calls above) land AFTER that, so one more refresh here is what
        # actually picks those up.
        self._update_wake_ranges()

    def keyPressEvent(self, event):
        ctrl = event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier
        if event.key() in (QtCore.Qt.Key.Key_Delete, QtCore.Qt.Key.Key_Backspace):
            self.delete_selected()
        elif ctrl and event.key() == QtCore.Qt.Key.Key_C:
            self.copy_selected()
        elif ctrl and event.key() == QtCore.Qt.Key.Key_V:
            self.paste_clipboard()
        elif ctrl and event.key() == QtCore.Qt.Key.Key_0:
            self.view.fit_all()
        else:
            super().keyPressEvent(event)

    def _convert_node_modulation(self, node_item, new_modulation):
        """Swaps ONE tag_*/rx_* node to a different modulation's
        underlying registry type (e.g. tag_ook -> tag_bpsk). See
        MODULATION_CHOICES' module comment for why this is deliberately
        scoped to exactly this node and never cascades to anything it's
        wired to.

        Implemented as delete-and-recreate (reusing add_node/_delete_node/
        add_edge rather than mutating a live NodeItem's port set in
        place) because the two types can have a different port count/
        layout and param list -- rebuilding is simpler and far less
        error-prone than surgery on an existing item's PortHandles.
        """
        is_tag = node_item.type_name.startswith("tag_")
        is_rx = node_item.type_name.startswith("rx_")
        if not (is_tag or is_rx):
            return
        key = "tag_type" if is_tag else "rx_type"
        new_type_name = registry.MODULATION_MAP[new_modulation][key]
        if new_type_name == node_item.type_name:
            return

        old_nt = registry.NODE_TYPES[node_item.type_name]
        new_nt = registry.NODE_TYPES[new_type_name]

        # Carry over a shared-name param only if its current value is a
        # deliberate edit, not just the OLD type's default/seed. Several
        # params (gamma0/1_mag/phase_deg, as_real/as_imag, si_isolation_db)
        # have genuinely different correct defaults per modulation -- the
        # gamma pair literally IS the modulation (OOK: big magnitude
        # contrast/same phase; BPSK: near-equal magnitude/opposite phase).
        # Blindly carrying these over left a switched node physically
        # configured for the OLD modulation while labeled as the new one.
        # Fix: compare each shared param's current value to a FRESH node
        # of the OLD type's default/seed -- if they match it was never
        # edited, so let the NEW type's fresh default apply instead; if
        # they differ, the user tuned it deliberately and it survives
        # the switch (slot_id, a hand-tuned bit_rate, etc.).
        old_seed = NODE_SEED_OVERRIDES.get(node_item.type_name, {})
        old_fresh = {p.name: old_seed.get(p.name, p.default) for p in old_nt.params}
        new_seed = NODE_SEED_OVERRIDES.get(new_type_name, {})
        shared = {p.name for p in old_nt.params} & {p.name for p in new_nt.params}
        new_params = {p.name: p.default for p in new_nt.params}
        new_params.update(new_seed)
        for name in shared:
            if name not in node_item.params:
                continue
            old_value = node_item.params[name]
            if old_value != old_fresh.get(name):
                new_params[name] = old_value

        # Positional port-rename map, per direction -- e.g. tag_ook's
        # single "out" <-> tag_fm0's single "Reflection_Out", both being
        # the 1st (and only) "out" port on each type. A port with no
        # same-direction counterpart at that position on the new type
        # maps to None (dropped, reported below).
        def _ports_by_dir(nt):
            return {
                "in": [p.name for p in nt.ports if p.direction == "in"],
                "out": [p.name for p in nt.ports if p.direction == "out"],
            }
        old_pd, new_pd = _ports_by_dir(old_nt), _ports_by_dir(new_nt)
        rename = {}
        for direction in ("in", "out"):
            for i, old_name in enumerate(old_pd[direction]):
                rename[old_name] = new_pd[direction][i] if i < len(new_pd[direction]) else None

        # Snapshot everything needed to rebuild, before the old node (and
        # every edge touching it) gets deleted.
        node_id = node_item.node_id
        # If the id still looks exactly like the auto-generated
        # "<old type><number>" (e.g. "tag_bpsk1"), update it to match the
        # new type (e.g. "tag_ook1") so the label on the canvas doesn't
        # keep showing the old modulation's name after switching --
        # purely cosmetic, never touches a custom id the user actually
        # typed in themselves. Skipped if that name's already taken
        # (another node of the new type already has it).
        m = re.fullmatch(re.escape(node_item.type_name) + r"(\d+)", node_id)
        if m:
            candidate = f"{new_type_name}{m.group(1)}"
            if candidate not in self.nodes or candidate == node_id:
                node_id = candidate
        # ANALOG special case (both directions), decided BEFORE the
        # snapshots below: an analog tag has NO payload concept at all --
        # switching a bit tag to Analog AM/FM must drop its payload/
        # packets state instead of carrying it into a node whose
        # NodeItem rejects it (a stale payload makes the inspector treat
        # the analog tag as a bit tag and crash on its None energy
        # fields), and switching an analog tag back to bits leaves every
        # snapshot None here, so add_node()'s fresh-tag defaults (a raw
        # [1,0,1,1,0] payload, Packets to Send 3, energy defaults)
        # apply -- exactly what a tag converted back from analog should
        # start with.
        new_is_analog = new_type_name in ANALOG_TAG_TYPES
        payload = None if new_is_analog else (
            list(node_item.payload) if node_item.payload is not None else None)
        # payload_mode/message_text/chunk_bytes: carried over exactly as-
        # is, same reasoning as payload/decoder_params right below -- a
        # modulation switch changes HOW bits get on the air, not WHAT
        # message a tag is sending. Missing this (add_node()'s defaults
        # are "raw"/""/4 for any brand-new tag) used to silently revert
        # a text-mode tag back to raw/empty the instant its modulation
        # was switched -- "switch to OOK and nothing shows anymore" is
        # exactly that: both tags got reset to raw mode, so neither one
        # was transmitting a framed message any more at all. None for a
        # non-tag node (rx_*), matching NodeItem.__init__'s own default.
        payload_mode = None if new_is_analog else node_item.payload_mode
        message_text = None if new_is_analog else node_item.message_text
        chunk_bytes = None if new_is_analog else node_item.chunk_bytes
        file_bytes = None if new_is_analog else node_item.file_bytes
        file_name = None if new_is_analog else node_item.file_name
        # packets_per_wake: same reasoning -- a modulation switch
        # shouldn't silently reset how many wake-burst repeats this tag
        # is configured for back to the fresh-tag default. add_node()
        # recomputes packet_bits itself from this against the rebuilt
        # item's own (possibly carried-over) payload/payload_mode/etc,
        # so no separate packet_bits carryover is needed here at all --
        # whatever numeric value new_params ends up with for it (via
        # the shared-param carryover logic above) is always overwritten
        # by that fresh derivation.
        packets_per_wake = node_item.packets_per_wake
        tag_loss_db = node_item.tag_loss_db
        # order_seq carries over too -- see NodeItem.order_seq's own
        # comment and add_node()'s order_seq param: without this, the
        # rebuilt item would get a BRAND NEW (later) order_seq, which
        # is exactly the "tag_id flips when you switch just one tag's
        # modulation" bug this was added to fix in the first place --
        # re-deleting/re-adding is an implementation detail of a
        # modulation switch, not a reason for this tag to act like it
        # was just placed on the canvas for the first time.
        order_seq = node_item.order_seq
        # decoder_params carries over as-is -- packet_hex_decoder's own
        # param set doesn't depend on which rx_* type feeds it (every
        # rx type decodes to the same byte stream shape), so a modulation
        # switch between rx types has no reason to reset it, unlike
        # `params` above which genuinely needs type-aware remapping.
        decoder_params = dict(node_item.decoder_params) if node_item.decoder_params is not None else None
        # ...except settings whose right value depends on the receiver
        # TYPE (DECODER_DEFAULTS_BY_RX): reset to the NEW type's default,
        # e.g. switching OOK -> BPSK turns accept_inverted on, BPSK -> OOK
        # turns it off. Without this, an OOK receiver switched to BPSK
        # would keep accept_inverted=0 and decode nothing whenever its
        # Costas loop happened to lock upside down.
        if decoder_params is not None and new_type_name.startswith("rx_"):
            decoder_params["accept_inverted"] = 0
            decoder_params.update(DECODER_DEFAULTS_BY_RX.get(new_type_name, {}))
        rect = node_item.rect()
        center = node_item.pos() + QtCore.QPointF(rect.width() / 2, rect.height() / 2)
        was_selected = node_item.isSelected()

        pending_edges = []  # (role, this_node's_old_port, other_node, other_port, link_state)
        # Channel settings live on the EDGE (noise, freq, gains, path-loss
        # exponent, phase, ...), and every edge touching this node is about
        # to be deleted and rebuilt by add_edge(), which seeds fresh
        # defaults. Snapshot each edge's settings (and a reader's hidden
        # return leg's) so they survive a modulation switch -- a switch
        # changes the tag/receiver, not the air between them.
        def _link_state(edge):
            shadow = getattr(edge, "reader_shadow", None)
            return {
                "role": edge.role,
                "channel_params": dict(edge.channel_params) if edge.channel_params is not None else None,
                "probes": set(getattr(edge, "signal_probe_ports", set())),
                "shadow_params": (dict(shadow.channel_params)
                                  if shadow is not None and shadow.channel_params is not None else None),
            }
        # A reader's rx being switched: its forward edge is untouched but
        # its hidden return leg gets re-derived below -- keep that leg's
        # settings too.
        reader_shadow_params = {}
        for e in self.edges:
            if e.is_reader_shadow and e.to_node is node_item and e.channel_params is not None:
                reader_shadow_params[e.from_node] = dict(e.channel_params)
        for e in self.edges:
            if e.is_reader_shadow:
                # Deliberately NOT queued for the generic recreate-via-add_edge()
                # loop below: that loop's add_edge() always scene-adds, which
                # would make this shadow pop into VISIBLE existence as a
                # duplicate arrow. Both real cases are already handled: converting
                # the shadow's TAG re-queues the real forward edge, whose
                # recreation re-fires add_edge()'s reader hook and re-derives a
                # fresh hidden shadow; converting the reader's RX doesn't touch
                # the forward edge at all, and is handled explicitly below.
                continue
            if e.from_node is node_item:
                pending_edges.append(("out", e.from_port_name, e.to_node, e.to_port_name, _link_state(e)))
            elif e.to_node is node_item:
                pending_edges.append(("in", e.to_port_name, e.from_node, e.from_port_name, _link_state(e)))

        # reader_partner: None for a tag (tags are never a reader's own
        # sender/rx half, see add_reader()) -- captured before the
        # delete below so a combined reader's rx can switch modulation
        # WITHOUT its sender half getting cascade-deleted along with it
        # (_cascade_partner=False), and so the link can be restored onto
        # the freshly rebuilt replacement node right after. Only a
        # reader's hidden RX ever actually reaches this method with
        # reader_partner set (TYPE_TO_MODULATION has no "sender" entry,
        # so a sender itself never goes through a modulation switch) --
        # which is also why add_to_scene below is keyed off it: the
        # rebuilt replacement has to stay just as invisible as the node
        # it's replacing, or a modulation switch would silently turn a
        # reader back into V1's two-visible-boxes bug.
        reader_partner = node_item.reader_partner
        self._delete_node(node_item, _cascade_partner=False)
        new_item = self.add_node(new_type_name, center, node_id=node_id,
                                  params=new_params, payload=payload, decoder_params=decoder_params,
                                  payload_mode=payload_mode, message_text=message_text,
                                  chunk_bytes=chunk_bytes, file_bytes=file_bytes,
                                  file_name=file_name, order_seq=order_seq,
                                  packets_per_wake=packets_per_wake,
                                  tag_loss_db=tag_loss_db,
                                  analog_sensor_mode=node_item.analog_sensor_mode,
                                  analog_sensor_hz=node_item.analog_sensor_hz,
                                  add_to_scene=reader_partner is None)
        if reader_partner is not None:
            new_item.reader_partner = reader_partner
            reader_partner.reader_partner = new_item
            # node_item here is always a reader's hidden rx (see this
            # method's own reader_partner comment above) -- reader_
            # partner is its sender, whose forward edge to a tag (if
            # any) was never touched by the delete above, since neither
            # of ITS endpoints is the rx being rebuilt. That forward
            # edge's own OLD shadow WAS torn down though (every edge
            # touching the old rx got deleted, see _delete_node()), and
            # was deliberately skipped from pending_edges above rather
            # than generically recreated -- re-derive it properly here
            # instead, now that new_item (the rebuilt rx) actually
            # exists to point it at.
            fwd = next((e for e in self.edges
                        if e.role == "forward" and e.from_node is reader_partner), None)
            if fwd is not None:
                self._wire_reader_shadow_return(fwd)
                shadow = fwd.reader_shadow
                saved = reader_shadow_params.get(fwd.to_node)
                if shadow is not None and saved is not None and shadow.channel_params is not None:
                    shadow.channel_params.update(saved)
        if was_selected:
            new_item.setSelected(True)

        dropped = []
        for role, old_port, other_node, other_port, state in pending_edges:
            new_port = rename.get(old_port)
            if new_port is None:
                dropped.append(f"{old_port} -> {other_node.node_id}.{other_port}")
                continue
            if role == "out":
                edge = self.add_edge(new_item, new_port, other_node, other_port)
            else:
                edge = self.add_edge(other_node, other_port, new_item, new_port)
            if edge is None:
                continue
            # put the link's own settings back (see _link_state above);
            # only same-role links, so a link whose meaning changed keeps
            # its fresh defaults
            if (state["channel_params"] is not None and edge.channel_params is not None
                    and edge.role == state["role"]):
                edge.channel_params.update(state["channel_params"])
            if hasattr(edge, "signal_probe_ports"):
                edge.signal_probe_ports |= state["probes"]
            # add_edge() may have re-derived a reader's hidden return leg
            # (and even re-switched the reader's rx, which re-derives it
            # again) -- fwd.reader_shadow is always the current one
            shadow = getattr(edge, "reader_shadow", None)
            if (shadow is not None and state["shadow_params"] is not None
                    and shadow.channel_params is not None):
                shadow.channel_params.update(state["shadow_params"])
        self._update_wake_ranges()

        msg = f"'{node_id}' switched to {new_modulation} ({new_type_name})."
        if dropped:
            msg += " Dropped edge(s) with no matching port: " + "; ".join(dropped)
        self.status.showMessage(msg, 7000)
        self.inspector.show_node(new_item)

    # --- canvas -> topology spec, same shape build_fixed_topology() produces ---

    def _find_upstream_tags(self, rx_item):
        """Walks backward from rx_item through the channel node(s)
        feeding it and returns the tag_* NodeItems found, in a STABLE
        order -- this receiver's decoder settings derive from exactly
        these tags (per-receiver, not global), and the returned order
        is what scene_to_topology() uses to assign tag_id, so stability
        here is what keeps tag_id stable across rebuilds.

        GOTCHA: sorted by order_seq, NOT edge-list insertion order
        (unstable -- _convert_node_modulation() re-adds a tag's edges at
        the end of self.edges on every switch, which used to flip which
        tag got tag_id 0 vs 1) and NOT node_id (also unstable -- a
        modulation switch can rename the node, e.g. tag_bpsk1->tag_ook1).
        order_seq is the one field deliberately preserved unchanged
        through a modulation switch's delete+recreate for this reason."""
        seen = set()
        frontier = [rx_item]
        tags = []
        while frontier:
            node = frontier.pop()
            if node.node_id in seen:
                continue
            seen.add(node.node_id)
            for e in self.edges:
                if e.to_node is node:
                    src = e.from_node
                    if src.type_name.startswith("tag_"):
                        tags.append(src)
                    elif src.type_name == "channel":
                        frontier.append(src)
        tags.sort(key=lambda t: t.order_seq)
        return tags

    def _find_downstream_receiver(self, tag_item):
        """The mirror of _find_upstream_tags(): walks FORWARD from a
        tag through however many channel node(s) it feeds into, and
        returns the first rx_* NodeItem found (None if the tag isn't
        wired to any receiver yet). Used only for display -- the
        decoder's "preamble" field, deliberately a receiver-side-only
        setting (see NodeInspector.show_node()'s preamble_info_label
        and plan_topology()'s own docstring), so a tag's own panel can
        still answer "what preamble am I actually going to transmit,
        and where do I change it" without needing its own editable
        copy of the same value."""
        seen = set()
        frontier = [tag_item]
        while frontier:
            node = frontier.pop()
            if node.node_id in seen:
                continue
            seen.add(node.node_id)
            for e in self.edges:
                if e.from_node is node:
                    dst = e.to_node
                    if dst.type_name.startswith("rx_"):
                        return dst
                    if dst.type_name == "channel":
                        frontier.append(dst)
        return None

    def _sync_decoder_params(self, rx_item, upstream_tags, notify=True):
        """Keeps a receiver's decoder config -- and, for FM0/Miller, its own
        bit_rate/payload_len/preamble -- derived from its upstream tag(s)
        instead of letting two editable copies of the same value drift apart.
        notify=False: silent recompute before display. notify=True: also
        posts a status-bar message when something had to be auto-corrected."""
        changed = False

        # preamble: FM0/Miller carry it as their own param now: just
        # mirror it into decoder_params as the single source of truth,
        # rather than deriving the two independently. Doesn't depend on
        # any tag data, so it's unconditional -- not gated on whether
        # the payload-length lookup below even resolves.
        if ("preamble" in rx_item.params
                and rx_item.decoder_params.get("preamble") != rx_item.params["preamble"]):
            rx_item.decoder_params["preamble"] = rx_item.params["preamble"]
            changed = True

        # effective_fragment_bits(), not len(t.payload) directly -- a
        # text-mode tag's real per-fragment length is header+chunk_bytes
        # (see NodeItem.effective_fragment_bits()/message_framer.py),
        # not the length of its (irrelevant, in that mode) self.payload.
        payload_lens = {t.effective_fragment_bits() for t in upstream_tags
                         if t.effective_fragment_bits()}
        if len(payload_lens) == 1:
            payload_len = payload_lens.pop()
            if "payload_len" in rx_item.params:
                # FM0/Miller: the receiver's own payload_len is the one
                # editable copy shown on the UI -- auto-correct IT, then
                # mirror the result into decoder_params, instead of
                # deriving the two independently (which is what let the
                # exact same number be shown, and separately settable,
                # in two different places).
                if rx_item.params["payload_len"] != payload_len:
                    rx_item.params["payload_len"] = payload_len
                    changed = True
                    if notify:
                        self.status.showMessage(
                            f"Auto-set {rx_item.node_id}'s payload length to "
                            f"{payload_len} bits to match its tag(s).", 5000)
                if (rx_item.decoder_params is not None
                        and rx_item.decoder_params.get("payload_len_bits") != rx_item.params["payload_len"]):
                    rx_item.decoder_params["payload_len_bits"] = rx_item.params["payload_len"]
                    changed = True
            else:
                # OOK/BPSK: no rx-level payload_len of their own --
                # derive the decoder's payload_len_bits directly, same
                # as before. (Skipped for rx_analog_fm: no decoder.)
                if (rx_item.decoder_params is not None
                        and rx_item.decoder_params.get("payload_len_bits") != payload_len):
                    rx_item.decoder_params["payload_len_bits"] = payload_len
                    changed = True
                    if notify:
                        self.status.showMessage(
                            f"Auto-set {rx_item.node_id}'s decoder Payload Length to "
                            f"{payload_len} bits to match its tag(s).", 5000)
        # Else: either no payload data yet (len==0, nothing to say), or
        # this receiver's own tags disagree on length (len>1) -- same
        # case build_fixed_topology() would assert on. Previously this
        # was a silent no-op either way, which is exactly what made a
        # genuine disagreement look like "auto-sync is just broken" --
        # reported first on BPSK, but the guard isn't BPSK-specific at
        # all (see payload_lens above: it's keyed off upstream_tags,
        # same set/same check for every modulation). Surface it instead:
        # a disagreement is almost always two tags feeding the same
        # receiver with different chunk_bytes (or one text-mode, one
        # raw-mode with a different payload length), which also means
        # whichever tag's length didn't get picked silently fails to
        # decode at all until its length matches too.
        elif len(payload_lens) > 1 and notify:
            self.status.showMessage(
                f"'{rx_item.node_id}': upstream tags disagree on fragment length "
                f"{sorted(payload_lens)} bits -- NOT auto-syncing payload length. "
                "Make every upstream tag's payload/chunk size match (only the "
                "matching one(s) will decode until then).", 9000)

        rates = {t.params.get("bit_rate") for t in upstream_tags
                  if t.params.get("bit_rate") is not None}
        bit_rate = None
        if rates:
            bit_rate = next(iter(rates))
            if len(rates) > 1 and notify:
                self.status.showMessage(
                    f"'{rx_item.node_id}': upstream tags have different bit rates "
                    f"{sorted(rates)} -- using {bit_rate} for its decoder.", 7000)

        if bit_rate is not None:
            if (rx_item.type_name in RX_ALREADY_AT_BIT_RATE
                    and rx_item.params.get("bit_rate") != bit_rate):
                rx_item.params["bit_rate"] = bit_rate
                changed = True
                if notify:
                    self.status.showMessage(
                        f"Auto-set {rx_item.node_id}'s own bit rate to {bit_rate} to "
                        "match its tag(s) -- it had drifted from a stale/default value.",
                        7000)

            decoder_bit_rate = bit_rate
            if getattr(rx_item, "avg_len_auto", None) and "avg_len" in rx_item.params:
                auto_len = ber_theory.recommended_avg_len(
                    rx_item.type_name, bit_rate,
                    self.global_samp_rate,
                    rx_item.params.get("m", 2))
                if rx_item.params.get("avg_len") != auto_len:
                    rx_item.params["avg_len"] = auto_len
                    changed = True
            decoder_samp_rate = (bit_rate if rx_item.type_name in RX_ALREADY_AT_BIT_RATE
                                  else self.global_samp_rate)
            if rx_item.decoder_params is not None and (
                    rx_item.decoder_params.get("bit_rate") != decoder_bit_rate
                    or rx_item.decoder_params.get("samp_rate") != decoder_samp_rate):
                rx_item.decoder_params["bit_rate"] = decoder_bit_rate
                rx_item.decoder_params["samp_rate"] = decoder_samp_rate
                changed = True

        # FSK / analog-FM receivers must listen at the SAME tones their
        # tag transmits (sc_f0/sc_f1), and rx_fsk's detector window is one
        # bit in samples -- copy both from the upstream tag(s) here, the
        # same place bit_rate gets synced, so a tag edit at Start can
        # never leave the receiver hunting the wrong frequency. Only
        # applies when exactly one distinct value is in use (several
        # differently-tuned tags upstream = a real conflict, leave the
        # receiver as the user set it rather than guessing).
        if rx_item.type_name in ("rx_fsk", "rx_analog_fm"):
            for tone_param in ("sc_f0", "sc_f1"):
                vals = {t.params.get(tone_param) for t in upstream_tags
                        if t.params.get(tone_param) is not None}
                if len(vals) == 1:
                    val = vals.pop()
                    if rx_item.params.get(tone_param) != val:
                        rx_item.params[tone_param] = val
                        changed = True
                        if notify:
                            self.status.showMessage(
                                f"Auto-set {rx_item.node_id}'s {tone_param} to "
                                f"{val:g} Hz to match its tag(s).", 5000)
            if rx_item.type_name == "rx_fsk" and bit_rate is not None:
                win = max(1, int(round(self.global_samp_rate / float(bit_rate))))
                if rx_item.params.get("fsk_win") != win:
                    rx_item.params["fsk_win"] = win
                    changed = True
            # Soft hint, all modulations: non-integer samples-per-bit means
            # the tag's interpreter and the receiver's windows truncate
            # differently and drift slightly against each other (FSK's
            # stricter tone-orthogonality rule is a HARD Start block in
            # _check_known_requirements). Decoding usually still works --
            # this is advice, not an error -- but nice rates (2 MHz / an
            # integer) are the well-trodden path.
            if bit_rate:
                sps = self.global_samp_rate / float(bit_rate)
                if abs(sps - round(sps)) > 1e-6 and notify:
                    self.status.showMessage(
                        f"Note: {float(bit_rate):g} bit/s = {sps:.2f} samples/bit "
                        f"(truncated to {int(sps)}). It usually still decodes, but "
                        "rates that divide the sample rate exactly (e.g. 10000, "
                        "5000, 2500, 2000) are the tested path.", 12000)

        if notify and changed and self.inspector.current_node is rx_item:
            self.inspector.show_node(rx_item)

    def _sync_tag_tari_from_senders(self):
        """Every tag's command detector must use the SAME Tari as the
        sender (or reader) that commands it, so the tag's own "tari" is
        never typed: it is copied from the sender on its forward edge,
        at every Start and whenever a tag's panel opens. (It used to be
        hard-coded 12.5 inside every tag block, so changing the sender's
        Tari silently stopped tags from waking.) A tag with no sender
        wired keeps whatever it has (12.5 by default)."""
        for e in self.edges:
            if (e.role == "forward" and "tari" in e.to_node.params
                    and "tari" in e.from_node.params):
                e.to_node.params["tari"] = float(e.from_node.params["tari"])

    def _on_global_samp_rate_changed(self, value):
        self.global_samp_rate = float(value)

    # --- Sweep engine -------------------------------------------------
    # One param, one element (edge or node), N linearly-spaced steps.
    # Each step: apply value -> on_start() -> fixed-duration QTimer ->
    # capture BER+SNR point (existing plot machinery) -> on_stop() ->
    # next step. The steps list is deliberately a list so a future
    # multi-param grid is a UI addition, not a rewrite.

    def _on_sweep_enable_toggled(self, checked):
        self.sweep_controls.setVisible(checked)
        if checked:
            self._update_sweep_target()
            # The sweep panel raises the palette's minimum width; satisfy
            # it by moving the splitter handle -- the space comes out of
            # the CANVAS pane, never out of the window. Without this, a
            # maximized window un-maximizes itself to satisfy the new
            # minimum (reported). Canvas keeps its own 200px floor; if it
            # can't give everything, the palette takes what it can.
            sizes = self.main_splitter.sizes()
            palette_pane = self.main_splitter.widget(0)
            if len(sizes) == 3 and palette_pane is not None:
                want = palette_pane.sizeHint().width() + 16
                old = sizes[0]
                new0 = max(old, want)
                canvas_min = 200  # self.view's own minimum
                new1 = max(canvas_min, sizes[1] - (new0 - old))
                new0 = old + (sizes[1] - new1)  # only what the canvas gave
                if new0 != old:
                    self.main_splitter.setSizes([new0, new1, sizes[2]])

    def _update_sweep_target(self):
        """Republishes the sweep param dropdown from the current canvas
        selection (called on every selection change while the sweep panel
        is enabled). Edge -> the channel's numeric params; node -> that
        block type's numeric params. dBm-displayed params (noise, tx
        power, p_th) are swept in dBm and converted per step."""
        if not hasattr(self, "sweep_param_combo") or not hasattr(self, "view"):
            return  # called during __init__, before the panel/view exist
        combo = self.sweep_param_combo
        combo.blockSignals(True)
        combo.clear()
        self._sweep_target = None
        if self.sweep_enable.isChecked():
            selected = self.view.scene().selectedItems()
            item = selected[0] if len(selected) == 1 else None
            entries = []  # (label, param_name, is_dbm)
            if isinstance(item, EdgeItem) and item.channel_params is not None:
                self._sweep_target = ("edge", item)
                self.sweep_target_label.setText(
                    f"Channel: {item.from_node.node_id} → {item.to_node.node_id}")
                for p in registry.NODE_TYPES["channel"].params:
                    if p.name in CONFIG_EXCLUDED_PARAMS or not isinstance(p.default, (int, float)):
                        continue
                    entries.append((p.label or p.name, p.name, p.name in DBM_PARAM_SPECS))
                entries.append(("Polarization Loss (dB)", POL_LOSS_KEY, False))
            elif isinstance(item, NodeItem):
                self._sweep_target = ("node", item)
                self.sweep_target_label.setText(
                    f"Node: {item.node_id} ({item.type_name})")
                for p in registry.NODE_TYPES[item.type_name].params:
                    if p.name in CONFIG_EXCLUDED_PARAMS or not isinstance(p.default, (int, float)):
                        continue
                    entries.append((p.label or p.name, p.name, p.name in DBM_PARAM_SPECS))
            else:
                self.sweep_target_label.setText("Select ONE edge or node")
            for label, name, is_dbm in entries:
                combo.addItem(label + (" (dBm)" if is_dbm else ""), (name, is_dbm))
        combo.blockSignals(False)
        self._on_sweep_param_changed()

    def _sweep_current_value(self):
        """The target's current value for the chosen param, in DISPLAY
        units (dBm where applicable), or None."""
        if self._sweep_target is None or self.sweep_param_combo.currentData() is None:
            return None
        kind, item = self._sweep_target
        name, is_dbm = self.sweep_param_combo.currentData()
        raw = (item.channel_params.get(name) if kind == "edge"
               else item.params.get(name))
        if raw is None:
            return None
        return units.raw_to_dbm(name, float(raw)) if is_dbm else float(raw)

    def _on_sweep_param_changed(self, _idx=0):
        current = self._sweep_current_value()
        if current is not None and math.isfinite(current):
            self.sweep_from_spin.setValue(current)
            self.sweep_to_spin.setValue(current)

    def _sweep_apply_value(self, state, display_value):
        """Writes one step's value into the live canvas state, exactly
        where a hand edit would put it (channel_params / node params),
        with the same side effects: a swept distance moves the downstream
        node like a typed distance does; a swept setting on a reader's
        forward edge mirrors onto its hidden return leg."""
        name, is_dbm = state["param"], state["is_dbm"]
        raw = units.dbm_to_raw(name, display_value) if is_dbm else display_value
        kind, item = state["kind"], state["target"]
        if kind == "edge":
            if name == "distance":
                self.set_channel_edge_distance(item, float(raw))
            else:
                item.channel_params[name] = raw
                shadow = getattr(item, "reader_shadow", None)
                if shadow is not None and shadow.channel_params is not None:
                    shadow.channel_params[name] = raw
            self._update_wake_ranges()
        else:
            default = next((p.default for p in
                            registry.NODE_TYPES[item.type_name].params
                            if p.name == name), None)
            item.params[name] = (int(round(raw))
                                 if isinstance(default, int) else raw)

    def on_run_sweep(self):
        if self._sweep_state is not None:
            return  # already running (button is disabled anyway)
        if self.mw is not None:
            QtWidgets.QMessageBox.information(
                self, "Sweep", "Stop the current run before starting a sweep.")
            return
        if self._sweep_target is None or self.sweep_param_combo.currentData() is None:
            QtWidgets.QMessageBox.information(
                self, "Sweep", "Select one edge or node on the canvas first.")
            return
        senders = [n for n in self.nodes.values() if n.type_name == "sender"]
        tags = [n for n in self.nodes.values() if n.type_name.startswith("tag_")]
        rxs = [n for n in self.nodes.values() if n.type_name.startswith("rx_")]
        if not (len(senders) == 1 and len(tags) == 1 and len(rxs) == 1):
            QtWidgets.QMessageBox.warning(
                self, "Sweep",
                "A sweep needs exactly one sender (or reader), one tag and one "
                "receiver on the canvas -- BER can't be attributed otherwise.")
            return
        rx = rxs[0]
        if rx.decoder_params is None:
            QtWidgets.QMessageBox.warning(
                self, "Sweep",
                "The receiver is analog -- sweeps need a packet receiver "
                "(there is no BER to plot for a sensor value).")
            return
        name, is_dbm = self.sweep_param_combo.currentData()
        lo, hi = self.sweep_from_spin.value(), self.sweep_to_spin.value()
        steps = self.sweep_steps_spin.value()
        values = [lo + (hi - lo) * i / (steps - 1) for i in range(steps)]
        self._sweep_state = {
            "kind": self._sweep_target[0], "target": self._sweep_target[1],
            "param": name, "is_dbm": is_dbm, "values": values, "idx": 0,
            "rx_id": rx.node_id,
            "duration_ms": int(self.sweep_duration_spin.value() * 1000),
        }
        # Remember what produced the current outputs so the save buttons
        # can describe them -- outputs themselves persist until the next
        # Run Sweep replaces them.
        self._last_sweep_rx_id = rx.node_id
        self._last_sweep_param_label = name + (" (dBm)" if is_dbm else "")
        self.sweep_results_table.setRowCount(0)
        self.sweep_run_button.setEnabled(False)
        self._sweep_launch_step()

    def _sweep_launch_step(self):
        state = self._sweep_state
        value = state["values"][state["idx"]]
        self._sweep_apply_value(state, value)
        self.sweep_status_label.setText(
            f"Step {state['idx'] + 1}/{len(state['values'])}: "
            f"{state['param']} = {value:g}")
        self.on_start()
        if self.mw is None:
            self._abort_sweep("Start failed -- sweep aborted.")
            return
        self._sweep_timer = QtCore.QTimer(self)
        self._sweep_timer.setSingleShot(True)
        self._sweep_timer.timeout.connect(self._sweep_step_done)
        self._sweep_timer.start(state["duration_ms"])

    def _sweep_step_done(self):
        state = self._sweep_state
        if state is None:
            return
        rx_id = state["rx_id"]
        stats = self.decoder_ber_stats.get(f"decoder_{rx_id}",
                                           {"errors": 0, "bits": 0})
        ber = (stats["errors"] / stats["bits"]) if stats["bits"] else None
        # The point lands on the SAME BER-vs-SNR plot Capture point uses
        # -- a distance sweep walks the SNR, so the points trace the
        # theory curve.
        self._capture_ber_snr_point(rx_id)
        row = self.sweep_results_table.rowCount()
        self.sweep_results_table.insertRow(row)
        self.sweep_results_table.setItem(row, 0, QtWidgets.QTableWidgetItem(
            f"{state['values'][state['idx']]:g}"))
        self.sweep_results_table.setItem(row, 1, QtWidgets.QTableWidgetItem(
            "--" if ber is None else f"{100.0 * ber:.3g}%"))
        self.sweep_results_table.setItem(row, 2, QtWidgets.QTableWidgetItem(
            str(stats["bits"])))
        self._sweep_internal_stop = True
        self.on_stop()
        self._sweep_internal_stop = False
        state["idx"] += 1
        if state["idx"] >= len(state["values"]):
            self.sweep_run_button.setEnabled(True)
            self.sweep_status_label.setText(
                f"Sweep complete -- {len(state['values'])} point(s) captured. "
                "See the BER-vs-SNR plot.")
            self._sweep_state = None
            self._show_ber_vs_snr_plot(rx_id)
        else:
            self._sweep_launch_step()

    def _on_sweep_save_plot(self):
        rx_id = self._last_sweep_rx_id
        if rx_id is None or not self.ber_vs_snr_points.get(rx_id):
            QtWidgets.QMessageBox.information(
                self, "Save plot", "No sweep points to save yet -- run a sweep first.")
            return
        path, _selected = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save BER plot", "ber_vs_snr.png",
            "PNG (*.png);;PDF (*.pdf);;SVG (*.svg)")
        if not path:
            return
        if "." not in os.path.basename(path):
            path += ".png"
        self._show_ber_vs_snr_plot(rx_id, save_path=path)

    def _on_sweep_save_table(self):
        if self.sweep_results_table.rowCount() == 0:
            QtWidgets.QMessageBox.information(
                self, "Save table", "The sweep results table is empty -- run a sweep first.")
            return
        path, _selected = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save sweep table", "sweep_results.csv", "CSV (*.csv)")
        if not path:
            return
        if not path.endswith(".csv"):
            path += ".csv"
        try:
            with open(path, "w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["swept_param", "value", "ber", "bits"])
                for row in range(self.sweep_results_table.rowCount()):
                    writer.writerow(
                        [self._last_sweep_param_label or ""]
                        + [self.sweep_results_table.item(row, col).text()
                           if self.sweep_results_table.item(row, col) else ""
                           for col in range(3)])
        except OSError as e:
            QtWidgets.QMessageBox.warning(self, "Save table", f"Couldn't write file:\n{e}")
            return
        self.status.showMessage(f"Sweep table saved to {path}", 6000)

    def _abort_sweep(self, reason):
        if self._sweep_state is None:
            return
        rx_id = self._sweep_state["rx_id"]
        self._sweep_state = None
        self.sweep_run_button.setEnabled(True)
        self.sweep_status_label.setText(reason + " Captured points kept.")
        if self.mw is not None:
            self._sweep_internal_stop = True
            self.on_stop()
            self._sweep_internal_stop = False
        if self.ber_vs_snr_points.get(rx_id):
            self._show_ber_vs_snr_plot(rx_id)

    def scene_to_topology(self):
        self._sync_tag_tari_from_senders()
        # One global sample rate, stamped onto every block at build time
        # (the per-block "samp_rate*" params are hidden from the inspector
        # -- the toolbar's Sample rate box is the single place it's set).
        for item in self.nodes.values():
            for name in ("samp_rate", "samp_rate_c1", "samp_rate_send"):
                if name in item.params:
                    item.params[name] = float(self.global_samp_rate)
        nodes = []
        node_dicts = {}  # node_id -> the dict just appended to `nodes`,
                          # so the receivers loop below can attach
                          # "payload_fragments" to a text-mode tag's
                          # ALREADY-built dict instead of a second pass
                          # over self.nodes.
        for node_id, item in self.nodes.items():
            # tags: gammas/structural scattering scaled by Tag Loss here,
            # so the block gets the lossy values while item.params keeps
            # what the user typed (see _apply_tag_loss())
            params = (_apply_tag_loss(item.params, item.tag_loss_db)
                      if item.tag_loss_db is not None else dict(item.params))
            n = {"id": node_id, "type": item.type_name, "params": params}
            if item.payload is not None:
                n["payload"] = list(item.payload)
            if item.analog_sensor_mode is not None:
                # Analog tags: the middleware's signal-generator settings
                # (never block params -- see NodeItem.analog_sensor_mode).
                n["sensor_mode"] = item.analog_sensor_mode
                n["sensor_hz"] = item.analog_sensor_hz
            nodes.append(n)
            node_dicts[node_id] = n

        # Every sender->tag_* or tag_*->rx_* edge IS a channel now (see
        # EdgeItem.role/channel_params): auto-create and wire that edge's
        # own "channel" node here, same auto-wiring precedent as the
        # Tx_Leakage/decoder wiring below. An OLD saved layout's plain
        # edges (role/channel_params None) just pass through unchanged
        # in the else branch. Interference_In is left unconnected --
        # plan_topology() zero-sources it on its own. channel_counter
        # guarantees a unique id per EDGE even on fan-in into one port.
        edges = []
        channel_counter = 0
        for e in self.edges:
            if e.role is None:
                edges.append((e.from_node.node_id, e.from_port_name,
                              e.to_node.node_id, e.to_port_name))
                continue
            channel_counter += 1
            prefix = "fwd_channel" if e.role == "forward" else "ret_channel"
            channel_id = f"{prefix}_{e.to_node.node_id if e.role == 'forward' else e.from_node.node_id}_{channel_counter}"
            # Remembered on the edge itself (see EdgeItem.live_channel_id's
            # own comment) so "View signal" on THIS edge's channel can
            # find it in a running TopologyMiddleware.nodes later --
            # this id is only ever meaningful for the run this call is
            # currently building, which is exactly when on_start() calls
            # this method.
            e.live_channel_id = channel_id
            nodes.append({"id": channel_id, "type": "channel",
                          "params": _effective_channel_params(e.channel_params)})  # polarization loss folded in
            edges.append((e.from_node.node_id, e.from_port_name, channel_id, "Signal_In"))
            edges.append((channel_id, "out", e.to_node.node_id, e.to_port_name))

        # Auto-wire every sender's Tx_Leakage_Out to every receiver's
        # Tx_Leakage_In -- see AUTO_WIRED_PORTS. BackscatterMiddleware/
        # build_fixed_topology connect this unconditionally themselves.
        #
        # Readers (add_reader()) are re-scoped: a reader's sender is a
        # dedicated co-located antenna for its own rx only -- wires ONLY
        # to that paired rx, never to any other receiver, and its rx
        # never sees leakage from any other sender (two readers are two
        # physically distinct devices). Standalone sender/receivers
        # (reader_partner is None) keep the old all-pairs behavior.
        senders = [n for n in self.nodes.values() if n.type_name == "sender"]
        receivers = [n for n in self.nodes.values() if n.type_name.startswith("rx_")]
        standalone_receivers = [n for n in receivers if n.reader_partner is None]
        for sender in senders:
            if sender.reader_partner is not None:
                edges.append((sender.node_id, "Tx_Leakage_Out",
                              sender.reader_partner.node_id, "Tx_Leakage_In"))
                continue
            for rx in standalone_receivers:
                edges.append((sender.node_id, "Tx_Leakage_Out", rx.node_id, "Tx_Leakage_In"))

        # Auto-create and wire one packet_hex_decoder per receiver,
        # using THAT receiver's own decoder_params (see NodeItem's
        # comment: not a draggable block, not a global/shared setting --
        # see PLACEABLE_NODE_TYPES' comment for the former). Same
        # auto-wiring precedent as Tx_Leakage. TopologyMiddleware now
        # gives each packet_hex_decoder instance it builds its OWN
        # queue, keyed by this exact decoder_id, and tags every packet
        # get_packets() returns with the decoder_id it came from -- see
        # that class's own comment -- which is what lets poll_packets()
        # below route a decoded packet to the right receiver's own tab
        # instead of one merged table no one could attribute.
        for rx in receivers:
            upstream_tags = self._find_upstream_tags(rx)
            # Derives/corrects payload_len_bits, bit_rate and samp_rate
            # (and, for FM0/Miller, the receiver's own bit_rate param)
            # from these tags -- see _sync_decoder_params' docstring.
            # Runs for rx_analog_fm too: no decoder/payload derives apply,
            # but its sc_f0/sc_f1 tone sync (match the upstream tag) lives
            # in the same method. Snapshotting decoder_params AFTER this
            # call (not before)
            # is what makes sure what actually gets built here is never
            # a stale value the inspector just hadn't refreshed yet.
            self._sync_decoder_params(rx, upstream_tags)
            # The sync can also change the RECEIVER's own params (FM0/
            # Miller: payload_len, bit_rate; FSK/analog-FM: sc_f0/sc_f1,
            # fsk_win), but this receiver's node dict
            # was copied from rx.params at the top of this function, BEFORE
            # the sync -- so the block was built with the stale values and
            # only the next Start caught up. Measured (2026-11-16): a freshly
            # dropped rx_fm0 went out with payload_len 5 while its decoder got
            # 80, and the first Start decoded nothing. Refresh the copy.
            if rx.node_id in node_dicts:
                node_dicts[rx.node_id]["params"] = dict(rx.params)

            if rx.decoder_params is None:
                continue  # rx_analog_fm: float sensor out, no packet decoder

            decoder_id = f"decoder_{rx.node_id}"
            params = dict(rx.decoder_params)
            nodes.append({"id": decoder_id, "type": "packet_hex_decoder", "params": params})
            edges.append((rx.node_id, "Data_Out", decoder_id, "Data_In"))

            # Text/file-mode tags (NodeItem.payload_mode/message_framer.py):
            # build each one's multi-fragment bitstream now that upstream_tags
            # for THIS receiver is known. tag_id is just this tag's index
            # among the receiver's own upstream tags (0..N-1) -- unique only
            # within this receiver's reassembly, which is all
            # FragmentReassembler needs. Overwrites the dict node_dicts
            # already built for this tag. Raw-mode tags are untouched. File
            # mode uses the already-read file_bytes, never re-reads disk.
            for tag_id, tag in enumerate(upstream_tags):
                if tag.payload_mode == "text":
                    fragments = message_framer.build_fragments(
                        tag.message_text, tag_id, tag.chunk_bytes)
                    node_dicts[tag.node_id]["payload_fragments"] = fragments
                elif tag.payload_mode == "file":
                    fragments = message_framer.build_fragments_from_bytes(
                        tag.file_bytes, tag_id, tag.chunk_bytes)
                    node_dicts[tag.node_id]["payload_fragments"] = fragments

        return nodes, edges

    # --- save/load: a full canvas layout (nodes, positions, params,
    # payloads, edges) as JSON -- the thing that was "bothersome to drag
    # and drop every time" before this. Tx_Leakage/Data_In edges are
    # never saved since they're auto-wired fresh every time regardless
    # (see scene_to_topology()) -- the edges list here is only what the
    # user actually drew. ---

    def _serialize_layout(self):
        nodes = []
        for node_id, item in self.nodes.items():
            center = item.pos() + QtCore.QPointF(item.rect().width() / 2, item.rect().height() / 2)
            n = {
                "id": node_id, "type": item.type_name,
                "x": center.x(), "y": center.y(),
                "params": dict(item.params),
                "order_seq": item.order_seq,
            }
            if item.payload is not None:
                n["payload"] = list(item.payload)
            if item.tag_loss_db is not None:
                n["tag_loss_db"] = item.tag_loss_db
            if item.avg_len_auto is not None:
                n["avg_len_auto"] = item.avg_len_auto
            if item.decoder_params is not None:
                n["decoder_params"] = dict(item.decoder_params)
            if item.payload_mode is not None:
                n["payload_mode"] = item.payload_mode
                n["message_text"] = item.message_text
                n["chunk_bytes"] = item.chunk_bytes
                # Saved as hex (JSON has no byte-string type) so a
                # "File" mode tag's chosen file round-trips through
                # Save/Load same as message_text does for "Text
                # message" -- without this, reloading a saved layout
                # would silently drop back to an empty file (chosen
                # again by hand) every time, same bug class as the
                # payload_mode-carryover fix message_text/chunk_bytes
                # already got.
                n["file_name"] = item.file_name
                n["file_bytes_hex"] = (item.file_bytes or b"").hex()
                n["packets_per_wake"] = item.packets_per_wake
            if item.energy_per_bit is not None:
                n["energy_per_bit"] = item.energy_per_bit
                n["energy_switch_mode"] = item.energy_switch_mode
                n["energy_c_gate_fF"] = item.energy_c_gate_fF
                n["energy_vdd"] = item.energy_vdd
                n["energy_r_bias_ohm"] = item.energy_r_bias_ohm
                n["energy_duty_cycle"] = item.energy_duty_cycle
                n["energy_static_rate"] = item.energy_static_rate
            if item.analog_sensor_mode is not None:
                n["analog_sensor_mode"] = item.analog_sensor_mode
                n["analog_sensor_hz"] = item.analog_sensor_hz
            if item.type_name.startswith("rx_"):
                # decode_snr_threshold_db is receiver-owned (standalone
                # rx_* node, or a reader's hidden rx half -- which gets
                # its own node_id/entry in this same loop, e.g.
                # "reader1_rx" -- so no special-casing needed here for
                # the reader case). This IS saved, unlike show_decode_
                # range: it's a calibration value the user sets
                # deliberately against their own measured BER, not a
                # view toggle -- losing it on every Save/Load would
                # throw away real experiment setup.
                n["decode_snr_threshold_db"] = item.decode_snr_threshold_db
            if item.type_name == "sender" or item.type_name.startswith("rx_"):
                n["ring_fade_margin_db"] = item.ring_fade_margin_db
            if item.reader_partner is not None:
                # See add_reader()/NodeItem.reader_partner -- just the
                # OTHER node's id. The hidden rx half's position is
                # saved the same way as any other node's (pos() works
                # fine on an item that was never added to the scene), but
                # it's cosmetic bookkeeping only now -- nothing on screen
                # ever reads it, since the rx half never draws and can't
                # be dragged (see add_node()'s add_to_scene param).
                n["reader_partner"] = item.reader_partner.node_id
            nodes.append(n)
        # Each edge saves as a plain [from, from_port, to, to_port] list
        # UNLESS it carries a channel (EdgeItem.role/channel_params), in
        # which case it's the dict form below -- so an edited distance/
        # fading/noise value round-trips through Save/Load.
        # _load_layout_dict accepts both shapes, so an OLD saved layout
        # (every edge a plain list) still loads unchanged.
        #
        # A reader's hidden shadow return edge is deliberately skipped
        # here -- it's always reconstructible from reader_partner plus
        # the tag's forward edge, and re-saving it would recreate it a
        # second time on Load, this time as a visible arrow (a plain
        # add_edge() on reload has no way to know it should stay hidden).
        edges = []
        for e in self.edges:
            if e.is_reader_shadow:
                continue
            if e.channel_params is not None:
                edges.append({
                    "from": e.from_node.node_id, "from_port": e.from_port_name,
                    "to": e.to_node.node_id, "to_port": e.to_port_name,
                    "channel_params": dict(e.channel_params),
                })
            else:
                edges.append([e.from_node.node_id, e.from_port_name,
                              e.to_node.node_id, e.to_port_name])
        return {"nodes": nodes, "edges": edges,
                "same_fades_each_run": self.same_fades_checkbox.isChecked(),
                "global_samp_rate": float(self.global_samp_rate)}

    def _load_layout_dict(self, data):
        # older layouts have no such key -> keep the default (ticked)
        self.same_fades_checkbox.setChecked(bool(data.get("same_fades_each_run", True)))
        # older layouts have no such key -> keep the current (default) rate
        if data.get("global_samp_rate"):
            self.samp_rate_spin.setValue(float(data["global_samp_rate"]))
        self.view.scene().clear()
        self.nodes = {}
        self.edges = []
        self.wake_range_items = []  # scene.clear() already deleted these Qt objects
        self._node_counter = defaultdict(int)
        self.ber_vs_snr_points = defaultdict(list)
        self.inspector.show_node(None)

        for n in data.get("nodes", []):
            # A reader's visible sender half uses its own "reader" icon
            # (see ICON_DIR's comment/add_reader()) -- known straight
            # from THIS node's own saved dict (its "reader_partner" key,
            # written by _serialize_layout()), no need to wait for the
            # link-restoration pass below. A plain sender has no
            # "reader_partner" key at all and keeps icon_type_name=None,
            # same as every other ordinary node.
            icon_type_name = (
                "reader" if n["type"] == "sender" and n.get("reader_partner") else None)
            self.add_node(
                n["type"], QtCore.QPointF(n["x"], n["y"]), node_id=n["id"],
                params=n.get("params"), payload=n.get("payload"),
                decoder_params=n.get("decoder_params"),
                payload_mode=n.get("payload_mode"), message_text=n.get("message_text"),
                chunk_bytes=n.get("chunk_bytes"), file_name=n.get("file_name"),
                file_bytes=(bytes.fromhex(n["file_bytes_hex"])
                            if n.get("file_bytes_hex") else None),
                # Missing on any layout saved before this existed -- None
                # falls back to add_node()'s normal fresh-allocation path,
                # which just means tag_id assignment for an old layout is
                # keyed off node LOAD order instead of original PLACEMENT
                # order (the two already coincide for anything that's
                # never been through a modulation switch, which is every
                # pre-existing saved layout).
                order_seq=n.get("order_seq"),
                # Missing on any layout saved before this existed --
                # None falls back to add_node()'s own fresh-tag default
                # (3), same reasoning as order_seq just above.
                packets_per_wake=n.get("packets_per_wake"),
                # missing on layouts saved before Tag Loss existed ->
                # None -> add_node() keeps the fresh-tag default 0.0
                tag_loss_db=n.get("tag_loss_db"),
                # missing on older layouts -> None -> receiver default (Auto on)
                avg_len_auto=n.get("avg_len_auto"),
                energy_per_bit=n.get("energy_per_bit"),
                energy_switch_mode=n.get("energy_switch_mode"),
                energy_c_gate_fF=n.get("energy_c_gate_fF"),
                energy_vdd=n.get("energy_vdd"),
                energy_r_bias_ohm=n.get("energy_r_bias_ohm"),
                energy_duty_cycle=n.get("energy_duty_cycle"),
                energy_static_rate=n.get("energy_static_rate"),
                decode_snr_threshold_db=n.get("decode_snr_threshold_db"),
                ring_fade_margin_db=n.get("ring_fade_margin_db"),  # older layouts: 0
                analog_sensor_mode=n.get("analog_sensor_mode"),
                analog_sensor_hz=n.get("analog_sensor_hz"),
                icon_type_name=icon_type_name,
            )

        # Restore combined-reader links (see add_reader()/NodeItem.
        # reader_partner) now that every node above has its real, final
        # position -- BEFORE the edges loop below, since add_edge()'s
        # own reader handling (auto-creating a tag's hidden shadow
        # return edge) only fires when a forward edge's from_node already
        # has reader_partner set. Missing entirely on any layout saved
        # before readers existed, same None-falls-through-harmlessly
        # pattern as order_seq above.
        for n in data.get("nodes", []):
            partner_id = n.get("reader_partner")
            if partner_id and n["id"] in self.nodes and partner_id in self.nodes:
                a, b = self.nodes[n["id"]], self.nodes[partner_id]
                a.reader_partner = b
                b.reader_partner = a
                # The loop above added every node via add_node()'s
                # default add_to_scene=True, so the hidden rx half just
                # got drawn same as any other node. Pull it back out now
                # that we know which of the pair it is -- a reader's
                # hidden rx is always type_name.startswith("rx_") (its
                # visible sender partner never is), matching the
                # add_to_scene=False add_reader() itself uses when
                # creating one fresh.
                for item in (a, b):
                    if item.type_name.startswith("rx_") and item.scene() is not None:
                        self.view.scene().removeItem(item)

        for entry in data.get("edges", []):
            if isinstance(entry, dict):
                from_id, from_port = entry["from"], entry["from_port"]
                to_id, to_port = entry["to"], entry["to_port"]
                channel_params = entry.get("channel_params")
            else:
                from_id, from_port, to_id, to_port = entry
                channel_params = None
            if from_id in self.nodes and to_id in self.nodes:
                edge = self.add_edge(self.nodes[from_id], from_port, self.nodes[to_id], to_port)
                if edge is not None and channel_params and edge.channel_params is not None:
                    edge.channel_params.update(channel_params)
                    # A reader's hidden return leg isn't saved on its own:
                    # it mirrors the one visible link. Copy the loaded
                    # settings onto it now, the same way moving a node does
                    # (update_edges_for_node). Before, a loaded reader ran
                    # its return leg on DEFAULT noise/freq/gains/... until
                    # something was moved -- and with fade seeds, would
                    # also have faded separately from its forward leg.
                    shadow = getattr(edge, "reader_shadow", None)
                    if shadow is not None and shadow.channel_params is not None:
                        shadow.channel_params.update(edge.channel_params)

    def _confirm_discard_if_nonempty(self):
        if not self.nodes:
            return True
        reply = QtWidgets.QMessageBox.question(
            self, "Replace current canvas?",
            "This will clear everything currently on the canvas. Continue?",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
        )
        return reply == QtWidgets.QMessageBox.StandardButton.Yes

    def on_save_as(self):
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save layout", "", "Layout files (*.json)")
        if not path:
            return
        with open(path, "w") as f:
            json.dump(self._serialize_layout(), f, indent=2)
        self.status.showMessage(f"Saved layout to {path}", 4000)

    def on_load(self):
        if self.mw is not None:
            self.status.showMessage("Stop the running topology before loading a new layout.", 4000)
            return
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Load layout", "", "Layout files (*.json)")
        if not path:
            return
        if not self._confirm_discard_if_nonempty():
            return
        try:
            with open(path) as f:
                self._load_layout_dict(json.load(f))
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "Couldn't load layout", str(e))
            return
        self.status.showMessage(f"Loaded layout from {path}", 4000)

    def on_save_as_default(self):
        with open(DEFAULT_LAYOUT_PATH, "w") as f:
            json.dump(self._serialize_layout(), f, indent=2)
        self.status.showMessage(f"Saved as default layout ({DEFAULT_LAYOUT_PATH})", 4000)

    # --- toolbar actions ---

    def on_validate(self):
        nodes, edges = self.scene_to_topology()
        try:
            plan = plan_topology(nodes, edges)
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "Topology problem", str(e))
            return

        problems = _check_known_requirements(nodes, edges)
        if problems:
            QtWidgets.QMessageBox.warning(self, "Topology problem", "\n\n".join(problems))
            return

        QtWidgets.QMessageBox.information(
            self, "Topology OK",
            f"{len(nodes)} node(s), {len(edges)} connection(s), "
            f"{len(plan['fanin_groups'])} fan-in group(s) -- wiring resolves cleanly.\n\n"
            "Note: this checks that every named port exists and resolves to a real "
            "position, plus the known traps in _check_known_requirements(): a sender "
            "exists for every receiver, every tag is linked from a sender and to a "
            "receiver, and every receiver has a tag linked to it. It does NOT check "
            "that connected ports agree on data type (complex/byte/float) -- if "
            "gnuradio still rejects something on Start, Start shows its message "
            "instead of crashing."
        )

    def _reseed_all_fades(self):
        """New random fading seed for every channel (the "Same fades every
        run" tick is off). A reader's hidden return leg takes its forward
        leg's new seed, so the shared-path rule still holds."""
        for e in self.edges:
            if e.channel_params is not None and not e.is_reader_shadow:
                e.channel_params["fade_seed"] = _new_fade_seed()
        for e in self.edges:
            shadow = getattr(e, "reader_shadow", None)
            if shadow is not None and e.channel_params is not None and shadow.channel_params is not None:
                shadow.channel_params["fade_seed"] = e.channel_params["fade_seed"]
        # refresh an open channel panel so it shows the new seed
        current = getattr(self.inspector, "current_edge", None)
        if current is not None:
            self.inspector.show_edge(current)

    def on_start(self):
        if not self.same_fades_checkbox.isChecked():
            self._reseed_all_fades()
        nodes, edges = self.scene_to_topology()
        problems = _check_known_requirements(nodes, edges)
        if problems:
            QtWidgets.QMessageBox.warning(self, "Can't start", "\n\n".join(problems))
            return
        try:
            self.mw = TopologyMiddleware(nodes, edges, samp_rate=self.global_samp_rate)
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "Can't start", str(e))
            self.mw = None
            return
        self._rebuild_decoder_docks()
        # Connects every ticked "View signal" tap BEFORE mw.start() --
        # see _open_pending_signal_views()'s own docstring for why that
        # ordering is what actually fixes the freeze/stutter opening one
        # mid-run used to cause.
        self._open_pending_signal_views()
        self._open_link_budget()
        try:
            self.mw.start()
        except Exception as e:
            # Safety net for anything _check_known_requirements() doesn't
            # know about yet: gnuradio's own flowgraph validation raises
            # from tb.start(), and an uncaught exception inside a Qt slot
            # takes the whole app down (PyQt6 aborts). Undo what was set
            # up above and show the message instead.
            if self._signal_view_window is not None:
                self._signal_view_window.close()
            try:
                self.mw.stop()
            except Exception:
                pass
            self.mw = None
            QtWidgets.QMessageBox.warning(
                self, "Can't start",
                "GNU Radio refused to start this layout:\n\n"
                f"{e}\n\n"
                "This usually means a block has a port with nothing linked to it. "
                "Check that every tag is linked from a sender and to a receiver."
            )
            return
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.validate_button.setEnabled(False)
        self.clear_button.setEnabled(False)
        self.timer.start()
        # Picks up both the newly-live mw (buttons that were disabled can
        # now be clicked) and, for a channel edge, the live_channel_id
        # scene_to_topology() just assigned above -- see
        # NodeInspector.refresh_after_run_state_change()'s own docstring.
        self.inspector.refresh_after_run_state_change()

    def on_stop(self):
        if self._sweep_state is not None and not self._sweep_internal_stop:
            # User pressed Stop mid-sweep: abort the remaining steps but
            # keep every point captured so far (the plot still opens).
            self._sweep_state = None
            self.sweep_run_button.setEnabled(True)
            self.sweep_status_label.setText(
                "Sweep aborted (Stop pressed) -- captured points kept.")
        self.timer.stop()
        # Force-close the signal-view window BEFORE mw.stop() -- its
        # closeEvent tears down every probe it holds via SignalProbe.
        # teardown(), which does its own tb.lock()/disconnect()/
        # tb.unlock() against the STILL-RUNNING flowgraph. Doing this
        # after mw.stop() would mean teardown() locking/disconnecting a
        # top_block that's already torn down, which is both pointless
        # and not a sequence GNU Radio's reconfiguration API is meant to
        # be used in.
        if self._signal_view_window is not None:
            self._signal_view_window.close()
        if self._link_budget_window is not None:
            # Freeze (teardown probes, keep last numbers on screen) --
            # must happen before mw.stop(), same ordering rule as the
            # signal-view window above.
            self._link_budget_window.freeze()
        if self.mw is not None:
            self.mw.stop()
            self.mw = None
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        self.validate_button.setEnabled(True)
        self.clear_button.setEnabled(True)
        self.inspector.refresh_after_run_state_change()

    def _open_pending_signal_views(self):
        """Opens ONE SignalViewWindow holding every output port ticked in
        the inspector (NodeItem/EdgeItem.signal_probe_ports) as a stacked
        row apiece -- one window, not a popup per tick. Called from
        on_start() right after self.mw is built but BEFORE self.mw.start().

        GOTCHA: that ordering matters -- tapping on-demand while already
        running calls SignalProbe's tb.lock()/connect()/tb.unlock(), and
        locking a RUNNING top_block pauses its scheduler, which showed up
        as the sim stuttering on open. Tapping here, before start(), means
        lock()/unlock() only ever hit a not-yet-scheduling flowgraph.
        self.mw.nodes is already populated at this point, so connecting
        here is both possible and safe. No-op if nothing is ticked."""
        pending = []  # (node_id, type_name, port_name, title)
        for node_item in self.nodes.values():
            for port_name in sorted(node_item.signal_probe_ports):
                pending.append((node_item.node_id, node_item.type_name, port_name,
                                 f"{node_item.node_id} / {port_name}"))
        for edge_item in self.edges:
            if edge_item.live_channel_id and "out" in edge_item.signal_probe_ports:
                title = (f"channel {edge_item.from_node.node_id}"
                         f"→{edge_item.to_node.node_id} / out")
                pending.append((edge_item.live_channel_id, "channel", "out", title))
        if not pending:
            return

        win = SignalViewWindow(on_closed=self._on_signal_view_closed)
        opened_any = False
        for node_id, type_name, port_name, title in pending:
            if self.mw is None or node_id not in self.mw.nodes:
                continue  # defensive -- self.mw is always set by the time this runs
            try:
                probe = SignalProbe(self.mw, node_id, type_name, port_name)
            except Exception as e:
                QtWidgets.QMessageBox.warning(self, "Can't view signal", f"{title}: {e}")
                continue
            win.add_probe(title, probe)
            opened_any = True
        if opened_any:
            self._signal_view_window = win
            win.show()

    def _on_signal_view_closed(self, win):
        """SignalViewWindow's on_closed callback -- clears the tracked
        reference regardless of which side closed it first (the user
        closing the window, or on_stop() force-closing it)."""
        if self._signal_view_window is win:
            self._signal_view_window = None

    def _open_link_budget(self):
        """Builds the standard power taps and opens the LinkBudgetWindow,
        if the toolbar's "Link budget" checkbox is ticked. Called from
        on_start() right after _open_pending_signal_views() -- BEFORE
        mw.start(), the same stutter-avoidance ordering (SignalProbe
        lock/connect must hit a not-yet-running flowgraph).

        Tap set, per run topology:
          - every sender's Carrier_Out ("sender out");
          - every forward edge's channel out = what the tag actually
            receives ("tag in") -- with that edge's noise floor;
          - every tag's reflected output ("tag out");
          - every return edge's channel out = what the receiver actually
            sees ("rx in") -- with that edge's noise floor, the row where
            "signal below noise, detector digs it out" becomes visible.
        Reader shadow return edges are included (their to_node is the
        hidden rx; labeled by the reader's visible id)."""
        if self._link_budget_window is not None:
            self._link_budget_window.close()
            self._link_budget_window = None
        if not self.link_budget_checkbox.isChecked() or self.mw is None:
            return

        taps = []  # (label, node_id, type_name, port_name, noise_floor_dbm)
        for node_item in self.nodes.values():
            if node_item.type_name == "sender":
                label = (f"reader '{node_item.node_id}' out"
                         if node_item.reader_partner is not None
                         else f"sender '{node_item.node_id}' out")
                taps.append((label, node_item.node_id, "sender", "Carrier_Out", None))
        for edge in self.edges:
            if edge.role is None or not edge.live_channel_id:
                continue
            floor = None
            nv = (edge.channel_params or {}).get("noise_volt_c1")
            if nv:
                floor = 10.0 * math.log10(float(nv) ** 2) + 30.0
            if edge.role == "forward":
                taps.append((f"tag '{edge.to_node.node_id}' in",
                             edge.live_channel_id, "channel", "out", floor))
            else:
                rx = edge.to_node
                label = (f"reader '{rx.reader_partner.node_id}' rx in"
                         if rx.reader_partner is not None
                         else f"rx '{rx.node_id}' in")
                taps.append((label, edge.live_channel_id, "channel", "out", floor))
        for node_item in self.nodes.values():
            if node_item.type_name.startswith("tag_"):
                out_port = next((p.name for p in registry.NODE_TYPES[
                    node_item.type_name].ports if p.direction == "out"), None)
                if out_port:
                    taps.append((f"tag '{node_item.node_id}' out",
                                 node_item.node_id, node_item.type_name, out_port, None))

        probes = []
        for label, node_id, type_name, port_name, floor in taps:
            if node_id not in self.mw.nodes:
                continue
            try:
                probe = SignalProbe(self.mw, node_id, type_name, port_name)
            except Exception as e:
                QtWidgets.QMessageBox.warning(self, "Link budget", f"{label}: {e}")
                continue
            probes.append((label, probe, floor))
        if not probes:
            return
        win = LinkBudgetWindow(
            probes, on_closed=lambda w: setattr(self, "_link_budget_window", None),
            parent=self)
        self._link_budget_window = win
        win.show()

    def on_clear(self):
        if self.mw is not None:
            return
        self.view.scene().clear()
        self.nodes = {}
        self.edges = []
        self.wake_range_items = []  # scene.clear() already deleted these Qt objects
        self._node_counter = defaultdict(int)
        self.ber_vs_snr_points = defaultdict(list)
        self.inspector.show_node(None)

    def _rebuild_decoder_docks(self):
        """(Re)builds the ONE "Decoder output" dock: a tabbed panel with
        one tab PER RECEIVER on the canvas (previously one dock per
        receiver, tabified by Qt -- same idea, but explicit tabs, and
        analog receivers get to be ordinary tabs too). Called from
        on_start() only -- not kept in sync incrementally, since the
        decoder_id naming (f"decoder_{rx.node_id}") is only meaningful
        for an actual run.

        Two tab shapes:
        - Byte receivers (decoder_params not None): the Fragments table
          + Reassembled messages splitter, exactly as before (same
          buttons: Capture point / BER plot / Export CSV).
        - Analog receivers (rx_analog / rx_analog_fm): a Sensor reading
          panel -- live value trace, latest/min/max, % of time heard,
          CSV export. No packets exist to decode; the receiver's
          Data_Out float stream IS the decoded result. The middleware
          taps it via AnalogReadingsSink; poll_packets() feeds the
          panels (_poll_analog_panels).

        Kept as a dock (not a plain widget) so it can still be floated/
        moved like any panel."""
        for dock in self.decoder_docks.values():
            self.removeDockWidget(dock)
            dock.deleteLater()
        self.decoder_docks = {}
        self.decoder_tables = {}
        self.message_tables = {}
        # Analog-receiver panels, keyed by the rx NODE id (not
        # decoder_id -- analog receivers have no decoder): the QLabel +
        # trace widget plus the polling bookkeeping (last consumed
        # absolute sample index, running stats).
        self.analog_panels = {}
        # Cumulative bit-error-rate bookkeeping, per decoder_id --
        # {"errors": int, "bits": int} -- reset here (a fresh Start),
        # accumulated across polls in poll_packets()/_compute_packet_
        # ber(). A running total across many packets is what's actually
        # useful for a BER figure (a single packet's ratio is too noisy
        # to mean much on its own), same reasoning as the energy
        # estimate wanting a stable number rather than an instant one.
        self.decoder_ber_stats = {}
        self.decoder_ber_labels = {}
        self.decoder_preambles = {}

        tab_widget = QtWidgets.QTabWidget()
        dock = QtWidgets.QDockWidget("Decoder output", self)
        dock.setObjectName("decoder_dock_panel")
        dock.setWidget(tab_widget)
        dock.setFeatures(
            QtWidgets.QDockWidget.DockWidgetFeature.DockWidgetMovable
            | QtWidgets.QDockWidget.DockWidgetFeature.DockWidgetFloatable
        )
        self.addDockWidget(QtCore.Qt.DockWidgetArea.BottomDockWidgetArea, dock)
        self.decoder_docks["panel"] = dock
        self.decoder_tabs = tab_widget

        receivers = [n for n in self.nodes.values() if n.type_name.startswith("rx_")]
        for rx in receivers:
            if rx.decoder_params is None:
                self._build_analog_tab(rx, tab_widget)
                continue
            decoder_id = f"decoder_{rx.node_id}"
            self.decoder_ber_stats[decoder_id] = {"errors": 0, "bits": 0}

            table = QtWidgets.QTableWidget(0, 7)
            table.setHorizontalHeaderLabels(
                ["Timestamp", "Bits", "Preamble", "Sim Info", "Hex", "ASCII", "BER"])
            table.horizontalHeader().setStretchLastSection(True)
            table.horizontalHeaderItem(2).setToolTip(
                "The preamble this row's packet synced on. Not independently "
                "decoded per row -- the decoder only starts collecting a packet "
                "on an EXACT match against this receiver's configured preamble "
                "(see the SEARCHING-state check in packet_hex_decoder_epy_"
                "block_0.py), so every row here is guaranteed, by construction, "
                "to have matched exactly this value -- there'd be no row at all "
                "otherwise. Change it on this receiver's Decoder settings."
            )
            table.horizontalHeaderItem(6).setToolTip(
                "This packet's bit errors vs. the exact bits this tag actually "
                "transmitted (TopologyMiddleware.tag_frame_bits) -- '--' when the "
                "source tag can't be identified (e.g. several raw-bits tags "
                "feeding one receiver with no per-packet tag id to disambiguate). "
                "See the cumulative figure above the table for a stable number -- "
                "any single packet's ratio is noisy on its own."
            )
            # "Sim Info" is the simulator's own tag/fragment bookkeeping
            # (message_framer.py's HEADER_BYTES), decoded and labeled
            # here instead of sitting as unexplained raw bytes inside
            # Hex/ASCII -- those two columns now show ONLY the chunk
            # (what the user actually typed/chose), via pkt["payload_
            # hex"]/["payload_ascii"] (see TopologyMiddleware.
            # get_packets()). Blank for a raw/non-framed tag's packets,
            # which have no header at all.
            table.horizontalHeaderItem(2).setToolTip(
                "Added by the simulation to track which tag/fragment this is -- "
                "not part of your message. Blank for a raw-bits tag (no framing)."
            )

            message_table = QtWidgets.QTableWidget(0, 3)
            message_table.setHorizontalHeaderLabels(["Tag", "Bytes", "Message (text)"])
            message_table.horizontalHeader().setStretchLastSection(True)
            # "Save message as file..." right-click -- see poll_packets()'s
            # UserRole data on column 0 and _show_message_table_context_
            # menu()/_save_message_bytes() below. rx.node_id (not the
            # decoder_id) is what's threaded through, since that's what
            # _find_upstream_tags() takes.
            message_table.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
            message_table.customContextMenuRequested.connect(
                lambda pos, t=message_table, rid=rx.node_id:
                    self._show_message_table_context_menu(t, rid, pos))
            # No setMaximumHeight() any more -- that's what made this
            # table permanently tiny and un-resizable (reported: "the
            # reassembled msg component is too small in height, only
            # fragment part is resizable"). A QSplitter between the two
            # panes instead gives an actual drag handle, same as any
            # other split view, with no hard ceiling on either side.

            # The RF-sync preamble itself never shows up anywhere in the
            # table below -- confirmed straight from the compiled
            # blocks: packet_hex_decoder's own state machine only starts
            # collecting bits (and only ever dispatches what it collects)
            # AFTER its shift register matches self.preamble, and that
            # match is consumed as a trigger, never forwarded into
            # packet_data. FM0/Miller's own sync block re-emits the
            # preamble into ITS output for exactly the same reason
            # (packet_hex_decoder's SEARCHING state re-detects it there
            # too) -- same story, preamble in, never preamble out. So
            # there's no PER-ROW decode happening (the Preamble table
            # column below isn't read off each packet individually) --
            # what IS true, and shown there, is the value this receiver
            # is configured to hunt for, which every row is implicit,
            # guaranteed proof of: an exact-match requirement means a
            # row with a DIFFERENT preamble could never have existed.
            synced_preamble = rx.decoder_params.get("preamble") or PREAMBLE
            self.decoder_preambles[decoder_id] = synced_preamble
            preamble_sync_label = QtWidgets.QLabel(f"Synced on preamble: {synced_preamble}")
            preamble_sync_label.setStyleSheet("color: #666666; font-style: italic;")
            preamble_sync_label.setToolTip(
                "This receiver's decoder only starts collecting a packet once its "
                "incoming bits match this exact pattern -- the match itself is "
                "consumed as a sync trigger and never forwarded into the Hex/ASCII "
                "below, so there's no per-row preamble to show. Every row in this "
                "table exists only because this pattern was detected first. "
                "Change it on this receiver's Decoder settings in the Inspector."
            )

            ber_label = QtWidgets.QLabel("Cumulative BER: no packets decoded yet")
            ber_label.setStyleSheet("font-weight: 600;")
            ber_label.setToolTip(
                "Running total across every packet decoded this run whose source "
                "tag could be identified -- bit errors / bits compared, vs. the "
                "exact bits that tag actually transmitted. More stable than any "
                "single row's own BER column."
            )
            self.decoder_ber_labels[decoder_id] = ber_label

            # "Export CSV..." -- Geethika's exact request: the only
            # configurable option is the row range, nothing else (no
            # column picker, no format choice). Row numbers are
            # 1-indexed against this table's CURRENTLY DISPLAYED rows,
            # which is the only range that exists -- MAX_DECODER_ROWS
            # evicts the oldest row once the table passes 500, so a
            # "line 1" from an hour ago may no longer be here to
            # export; _export_table_csv()'s dialog caps the range to
            # whatever's actually still in the table right now.
            export_fragments_button = QtWidgets.QPushButton("Export CSV...")
            export_fragments_button.setToolTip(
                "Export a row range from this table (as currently shown) to a "
                "CSV file, same columns as above. Rows older than the "
                f"{self.MAX_DECODER_ROWS}-row cap have already been dropped "
                "and can't be recovered."
            )
            export_fragments_button.clicked.connect(
                lambda _checked=False, t=table, stem=f"{rx.node_id}_fragments":
                    self._export_table_csv(t, stem))

            # "Capture point" / "Show BER vs SNR Plot" -- the in-app
            # replacement for the earlier CSV+JSON-config workflow
            # ("nobody has time to prepare jsons"). Capture grabs THIS
            # receiver's current cumulative BER (self.decoder_ber_stats,
            # already being accumulated every poll) plus the real SNR
            # for its upstream tag's CURRENT link settings (same formula
            # _update_wake_ranges()'s decode-range ring already draws),
            # and appends one point to self.ber_vs_snr_points[rx.node_id]
            # -- a list that survives Start/Stop/Start (see that dict's
            # own comment in __init__), so stop, change distance, Start
            # again, Capture again builds up a real multi-run curve.
            capture_point_button = QtWidgets.QPushButton("Capture point")
            capture_point_button.setToolTip(
                "Records this receiver's current cumulative BER, and the real "
                "SNR for its tag's current settings, as one point on the BER "
                "vs SNR plot below. Only works with exactly one tag feeding "
                "this receiver (ambiguous otherwise -- same restriction the "
                "BER column itself already has for raw-mode fan-in)."
            )
            capture_point_button.clicked.connect(
                lambda _checked=False, rid=rx.node_id: self._capture_ber_snr_point(rid))

            show_plot_button = QtWidgets.QPushButton("Show BER vs SNR Plot")
            show_plot_button.setToolTip(
                "Opens the theoretical BER-vs-SNR curves plus every point "
                "captured so far for this receiver (across any number of "
                "Start/Stop/Start cycles). Re-open after capturing a new "
                "point to see it added."
            )
            show_plot_button.clicked.connect(
                lambda _checked=False, rid=rx.node_id: self._show_ber_vs_snr_plot(rid))

            export_row = QtWidgets.QHBoxLayout()
            export_row.addStretch(1)
            export_row.addWidget(capture_point_button)
            export_row.addWidget(show_plot_button)
            export_row.addWidget(export_fragments_button)

            fragments_pane = QtWidgets.QWidget()
            fragments_layout = QtWidgets.QVBoxLayout(fragments_pane)
            fragments_layout.setContentsMargins(0, 0, 0, 0)
            fragments_layout.addWidget(QtWidgets.QLabel("Fragments"))
            fragments_layout.addWidget(preamble_sync_label)
            fragments_layout.addWidget(ber_label)
            fragments_layout.addWidget(table)
            fragments_layout.addLayout(export_row)

            messages_pane = QtWidgets.QWidget()
            messages_layout = QtWidgets.QVBoxLayout(messages_pane)
            messages_layout.setContentsMargins(0, 0, 0, 0)
            messages_layout.addWidget(QtWidgets.QLabel("Reassembled messages"))
            messages_layout.addWidget(message_table)

            splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
            splitter.addWidget(fragments_pane)
            splitter.addWidget(messages_pane)
            # Fragments pane starts bigger (it's normally the busier of
            # the two), but both are freely draggable from here on --
            # stretch factors just set the INITIAL split, not a limit.
            splitter.setStretchFactor(0, 3)
            splitter.setStretchFactor(1, 1)

            container = QtWidgets.QWidget()
            container_layout = QtWidgets.QVBoxLayout(container)
            container_layout.setContentsMargins(2, 2, 2, 2)
            container_layout.addWidget(splitter)

            tab_widget.addTab(container, rx.node_id)
            self.decoder_tables[decoder_id] = table
            self.message_tables[decoder_id] = message_table

        if receivers:
            # QTabWidget defaults to the LAST-added tab being current --
            # start on the first receiver's tab instead, so a fresh
            # Start is predictable rather than dict-order-dependent.
            tab_widget.setCurrentIndex(0)

    def _build_analog_tab(self, rx, tab_widget):
        """One Sensor-reading tab for an analog receiver (rx_analog /
        rx_analog_fm). No Fragments/Reassembled tables -- there are no
        packets; the receiver's decoded output is the recovered sensor
        value (0..1, or -1 = nothing heard), which the middleware taps
        via an AnalogReadingsSink on Data_Out. This tab shows the live
        value trace + running stats, and exports the tap window to CSV.
        Polling itself happens in _poll_analog_panels() (called from
        poll_packets()); here only the widgets + bookkeeping dict."""
        stats_label = QtWidgets.QLabel("Latest: --   Min: --   Max: --   Heard: --")
        stats_label.setStyleSheet("font-weight: 600;")
        stats_label.setToolTip(
            "Latest / min / max of the decoded sensor value this run (0..1, "
            "over samples where the receiver heard the tag). 'Heard' is the "
            "fraction of samples where the tone was detected at all -- drop "
            "below 100% means the link was out of range or below the "
            "receiver's SNR threshold for stretches."
        )

        hint_label = QtWidgets.QLabel(
            "Decoded value 0..1 (gaps = nothing heard). Compare this trace "
            "against the tag's Sensor source settings. Window: the last "
            "~5 s of tapped samples (see Export CSV).")
        hint_label.setStyleSheet("color: #666666; font-style: italic;")
        hint_label.setWordWrap(True)

        trace = _ValueTraceWidget()

        export_button = QtWidgets.QPushButton("Export CSV...")
        export_button.setToolTip(
            "Export the receiver's decoded value stream (the tapped "
            "window -- the last ~5 s at 2 MHz, decimated so the file "
            "stays a sane size; the value only changes every receiver "
            "FFT, so nothing is lost) as sample index / time / value."
        )
        export_button.clicked.connect(
            lambda _checked=False, rid=rx.node_id: self._export_analog_csv(rid))

        button_row = QtWidgets.QHBoxLayout()
        button_row.addStretch(1)
        button_row.addWidget(export_button)

        container = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(container)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.addWidget(stats_label)
        layout.addWidget(trace)
        layout.addWidget(hint_label)
        layout.addLayout(button_row)

        tab_widget.addTab(container, rx.node_id)
        self.analog_panels[rx.node_id] = {
            "stats": stats_label, "trace": trace,
            "cursor": None, "heard": 0, "total": 0,
            "min": None, "max": None, "latest": None,
            "trace_values": [],
        }

    def _best_match_packet_ber(self, rx_item, tag_items, pkt):
        """(n_wrong, n_bits) against the closest fragment any upstream tag
        sent this run, or None if nothing comparable exists. Fragments of a
        tag are fixed-size (preamble + n_bits each, see message_framer)."""
        preamble_len = len(rx_item.decoder_params.get("preamble") or PREAMBLE)
        n_bits = pkt["bits"]
        if n_bits <= 0:
            return None
        decoded_bits = _hex_str_to_bits(pkt["hex"], n_bits)
        if len(decoded_bits) != n_bits:
            return None
        block_size = preamble_len + n_bits
        best = None
        for tag in tag_items:
            frame_bits = self.mw.tag_frame_bits.get(tag.node_id)
            if not frame_bits or len(frame_bits) % block_size != 0:
                continue
            for k in range(len(frame_bits) // block_size):
                start = k * block_size + preamble_len
                expected = frame_bits[start:start + n_bits]
                n_wrong = sum(1 for a, b in zip(expected, decoded_bits) if a != b)
                if best is None or n_wrong < best:
                    best = n_wrong
        return None if best is None else (best, n_bits)

    def _compute_packet_ber(self, decoder_id, pkt):
        """Bit-error count for one decoded packet, against the EXACT
        bits that tag actually transmitted this run (TopologyMiddleware.
        tag_frame_bits -- see plan_topology()'s own docstring: the same
        bits used to build that tag's vector_source_b in the first
        place, not a fresh re-derivation that could drift from it).

        Returns (n_wrong, n_bits), or None when there isn't enough
        information to compare -- no running sim, no dock for this
        decoder, or (raw/non-framed packets only) more than one
        upstream tag feeding this receiver with nothing in the packet
        itself to say which one sent it. A framed packet always
        carries its own sim_header['tag_id'], so fan-in is never
        ambiguous there.

        No Tier-1 block involved or changed: packet_hex_decoder already
        emits everything needed (hex + the pre-padding bit count) to
        reconstruct the exact decoded bit sequence -- see
        _hex_str_to_bits()."""
        if self.mw is None:
            return None
        rx_node_id = decoder_id[len("decoder_"):] if decoder_id.startswith("decoder_") else None
        rx_item = self.nodes.get(rx_node_id) if rx_node_id else None
        if rx_item is None:
            return None

        sim_header = pkt.get("sim_header")
        tag_items = self._find_upstream_tags(rx_item)
        if sim_header is not None and not sim_header.get("crc_ok", True):
            # Damaged packet: its header's tag_id/frag_index can't be
            # trusted. Looking up the expected bits by a flipped frag_index
            # compared the packet against the WRONG fragment (measured: one
            # real bit error in frag_index showed as 17/88). Instead compare
            # against every fragment every upstream tag actually sent and
            # keep the closest. (Not "--": that would drop exactly the
            # error-carrying packets from the cumulative BER.)
            return self._best_match_packet_ber(rx_item, tag_items, pkt)
        if sim_header is not None:
            idx = sim_header["tag_id"]
            if idx < 0 or idx >= len(tag_items):
                return None
            tag_node_id = tag_items[idx].node_id
        else:
            if len(tag_items) != 1:
                return None
            tag_node_id = tag_items[0].node_id

        frame_bits = self.mw.tag_frame_bits.get(tag_node_id)
        if not frame_bits:
            return None
        preamble_len = len(rx_item.decoder_params.get("preamble") or PREAMBLE)
        n_bits = pkt["bits"]

        if sim_header is not None:
            # Fixed-size fragments (every fragment for a given tag is
            # the same length -- see message_framer.fragment_len_bits()
            # and the "Hello"/"Geethika" regression check in
            # test_energy_estimate.py that depends on this same fact),
            # so pkt['bits'] IS that fixed per-fragment length and can
            # be used directly as the block size without importing
            # message_framer here at all.
            block_size = preamble_len + n_bits
            start = sim_header["frag_index"] * block_size + preamble_len
        else:
            start = preamble_len
        expected = frame_bits[start:start + n_bits]
        if len(expected) != n_bits or n_bits <= 0:
            return None

        decoded_bits = _hex_str_to_bits(pkt["hex"], n_bits)
        if len(decoded_bits) != n_bits:
            return None
        n_wrong = sum(1 for a, b in zip(expected, decoded_bits) if a != b)
        return n_wrong, n_bits

    def poll_packets(self):
        """Drains the backend (every DECODER_POLL_INTERVAL_MS, not per
        packet) and refreshes each receiver's table.

        GOTCHA: packets are grouped by destination table first, each
        batch inserted with repainting suspended (setUpdatesEnabled(False))
        and ONE scrollToBottom() at the end, with MAX_DECODER_ROWS capping
        row count -- a naive per-packet insertRow()/repaint caused
        hundreds of relayouts per poll on a busy decoder.

        A completed reassembled message (pkt["message"] set only on the
        fragment that completes it) goes into that receiver's separate
        "Reassembled messages" table, batched/capped the same way."""
        if self.mw is None:
            return
        by_table = defaultdict(list)
        by_message_table = defaultdict(list)
        for pkt in self.mw.get_packets():
            decoder_id = pkt.get("decoder_id")
            table = self.decoder_tables.get(decoder_id)
            if table is None:
                # No dock for this decoder_id -- shouldn't happen (docks
                # are rebuilt from the same receiver set on every Start),
                # but drop the packet rather than crash if it ever does.
                continue
            by_table[table].append(pkt)
            if pkt.get("message") is not None:
                message_table = self.message_tables.get(decoder_id)
                if message_table is not None:
                    by_message_table[message_table].append(pkt["message"])

        for table, pkts in by_table.items():
            table.setUpdatesEnabled(False)
            try:
                for pkt in pkts:
                    row = table.rowCount()
                    table.insertRow(row)
                    decoder_id = pkt.get("decoder_id")
                    table.setItem(row, 0, QtWidgets.QTableWidgetItem(f"{pkt['timestamp']:.3f}"))
                    table.setItem(row, 1, QtWidgets.QTableWidgetItem(str(pkt['bits'])))

                    # See this column's header tooltip (_rebuild_decoder_
                    # docks()): not decoded independently per row -- every
                    # row's packet is guaranteed, by the decoder's own
                    # exact-match requirement, to have synced on exactly
                    # this receiver's configured preamble.
                    preamble_str = self.decoder_preambles.get(decoder_id, "")
                    preamble_item = QtWidgets.QTableWidgetItem(preamble_str)
                    preamble_item.setForeground(QtGui.QColor("#888888"))
                    pfont = preamble_item.font()
                    pfont.setItalic(True)
                    preamble_item.setFont(pfont)
                    table.setItem(row, 2, preamble_item)

                    sim_header = pkt.get("sim_header")
                    sim_item = QtWidgets.QTableWidgetItem(_format_sim_header(sim_header))
                    # Styled distinctly (gray/italic) from the two payload
                    # columns next to it -- a glance should tell "this
                    # column isn't yours" without reading the tooltip.
                    sim_item.setForeground(QtGui.QColor("#888888"))
                    font = sim_item.font()
                    font.setItalic(True)
                    sim_item.setFont(font)
                    if sim_header is not None and not sim_header["crc_ok"]:
                        sim_item.setToolTip("This fragment failed its checksum -- dropped, not reassembled.")
                    table.setItem(row, 3, sim_item)
                    table.setItem(row, 4, QtWidgets.QTableWidgetItem(pkt.get("payload_hex", pkt["hex"])))
                    table.setItem(row, 5, QtWidgets.QTableWidgetItem(pkt.get("payload_ascii", pkt["ascii"])))

                    ber_result = self._compute_packet_ber(decoder_id, pkt) if decoder_id else None
                    if ber_result is None:
                        ber_item = QtWidgets.QTableWidgetItem("--")
                        ber_item.setForeground(QtGui.QColor("#888888"))
                    else:
                        n_wrong, n_cmp = ber_result
                        pct = 100.0 * n_wrong / n_cmp if n_cmp else 0.0
                        ber_item = QtWidgets.QTableWidgetItem(f"{n_wrong}/{n_cmp} ({pct:.2f}%)")
                        if n_wrong > 0:
                            ber_item.setForeground(QtGui.QColor("#c0392b"))
                        stats = self.decoder_ber_stats.setdefault(decoder_id, {"errors": 0, "bits": 0})
                        stats["errors"] += n_wrong
                        stats["bits"] += n_cmp
                        label = self.decoder_ber_labels.get(decoder_id)
                        if label is not None and stats["bits"] > 0:
                            cum_pct = 100.0 * stats["errors"] / stats["bits"]
                            label.setText(
                                f"Cumulative BER: {stats['errors']}/{stats['bits']} bits "
                                f"({cum_pct:.3f}%)")
                    table.setItem(row, 6, ber_item)
                overflow = table.rowCount() - self.MAX_DECODER_ROWS
                if overflow > 0:
                    for _ in range(overflow):
                        table.removeRow(0)
            finally:
                table.setUpdatesEnabled(True)
            table.scrollToBottom()

        for message_table, messages in by_message_table.items():
            message_table.setUpdatesEnabled(False)
            try:
                for msg in messages:
                    row = message_table.rowCount()
                    message_table.insertRow(row)
                    tag_item = QtWidgets.QTableWidgetItem(str(msg["tag_id"]))
                    # Raw bytes ride along as UserRole data on this
                    # item -- never shown, just carried so a later
                    # right-click ("Save message as file...", see
                    # _show_message_table_context_menu()) can write out
                    # the EXACT reassembled bytes, not whatever the
                    # "Message (text)" column's best-effort UTF-8
                    # decode produced. Works the same whether this
                    # message actually came from a text-mode or
                    # file-mode tag -- the data here is mode-agnostic,
                    # same as everything downstream of message_framer.
                    tag_item.setData(QtCore.Qt.ItemDataRole.UserRole, msg["bytes"])
                    message_table.setItem(row, 0, tag_item)
                    message_table.setItem(row, 1, QtWidgets.QTableWidgetItem(str(len(msg["bytes"]))))
                    # A file's bytes almost never decode as clean UTF-8
                    # -- showing the resulting replacement-character
                    # soup ("Message (text)" full of U+FFFD) reads as
                    # broken/garbled rather than "this is binary data,
                    # right-click to save it", so swap in a plain
                    # indicator whenever the decode wasn't clean,
                    # regardless of which payload mode produced it.
                    text = msg["text"]
                    display = text if "�" not in text else (
                        f"<binary data, {len(msg['bytes'])} byte(s) -- right-click to save>")
                    message_table.setItem(row, 2, QtWidgets.QTableWidgetItem(display))
                overflow = message_table.rowCount() - self.MAX_DECODER_ROWS
                if overflow > 0:
                    for _ in range(overflow):
                        message_table.removeRow(0)
            finally:
                message_table.setUpdatesEnabled(True)
            message_table.scrollToBottom()

        self._poll_analog_panels()

    def _poll_analog_panels(self):
        """Analog-receiver half of poll_packets(): pulls each analog
        receiver's new decoded-value samples from the middleware's
        AnalogReadingsSink (see _build_analog_tab), updates the tab's
        stats label and trace widget. Cheap enough per tick: read_analog
        returns a view-copy of the ~5 s ring buffer; we only DIFF against
        the last consumed index and decimate the new stretch to a few
        hundred points for the trace."""
        if self.mw is None or not getattr(self, "analog_panels", None):
            return
        for rx_id, panel in self.analog_panels.items():
            data = self.mw.read_analog(rx_id)
            if data is None:
                continue
            values, first_abs = data
            end_abs = first_abs + len(values)
            cursor = panel["cursor"]
            if cursor is None or cursor < first_abs:
                # First poll, or the ring wrapped since the last poll --
                # take the window as-is and restart the running stats.
                new = values
                panel["heard"] = 0
                panel["total"] = 0
                panel["min"] = panel["max"] = panel["latest"] = None
            elif cursor >= end_abs:
                continue
            else:
                new = values[cursor - first_abs:]
            panel["cursor"] = end_abs

            valid = new[new >= 0.0]
            panel["total"] += len(new)
            panel["heard"] += int(len(valid))
            if len(valid):
                vmin, vmax, vlast = float(valid.min()), float(valid.max()), float(valid[-1])
                panel["min"] = vmin if panel["min"] is None else min(panel["min"], vmin)
                panel["max"] = vmax if panel["max"] is None else max(panel["max"], vmax)
                panel["latest"] = vlast

            def _fmt(v):
                return "--" if v is None else f"{v:.3f}"
            heard_pct = (100.0 * panel["heard"] / panel["total"]) if panel["total"] else 0.0
            panel["stats"].setText(
                f"Latest: {_fmt(panel['latest'])}   Min: {_fmt(panel['min'])}   "
                f"Max: {_fmt(panel['max'])}   Heard: {heard_pct:.0f}%")

            stride = max(1, len(new) // 300)
            panel["trace_values"] = (panel["trace_values"] + list(new[::stride]))[
                -_ValueTraceWidget.TRACE_LEN:]
            panel["trace"].set_values(panel["trace_values"])

    def _export_analog_csv(self, rx_node_id):
        """Sensor-reading tab's Export CSV: the receiver's decoded value
        stream from the middleware's AnalogReadingsSink (a ring window,
        not the whole run -- the tooltip says so), decimated to at most
        ~200k rows so the file stays a sane size. The value only changes
        every receiver FFT, so decimation loses nothing meaningful."""
        if self.mw is None:
            return
        data = self.mw.read_analog(rx_node_id)
        if data is None or len(data[0]) == 0:
            QtWidgets.QMessageBox.information(
                self, "Export CSV", "No readings to export yet.")
            return
        values, first_abs = data
        path, _selected = QtWidgets.QFileDialog.getSaveFileName(
            self, "Export sensor readings", f"{rx_node_id}_readings.csv", "CSV (*.csv)")
        if not path:
            return
        stride = max(1, len(values) // 200_000)
        try:
            with open(path, "w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["sample", "time_s", "value"])
                for i in range(0, len(values), stride):
                    abs_i = first_abs + i
                    writer.writerow([abs_i, f"{abs_i / SAMP_RATE:.6f}",
                                     f"{float(values[i]):.6g}"])
        except OSError as e:
            QtWidgets.QMessageBox.warning(self, "Export CSV", f"Couldn't write file:\n{e}")
            return
        self.status.showMessage(
            f"Exported {len(range(0, len(values), stride))} reading(s) to {path}", 6000)

    def _export_table_csv(self, table, default_stem):
        """Exports a user-chosen contiguous row range (1-indexed,
        inclusive, against this table's CURRENTLY DISPLAYED rows -- see
        the "Export CSV..." button's tooltip in _rebuild_decoder_docks()
        re: MAX_DECODER_ROWS eviction) to a CSV file. Row range is the
        ONLY configurable option, per Geethika's exact request -- no
        column picker, no delimiter choice.

        Reads cell TEXT only (.text()), not font/color -- the Preamble/
        Sim Info columns' gray-italic styling and the BER column's
        red-on-error styling are visual hints with no CSV equivalent
        anyway, so losing them isn't a loss of data.

        Written generically over any QTableWidget-with-headers (table,
        default_stem) rather than hardcoded to the Fragments table, so
        it's a one-line wire-up if the Reassembled-messages table (or
        any future table) ever wants the same button -- currently only
        wired to Fragments, since that's the one she asked for."""
        row_count = table.rowCount()
        if row_count == 0:
            QtWidgets.QMessageBox.information(
                self, "Export CSV", "This table has no rows to export yet.")
            return

        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle("Export CSV")
        form = QtWidgets.QFormLayout(dialog)
        from_spin = QtWidgets.QSpinBox()
        from_spin.setRange(1, row_count)
        from_spin.setValue(1)
        to_spin = QtWidgets.QSpinBox()
        to_spin.setRange(1, row_count)
        to_spin.setValue(row_count)
        form.addRow("From row:", from_spin)
        form.addRow("To row:", to_spin)
        note = QtWidgets.QLabel(f"{row_count} row(s) currently shown (rows 1-{row_count}).")
        note.setStyleSheet("color: #666666; font-style: italic;")
        form.addRow(note)
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok
            | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return

        start, end = from_spin.value(), to_spin.value()
        if start > end:
            start, end = end, start  # tolerate either order rather than erroring

        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Export CSV", f"{default_stem}.csv", "CSV files (*.csv)")
        if not path:
            return

        headers = [table.horizontalHeaderItem(c).text() for c in range(table.columnCount())]
        try:
            with open(path, "w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(headers)
                for row in range(start - 1, end):
                    row_texts = []
                    for col in range(table.columnCount()):
                        item = table.item(row, col)
                        row_texts.append(item.text() if item is not None else "")
                    writer.writerow(row_texts)
        except OSError as e:
            QtWidgets.QMessageBox.warning(self, "Export CSV", f"Couldn't write {path}: {e}")
            return
        self.status.showMessage(f"Exported rows {start}-{end} ({end - start + 1} row(s)) to {path}", 5000)

    def _resolve_link_params_for_tag(self, tag, rx):
        """Every setting that decides how strong `tag`'s signal is at
        `rx` right now, looked up the same way _update_wake_ranges()
        does for the decode-range ring (same forward/return edge search,
        same tag gamma params, same channel_params keys). Returns a dict
        of floats, or None if the tag isn't fully wired yet (missing
        forward or return edge, that return edge not ending at `rx`, or
        any needed param absent). Shared by _resolve_decode_snr_db_for_
        tag() (the ring's SNR) and _capture_ber_snr_point() (the BER
        plot's SNR), so both always read identical settings."""
        fwd_edge = next((e for e in self.edges if e.role == "forward" and e.to_node is tag), None)
        if fwd_edge is None or fwd_edge.channel_params is None:
            return None
        sender = fwd_edge.from_node
        ret_edge = next((e for e in self.edges if e.role == "return" and e.from_node is tag), None)
        if ret_edge is None or ret_edge.channel_params is None or ret_edge.to_node is not rx:
            return None
        fwd, ret = fwd_edge.channel_params, ret_edge.channel_params
        tag_eff = _apply_tag_loss(tag.params, tag.tag_loss_db)  # same values the block gets
        raw = {
            "tx_power_send": sender.params.get("tx_power_send"),
            "fwd_freq": fwd.get("freq"),
            "fwd_g_reader_dbi": fwd.get("g_reader_dbi"),
            "fwd_g_tag_dbi": _effective_g_tag_dbi(fwd),  # minus polarization loss
            "fwd_distance_m": fwd.get("distance"),
            "ret_freq": ret.get("freq"),
            "ret_g_reader_dbi": ret.get("g_reader_dbi"),
            "ret_g_tag_dbi": _effective_g_tag_dbi(ret),
            "ret_noise_volt_c1": ret.get("noise_volt_c1"),
            "ret_distance_m": ret.get("distance"),
            # path-loss exponent per leg (absent on layouts saved before
            # it existed -> 2.0, plain Friis, same as the block default)
            "fwd_path_loss_exp": fwd.get("path_loss_exp", 2.0),
            "ret_path_loss_exp": ret.get("path_loss_exp", 2.0),
            "gamma0_mag": tag_eff.get("gamma0_mag"),
            "gamma0_phase_deg": tag_eff.get("gamma0_phase_deg"),
            "gamma1_mag": tag_eff.get("gamma1_mag"),
            "gamma1_phase_deg": tag_eff.get("gamma1_phase_deg"),
            # structural scattering: absent on some tag types -> 0
            "as_real": tag_eff.get("as_real", 0.0),
            "as_imag": tag_eff.get("as_imag", 0.0),
        }
        if (raw["tx_power_send"] is None or not raw["fwd_freq"] or raw["fwd_distance_m"] is None
                or raw["gamma0_mag"] is None or raw["gamma1_mag"] is None
                or not raw["ret_freq"] or raw["ret_noise_volt_c1"] is None
                or raw["ret_distance_m"] is None):
            return None
        for key in ("fwd_path_loss_exp", "ret_path_loss_exp"):
            if raw[key] is None:
                raw[key] = 2.0
        for key in ("gamma0_phase_deg", "gamma1_phase_deg", "as_real", "as_imag",
                    "fwd_g_reader_dbi", "fwd_g_tag_dbi", "ret_g_reader_dbi", "ret_g_tag_dbi"):
            if raw[key] is None:
                raw[key] = 0.0
        return {k: float(v) for k, v in raw.items()}

    def _resolve_decode_snr_db_for_tag(self, tag, rx):
        """The decode-range ring's SNR (full reflection swing vs return
        noise, _decode_snr_db()) for tag's CURRENT link to rx -- the same
        number that ring is drawn at. None if not fully wired (see
        _resolve_link_params_for_tag()). NOT the BER plot's x-axis any
        more: that uses core.ber_theory.decision_snr_db() (half the
        level gap the slicer sees), see _capture_ber_snr_point()."""
        lp = self._resolve_link_params_for_tag(tag, rx)
        if lp is None:
            return None
        return _decode_snr_db(
            lp["ret_distance_m"], lp["tx_power_send"],
            lp["fwd_freq"], lp["fwd_g_reader_dbi"], lp["fwd_g_tag_dbi"],
            lp["gamma0_mag"], lp["gamma0_phase_deg"],
            lp["gamma1_mag"], lp["gamma1_phase_deg"],
            lp["ret_freq"], lp["ret_g_reader_dbi"], lp["ret_g_tag_dbi"],
            lp["ret_noise_volt_c1"],
            fwd_distance_m=lp["fwd_distance_m"],
            fwd_path_loss_exp=lp["fwd_path_loss_exp"],
            ret_path_loss_exp=lp["ret_path_loss_exp"],
            swing_scale=(2.0 / math.pi if tag.type_name == "tag_fsk" else 1.0))

    def _resolve_decision_snr_for_tag(self, tag, rx):
        """The BER plot's SNR for tag's current link to rx: E = a^2 /
        sigma^2 in dB (core.ber_theory's one definition -- a = half the
        gap between the two levels THIS receiver type's slicer separates,
        sigma^2 = return noise power), plus the OOK off_ratio the exact
        OOK curve needs. Returns (e_db, off_ratio) or None if not wired."""
        lp = self._resolve_link_params_for_tag(tag, rx)
        if lp is None:
            return None
        carrier_amp_at_rx = (
            lp["tx_power_send"]
            * _friis_amplitude_gain(lp["fwd_distance_m"], lp["fwd_freq"],
                                    lp["fwd_g_reader_dbi"], lp["fwd_g_tag_dbi"],
                                    lp["fwd_path_loss_exp"])
            * _friis_amplitude_gain(lp["ret_distance_m"], lp["ret_freq"],
                                    lp["ret_g_reader_dbi"], lp["ret_g_tag_dbi"],
                                    lp["ret_path_loss_exp"]))
        g0 = ber_theory.gamma_from_polar(lp["gamma0_mag"], lp["gamma0_phase_deg"])
        g1 = ber_theory.gamma_from_polar(lp["gamma1_mag"], lp["gamma1_phase_deg"])
        a_s = complex(lp["as_real"], lp["as_imag"])
        n_avg = 1
        if rx.type_name in AVERAGING_RX_TYPES and int(rx.params.get("enable_avg", 0) or 0):
            n_avg = int(rx.params.get("avg_len", 1) or 1)
        e_db = ber_theory.decision_snr_db(
            rx.type_name, carrier_amp_at_rx, g0, g1, a_s, lp["ret_noise_volt_c1"], n_avg=n_avg)
        return e_db, ber_theory.ook_off_ratio(g0, g1, a_s)

    def _capture_ber_snr_point(self, rx_node_id):
        """"Capture point" button, Fragments pane -- the in-app
        replacement for exporting a CSV and hand-writing a JSON config
        just to get one measured (SNR, BER) point. Grabs this
        receiver's current cumulative BER (self.decoder_ber_stats,
        already accumulated by poll_packets()/_compute_packet_ber() --
        no CSV round-trip needed, it's already in memory) and the real
        SNR for its upstream tag's current settings (_resolve_decode_
        snr_db_for_tag(), same math the decode-range ring already
        draws), then appends one point to self.ber_vs_snr_points[rx_
        node_id] -- a list that survives Start/Stop/Start (see that
        dict's own comment in __init__), so Stop -> change distance ->
        Start -> Capture again builds a real curve across several runs
        rather than one run's single noisy point.

        Only supported for a receiver fed by EXACTLY ONE tag right now
        -- same ambiguity _compute_packet_ber() already refuses to
        guess through for raw-mode fan-in (the cumulative BER figure
        doesn't say which tag each error belongs to once more than one
        feeds the same receiver)."""
        rx = self.nodes.get(rx_node_id)
        if rx is None:
            return
        decoder_id = f"decoder_{rx_node_id}"
        stats = self.decoder_ber_stats.get(decoder_id)
        if not stats or stats["bits"] == 0:
            QtWidgets.QMessageBox.information(
                self, "Capture BER/SNR point",
                "No attributed packets decoded yet on this receiver -- run "
                "the sim (or let it run a bit longer) before capturing a point.")
            return
        tag_items = self._find_upstream_tags(rx)
        if len(tag_items) != 1:
            QtWidgets.QMessageBox.information(
                self, "Capture BER/SNR point",
                f"This receiver has {len(tag_items)} upstream tag(s) -- SNR "
                f"capture only works for exactly one. With more than one, the "
                f"cumulative BER figure mixes their errors together with no "
                f"way to say which tag's link the SNR number would even be "
                f"for.")
            return
        tag = tag_items[0]
        resolved = self._resolve_decision_snr_for_tag(tag, rx)
        if resolved is None:
            QtWidgets.QMessageBox.information(
                self, "Capture BER/SNR point",
                "This tag isn't fully wired for an SNR calculation yet -- "
                "needs a forward edge (from a sender) AND a return edge (to "
                "this receiver), both with their channel settings filled in.")
            return
        e_db, off_ratio = resolved
        if not math.isfinite(e_db):
            QtWidgets.QMessageBox.information(
                self, "Capture BER/SNR point",
                "The SNR for this link is "
                + ("infinite (return-channel noise is Off)" if e_db > 0
                   else "zero (the tag's two reflection states look identical to this receiver)")
                + " -- a point there can't be drawn on a BER-vs-SNR plot.")
            return
        ber = stats["errors"] / stats["bits"]
        self.ber_vs_snr_points[rx_node_id].append({
            "snr_db": e_db, "ber": ber,
            "n_wrong": stats["errors"], "n_bits": stats["bits"],
            "tag_id": tag.node_id,
            "rx_type": rx.type_name, "off_ratio": off_ratio,
        })
        self.status.showMessage(
            f"Captured point: SNR={e_db:.2f} dB, BER={ber:.4g} "
            f"({stats['errors']}/{stats['bits']}) -- "
            f"{len(self.ber_vs_snr_points[rx_node_id])} point(s) so far for {rx_node_id}",
            6000)

    def _show_ber_vs_snr_plot(self, rx_node_id, save_path=None):
        """"Show BER vs SNR Plot" button, Fragments pane -- opens a
        plain matplotlib window (Geethika's own pick over an embedded
        panel: simpler, free pan/zoom/save) with the ONE theory curve
        matching this receiver's type (core.ber_theory.CURVE_FOR_RX_TYPE;
        none for FM0/Miller) plus every point captured so far for this
        receiver via _capture_ber_snr_point(), all on the same SNR
        definition (core.ber_theory's decision-point E). Rewritten
        2026-11-11: the first version drew three curves in three
        different SNR conventions and placed points in a fourth.
        A separate window, not tied to this dock -- capturing another
        point afterward doesn't live-update an already-open plot;
        re-click this button to see the new point on a fresh one.

        save_path: instead of showing, write the figure to this file
        (PNG/PDF/SVG by extension) -- used by the sweep panel's
        "Save plot..." button. Points live in self.ber_vs_snr_points
        either way, so saving can happen any time after a sweep."""
        try:
            import matplotlib
            matplotlib.use("QtAgg")
            import matplotlib.pyplot as plt
        except ImportError as e:
            QtWidgets.QMessageBox.warning(
                self, "Show BER vs SNR Plot",
                f"matplotlib isn't installed in this environment: {e}")
            return
        rx_node = self.nodes.get(rx_node_id)
        rx_type = rx_node.type_name if rx_node is not None else None
        curve_key = ber_theory.CURVE_FOR_RX_TYPE.get(rx_type)

        points = self.ber_vs_snr_points.get(rx_node_id, [])
        snr_lo = min([-5.0] + [p["snr_db"] - 2 for p in points])
        snr_hi = max([15.0] + [p["snr_db"] + 2 for p in points])
        snr_range = [snr_lo + i * (snr_hi - snr_lo) / 199.0 for i in range(200)]

        # Floor for DRAWING only, never a stand-in for a real value: a
        # run with 0 bit errors has a true BER of exactly 0, which a
        # log-scale axis can't show at all, and a theory curve
        # underflows to 0.0 at high SNR too. Floor from THIS plot's own
        # data -- the smallest real nonzero measured BER, or the finest
        # resolution a 0-error run could possibly have shown (1 error in
        # n_bits) -- with a little headroom, so the axis only covers a
        # range that's meaningful for what was measured (see
        # claude/ber-measurement.md).
        nonzero_pts = [p for p in points if p["n_wrong"] > 0]
        zero_pts = [p for p in points if p["n_wrong"] == 0]
        zero_bounds = [1.0 / p["n_bits"] for p in zero_pts if p["n_bits"]]
        y_floor = min([1e-6] + [p["ber"] for p in nonzero_pts] + zero_bounds) * 0.3

        def _above_floor(y):
            # off the bottom of the chart -> not drawn (NaN), instead of a
            # misleading flat line along the floor
            return y if y >= y_floor else float("nan")

        fig, ax = plt.subplots(figsize=(7.5, 6))
        # ONE theory curve: the one matching this receiver type. For OOK
        # the exact curve depends on how much the tag reflects in its
        # "off" state, so draw one per distinct setting captured (usually
        # one), or for the currently wired tag if nothing captured yet.
        if curve_key == "bpsk":
            label, fn = ber_theory.THEORETICAL_CURVES["bpsk"]
            ax.semilogy(snr_range, [_above_floor(fn(x)) for x in snr_range],
                        label=f"Theory: {label}", linewidth=1.6, color="#2c6fbb")
        elif curve_key == "ook_envelope":
            ratios = sorted({round(p.get("off_ratio", 0.0), 3) for p in points})
            if not ratios and rx_node is not None:
                tags = self._find_upstream_tags(rx_node)
                if len(tags) == 1:
                    resolved = self._resolve_decision_snr_for_tag(tags[0], rx_node)
                    if resolved is not None:
                        ratios = [round(resolved[1], 3)]
            for r in (ratios or [0.0])[:3]:
                label, fn = ber_theory.THEORETICAL_CURVES["ook_envelope"]
                ax.semilogy(snr_range, [_above_floor(fn(x, r)) for x in snr_range],
                            label=f"Theory: {label}, off/on reflection {r:.2f}",
                            linewidth=1.6)
        if nonzero_pts:
            xs = [p["snr_db"] for p in nonzero_pts]
            ys = [p["ber"] for p in nonzero_pts]
            ax.semilogy(xs, ys, "o", markersize=8, markeredgecolor="black",
                        markeredgewidth=0.6, color="#c0392b",
                        label=f"Your runs ({rx_node_id}, {len(nonzero_pts)} point(s))")
        if zero_pts:
            # 0 errors observed is an UPPER BOUND on that run's true BER,
            # not a precise measurement -- drawn as a distinct downward
            # marker at the finest resolution that run could have shown.
            xs = [p["snr_db"] for p in zero_pts]
            ys = [max(1.0 / p["n_bits"], y_floor) if p["n_bits"] else y_floor for p in zero_pts]
            ax.semilogy(xs, ys, "v", markersize=9, markeredgecolor="black",
                        markeredgewidth=0.6, color="#27ae60",
                        label=f"Runs with 0 errors ({len(zero_pts)}): true BER is below this")
        notes = []
        if curve_key is None:
            notes.append(f"No textbook curve for {rx_type or 'this receiver'} "
                         "(FM0/Miller depend on their own decoders) -- points only.")
        if not points:
            notes.append('No points yet: run the sim, then click "Capture point".')
        if notes:
            ax.text(0.5, 0.55, "\n".join(notes), transform=ax.transAxes,
                    ha="center", va="center", fontsize=9, color="gray")
        ax.set_xlabel("SNR at the receiver's decision point, after its averaging (dB)\n"
                      "= (half the gap between the bit-0 and bit-1 levels)\u00b2 / noise power",
                      fontsize=9)
        ax.set_ylabel("Bit error rate (fraction of bits wrong)")
        ax.set_title(f"BER vs SNR -- {rx_node_id} ({rx_type})")
        ax.set_ylim(bottom=y_floor, top=1.0)
        ax.set_xlim(snr_lo, snr_hi)
        ax.grid(True, which="both", alpha=0.3)
        ax.legend(fontsize=8, loc="lower left")
        fig.tight_layout()
        if save_path:
            fig.savefig(save_path, dpi=150, bbox_inches="tight")
            plt.close(fig)
            self.status.showMessage(f"Plot saved to {save_path}", 6000)
        else:
            plt.show(block=False)

    def _show_message_table_context_menu(self, message_table, rx_node_id, pos):
        """Right-click on a completed row in a receiver's "Reassembled
        messages" table -- offers to write that row's EXACT raw bytes
        (UserRole data on column 0, see poll_packets()) to a file, the
        natural receive-side counterpart to a tag's own "Choose File..."
        on the send side. Works for ANY completed row, not just ones
        that came from a file-mode tag -- a text message is just as
        saveable, it just defaults to a .txt-ish name instead of the
        original filename."""
        item = message_table.itemAt(pos)
        if item is None:
            return
        row = item.row()
        tag_item = message_table.item(row, 0)
        data = tag_item.data(QtCore.Qt.ItemDataRole.UserRole)
        if data is None:
            return
        try:
            tag_id = int(tag_item.text())
        except ValueError:
            tag_id = None
        menu = QtWidgets.QMenu(message_table)
        action = menu.addAction("Save message as file...")
        if menu.exec(message_table.viewport().mapToGlobal(pos)) is action:
            self._save_message_bytes(data, rx_node_id, tag_id)

    def _save_message_bytes(self, data, rx_node_id, tag_id):
        """Writes `data` (a completed message's raw reassembled bytes)
        to a file the user picks. Defaults the save-dialog's filename
        to the ORIGINATING tag's own file_name when that tag is still
        on the canvas, still in file mode, and still has one chosen
        (resolved via _find_upstream_tags() the same way scene_to_
        topology() originally assigned this message's tag_id, so the
        lookup lines up with what actually sent it) -- falls back to a
        generic name otherwise (the tag was in text mode, has since
        been deleted/reconfigured, or tag_id couldn't be read back out
        of the table row)."""
        default_name = f"tag{tag_id}_message.bin" if tag_id is not None else "message.bin"
        rx = self.nodes.get(rx_node_id)
        if rx is not None and tag_id is not None:
            upstream_tags = self._find_upstream_tags(rx)
            if 0 <= tag_id < len(upstream_tags):
                origin = upstream_tags[tag_id]
                if origin.payload_mode == "file" and origin.file_name:
                    default_name = origin.file_name
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save message as file", default_name)
        if not path:
            return
        try:
            with open(path, "wb") as f:
                f.write(data)
        except OSError as e:
            QtWidgets.QMessageBox.warning(self, "Couldn't save file", str(e))
            return
        self.status.showMessage(f"Saved {len(data)} byte(s) to {path}", 4000)

    def closeEvent(self, event):
        self.on_stop()
        event.accept()


def main():
    app = QtWidgets.QApplication(sys.argv)
    window = CanvasWindow()
    window.resize(1250, 780)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
