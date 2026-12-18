"""Issue #7 (2026-12-18): Logs-tab labels and sudo-line hygiene.

Root cause the tests pin: journalctl -o json carries the unit as
``_SYSTEMD_UNIT``; the old code read ``UNIT``/``SYSTEMD_UNIT`` and therefore
labeled EVERY line "unknown" (live-journal confirmed). Acceptance per Spec:
every row names its real service (or ships no label), and the sudo user
field never appears.
"""
from __future__ import annotations

import json

from glaiss_app.journal import JournalRing, sanitize_text, unit_label


def _rec(**kw):
    base = {"__REALTIME_TIMESTAMP": "1766000000000000", "PRIORITY": "6",
            "MESSAGE": "hello"}
    base.update(kw)
    return json.dumps(base)


def test_unit_label_reads_the_journal_field_that_exists():
    assert unit_label({"_SYSTEMD_UNIT": "model-waitroom.service"}) == "model-waitroom"
    assert unit_label({"UNIT": "strata31.service"}) == "strata31"
    # display aliases keep working with the suffix stripped before the lookup
    assert unit_label({"_SYSTEMD_UNIT": "comfyui.service"}) == "comfy-ui"
    assert unit_label({"_SYSTEMD_UNIT": "xolotl-dsv41.service"}) == "xolotl-dsv41.service"
    assert unit_label({}) is None


def test_ring_labels_units_never_unknown():
    ring = JournalRing()
    ring.add(_rec(_SYSTEMD_UNIT="model-waitroom.service"))
    ring.add(_rec())  # nothing to name the line: no label, NOT the word unknown
    entries = list(ring.records)
    assert entries[0]["unit"] == ["model-waitroom"]
    assert entries[1]["unit"] == []
    assert all("unknown" not in u for e in entries for u in e["unit"])
    # per-unit filtering still matches the label the ring just wrote
    assert ring.tail(unit="model-waitroom")[0]["ts"] == entries[0]["ts"]


def test_sudo_command_line_loses_the_user_and_env_preamble():
    live = ("graffunder :  PWD=/home/graffunder ; USER=root ; "
            "COMMAND=/usr/bin/systemctl start strata-swift")
    out = sanitize_text("sudo", live)
    assert out == "sudo: /usr/bin/systemctl start strata-swift"
    assert "graffunder" not in out and "PWD" not in out and "USER" not in out


def test_sudo_pam_session_chatter_is_dropped_from_the_ring():
    ring = JournalRing()
    ring.add(_rec(_COMM="sudo", _SYSTEMD_UNIT="glaiss.service",
                  MESSAGE="pam_unix(sudo:session): session opened for user root(uid=0) by (uid=1000)"))
    ring.add(_rec(_COMM="sudo", _SYSTEMD_UNIT="glaiss.service",
                  MESSAGE="pam_unix(sudo:session): session closed for user root"))
    assert len(ring.records) == 0
    # the actual command line still lands, labeled with its REAL service
    ring.add(_rec(_COMM="sudo", _SYSTEMD_UNIT="model-waitroom.service",
                  MESSAGE="graffunder : TTY=unknown ; PWD=/ ; USER=root ; "
                          "COMMAND=/usr/bin/systemctl stop xolotl-dsv41.service"))
    e = ring.records[-1]
    assert e["unit"] == ["model-waitroom"]
    assert e["text"] == "sudo: /usr/bin/systemctl stop xolotl-dsv41.service"


def test_non_sudo_text_passes_through_untouched():
    assert sanitize_text("python3", "graffunder : not a sudo line") == "graffunder : not a sudo line"
    assert sanitize_text(None, "plain") == "plain"
