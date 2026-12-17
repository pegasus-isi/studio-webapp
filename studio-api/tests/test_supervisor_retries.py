"""Every supervised program must retry more than supervisord's default 3.

A program that fails to start three times in a row goes FATAL and is never
tried again, while supervisord (PID 1) stays up, so the pod looks healthy with
part of Studio permanently down until a manual restart (INF-6, #639). Only
opencode used to set this.
"""

from __future__ import annotations

import configparser
import os


def test_every_program_retries_at_least_ten_times():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(os.path.dirname(here), "docker", "supervisor", "supervisord.conf")
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(path)
    programs = [s for s in cp.sections() if s.startswith("program:")]
    assert programs
    low = {p: cp[p].get("startretries") for p in programs
           if int(cp[p].get("startretries", "3")) < 10}
    assert not low, f"programs with fewer than 10 start retries: {low}"
