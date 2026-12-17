"""JupyterLab must be pinned to one exact version in both images.

With ``jupyterlab>=4.2`` a rebuild took whatever was newest. 4.7.0 removed the
``LabApp.page_config_data`` trait Studio's config set, and JupyterLab
crash-looped on ``:develop`` while the build itself passed (#749). Pinned, a
JupyterLab upgrade is a reviewed change. The OOD image is built from a
different file, so it is checked too, and must match.
"""

from __future__ import annotations

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DOCKERFILE = os.path.join(ROOT, "Dockerfile")
OOD_DEF = os.path.join(ROOT, "ood-app", "studio-el9.def")

_SPEC = re.compile(r"""^\s*"?jupyterlab([=<>!~][^\s"\\]*)?"?\s*\\?\s*$""")


def _specs(path: str) -> list[str]:
    with open(path, encoding="utf-8") as fh:
        lines = [l for l in fh if not l.lstrip().startswith("#")]
    return [m.group(1) or "" for l in lines if (m := _SPEC.match(l))]


def test_dockerfile_pins_jupyterlab_exactly():
    specs = _specs(DOCKERFILE)
    assert specs, "Dockerfile no longer installs jupyterlab"
    assert all(re.fullmatch(r"==\d+\.\d+\.\d+", s) for s in specs), specs


def test_ood_image_pins_the_same_jupyterlab():
    ood = _specs(OOD_DEF)
    assert ood, "studio-el9.def no longer installs jupyterlab"
    assert set(ood) == set(_specs(DOCKERFILE)), (ood, _specs(DOCKERFILE))
