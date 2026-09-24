"""Desktop alert policy shared by the desktop shells.

Both shells deliver the same alerts while the dashboard is open - fan_gtk via
Gio.Notification, the Windows shell via a tray balloon - so the decision of
*when* to alert lives here and only the delivery sink differs.
"""

from __future__ import annotations


class DesktopAlerts:
    """Turns live snapshots into desktop notifications.

    ``notify(title, body, key)`` is the delivery sink; ``key`` lets a sink with
    replacement semantics (Gio uses it as the notification id) collapse repeats
    of the same alert. A critical control temperature alerts once and re-arms
    only after the temperature falls 5 °C below the threshold; automation
    notifications are delivered once per ``seq``. Everything is gated on the
    configured ``alerts.desktop`` switch, but the ``seq`` high-water mark
    advances either way so switching alerts on never replays old events.
    """

    def __init__(self, notify):
        self._notify = notify
        self._critical = False
        self._seq = 0

    def maybe_notify(self, snap):
        temp = snap.get("control_temp")
        # 95 is fan_policy.DEFAULT_CRITICAL_TEMP spelled out on purpose: both
        # shells import this module, and fan_policy pulls in the backend, so
        # importing the constant would drag hardware code into a notification
        # policy. This is only a fallback for a snapshot that predates the key.
        critical = snap.get("critical_temp", 95)
        enabled = (snap.get("alerts") or {}).get("desktop")
        if (temp is not None and temp >= critical and enabled
                and snap.get("critical_alerts", True) and not self._critical):
            self._critical = True
            self._notify(
                "Fan Control",
                f"Critical control temperature: {temp:.1f}°C. Maximum cooling engaged.",
                "critical-temp",
            )
        if temp is not None and temp < critical - 5:
            self._critical = False
        events = snap.get("notifications") or []
        if events and max(event["seq"] for event in events) < self._seq:
            # The daemon restarted: its notification counter is per-process and
            # starts at 1 again, so keeping the old high-water mark would
            # suppress every automation alert of the new session.
            self._seq = 0
        for event in events:
            if event["seq"] > self._seq and enabled:
                self._notify("Fan Control automation", event["message"], "rule-" + event["rule"])
            self._seq = max(self._seq, event["seq"])
