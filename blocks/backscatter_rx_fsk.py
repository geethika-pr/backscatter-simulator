# -*- coding: utf-8 -*-

#
# SPDX-License-Identifier: GPL-3.0
#
# GNU Radio Python Flow Graph
# Title: Reciever FSK (Backscatter)
# GNU Radio version: 3.10.12.0

from gnuradio import blocks
from gnuradio import digital
from gnuradio import gr
from gnuradio.filter import firdes
from gnuradio.fft import window
import sys
import signal
import backscatter_rx_fsk_epy_block_0 as epy_block_0  # embedded python block
import cmath, math
import threading







class backscatter_rx_fsk(gr.hier_block2):
    def __init__(self, avg_len=100, dc_len=1024, enable_avg=1, fsk_win=200, leak_phase_deg=180.0, samp_rate=2e6, sc_f0=50e3, sc_f1=100e3, si_enable=1, si_isolation_db=25.0):
        gr.hier_block2.__init__(
            self, "Reciever FSK (Backscatter)",
                gr.io_signature.makev(2, 2, [gr.sizeof_gr_complex*1, gr.sizeof_gr_complex*1]),
                gr.io_signature(1, 1, gr.sizeof_char*1),
        )

        ##################################################
        # Parameters
        ##################################################
        self.avg_len = avg_len
        self.dc_len = dc_len
        self.enable_avg = enable_avg
        self.fsk_win = fsk_win
        self.leak_phase_deg = leak_phase_deg
        self.samp_rate = samp_rate
        self.sc_f0 = sc_f0
        self.sc_f1 = sc_f1
        self.si_enable = si_enable
        self.si_isolation_db = si_isolation_db

        ##################################################
        # Blocks
        ##################################################

        self.epy_block_0 = epy_block_0.fsk_energy_detector(f0=sc_f0, f1=sc_f1, win=fsk_win, use_mirror=1, samp_rate=samp_rate)
        self.digital_binary_slicer_fb_0 = digital.binary_slicer_fb()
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
        self.connect((self.digital_binary_slicer_fb_0, 0), (self, 0))
        self.connect((self.epy_block_0, 0), (self.digital_binary_slicer_fb_0, 0))
        self.connect((self, 0), (self.blocks_add_xx_0, 0))
        self.connect((self, 0), (self.blocks_selector_0, 0))
        self.connect((self, 1), (self.blocks_multiply_const_vxx_0, 0))


    def get_avg_len(self):
        return self.avg_len

    def set_avg_len(self, avg_len):
        self.avg_len = avg_len

    def get_dc_len(self):
        return self.dc_len

    def set_dc_len(self, dc_len):
        self.dc_len = dc_len

    def get_enable_avg(self):
        return self.enable_avg

    def set_enable_avg(self, enable_avg):
        self.enable_avg = enable_avg

    def get_fsk_win(self):
        return self.fsk_win

    def set_fsk_win(self, fsk_win):
        self.fsk_win = fsk_win
        self.epy_block_0.win = self.fsk_win

    def get_leak_phase_deg(self):
        return self.leak_phase_deg

    def set_leak_phase_deg(self, leak_phase_deg):
        self.leak_phase_deg = leak_phase_deg
        self.blocks_multiply_const_vxx_0.set_k((10.0 ** (-self.si_isolation_db / 20.0)) * cmath.exp(1j * math.pi * self.leak_phase_deg / 180.0))

    def get_samp_rate(self):
        return self.samp_rate

    def set_samp_rate(self, samp_rate):
        self.samp_rate = samp_rate
        self.epy_block_0.samp_rate = self.samp_rate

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

