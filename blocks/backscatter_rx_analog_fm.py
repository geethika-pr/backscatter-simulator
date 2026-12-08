# -*- coding: utf-8 -*-

#
# SPDX-License-Identifier: GPL-3.0
#
# GNU Radio Python Flow Graph
# Title: Reciever Analog FM (Backscatter)
# GNU Radio version: 3.10.12.0

from gnuradio import blocks
from gnuradio import gr
from gnuradio.filter import firdes
from gnuradio.fft import window
import sys
import signal
import backscatter_rx_analog_fm_epy_block_0 as epy_block_0  # embedded python block
import cmath, math
import threading







class backscatter_rx_analog_fm(gr.hier_block2):
    def __init__(self, fft_size=4096, harmonic=1, leak_phase_deg=180.0, samp_rate=2e6, sc_f0=50e3, sc_f1=60e3, si_enable=1, si_isolation_db=25.0, snr_db=10.0):
        gr.hier_block2.__init__(
            self, "Reciever Analog FM (Backscatter)",
                gr.io_signature.makev(2, 2, [gr.sizeof_gr_complex*1, gr.sizeof_gr_complex*1]),
                gr.io_signature(1, 1, gr.sizeof_float*1),
        )

        ##################################################
        # Parameters
        ##################################################
        self.fft_size = fft_size
        self.harmonic = harmonic
        self.leak_phase_deg = leak_phase_deg
        self.samp_rate = samp_rate
        self.sc_f0 = sc_f0
        self.sc_f1 = sc_f1
        self.si_enable = si_enable
        self.si_isolation_db = si_isolation_db
        self.snr_db = snr_db

        ##################################################
        # Blocks
        ##################################################

        self.epy_block_0 = epy_block_0.harmonic_peak_tracker(f0=sc_f0, f1=sc_f1, harmonic=harmonic, fft_size=fft_size, snr_db=snr_db, samp_rate=samp_rate)
        self.blocks_selector_0 = blocks.selector(gr.sizeof_gr_complex*1,si_enable,0)
        self.blocks_selector_0.set_enabled(True)
        self.blocks_multiply_const_vxx_0 = blocks.multiply_const_cc((10.0 ** (-si_isolation_db / 20.0)) * cmath.exp(1j * math.pi * leak_phase_deg / 180.0))
        self.blocks_add_xx_0 = blocks.add_vcc(1)


        ##################################################
        # Connections
        ##################################################
        self.connect((self.blocks_add_xx_0, 0), (self.blocks_selector_0, 1))
        self.connect((self.blocks_multiply_const_vxx_0, 0), (self.blocks_add_xx_0, 1))
        self.connect((self.blocks_selector_0, 0), (self.epy_block_0, 0))
        self.connect((self.epy_block_0, 0), (self, 0))
        self.connect((self, 0), (self.blocks_add_xx_0, 0))
        self.connect((self, 0), (self.blocks_selector_0, 0))
        self.connect((self, 1), (self.blocks_multiply_const_vxx_0, 0))


    def get_fft_size(self):
        return self.fft_size

    def set_fft_size(self, fft_size):
        self.fft_size = fft_size

    def get_harmonic(self):
        return self.harmonic

    def set_harmonic(self, harmonic):
        self.harmonic = harmonic

    def get_leak_phase_deg(self):
        return self.leak_phase_deg

    def set_leak_phase_deg(self, leak_phase_deg):
        self.leak_phase_deg = leak_phase_deg
        self.blocks_multiply_const_vxx_0.set_k((10.0 ** (-self.si_isolation_db / 20.0)) * cmath.exp(1j * math.pi * self.leak_phase_deg / 180.0))

    def get_samp_rate(self):
        return self.samp_rate

    def set_samp_rate(self, samp_rate):
        self.samp_rate = samp_rate

    def get_sc_f0(self):
        return self.sc_f0

    def set_sc_f0(self, sc_f0):
        self.sc_f0 = sc_f0
        self.epy_block_0.f0 = self.sc_f0

    def get_sc_f1(self):
        return self.sc_f1

    def set_sc_f1(self, sc_f1):
        self.sc_f1 = sc_f1
        self.epy_block_0.f1 = self.sc_f1

    def get_si_enable(self):
        return self.si_enable

    def set_si_enable(self, si_enable):
        self.si_enable = si_enable
        self.blocks_selector_0.set_input_index(self.si_enable)

    def get_si_isolation_db(self):
        return self.si_isolation_db

    def set_si_isolation_db(self, si_isolation_db):
        self.si_isolation_db = si_isolation_db
        self.blocks_multiply_const_vxx_0.set_k((10.0 ** (-self.si_isolation_db / 20.0)) * cmath.exp(1j * math.pi * self.leak_phase_deg / 180.0))

    def get_snr_db(self):
        return self.snr_db

    def set_snr_db(self, snr_db):
        self.snr_db = snr_db

