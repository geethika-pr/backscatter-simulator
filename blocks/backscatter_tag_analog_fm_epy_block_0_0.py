import numpy as np
from gnuradio import gr


class subcarrier_switch(gr.sync_block):
    """Frequency-shifting tag switch (square-wave subcarrier).

    Real long-range / analog backscatter tags (LoRea, Liu 2025, HarmonicID,
    Padmal 2024) don't reflect on the carrier frequency. They toggle their RF
    switch at a rate f, which puts the reply at carrier +/- f (plus odd
    harmonics 3f, 5f... with 1/n^2 power for a 50 % duty cycle). This block
    makes that switching signal m(t) for the Complex Gamma Modulator.

    in0: level, one item per sample
         mode 0 (FSK):    0/1 bit level from the Tag Burst Player
         mode 1 (analog): sensor value 0..1 (e.g. from the auto normalizer)
         mode 2 (tone):   ignored (fixed f0, like an ID / test tone)
    in1: gate, one item per sample (1 = tag is talking). From the Tag PIE
         Decoder. Gate 0 -> output 0 (tag stays in its absorbing state).
    out: m(t), 0..1, one item per sample -> Harvesting Gate in1

    mode:     0 = FSK, 1 = analog (VCO: f = f0 + (f1 - f0) * level), 2 = tone
    f0, f1:   FSK: frequency for bit 0 / bit 1 (Hz). Analog: frequency at
              level 0 / level 1. Tone: f0 only.
    duty:     fraction of each cycle spent in state 1 (0.5 = square wave;
              HarmonicID-style IDs use other values: harmonics n = k*q vanish
              for duty = p/q)
    bandlimit: 1 = build the square wave from its harmonics that fit below
              Nyquist (no aliasing, recommended). 0 = hard 0/1 switching
              (harmonics above samp_rate/2 fold back into the band).
    The phase is continuous across bits / frequency changes, like a real
    oscillator.
    """

    def __init__(self, mode=0, f0=50e3, f1=100e3, duty=0.5, bandlimit=1,
                 samp_rate=2e6):
        gr.sync_block.__init__(
            self,
            name="Subcarrier Switch",
            in_sig=[np.float32, np.float32],
            out_sig=[np.float32],
        )
        self.mode = int(mode)
        self.f0 = float(f0)
        self.f1 = float(f1)
        self.duty = min(max(float(duty), 0.01), 0.99)
        self.bandlimit = int(bandlimit)
        self.samp_rate = float(samp_rate)
        self.phase = 0.0           # in cycles, kept in [0, 1)

    def work(self, input_items, output_items):
        lvl = input_items[0]
        gate = input_items[1]
        out = output_items[0]
        n = len(out)
        if self.mode == 0:
            f = np.where(lvl > 0.5, self.f1, self.f0)
        elif self.mode == 1:
            f = self.f0 + (self.f1 - self.f0) * np.clip(lvl.astype(np.float64), 0.0, 1.0)
        else:
            f = np.full(n, self.f0)
        on = gate > 0.5
        # the oscillator only runs while the tag talks
        step = np.where(on, np.asarray(f, np.float64) / self.samp_rate, 0.0)   # float64: float32 phase drifts
        ph = self.phase + np.cumsum(step) - step      # phase at each sample
        self.phase = float((self.phase + step.sum()) % 1.0)
        ph = ph % 1.0
        d = self.duty
        if self.bandlimit:
            fmax = float(np.max(f)) if n else self.f0
            nmax = max(1, int(0.95 * 0.5 * self.samp_rate / max(fmax, 1.0)))
            m = np.full(n, d)
            th = 2.0 * np.pi * (ph - 0.5 * d)
            for k in range(1, nmax + 1):
                ak = 2.0 / (k * np.pi) * np.sin(k * np.pi * d)
                if abs(ak) > 1e-9:
                    m += ak * np.cos(k * th)
        else:
            m = (ph < d).astype(np.float32)
        out[:] = np.where(on, m, 0.0)
        return n
