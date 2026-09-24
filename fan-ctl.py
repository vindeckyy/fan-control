#!/usr/bin/env python3
"""Command-line client for fan-control configuration and live state."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent
for _candidate in (_ROOT, pathlib.Path("/usr/local/lib/fan-control"), pathlib.Path("/usr/lib/fan-control")):
    if (_candidate / "fan_backend.py").is_file():
        if str(_candidate) not in sys.path:
            sys.path.insert(0, str(_candidate))
        break

from fan_diagnostics import diagnose
from fan_policy import LEGACY_MODES, PROFILES
from fan_rpc import RpcClient, RpcError, control_socket_path
from fan_runtime import runtime_dir


class Result:
    def __init__(self, stdout="", code=0):
        self.stdout = stdout
        self.code = code


def manual_floor(client):
    """The lowest duty manual mode applies, as the daemon publishes it.

    The pipeline lifts lower targets to this floor, so a client that reports the
    requested value describes a duty the hardware never sees. A daemon that does
    not publish the field has no floor to honour (older builds); the value stays
    0 rather than being guessed.
    """
    try:
        caps = client.call("capabilities")
    except RpcError:
        return 0
    value = caps.get("manual_min_duty") if isinstance(caps, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def run_command(argv):
    parser = argparse.ArgumentParser(
        prog="fan-ctl",
        description=__doc__,
        epilog=(
            f"mode accepts: {', '.join(LEGACY_MODES)} (set it in each daemon session; "
            f"a saved mode is not applied until you do)\n"
            f"profile accepts: {', '.join(PROFILES)} (or 'cycle')\n"
            + "\n".join(
                f"{method.replace('.', ' ')} accepts: {', '.join(keys)}"
                for method, keys in V2_OPTIONS.items()
            )
        ),
    )
    default_config = os.environ.get(
        "FAN_CONTROL_CONFIG",
        str(pathlib.Path(os.environ.get("PROGRAMDATA", "C:\\ProgramData")) / "fan-control" / "fan-control.json")
        if sys.platform == "win32"
        else "/etc/fan-control.json",
    )
    parser.add_argument("--config", default=default_config)
    parser.add_argument("--runtime-dir")
    parser.add_argument(
        "--pipe-name",
        help="override the Windows named-pipe name (tests and diagnostics; "
             "only used on the named-pipe transport -- Windows builds without "
             "AF_UNIX -- where the daemon publishes its name in the control "
             "file)",
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "cmd",
        choices=("status", "profile", "mode", "set", "cap", "config", "curve", "curves", "diagnose", "fans", "rules", "history", "sensors", "diagnostics", "capabilities"),
    )
    parser.add_argument("rest", nargs="*")
    args = parser.parse_intermixed_args(argv)

    if args.cmd in ("fans", "rules", "history", "sensors", "diagnostics", "capabilities") or (
        args.cmd == "curves" and args.rest and args.rest[0] in ("list", "assign")
    ):
        rdir = runtime_dir(demo=False, override=args.runtime_dir)
        with RpcClient(control_socket_path(rdir), pipe_name=args.pipe_name) as client:
            data = _v2_command(client, args.cmd, args.rest)
        return Result(json.dumps(data, indent=2) + "\n")

    def emit(data, text):
        payload = json.dumps(data, indent=2) + "\n" if args.json else text + "\n"
        return Result(payload)

    if args.cmd == "diagnose":
        text = diagnose(args.config)
        return emit({"text": text}, text.rstrip())

    rdir = runtime_dir(demo=False, override=args.runtime_dir)
    with RpcClient(control_socket_path(rdir), pipe_name=args.pipe_name) as client:
        client.connect()
        if args.cmd == "status":
            cfg = client.call("config.get")
            live = client.call("live")
            def _pct(value):
                return f"{value}%" if isinstance(value, (int, float)) and not isinstance(value, bool) else "--%"
            data = {
                "profile": cfg.get("profile", "?"),
                "mode": cfg.get("mode", "?"),
                "max_duty": cfg.get("max_duty", "?"),
                "hysteresis": cfg.get("hysteresis", "?"),
                "critical_temp": cfg.get("critical_temp", "?"),
                "linked": cfg.get("linked", "?"),
                "control_temp": live.get("control_temp"),
                "fan1": live.get("fan1"),
                "fan2": live.get("fan2"),
                "fan3": live.get("fan3"),
                "daemon_reachable": True,
                # False while firmware still owns the fans: without it, `mode
                # manual` reads as "manual control is active" when nothing is
                # being applied yet.
                "control_engaged": live.get("control_engaged"),
                # The daemon's own predicate, so the hint cannot contradict the
                # UI banner (a rule or schedule driving the fans makes this
                # false even though control was never engaged).
                "consent_pending": live.get("consent_pending"),
            }
            ctrl = f"{data['control_temp']}°C" if data["control_temp"] is not None else "--°C"
            text = (
                f"profile {data['profile']}  mode {data['mode']}  "
                f"cap {data['max_duty']}%  hysteresis {data['hysteresis']}  critical {data['critical_temp']}°C  linked {data['linked']}\n"
                f"control_temp {ctrl}  fan1 {_pct(data['fan1'])}  fan2 {_pct(data['fan2'])}  daemon_reachable {data['daemon_reachable']}"
            )
            if data["consent_pending"]:
                # The saved mode is not being applied: firmware owns the fans
                # until a mode is set in this daemon session.
                text += "\nfirmware owns the fans; set a mode to apply the configured one"
            return emit(data, text)
        if args.cmd == "curve":
            cfg = client.call("config.get")
            which = args.rest[0].lower() if args.rest else "shared"
            if which == "cpu":
                curve = cfg.get("curve_cpu") or cfg["curve"]
            elif which == "gpu":
                curve = cfg.get("curve_gpu") or cfg["curve"]
            else:
                curve = cfg["curve"]
            data = {"which": which, "curve": [list(p) for p in curve]}
            text = f"{which.upper()} curve:\n" + "\n".join(f"  {t}°C -> {d}%" for t, d in curve)
            return emit(data, text)
        if args.cmd == "curves":
            cfg = client.call("config.get")
            named = cfg.get("named_curves") or {}
            if args.rest:
                sub = args.rest[0]
                if sub == "load" and len(args.rest) > 1:
                    target = args.rest[1]
                    if target not in named:
                        raise SystemExit(f"unknown named curve {target!r}")
                    client.call("curves.load", {"name": target})
                    return emit({"ok": True, "loaded": target}, f"loaded curve {target}")
                if sub in named:
                    c = named[sub]
                    return emit({"name": sub, "curve": [list(p) for p in c]}, f"{sub}:\n" + "\n".join(f"  {t}°C -> {d}%" for t, d in c))
                raise SystemExit(f"unknown named curve {sub!r}")
            data = {
                "profiles": list(PROFILES.keys()),
                "named_curves": sorted(named.keys()),
            }
            text = f"Built-in profiles: {', '.join(data['profiles'])}\nSaved named curves: {', '.join(data['named_curves']) or 'none'}"
            return emit(data, text)
        if args.cmd == "profile":
            if args.rest and args.rest[0] == "cycle":
                subset = args.rest[1:]
                invalid = [p for p in subset if p not in PROFILES]
                if invalid:
                    raise SystemExit(
                        f"unknown profile(s) {', '.join(invalid)}; expected a subset of: {', '.join(PROFILES.keys())}"
                    )
                params = {"profiles": subset} if subset else {}
                reply = client.call("profile.cycle", params)
                prof = reply.get("changed", {}).get("profile") or reply.get("config", {}).get("profile")
                return emit({"ok": True, "profile": prof}, f"profile {prof}")
            if not args.rest or args.rest[0] not in PROFILES:
                raise SystemExit(f"profile must be one of: {', '.join(PROFILES.keys())}, or 'cycle'")
            prof = args.rest[0]
            client.call("profile", {"profile": prof})
            return emit({"ok": True, "profile": prof}, f"profile {prof}")
        if args.cmd == "mode":
            if not args.rest or args.rest[0] not in LEGACY_MODES:
                raise SystemExit(f"mode must be one of {', '.join(LEGACY_MODES)}")
            m = args.rest[0]
            client.call("mode", {"mode": m})
            return emit({"ok": True, "mode": m}, f"mode {m}")
        if args.cmd == "set":
            if len(args.rest) < 2:
                raise SystemExit("usage: fan-ctl set <fan> <pct>")
            try:
                fan = int(args.rest[0])
                pct = int(args.rest[1])
            except ValueError:
                raise SystemExit("fan and pct must be integers") from None
            if not 0 <= pct <= 100:
                raise SystemExit("pct must be 0-100")
            floor = manual_floor(client)
            applied = max(pct, floor)
            client.call("set", {"fan": fan, "pct": applied})
            note = f" (raised to the {floor}% manual floor)" if applied != pct else ""
            return emit(
                {"ok": True, "fan": fan, "pct": applied},
                f"fan {fan} -> {applied}%{note}",
            )
        if args.cmd == "cap":
            if not args.rest:
                raise SystemExit("usage: fan-ctl cap <pct>")
            try:
                val = int(args.rest[0])
            except ValueError:
                raise SystemExit("cap must be an integer percentage") from None
            val = max(20, min(100, val))
            client.call("config", {"max_duty": val})
            return emit({"ok": True, "max_duty": val}, f"cap set to {val}%")
        if args.cmd == "config":
            cfg = client.call("config.get")
            if not args.rest:
                data = {
                    "max_duty": cfg["max_duty"],
                    "hysteresis": cfg["hysteresis"],
                    "critical_temp": cfg["critical_temp"],
                    "linked": cfg["linked"],
                    "theme": cfg.get("theme", "dark"),
                }
                text = "\n".join(f"{k} = {v}" for k, v in data.items())
                return emit(data, text)
            def number(key, val, low, high):
                # int() used to escape as a traceback: main() catches SystemExit
                # and the connection errors, so `config max_duty=abc` printed a
                # ValueError stack instead of naming the accepted range.
                try:
                    value = int(val)
                except ValueError:
                    raise SystemExit(
                        f"{key} must be an integer between {low} and {high} (got {val!r})"
                    ) from None
                return max(low, min(high, value))

            updated = {}
            for item in args.rest:
                if "=" not in item:
                    raise SystemExit(f"config arguments must be key=value (got {item!r})")
                key, val = item.split("=", 1)
                key = key.strip()
                if key == "max_duty":
                    updated[key] = number(key, val, 20, 100)
                elif key == "hysteresis":
                    updated[key] = number(key, val, 0, 30)
                elif key == "critical_temp":
                    updated[key] = number(key, val, 70, 110)
                elif key == "linked":
                    # A membership test read anything unrecognised as "no", so
                    # `linked=ture` wrote False - the opposite of the request -
                    # and reported success. Refuse the value instead.
                    updated[key] = _boolean(key, val)
                elif key == "theme":
                    # An invalid theme was dropped, and dropping the only
                    # argument printed "updated config: " with exit 0.
                    if val not in ("dark", "light"):
                        raise SystemExit(f"theme must be dark or light (got {val!r})")
                    updated[key] = val
                else:
                    # The two keys users reach for here have commands of their
                    # own, and "unknown config key" alone leaves them guessing -
                    # especially for `mode`, which is also the consent gate's
                    # subject: a saved mode is not applied until it is set in
                    # this daemon session.
                    if key == "mode":
                        raise SystemExit(
                            "mode is not a config key; use: "
                            f"fan-ctl mode <{'|'.join(LEGACY_MODES)}>"
                        )
                    if key == "profile":
                        raise SystemExit(
                            "profile is not a config key; use: fan-ctl profile <name>"
                        )
                    raise SystemExit(f"unknown config key: {key}")
            client.call("config", updated)
            return emit({"ok": True, "updated": updated}, f"updated config: {', '.join(f'{k}={v}' for k, v in updated.items())}")
        raise SystemExit("unknown command")


# The flat options each command accepts. The RPC handlers ignore keys they do
# not know, which is deliberate - the dashboard posts whole objects back - so a
# typo on the command line (`fans configure fan1 maxduty=60`) used to report
# success while the bound never moved. The CLI knows exactly which keys it is
# forwarding, so it is the layer that can refuse one.
V2_OPTIONS = {
    "fans.configure": ("name", "enabled", "min_duty", "max_duty", "control"),
    "fans.test": ("delta", "duration_ms"),
    "history.query": ("fans", "sensors", "max_points", "since", "until"),
    "history.stats": ("since", "until"),
}

# Keys the controller reads for each control type. It keeps the fan's existing
# value for every other key, so a plausible slip like
# `control={"type":"manual","duty":50}` - "duty" is this project's own word in
# min_duty/max_duty - switched the fan to manual at its OLD target, engaged the
# consent flag, and reported success while the requested 50% never arrived. A
# key belonging to a different type is ignored just as silently.
CONTROL_KEYS_BY_TYPE = {
    "linked": (),
    "profile": ("temp_source",),
    "curve": ("curve_ref",),
    "manual": ("target",),
}
# Every key any type reads, in a stable order for messages.
CONTROL_KEYS = ("type",) + tuple(
    key for key in ("curve_ref", "temp_source", "target")
    if any(key in keys for keys in CONTROL_KEYS_BY_TYPE.values())
)


def _boolean(key, val):
    """The words a user actually types. Without this, `enabled=no` reached the
    handler as the string "no", where bool("no") is True: asking to disable a
    fan enabled it."""
    lowered = str(val).strip().lower()
    if lowered in ("true", "1", "yes", "on"):
        return True
    if lowered in ("false", "0", "no", "off"):
        return False
    raise SystemExit(
        f"{key} must be one of true, false, 1, 0, yes, no, on, off (got {val!r})"
    )


def _check_control(client, fan_id, control):
    """Refuse control keys the handler would ignore. The dashboard posts its own
    control object, so this check belongs to the CLI.

    A key that belongs to a different control type is only a problem when it
    asks for something: the daemon stores and republishes all four keys (unused
    ones null or zero), so the whole object from `fans list` has to stay valid
    input here.
    """
    ctype = control.get("type")
    unknown = [key for key in control if key != "type" and key not in CONTROL_KEYS]
    if unknown:
        raise SystemExit(
            f"unknown control key {', '.join(repr(key) for key in unknown)}; "
            f"accepted: {', '.join(CONTROL_KEYS)}"
        )
    keys = CONTROL_KEYS_BY_TYPE.get(ctype)
    if keys is None:
        return  # unknown type: the handler refuses it by name
    if ctype == "profile" and control.get("temp_source") not in ("cpu", "gpu", None):
        # The handler substitutes a default for an unrecognised source, so the
        # fan would run on cpu while the command reports success.
        raise SystemExit(
            f"temp_source must be cpu or gpu (got {control['temp_source']!r})"
        )
    ignored = [key for key in control if key != "type" and key not in keys]
    if not ignored:
        return  # nothing inapplicable, so no need to read the fan's state
    current = None
    try:
        for record in client.call("fans.list", {}).get("fans", []):
            if record.get("id") == fan_id:
                current = record.get("control")
                break
    except (RuntimeError, OSError):
        return  # the configure call below reports the connection failure
    if current is None:
        return  # unknown fan: the handler names it
    still = [key for key in ignored if control[key] != current.get(key)]
    if still:
        raise SystemExit(
            f"control key {', '.join(repr(key) for key in still)} is not used by type "
            f"{ctype!r} and would be ignored; accepted for that type: "
            f"{', '.join(('type',) + keys)}"
        )


def _v2_command(client, command, rest):
    def options(method, items):
        accepted = V2_OPTIONS[method]
        result = {}
        for item in items:
            if "=" not in item:
                raise SystemExit("options must be key=value; use JSON for control objects and arrays")
            key, value = item.split("=", 1)
            # expected_revision is the protocol's own key, not a per-command
            # option, so it is accepted everywhere and never advertised.
            if key not in accepted and key != "expected_revision":
                raise SystemExit(
                    f"unknown option {key!r} for {method}; accepted: {', '.join(accepted)}"
                )
            try:
                result[key] = json.loads(value)
            except ValueError:
                result[key] = value
        return result

    if command in ("diagnostics", "capabilities"):
        return client.call("diagnostics.snapshot" if command == "diagnostics" else command)
    sub = rest[0] if rest else "list"
    if command == "fans" and sub in ("configure", "test"):
        if len(rest) < 2:
            raise SystemExit(
                f"usage: fan-ctl fans {sub} fan1 "
                f"{'|'.join(f'{key}=<value>' for key in V2_OPTIONS[f'fans.{sub}'])} ..."
            )
        payload = {"fan": rest[1], **options(f"fans.{sub}", rest[2:])}
        if sub == "configure":
            if "enabled" in payload and not isinstance(payload["enabled"], bool):
                payload["enabled"] = _boolean("enabled", payload["enabled"])
            if isinstance(payload.get("control"), dict):
                _check_control(client, payload["fan"], payload["control"])
        return client.call(f"fans.{sub}", payload)
    if command == "curves" and sub == "assign":
        if len(rest) != 3:
            raise SystemExit("usage: fan-ctl curves assign fan1 curve_id")
        return client.call("curves.assign", {"fan": rest[1], "curve_ref": rest[2]})
    if command == "rules" and sub in ("test", "enable", "disable"):
        if len(rest) != 2:
            raise SystemExit(f"usage: fan-ctl rules {sub} rule_id")
        if sub == "test":
            return client.call("rules.test", {"id": rest[1]})
        listing = client.call("rules.list")
        rule = next((r for r in listing["rules"] if r["id"] == rest[1]), None)
        if rule is None:
            raise SystemExit(f"unknown rule {rest[1]!r}")
        rule["enabled"] = sub == "enable"
        return client.call("rules.set", {"rule": rule, "expected_revision": listing["config_revision"]})
    if command == "history" and sub in ("query", "stats"):
        return client.call(f"history.{sub}", options(f"history.{sub}", rest[1:]))
    if sub == "list" and command in ("fans", "curves", "rules", "sensors"):
        return client.call(f"{command}.list")
    raise SystemExit(f"unknown {command} operation {sub!r}")


def main():
    # Human output carries "°C". A redirected stdout on Windows would encode it
    # in the locale code page (0xb0) while the console and every other platform
    # use UTF-8, so make the pipe deterministic instead of surprising whoever
    # parses it. Console output is already UTF-8; this only changes pipes/files.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError, OSError):
            pass
    use_json = "--json" in sys.argv
    try:
        result = run_command(sys.argv[1:])
    except SystemExit as exc:
        if exc.code in (0, None):
            return
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
            sys.exit(1)
        sys.exit(exc.code)
    except (ConnectionError, PermissionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
    except RuntimeError as exc:
        code = getattr(exc, "code", None)
        if use_json:
            sys.stdout.write(json.dumps({"ok": False, "code": code or "ERROR", "message": str(exc)}) + "\n")
        else:
            print(f"error [{code}] {exc}" if code else f"error: {exc}", file=sys.stderr)
        sys.exit(1)
    if result.stdout:
        sys.stdout.write(result.stdout)


if __name__ == "__main__":
    main()
