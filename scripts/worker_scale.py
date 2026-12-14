"""Reconcile the configured Xiaobai worker counts with the installed systemd units."""

import argparse
import re
import subprocess

from shared.runtime_config import validate, value


def run(*args):
    return subprocess.check_output(["systemctl", *args], text=True, timeout=30)


def instance_number(unit):
    if "@" not in unit:
        return 1
    return int(unit.split("@", 1)[1].split(".", 1)[0])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Apply the displayed changes")
    args = parser.parse_args()
    validate()

    # Retired installed units must never multiply the four new category pools.
    for role in ('edit','generation','discovery'):
        known=run('list-units',f'updream-video-ds-{role}-worker*','--state=active,activating','--no-legend','--no-pager')
        if known.strip():
            raise RuntimeError('Retired media services are active; complete the offline topology migration first: '+role)

    for role, option in (
        ("dsh", "DSH_WORKER_COUNT"),
        ("media", "MEDIA_WORKER_COUNT"),
    ):
        stem = f"updream-video-ds-{role}-worker"
        count = value(option)
        pattern = re.compile(rf"{re.escape(stem)}(?:@\d+)?\.service")
        desired = {stem + ("" if i == 1 else f"@{i}") + ".service" for i in range(1, count + 1)}
        known = run("list-unit-files", stem + "*", "--no-legend", "--no-pager")
        known += run("list-units", stem + "*", "--all", "--no-legend", "--no-pager")
        current = {name for line in known.splitlines() if (fields := line.split())
                   for name in fields[:2] if pattern.fullmatch(name)
                   and any(state in fields[1:4] for state in ("enabled", "enabled-runtime", "active", "activating"))}
        print(f"{role}: {count} configured")
        for unit in sorted(desired | current, key=instance_number):
            if unit in desired:
                enabled = subprocess.run(["systemctl", "is-enabled", "--quiet", unit], check=False, timeout=10).returncode == 0
                active = subprocess.run(["systemctl", "is-active", "--quiet", unit], check=False, timeout=10).returncode == 0
                if enabled and active:
                    continue
                action = "enable"
            else:
                action = "disable"
            print(f"  systemctl {action} --now {unit}")
            if args.apply:
                subprocess.run(["systemctl", action, "--now", unit], check=True, timeout=60)


if __name__ == "__main__":
    main()
