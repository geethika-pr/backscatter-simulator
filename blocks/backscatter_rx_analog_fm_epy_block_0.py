import numpy as np
from gnuradio import gr


class harmonic_peak_tracker(gr.sync_block):
    """Receiver for frequency-mapped analog backscatter (HarmonicID,
    Unlocking-sensing, Padmal 2024 style).

    The tag's switching frequency f moves between f0 and f1 with the sensor
    value. Every fft_size samples this block takes an FFT of the received
    baseband, looks for the strongest peak of harmonic n in the band
    [n*f0, n*f1] (adding the mirror side -n*f), refines it between bins, and
    turns it back into a sensor value 0..1:  value = (f_peak/n - f0)/(f1 - f0).
    Output: that value, held until the next FFT (one item per sample), or
    -1 when no peak is snr_db above the band's median (nothing heard).

    Higher n spreads the same frequency change over n times more bins: finer
    resolution with a smaller FFT, but the n-th harmonic is ~20*log10(n) dB
    weaker (50 % duty cycle, odd n only).

    f0, f1:    frequency at value 0 / 1 (must match the tag)
    harmonic:  which harmonic to read (1 = fundamental, 3, 5, ...)
    fft_size:  samples per FFT (bin = samp_rate / fft_size)
    snr_db:    detection threshold (the papers use 10 dB)
    """

    def __init__(self, f0=50e3, f1=100e3, harmonic=1, fft_size=4096,
                 snr_db=10.0, samp_rate=2e6):
        gr.sync_block.__init__(
            self,
            name="Harmonic Peak Tracker",
            in_sig=[np.complex64],
            out_sig=[np.float32],
        )
        self.f0 = float(f0)
        self.f1 = float(f1)
        self.h = max(1, int(harmonic))
        self.N = max(64, int(fft_size))
        self.snr = float(snr_db)
        self.fs = float(samp_rate)
        self.buf = np.zeros(0, np.complex64)
        self.val = -1.0
        self.win = np.hanning(self.N)
        self.last_snr_db = -np.inf

    def _estimate(self, x):
        X = np.abs(np.fft.fft(x * self.win)) ** 2
        fr = np.fft.fftfreq(self.N, 1.0 / self.fs)
        lo, hi = sorted((self.h * self.f0, self.h * self.f1))
        lo, hi = lo - 2 * self.fs / self.N, hi + 2 * self.fs / self.N
        pos = (fr >= lo) & (fr <= hi)
        idx = np.flatnonzero(pos)
        if len(idx) < 3:
            return -1.0
        # add the mirror image (-f) onto the + side
        mirror = np.array([np.argmin(np.abs(fr + fr[i])) for i in idx])
        P = X[idx] + X[mirror]
        k = int(np.argmax(P))
        floor = np.median(P) + 1e-30
        self.last_snr_db = 10 * np.log10(P[k] / floor)
        if self.last_snr_db < self.snr:
            return -1.0
        # parabolic interpolation between bins
        if 0 < k < len(P) - 1:
            a, b, c = np.log(P[k - 1] + 1e-30), np.log(P[k] + 1e-30), np.log(P[k + 1] + 1e-30)
            den = a - 2 * b + c
            off = 0.5 * (a - c) / den if den != 0 else 0.0
        else:
            off = 0.0
        f_peak = fr[idx[k]] + off * self.fs / self.N
        return float((f_peak / self.h - self.f0) / (self.f1 - self.f0))

    def work(self, input_items, output_items):
        x = input_items[0]
        out = output_items[0]
        n = len(x)
        i = 0
        while i < n:
            need = self.N - len(self.buf)
            take = min(need, n - i)
            self.buf = np.concatenate([self.buf, x[i:i + take]])
            out[i:i + take] = self.val          # previous estimate until a new one is ready
            i += take
            if len(self.buf) >= self.N:
                self.val = self._estimate(self.buf[:self.N])
                self.buf = np.zeros(0, np.complex64)
        return n
