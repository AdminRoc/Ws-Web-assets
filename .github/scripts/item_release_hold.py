"""Defer one reviewed DE input only while a complete release is still served."""
import argparse
import os
from pathlib import Path

import publish_item_release_pointer as pub
import verify_main_site_item_release as site


# Assets #9, run 48966254297: two Ancient Thumper and four Sump Cataphract
# sources missing. This never authorizes a removal. A changed input, review or base
# goes back through the full producer, including the Core continuity guard.
REVIEWED_CONFLICT = (
    "310e86fd629fb7341f4ad46e17326dba2486fe3f6113da0b9d7d3b6b416c54a3",
    "ffe558375fe00f4e64048029170eb7266763f2ebe02d65b6fd3e01526e79f34d",
    "057659838e9ca0373ac04b641922c0c87528333a18402b0b98d665ae3fd8b141",
)


def known_conflict(raw, baseline, review):
    return (pub.sha(raw), pub.sha(baseline), pub.sha(review)) == REVIEWED_CONFLICT


def verify_serving(required_drops=None):
    active, payloads = pub.read_active_release()
    if required_drops and pub.sha(payloads["drops-index.json"]) != required_drops:
        raise SystemExit("Current Item drops differ from the reviewed baseline")
    expected = {name: (pub.sha(payloads[name]), len(payloads[name])) for name in site.ARTIFACTS}
    if site.check_once(expected, deadline=site.monotonic_deadline(70)):
        raise SystemExit("Main-site Item pair not verified against the active Git release")
    pub.verify_current_snapshot(active, payloads)
    return (f"Verified Item delivery at Git {active['assets_revision']}, generation {active['generation']}, "
            f"slot {active['snapshot']['slot']}, {len(payloads)} files and both main-site artifacts.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, help="DE HTML. Omit for a read-only audit after a failed producer.")
    args = parser.parse_args()
    if args.input:
        raw = args.input.read_bytes()
        if not raw:
            raise SystemExit("Empty official drop table")
        review = Path(__file__).with_name("reviewed-drop-source-removals-tau.json").read_bytes()
        if not known_conflict(raw, (pub.ROOT / "data/item/drops-index.json").read_bytes(), review):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write("produce=true\n")
            return
        title = f"HELD - Assets #9, reviewed DE input {pub.sha(raw)}. No WM capture or publication."
        print("::warning::" + title)
    else:
        title = "Producer failed. Read-only check of the currently served release."
    receipt = verify_serving(REVIEWED_CONFLICT[1] if args.input else None)
    print(receipt)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        summary.write(f"### {title}\n\n{receipt}\n\nDelivery verification does not establish data freshness.\n")
    if args.input:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write("produce=false\n")


if __name__ == "__main__":
    main()
