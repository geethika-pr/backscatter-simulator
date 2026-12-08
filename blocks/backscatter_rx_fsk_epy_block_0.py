import numpy as np
from gnuradio import gr


class fsk_energy_detector(gr.sync_block):
    """Non-coherent 2-FSK detector for frequency-shifted backscatter.

    Mixes the received baseband down by each tone (f0, f1), averages over one
    bit (a matched "integrate" filter) and compares the energies. Output
    E1 - E0 per sample: > 0 means bit 1. Goes into the Binary Slicer.

    The tag's reply sits at +/- f (mirror image), so both sides are added
    (use_mirror = 1) for ~3 dB more signal. The carrier / transmitter
    leakage sits at 0 Hz, so it is ignored automatically: no DC blocker is
    needed, which is exactly why real long-range tags shift frequency.
    No phase lock, no inversion problem.

    f0, f1:     tone frequencies (Hz), must match the tag
    win:        averaging length in samples (one bit = samp_rate / bit_rate)
    use_mirror: 1 = also use the -f0 / -f1 images
    """

    def __init__(self, f0=50e3, f1=100e3, win=200, use_mirror=1, samp_rate=2e6):
        gr.sync_block.__init__(
            self,
            name="FSK Energy Detector",
            in_sig=[np.complex64],
            out_sig=[np.float32],
        )
        self.f0 = float(f0)
        self.f1 = float(f1)
        self.win = max(1, int(win))
        self.use_mirror = int(use_mirror)
        self.samp_rate = float(samp_rate)
        self.n = 0                                    # sample counter (phase)
        self.tones = []
        self._build()

    def _build(self):
        fs = [(self.f0, 0), (self.f1, 1)]
        if self.use_mirror:
            fs += [(-self.f0, 0), (-self.f1, 1)]
        self.tones = fs
        self.hist = {i: np.zeros(self.win - 1, np.complex64) for i in range(len(fs))}

    def work(self, input_items, output_items):
        x = input_items[0]
        out = output_items[0]
        n = len(x)
        t = (self.n + np.arange(n)) / self.samp_rate
        e = [np.zeros(n), np.zeros(n)]
        k = np.ones(self.win) / self.win
        for i, (f, b) in enumerate(self.tones):
            y = x * np.exp(-2j * np.pi * f * t)
            yy = np.concatenate([self.hist[i], y])
            avg = np.convolve(yy, k, mode="valid")          # length n
            self.hist[i] = yy[-(self.win - 1):] if self.win > 1 else self.hist[i]
            e[b] += np.abs(avg) ** 2
        self.n = (self.n + n) % int(self.samp_rate * 1000)   # keep it bounded
        out[:] = (e[1] - e[0]).astype(np.float32)
        return n
